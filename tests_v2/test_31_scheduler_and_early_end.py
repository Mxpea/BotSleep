"""Tests for P0-1 Early-End Guard + Deferred Release, P0-3 Scheduler Denoise/Soft-Spine, and P0-6 Breed Carrot Fix."""

from __future__ import annotations

import tempfile
import time
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.observe_node import SyncBlackboardNode
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.competition_scheduler import CompetitionScheduler
from v2.planner.deps_planner import DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.planner.llm_client import LLMResponse, LLMToolCall
from v2.primitives.base import PrimitiveContext
from v2.tasks.advancement_actions import InteractEntityAdvTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition import CompetitionManager
from v2.tasks.competition.graph import ADVANCEMENT_GRAPH


def _make_ctx(sim: VirtualMcApiServer, td: str, url: str, name: str = "SchedBot"):
    db = UnifiedWorldDB.for_scope(td, url, name, "w1")
    journal = PendingTransactionJournal(db)
    client = MinecraftAgentClient(url, name, "pass")
    client.login()
    gw = VirtualWorldGateway(client, db=db)
    ctx = PrimitiveContext(gw, journal)
    return db, journal, client, gw, ctx


class TestSchedulerAndEarlyEnd(unittest.TestCase):
    def test_golem_waits_for_a_pumpkin_or_iron_stock_underground(self) -> None:
        cat = TaskCatalogue()
        mgr = CompetitionManager(cat)
        scheduler = CompetitionScheduler(cat, mgr)
        bb = Blackboard()
        bb.status = {"dimension": "overworld", "pos": [0, 13, 0], "health": 13, "food": 13}
        bb.inventory_counts = {"stone_pickaxe": 2, "iron_ingot": 1}
        golem = "minecraft:adventure/summon_iron_golem"
        def offered() -> bool:
            return any(c.item == golem for c in scheduler.select_top(bb, limit=200))
        self.assertFalse(offered())
        bb.inventory_counts["carved_pumpkin"] = 1
        self.assertTrue(offered())
        del bb.inventory_counts["carved_pumpkin"]
        bb.inventory_counts["iron_block"] = 4
        self.assertTrue(offered())

    def test_rebuilding_after_death_keeps_iron_pick_visible_and_ignores_buried_skeletons(self) -> None:
        cat = TaskCatalogue()
        mgr = CompetitionManager(cat)
        mgr.completed_ids.update({"minecraft:story/mine_stone", "minecraft:story/upgrade_tools", "minecraft:story/smelt_iron",
                                  "minecraft:story/obtain_armor", "minecraft:husbandry/plant_seed"})
        iron = "minecraft:story/iron_tools"
        mgr.failure_counts[iron] = 3
        bb = Blackboard()
        bb.status = {"dimension": "overworld", "pos": [0.5, 68, 0.5]}
        bb.inventory_counts = {"wooden_pickaxe": 1, "stick": 1, "stone_sword": 1}
        bb.entities = [{"id": 1, "name": "skeleton", "type": "hostile", "pos": [2, 47, 3]}]
        bb.set("island_recon", {"skeleton": [{"dim": "overworld", "pos": [2, 47, 3]}]}, writer="test")
        sched = CompetitionScheduler(cat, mgr)
        ids = [c.item for c in sched.select_top(bb, limit=5)]
        self.assertIn(iron, ids)
        self.assertNotIn("minecraft:adventure/sniper_duel", [c.item for c in sched.select_top(bb, limit=50)])
        mgr.deferred_until[iron] = time.time() + 90
        self.assertNotIn(iron, [c.item for c in sched.select_top(bb, limit=5)])

    def test_early_end_guard_and_release_earliest_deferred(self) -> None:
        cat = TaskCatalogue()
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _j, client, _gw, ctx = _make_ctx(sim, td, srv.base_url, "EarlyEndBot")
            try:
                mgr = CompetitionManager(cat, db=db)
                self.assertFalse(mgr.allow_early_end)

                # Refuses when remaining > 60s and uncompleted executable tasks exist
                refused = mgr.end_competition("give_up", remaining_seconds=300.0)
                self.assertFalse(refused["ok"])
                self.assertEqual(refused["error"], "competition_time_remaining")
                self.assertEqual(refused["remaining_seconds"], 300.0)
                self.assertFalse(mgr.ended)

                unlimited = CompetitionManager(cat, unlimited=True)
                self.assertEqual(unlimited.end_competition("give_up")["error"], "competition_time_remaining")
                self.assertFalse(unlimited.ended)
                self.assertTrue(unlimited.end_competition("operator_stop", force=True)["ok"])

                # Allows when <= 60s remain or force=True or allow_early_end=True
                forced = mgr.end_competition("manual_stop", remaining_seconds=300.0, force=True)
                self.assertTrue(forced["ok"])
                self.assertTrue(mgr.ended)

                mgr_opt = CompetitionManager(cat, allow_early_end=True)
                self.assertTrue(mgr_opt.end_competition("test_end", remaining_seconds=500.0)["ok"])

                mgr_endgame = CompetitionManager(cat)
                self.assertTrue(mgr_endgame.end_competition("near_end", remaining_seconds=45.0)["ok"])

                # Allows when every executable task in catalog is completed
                mgr_all_done = CompetitionManager(cat)
                for aid in list(mgr_all_done.catalog):
                    if mgr_all_done.is_executable(aid):
                        mgr_all_done.completed_ids.add(aid)
                self.assertTrue(mgr_all_done.end_competition("all_done", remaining_seconds=600.0)["ok"])

                # release_earliest_deferred: no-op when selectable_tasks() is non-empty
                mgr2 = CompetitionManager(cat, db=db, reset=True)
                now = time.time()
                mgr2.deferred_until["minecraft:husbandry/fishy_business"] = now + 50.0
                self.assertIsNone(mgr2.release_earliest_deferred(now=now))

                # Defer all executable tasks; tie-break favors core story/mining when expiry matches
                for e in mgr2.selectable_tasks(now=now):
                    mgr2.deferred_until[e.id] = now + 500.0
                mgr2.deferred_until["minecraft:husbandry/fishy_business"] = now + 100.0
                mgr2.deferred_until["minecraft:story/smelt_iron"] = now + 100.0
                mgr2.deferred_until["minecraft:story/mine_diamond"] = now + 200.0
                self.assertEqual(mgr2.selectable_tasks(now=now), [])

                released = mgr2.release_earliest_deferred(now=now)
                self.assertEqual(released, "minecraft:story/smelt_iron")
                self.assertIn("minecraft:story/smelt_iron", [e.id for e in mgr2.selectable_tasks(now=now)])

                # Verify persisted
                mgr2_reloaded = CompetitionManager(cat, db=db)
                self.assertNotIn("minecraft:story/smelt_iron", mgr2_reloaded.deferred_until)

                # IntentCompiler + DepsPlanner auto-release & immediate mount on blocked end_competition
                for e in mgr2.selectable_tasks(now=now):
                    mgr2.deferred_until[e.id] = now + 300.0
                mgr2.deferred_until["minecraft:story/mine_stone"] = now + 50.0
                compiler = IntentCompiler(ctx, cat, objective="competition", competition=mgr2)
                horizon = HorizonSelector(cat, objective="competition", competition=mgr2)
                planner = DepsPlanner(None, compiler, horizon)

                bb = Blackboard()
                bb.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "health": 20.0, "food": 20, "oxygen": 20}
                bb.inventory_counts = {}
                bb.set("competition_remaining_seconds", 420.0, writer="test")

                resp = LLMResponse(
                    requested_model="default",
                    confirmed_model="qwen3.6-35b-a3b",
                    content="",
                    tool_calls=[LLMToolCall("c_end", "end_competition", {"reason": "done"})],
                )
                task, res, _ = planner.apply_llm_response(resp, bb)
                self.assertIsNotNone(task)
                self.assertTrue(res["ok"])
                self.assertEqual(res.get("auto_selected_from"), "early_end_blocked")
                self.assertEqual(bb.get("early_end_blocked_count"), 1)
                self.assertEqual(mgr2.active_task_id, "minecraft:story/mine_stone")

                # A delayed model response must not remount the goal that just timed out.
                mgr2.force_exit_task("task_timeout_stoploss")
                stale = "minecraft:story/mine_stone"
                saved = db.load_checkpoint("competition")
                saved["active_task_id"] = stale
                db.save_checkpoint("competition", saved)
                restored = CompetitionManager(cat, db=db)
                self.assertIsNone(restored.active_task_id)
                self.assertEqual(mgr2.select_task(stale)["error"], "task_deferred")
                resp.tool_calls = [LLMToolCall("stale", "select_task", {"task_id": stale})]
                task, res, _ = planner.apply_llm_response(resp, bb)
                self.assertIsNotNone(task)
                self.assertEqual(res.get("auto_selected_from"), "task_deferred")
                self.assertNotEqual(mgr2.active_task_id, stale)

                # plan_once with brain=None also releases earliest deferred when all tasks are deferred
                mgr3 = CompetitionManager(cat)
                for e in mgr3.selectable_tasks(now=now):
                    mgr3.deferred_until[e.id] = now + 300.0
                mgr3.deferred_until["minecraft:story/upgrade_tools"] = now + 90.0
                planner_det = DepsPlanner(
                    None,
                    IntentCompiler(ctx, cat, objective="competition", competition=mgr3),
                    HorizonSelector(cat, objective="competition", competition=mgr3),
                )
                bb_det = Blackboard()
                bb_det.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "health": 20.0, "food": 20}
                task_det, res_det, _ = planner_det.plan_once(bb_det)
                self.assertIsNotNone(task_det)
                self.assertTrue(res_det["ok"])
                self.assertEqual(mgr3.active_task_id, "minecraft:story/upgrade_tools")
            finally:
                client.close()
                db.close()

    def test_scheduler_denoise_soft_spine_and_underground_guards(self) -> None:
        cat = TaskCatalogue()
        # Keep shiny_gear as diamond_boots (4 diamonds) and fishy_business without broad water trigger
        self.assertEqual(ADVANCEMENT_GRAPH["minecraft:story/shiny_gear"].target, "diamond_boots")
        self.assertNotIn("water", ADVANCEMENT_GRAPH["minecraft:husbandry/fishy_business"].world_triggers)

        mgr = CompetitionManager(
            cat,
            eligibility_overrides={
                "minecraft:husbandry/ride_a_boat_with_a_goat": True,
                "minecraft:adventure/brush_armadillo": True,
                "minecraft:adventure/spyglass_at_parrot": True,
            },
        )
        sched = CompetitionScheduler(cat, mgr)

        # 1) Ultra-rare entity tasks skipped completely when not seen; entity-gated tasks stay gated even with miss_steps==0
        bb = Blackboard()
        bb.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "food": 20, "health": 20.0}
        bb.inventory_counts = {
            "stone_pickaxe": 1,
            "bow": 1,
            "arrow": 8,
            "shield": 1,
            "oak_boat": 1,
            "brush": 1,
            "spyglass": 1,
            "oak_sign": 1,
            "glow_ink_sac": 1,
            "fishing_rod": 1,
        }
        bb.set("island_recon", {"water": [{"dim": "overworld", "pos": [3.0, 63.0, 0.5], "ts": time.time()}]}, writer="test")
        all_cands = sched.select_top(bb, limit=50)
        all_ids = [c.item for c in all_cands]
        tags = {c.item: c.priority_tag for c in all_cands}

        for rare_aid in (
            "minecraft:husbandry/ride_a_boat_with_a_goat",
            "minecraft:adventure/sniper_duel",
            "minecraft:adventure/brush_armadillo",
            "minecraft:adventure/spyglass_at_parrot",
        ):
            self.assertNotIn(rare_aid, all_ids)

        # Broad water does NOT give OPP_ boost to fishy_business
        self.assertFalse(tags.get("minecraft:husbandry/fishy_business", "").startswith("OPP_"))
        # Entity-gated sign/arrow tasks with miss_steps==0 stay behind Stage 1 core tasks when unseen
        self.assertIn("minecraft:story/iron_tools", all_ids[:5])
        self.assertNotIn("minecraft:husbandry/make_a_sign_glow", all_ids[:4])
        self.assertNotIn("minecraft:story/deflect_arrow", all_ids[:4])

        # When parrot IS seen nearby, spyglass_at_parrot appears as OPP
        bb.entities = [{"id": 77, "name": "parrot", "type": "passive", "pos": [5.0, 64.0, 0.5]}]
        parrot_cands = [c.item for c in sched.select_top(bb, limit=25)]
        self.assertIn("minecraft:adventure/spyglass_at_parrot", parrot_cands)

        # 2) Soft Spine progression & non-locking desert seed behavior
        mgr_spine = CompetitionManager(cat)
        sched_spine = CompetitionScheduler(cat, mgr_spine)
        bb_s0 = Blackboard()
        bb_s0.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 1000, "health": 20.0}
        bb_s0.inventory_counts = {}
        top_s0 = [c.item for c in sched_spine.select_top(bb_s0, limit=5)]
        self.assertTrue(any(x in top_s0[:3] for x in ("minecraft:story/mine_stone", "minecraft:story/upgrade_tools")))

        # Even if Stage 0 plant_seed/mine_stone are deferred (desert seed), Stage 1 still remains selectable!
        mgr_spine.deferred_until["minecraft:husbandry/plant_seed"] = time.time() + 300.0
        mgr_spine.deferred_until["minecraft:story/mine_stone"] = time.time() + 300.0
        bb_s1 = Blackboard()
        bb_s1.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 1000, "health": 20.0}
        bb_s1.inventory_counts = {"stone_pickaxe": 1}
        top_s1 = [c.item for c in sched_spine.select_top(bb_s1, limit=5)]
        self.assertTrue(any(x in top_s1[:3] for x in ("minecraft:story/smelt_iron", "minecraft:story/iron_tools", "minecraft:story/obtain_armor")))

        # Stage 2 leads after Stage 1 completed
        mgr_spine.completed_ids.update({
            "minecraft:story/mine_stone",
            "minecraft:story/upgrade_tools",
            "minecraft:story/smelt_iron",
            "minecraft:story/iron_tools",
            "minecraft:story/obtain_armor",
        })
        bb_s2 = Blackboard()
        bb_s2.status = {"dimension": "overworld", "pos": [0.5, 16.0, 0.5], "time_of_day": 1000, "health": 20.0}
        bb_s2.inventory_counts = {"iron_pickaxe": 1, "cobblestone": 32, "oak_planks": 8}
        top_s2 = [c.item for c in sched_spine.select_top(bb_s2, limit=5)]
        self.assertIn(top_s2[0], {"minecraft:story/mine_diamond", "minecraft:story/shiny_gear"})

        # 3) Underground low-HP guard suppresses surface combat even with skeleton/zombie nearby
        bb_low = Blackboard()
        bb_low.status = {"dimension": "overworld", "pos": [0.5, 30.0, 0.5], "time_of_day": 1000, "health": 7.0}
        bb_low.inventory_counts = {"iron_pickaxe": 1, "stone_sword": 1, "shield": 1, "bow": 1, "arrow": 8}
        bb_low.entities = [
            {"id": 1, "name": "skeleton", "type": "hostile", "pos": [4.0, 30.0, 0.5]},
            {"id": 2, "name": "zombie", "type": "hostile", "pos": [3.0, 30.0, 0.5]},
        ]
        low_ids = [c.item for c in sched_spine.select_top(bb_low, limit=8)]
        self.assertIn(low_ids[0], {"minecraft:story/mine_diamond", "minecraft:story/shiny_gear"})
        for combat_aid in ("minecraft:adventure/kill_a_mob", "minecraft:story/deflect_arrow", "minecraft:adventure/shoot_arrow"):
            if combat_aid in low_ids:
                self.assertGreater(low_ids.index(combat_aid), 2)

        # 4) Deferred underground core tasks unblock PORTAL_GATE_READY pinning underground
        now = time.time()
        for ug_core in ("minecraft:story/obtain_armor", "minecraft:story/mine_diamond", "minecraft:story/shiny_gear"):
            mgr_spine.deferred_until[ug_core] = now + 300.0
        bb_ug_portal = Blackboard()
        bb_ug_portal.status = {"dimension": "overworld", "pos": [0.5, 20.0, 0.5], "time_of_day": 1000, "health": 20.0}
        bb_ug_portal.inventory_counts = {"iron_pickaxe": 1}
        top_ug_portal = sched_spine.select_top(bb_ug_portal, limit=3)
        self.assertEqual(top_ug_portal[0].item, "minecraft:story/enter_the_nether")
        self.assertEqual(top_ug_portal[0].priority_tag, "PORTAL_GATE_READY")

    def test_breed_an_animal_skips_pigs_without_carrots_and_uses_owned_or_producible(self) -> None:
        cat = TaskCatalogue()
        mgr = CompetitionManager(cat)
        sched = CompetitionScheduler(cat, mgr)

        # Scheduler: 2 pigs without >=2 carrot/potato/beetroot do NOT get OPP boost
        bb_sched = Blackboard()
        bb_sched.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "health": 20.0}
        bb_sched.inventory_counts = {}
        bb_sched.entities = [
            {"id": 1, "name": "pig", "type": "passive", "pos": [3.0, 64.0, 0.5]},
            {"id": 2, "name": "pig", "type": "passive", "pos": [4.0, 64.0, 0.5]},
        ]
        breed_tags = {c.item: c.priority_tag for c in sched.select_top(bb_sched, limit=30)}
        self.assertFalse(breed_tags.get("minecraft:husbandry/breed_an_animal", "").startswith("OPP_"))

        # Runtime: pigs only + 0 carrots -> returns NEEDS_AI cleanly without unknown_production_route:carrot
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-6, 63, -6, 6, 63, 6, "grass_block")
        sim.add_entity(101, "pig", [2.0, 64.0, 0.5], kind="passive")
        sim.add_entity(102, "pig", [2.5, 64.0, 1.0], kind="passive")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _j, client, gw, ctx = _make_ctx(sim, td, srv.base_url, "BreedBot")
            try:
                obs = SyncBlackboardNode(gw)
                bb = Blackboard()
                task = InteractEntityAdvTask(ctx, cat, "breed_an_animal")
                obs.tick(bb)
                st = task.tick(bb)
                self.assertEqual(st, "NEEDS_AI")
                self.assertNotIn("carrot", bb.last_failure_reason)
                self.assertEqual(bb.last_failure_reason, "breed:no_producible_food")

                # Even with only 1 carrot (<2 needed), still skips pigs cleanly
                sim.give("carrot", 1)
                obs.tick(bb)
                task.stop(bb)
                st_one = task.tick(bb)
                self.assertEqual(st_one, "NEEDS_AI")
                self.assertEqual(bb.last_failure_reason, "breed:no_producible_food")

                # With 2 carrots in inventory, breeds pigs to COMPLETED!
                sim.give("carrot", 1)
                obs.tick(bb)
                task.stop(bb)
                st2 = "RUNNING"
                for _ in range(6):
                    obs.tick(bb)
                    st2 = task.tick(bb)
                    if st2 == "COMPLETED":
                        break
                self.assertEqual(st2, "COMPLETED")

                # When both pigs (unproducible carrot) and cows (producible wheat) exist without food,
                # _step_breed skips pigs and chooses cows -> wheat without unknown_production_route:carrot
                sim.inventory_counts.clear()
                sim.add_entity(103, "cow", [2.0, 64.0, 2.0], kind="passive")
                sim.add_entity(104, "cow", [2.5, 64.0, 2.0], kind="passive")
                obs.tick(bb)
                task.stop(bb)
                st3 = task.tick(bb)
                self.assertEqual(st3, "RUNNING")
                self.assertIsNotNone(task._active_child)
                self.assertEqual(task._active_child.item, "wheat")
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
