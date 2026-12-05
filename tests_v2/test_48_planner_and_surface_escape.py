"""Regression tests for reconciled deps_planner finite cooldown/auto-escape and surface_escape all_directions_blocked fixes."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Status
from v2.bt.blackboard import Blackboard
from v2.domain import block_coord
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.planner.deps_planner import ActiveGoalMount, AsyncLLMReplanNode, DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.planner.llm_client import LLMResponse, LLMToolCall
from v2.planner.model_worker import SerialModelWorker
from v2.primitives import ActionOutcome, PrimitiveContext
from v2.tasks import TaskCatalogue
from v2.tasks.competition.manager import CompetitionManager
from v2.tasks.surface import ReturnToSurfaceTask


class _StubBrain:
    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        raise RuntimeError("stub_should_not_be_called")


class TestPlannerAndSurfaceEscape(unittest.TestCase):
    def _make_env(
        self, sim: VirtualMcApiServer, username: str
    ) -> tuple[UnifiedWorldDB, MinecraftAgentClient, VirtualWorldGateway, PendingTransactionJournal]:
        stack = ExitStack()
        self.addCleanup(stack.close)
        srv = stack.enter_context(VirtualMcHttpServer(sim))
        td = stack.enter_context(TemporaryDirectory())
        db = UnifiedWorldDB.for_scope(td, srv.base_url, username, "w_48")
        client = MinecraftAgentClient(srv.base_url, username, "pw")
        self.addCleanup(db.close)
        self.addCleanup(client.close)
        client.login(max_wait_seconds=5.0)
        gw = VirtualWorldGateway(client, db=db)
        journal = PendingTransactionJournal(db)
        return db, client, gw, journal

    def test_finite_l4_cooldown_unstuck_and_pickaxe_auto_surface_escape(self) -> None:
        sim = VirtualMcApiServer()
        _db, _client, gw, journal = self._make_env(sim, "PlannerEscapeBot")
        ctx = PrimitiveContext(gw, journal)
        cat = TaskCatalogue()
        compiler = IntentCompiler(ctx, cat, objective="daily")
        horizon = HorizonSelector(cat, objective="daily")
        brain = _StubBrain()
        planner = DepsPlanner(brain, compiler, horizon)

        # 1) Second consecutive unstuck_l4_exhausted at same spot keeps finite 20s cooldown & triggers unstuck
        mount1 = ActiveGoalMount()
        replan1 = AsyncLLMReplanNode(planner, mount1, worker=SerialModelWorker())
        bb1 = Blackboard()
        bb1.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "health": 20.0, "food": 20}
        bb1.inventory_counts = {"stone_pickaxe": 1}
        bb1.last_failure_reason = "unstuck_l4_exhausted"
        replan1._same_pos_l4_streak = 1
        replan1._same_pos_l4_pos = (0.5, 64.0, 0.5)

        st1 = replan1.update(bb1)
        self.assertEqual(st1, Status.RUNNING)
        self.assertEqual(bb1.last_action_outcome, "llm_same_pos_cooldown")
        self.assertTrue(bb1.get("unstuck_needed"))
        self.assertEqual(brain.calls, 0)
        cd_first = replan1._same_pos_cooldown_until
        self.assertGreater(cd_first, time.monotonic())

        # Re-ticking while awaiting attempt must NOT extend cooldown
        st1b = replan1.update(bb1)
        self.assertEqual(st1b, Status.RUNNING)
        self.assertEqual(replan1._same_pos_cooldown_until, cd_first)

        # 2) Third consecutive unstuck_l4_exhausted underground auto-mounts ReturnToSurfaceTask even with pickaxe
        mount2 = ActiveGoalMount()
        replan2 = AsyncLLMReplanNode(planner, mount2, worker=SerialModelWorker())
        bb2 = Blackboard()
        bb2.status = {"dimension": "overworld", "pos": [0.5, 36.0, 0.5], "health": 20.0, "food": 20}
        bb2.inventory_counts = {"stone_pickaxe": 1}
        bb2.last_failure_reason = "unstuck_l4_exhausted"
        replan2._same_pos_l4_streak = 2
        replan2._same_pos_l4_pos = (0.5, 36.0, 0.5)
        st2 = replan2.update(bb2)
        self.assertEqual(st2, Status.SUCCESS)
        self.assertIsInstance(mount2.goal, ReturnToSurfaceTask)

        # 3) Second consecutive mine:all_directions_blocked underground auto-mounts ReturnToSurfaceTask even with pickaxe
        mount3 = ActiveGoalMount()
        replan3 = AsyncLLMReplanNode(planner, mount3, worker=SerialModelWorker())
        bb3 = Blackboard()
        bb3.status = {"dimension": "overworld", "pos": [0.5, 36.0, 0.5], "health": 20.0, "food": 20}
        bb3.inventory_counts = {"stone_pickaxe": 1}
        bb3.last_failure_reason = "mine:all_directions_blocked"
        replan3._mine_blocked_streak = 1
        replan3._mine_blocked_pos = (0.5, 36.0, 0.5)
        st3 = replan3.update(bb3)
        self.assertEqual(st3, Status.SUCCESS)
        self.assertIsInstance(mount3.goal, ReturnToSurfaceTask)

    def test_single_use_force_replan_break_and_competition_deferred_fallback_preserved(self) -> None:
        sim = VirtualMcApiServer()
        sim.give("stone_pickaxe", 1)
        _db, client, gw, journal = self._make_env(sim, "CompatPlannerBot")
        ctx = PrimitiveContext(gw, journal)
        cat = TaskCatalogue()
        mgr = CompetitionManager(cat)
        comp = IntentCompiler(ctx, cat, objective="competition", competition=mgr)
        horizon = HorizonSelector(cat, objective="competition", competition=mgr)
        planner = DepsPlanner(_StubBrain(), comp, horizon)

        # Single-use break flag on first unstuck_l4_exhausted clears once and is NOT re-armed by stale fail_reason
        node = AsyncLLMReplanNode(planner, ActiveGoalMount(), worker=SerialModelWorker())
        bb = Blackboard()
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.inventory_counts = dict(sim.inventory_counts)
        bb.goal_status = "IDLE"
        bb.last_failure_reason = "unstuck_l4_exhausted"
        node._last_replan_pos = bb.pos
        node._last_replan_inv = node._inventory_signature(bb)
        node._same_pos_cooldown_until = time.monotonic() + 20.0
        node._submit_cooldown_until = time.monotonic() + 20.0
        bb.set("force_replan_break_cooldown", False, writer="test")
        st = node.update(bb)
        self.assertEqual(st, Status.RUNNING)
        self.assertEqual(bb.last_action_outcome, "llm_same_pos_cooldown")

        # Competition idle fallback releases deferred tasks when needed
        bb.begin_tick()
        deferred_resp = LLMResponse(
            requested_model="test-model",
            confirmed_model="test-model",
            content="",
            tool_calls=[LLMToolCall(id="c1", name="update_progress", arguments={})],
        )
        task, res, _ = planner.apply_llm_response(deferred_resp, bb)
        self.assertIsNotNone(task)
        self.assertTrue(res.get("ok"))

    def test_surface_escape_sidesteps_under_overhead_water_hazard_without_breaching(self) -> None:
        # Enclosed stone at Y=40 with water directly above overhead cap (0, 43, 0):
        # all 4 upward staircases share unsafe (0, 42, 0), so ReturnToSurfaceTask must sidestep safely & climb out!
        sim = VirtualMcApiServer(spawn_pos=(0.5, 40.0, 0.5))
        sim.fill(-4, 38, -4, 10, 50, 4, "stone")
        sim.set_block(0, 40, 0, "air")
        sim.set_block(0, 41, 0, "air")
        sim.set_block(0, 43, 0, "water", {"level": "0"})
        sim.give("iron_pickaxe", 1)
        _db, _client, gw, journal = self._make_env(sim, "SidestepBot")
        ctx = PrimitiveContext(gw, journal)
        rt = BTRuntime(gw, journal, enable_auto_sleep=False)
        rt.mount_goal(ReturnToSurfaceTask(ctx, target_y=45))

        for _ in range(36):
            rt.tick_once()
            if rt.bb.goal_status in {"COMPLETED", "NEEDS_AI"}:
                break

        self.assertEqual(rt.bb.goal_status, "COMPLETED")
        self.assertNotEqual(rt.bb.last_failure_reason, "surface_escape:all_directions_blocked")
        self.assertEqual(sim.block_name(0, 42, 0), "stone")
        self.assertEqual(sim.block_name(0, 43, 0), "water")
        self.assertGreaterEqual(block_coord(sim.pos)[1], 45)

    def test_surface_escape_pillars_open_chimney_even_with_pickaxe(self) -> None:
        # Bot holds iron_pickaxe in a 1x1 open vertical chimney ringed by lava at y=40 so lateral steps fail:
        # must pillar straight up instead of failing surface_escape:all_directions_blocked.
        sim = VirtualMcApiServer(spawn_pos=(0.5, 40.0, 0.5))
        sim.fill(-3, 38, -3, 3, 47, 3, "stone")
        sim.fill(0, 40, 0, 0, 46, 0, "air")
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            sim.set_block(dx, 40, dz, "lava", {"level": "0"})
            sim.set_block(dx, 41, dz, "lava", {"level": "0"})
            sim.set_block(dx, 42, dz, "lava", {"level": "0"})
        sim.give("iron_pickaxe", 1)
        sim.give("cobblestone", 16)
        _db, client, gw, journal = self._make_env(sim, "PickPillarBot")
        ctx = PrimitiveContext(gw, journal)
        task = ReturnToSurfaceTask(ctx, target_y=45)
        bb = Blackboard()

        # Verify _try_pillar_open_chimney fires when all 4 lateral staircase directions are blocked by lava
        with patch.object(task._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as nav:
            bb.begin_tick()
            bb.status = client.get_status()["result"]
            bb.inventory_counts = dict(sim.inventory_counts)
            res = task.on_tick(bb)

        self.assertEqual(res, "RUNNING")
        self.assertNotEqual(bb.last_failure_reason, "surface_escape:all_directions_blocked")
        self.assertEqual(nav.call_args.args[1], (0.5, 43.0, 0.5))
        self.assertTrue(nav.call_args.kwargs.get("prefer_3d"))

    def test_surface_escape_pickless_unusable_open_direction_does_not_false_lock(self) -> None:
        # Reproduce Round-3 bot_3 pattern at Y=36 without pickaxe:
        # +X has air at (1, 37..38, 0) over lava at (1, 36, 0) (unusable floor), other 3 dirs are sealed stone.
        # open_or_soft_available must stay False so sealed barehand climb runs and escalates no_pickaxe (not all_directions_blocked).
        sim = VirtualMcApiServer(spawn_pos=(0.5, 36.0, 0.5))
        sim.fill(-3, 34, -3, 4, 42, 3, "stone")
        sim.set_block(0, 36, 0, "air")
        sim.set_block(0, 37, 0, "air")
        sim.set_block(0, 38, 0, "air")
        sim.set_block(1, 38, 0, "air")
        sim.set_block(1, 37, 0, "air")
        sim.set_block(1, 36, 0, "lava", {"level": "0"})
        _db, client, gw, journal = self._make_env(sim, "PicklessLockBot")
        ctx = PrimitiveContext(gw, journal)
        task = ReturnToSurfaceTask(ctx, target_y=62)
        bb = Blackboard()

        orig_dig = client.dig

        def _warn_dig(pos, collect=True):
            res = orig_dig(pos, collect=collect)
            res.setdefault("result", {})["warning"] = "no proper tool: block drops nothing"
            return res

        with patch.object(client, "dig", side_effect=_warn_dig):
            res = "RUNNING"
            for _ in range(ReturnToSurfaceTask.SEALED_BAREHAND_DIGS_PER_LEVEL + 4):
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)
                res = task.on_tick(bb)
                if res == "NEEDS_AI":
                    break

        self.assertNotEqual(bb.last_failure_reason, "surface_escape:all_directions_blocked")
        self.assertGreater(len([w for w in sim.write_calls if w[0] == "dig"]), 0)


if __name__ == "__main__":
    unittest.main()
