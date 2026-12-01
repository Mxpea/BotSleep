"""Unit tests for P1-1 hard scheduler gates, short spine defer, dynamic idle tools, and cooldown surface escape."""

from __future__ import annotations

import json
import tempfile
import time
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.goal_mount import ActiveGoalMount
from v2.bt.kernel import Status
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.competition_scheduler import CompetitionScheduler
from v2.planner.deps_planner import AsyncLLMReplanNode, DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.planner.llm_client import LLMResponse, LLMToolCall, OpenAIBrain
from v2.planner.model_worker import SerialModelWorker
from v2.primitives.base import PrimitiveContext
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition.manager import COMPETITION_TOOL_NAMES, CompetitionManager
from v2.tasks.surface import ReturnToSurfaceTask


class _NeverCalledBrain(OpenAIBrain):
    def __init__(self) -> None:
        pass

    def chat(self, messages, tools=None):  # pragma: no cover - must never be called
        raise AssertionError("Brain should not be called during deterministic escape")


def _make_runtime_ctx(sim: VirtualMcApiServer, td: str, url: str, name: str = "GateTestBot"):
    db = UnifiedWorldDB.for_scope(td, url, name, "w1")
    journal = PendingTransactionJournal(db)
    client = MinecraftAgentClient(url, name, "pass")
    client.login()
    gw = VirtualWorldGateway(client, db=db)
    ctx = PrimitiveContext(gw, journal)
    return db, journal, client, gw, ctx


class TestSchedulerGatesAndDynamicTools(unittest.TestCase):
    def test_hard_entity_and_material_precondition_gates(self) -> None:
        cat = TaskCatalogue()
        mgr = CompetitionManager(cat, eligibility_overrides={"minecraft:husbandry/safely_harvest_honey": True})
        sched = CompetitionScheduler(cat, mgr)

        def offered(bb: Blackboard) -> set[str]:
            return {c.item for c in sched.select_top(bb, limit=200)}

        # 1) tame_an_animal: skipped when unseen or lacking required item for wolf/cat; allowed for horse or matching item
        bb_tame = Blackboard()
        bb_tame.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "health": 20.0}
        bb_tame.inventory_counts = {"bone": 5}
        self.assertNotIn("minecraft:husbandry/tame_an_animal", offered(bb_tame))

        bb_tame.inventory_counts = {}
        bb_tame.entities = [{"id": 1, "name": "wolf", "type": "passive", "pos": [4.0, 64.0, 0.5]}]
        self.assertNotIn("minecraft:husbandry/tame_an_animal", offered(bb_tame))

        bb_tame.inventory_counts = {"bone": 1}
        self.assertIn("minecraft:husbandry/tame_an_animal", offered(bb_tame))

        bb_tame.inventory_counts = {}
        bb_tame.entities = [{"id": 2, "name": "cat", "type": "passive", "pos": [4.0, 64.0, 0.5]}]
        self.assertNotIn("minecraft:husbandry/tame_an_animal", offered(bb_tame))

        bb_tame.inventory_counts = {"cod": 1}
        self.assertIn("minecraft:husbandry/tame_an_animal", offered(bb_tame))

        bb_tame.inventory_counts = {}
        bb_tame.entities = [{"id": 3, "name": "horse", "type": "passive", "pos": [4.0, 64.0, 0.5]}]
        self.assertIn("minecraft:husbandry/tame_an_animal", offered(bb_tame))

        # 2) make_a_sign_glow: skipped when glow_ink_sac == 0 and no glow_squid nearby
        bb_sign = Blackboard()
        bb_sign.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "health": 20.0}
        bb_sign.inventory_counts = {"oak_sign": 1}
        self.assertNotIn("minecraft:husbandry/make_a_sign_glow", offered(bb_sign))

        bb_sign.inventory_counts["glow_ink_sac"] = 1
        self.assertIn("minecraft:husbandry/make_a_sign_glow", offered(bb_sign))

        bb_sign.inventory_counts = {"oak_sign": 1}
        bb_sign.entities = [{"id": 4, "name": "glow_squid", "type": "passive", "pos": [5.0, 62.0, 0.5]}]
        self.assertIn("minecraft:husbandry/make_a_sign_glow", offered(bb_sign))

        # 3) safely_harvest_honey: skipped when no bee_nest/beehive/bee nearby (even with campfire/glass_bottle)
        bb_honey = Blackboard()
        bb_honey.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "health": 20.0}
        bb_honey.inventory_counts = {"campfire": 1, "glass_bottle": 1, "oak_log": 4, "coal": 4}
        self.assertNotIn("minecraft:husbandry/safely_harvest_honey", offered(bb_honey))

        bb_honey.entities = [{"id": 5, "name": "bee", "type": "passive", "pos": [4.0, 65.0, 0.5]}]
        self.assertIn("minecraft:husbandry/safely_harvest_honey", offered(bb_honey))

        bb_honey.entities = []
        bb_honey.set("island_recon", {"bee_nest": [{"dim": "overworld", "pos": [8.0, 66.0, 0.5]}]}, writer="test")
        self.assertIn("minecraft:husbandry/safely_harvest_honey", offered(bb_honey))

        # 4) fishy_business: skipped when fishing_rod == 0 and string < 2 and no spider nearby
        bb_fish = Blackboard()
        bb_fish.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "health": 20.0}
        bb_fish.inventory_counts = {"string": 1}
        self.assertNotIn("minecraft:husbandry/fishy_business", offered(bb_fish))

        bb_fish.inventory_counts = {"string": 2}
        self.assertIn("minecraft:husbandry/fishy_business", offered(bb_fish))

        bb_fish.inventory_counts = {"fishing_rod": 1}
        self.assertIn("minecraft:husbandry/fishy_business", offered(bb_fish))

        bb_fish.inventory_counts = {}
        bb_fish.entities = [{"id": 6, "name": "spider", "type": "hostile", "pos": [6.0, 64.0, 0.5]}]
        self.assertIn("minecraft:husbandry/fishy_business", offered(bb_fish))

        # 5) sniper_duel: down-weighted out of top-5 while active_spine_stage < 3 unless is_opp and bow > 0 and arrow >= 8
        bb_snip = Blackboard()
        bb_snip.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "health": 20.0}
        bb_snip.inventory_counts = {"bow": 1, "arrow": 7}
        bb_snip.entities = [{"id": 7, "name": "skeleton", "type": "hostile", "pos": [8.0, 64.0, 0.5]}]
        self.assertNotIn("minecraft:adventure/sniper_duel", [c.item for c in sched.select_top(bb_snip, limit=5)])

        bb_snip.inventory_counts = {"bow": 1, "arrow": 8}
        self.assertIn("minecraft:adventure/sniper_duel", [c.item for c in sched.select_top(bb_snip, limit=5)])

        # Without bow+8 arrows, stage 3 lifts the early-spine penalty when skeleton is nearby
        mgr_s3 = CompetitionManager(cat)
        mgr_s3.completed_ids.update({
            "minecraft:story/mine_stone",
            "minecraft:story/upgrade_tools",
            "minecraft:story/smelt_iron",
            "minecraft:story/iron_tools",
            "minecraft:story/obtain_armor",
            "minecraft:story/mine_diamond",
            "minecraft:story/shiny_gear",
        })
        sched_s3 = CompetitionScheduler(cat, mgr_s3)
        bb_snip.inventory_counts = {"bow": 1, "arrow": 8}
        self.assertIn("minecraft:adventure/sniper_duel", [c.item for c in sched_s3.select_top(bb_snip, limit=5)])

    def test_short_defer_backoff_for_core_spine_tasks(self) -> None:
        cat = TaskCatalogue()
        core_ids = (
            "minecraft:story/mine_stone",
            "minecraft:story/upgrade_tools",
            "minecraft:story/smelt_iron",
            "minecraft:story/iron_tools",
            "minecraft:story/obtain_armor",
            "minecraft:story/mine_diamond",
            "minecraft:story/shiny_gear",
        )
        mgr = CompetitionManager(cat, defer_seconds=300.0)
        for aid in core_ids:
            mgr.select_task(aid)
            r1 = mgr.force_exit_task("stalled_1")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["fails"], 1)
            self.assertLessEqual(r1["defer_seconds"], 90.0)
            self.assertGreater(r1["defer_seconds"], 0.0)

            mgr.deferred_until.pop(aid, None)
            mgr.select_task(aid)
            r2 = mgr.force_exit_task("stalled_2")
            self.assertEqual(r2["fails"], 2)
            self.assertLessEqual(r2["defer_seconds"], 120.0)
            self.assertGreater(r2["defer_seconds"], 0.0)

            mgr.deferred_until.pop(aid, None)
            mgr.select_task(aid)
            r3 = mgr.force_exit_task("stalled_3")
            self.assertEqual(r3["fails"], 3)
            self.assertGreaterEqual(r3["defer_seconds"], 300.0)

        # Non-spine task retains standard 300s initial backoff
        mgr.select_task("minecraft:husbandry/fishy_business")
        r_non = mgr.force_exit_task("stalled")
        self.assertEqual(r_non["defer_seconds"], 300.0)

    def test_dynamic_competition_tool_schemas_omit_active_only_tools_when_idle(self) -> None:
        cat = TaskCatalogue()
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _j, client, _gw, ctx = _make_runtime_ctx(sim, td, srv.base_url, "DynamicToolBot")
            try:
                mgr = CompetitionManager(cat, db=db)
                compiler = IntentCompiler(ctx, cat, objective="competition", competition=mgr)

                # Default backwards-compatible behavior keeps all 5 tools
                default_names = tuple(t["function"]["name"] for t in compiler.tool_schemas())
                self.assertEqual(default_names, COMPETITION_TOOL_NAMES)

                # IDLE (has_active_task=False) omits finish_task and force_exit_task
                idle_names = [t["function"]["name"] for t in compiler.tool_schemas(has_active_task=False)]
                self.assertEqual(idle_names, ["select_task", "update_progress", "end_competition"])

                planner = DepsPlanner(None, compiler, HorizonSelector(cat, objective="competition", competition=mgr))
                bb = Blackboard()
                bb.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "health": 20.0, "food": 20}

                msgs_idle, tools_idle = planner.build_request_payload(bb)
                idle_payload_names = [t["function"]["name"] for t in tools_idle]
                self.assertEqual(idle_payload_names, ["select_task", "update_progress", "end_competition"])
                self.assertLessEqual(
                    len(json.dumps({"messages": msgs_idle, "tools": tools_idle}, ensure_ascii=False).encode("utf-8")),
                    DepsPlanner.MAX_REQUEST_BYTES,
                )

                # Active competition task exposes all 5 tools
                mgr.select_task("minecraft:story/mine_stone")
                _msgs_act, tools_act = planner.build_request_payload(bb)
                self.assertEqual(tuple(t["function"]["name"] for t in tools_act), COMPETITION_TOOL_NAMES)

                # Fallback bb.active_goal_name (e.g. ReturnToSurfaceTask) while competition.active_task_id is None
                # MUST NOT expose finish_task / force_exit_task in competition mode!
                mgr.active_task_id = None
                bb.active_goal_name = "return_to_surface"
                _msgs_goal, tools_goal = planner.build_request_payload(bb)
                self.assertEqual(
                    [t["function"]["name"] for t in tools_goal],
                    ["select_task", "update_progress", "end_competition"],
                )

                # Async race: stale force_exit_task arriving while active_goal_name is set returns benign already_inactive
                stale_while_surf = LLMResponse(
                    requested_model="default",
                    confirmed_model="mock",
                    content="",
                    tool_calls=[LLMToolCall("c_surf", "force_exit_task", {"reason": "goal_failed_local:stalled"})],
                )
                task_s, res_s, _ = planner.apply_llm_response(stale_while_surf, bb)
                self.assertIsNone(task_s)
                self.assertTrue(res_s["ok"])
                self.assertTrue(res_s["already_inactive"])
                self.assertIsNone(mgr.active_task_id)

                # Async race: stale force_exit_task or finish_task when IDLE auto-selects top task cleanly
                bb.active_goal_name = ""
                for idx, tool_name in enumerate(("force_exit_task", "finish_task")):
                    mgr.active_task_id = None
                    stale_resp = LLMResponse(
                        requested_model="default",
                        confirmed_model="mock",
                        content="",
                        tool_calls=[
                            LLMToolCall(
                                f"c_race_{idx}",
                                tool_name,
                                {"reason": "goal_failed_local:timeout"} if tool_name == "force_exit_task" else {},
                            )
                        ],
                    )
                    task_r, res_r, _ = planner.apply_llm_response(stale_resp, bb)
                    self.assertIsNotNone(task_r)
                    self.assertTrue(res_r["ok"])
                    self.assertTrue(res_r["already_inactive"])
                    self.assertIsNotNone(mgr.active_task_id)
                    self.assertNotIn("error", res_r)

                # Compacting >2 turns must NOT record benign already_inactive force_exit_task into PROGRESS_CARD failed_goals
                stale_extra = LLMResponse(
                    requested_model="default",
                    confirmed_model="mock",
                    content="",
                    tool_calls=[LLMToolCall("c_extra", "select_task", {"task_id": "minecraft:story/mine_stone"})],
                )
                planner.apply_llm_response(stale_extra, bb)
                self.assertEqual(planner.compactor.card.failed_goals, [])
                self.assertNotIn("force_exit_task", planner.compactor.card.to_compact_text())

                # Direct CompetitionManager.force_exit_task / finish_task stays strict when no task is active
                mgr.active_task_id = None
                self.assertEqual(mgr.force_exit_task("direct")["error"], "no_active_task")
                self.assertEqual(mgr.finish_task(client)["error"], "no_active_task")
            finally:
                client.close()
                db.close()

    def test_deterministic_return_to_surface_mount_on_underground_escape_or_cooldown(self) -> None:
        cat = TaskCatalogue()
        sim = VirtualMcApiServer(spawn_pos=(0.5, 30.0, 0.5))
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _j, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url, "EscapeMountBot")
            try:
                compiler = IntentCompiler(ctx, cat, objective="daily")
                horizon = HorizonSelector(cat, objective="daily")

                # 1) underground_unstuck_escape_needed triggers ReturnToSurfaceTask immediately & clears flag
                planner = DepsPlanner(_NeverCalledBrain(), compiler, horizon)
                mount1 = ActiveGoalMount()
                replan1 = AsyncLLMReplanNode(planner, mount1, worker=SerialModelWorker())
                bb1 = Blackboard()
                bb1.status = {"dimension": "overworld", "pos": [0.5, 30.0, 0.5], "health": 20.0, "food": 20}
                bb1.inventory_counts = {}
                bb1.set("underground_unstuck_escape_needed", True, writer="test")

                st1 = replan1.update(bb1)
                self.assertEqual(st1, Status.SUCCESS)
                self.assertIsInstance(mount1.goal, ReturnToSurfaceTask)
                self.assertFalse(bb1.get("underground_unstuck_escape_needed"))
                self.assertEqual(bb1.last_failure_reason, "")

                # 2) Same-pos cooldown + surface_escape:no_pickaxe / unstuck_l4_exhausted mounts ReturnToSurfaceTask
                for reason in ("surface_escape:no_pickaxe", "unstuck_l4_exhausted"):
                    mount2 = ActiveGoalMount()
                    replan2 = AsyncLLMReplanNode(planner, mount2, worker=SerialModelWorker())
                    bb2 = Blackboard()
                    bb2.status = {"dimension": "overworld", "pos": [0.5, 28.0, 0.5], "health": 20.0, "food": 20}
                    bb2.inventory_counts = {}
                    bb2.last_failure_reason = reason
                    replan2._same_pos_cooldown_until = time.monotonic() + 30.0
                    replan2._last_replan_pos = (0.5, 28.0, 0.5)
                    replan2._last_replan_inv = ()

                    st2 = replan2.update(bb2)
                    self.assertEqual(st2, Status.SUCCESS, msg=f"reason={reason}")
                    self.assertIsInstance(mount2.goal, ReturnToSurfaceTask)

                # 3) Holding a pickaxe does NOT force ReturnToSurfaceTask during cooldown
                mount3 = ActiveGoalMount()
                replan3 = AsyncLLMReplanNode(planner, mount3, worker=SerialModelWorker())
                bb3 = Blackboard()
                bb3.status = {"dimension": "overworld", "pos": [0.5, 28.0, 0.5], "health": 20.0, "food": 20}
                bb3.inventory_counts = {"stone_pickaxe": 1}
                bb3.set("underground_unstuck_escape_needed", True, writer="test")
                replan3._same_pos_cooldown_until = time.monotonic() + 30.0
                st3 = replan3.update(bb3)
                self.assertEqual(st3, Status.RUNNING)
                self.assertIsNone(mount3.goal)
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
