"""Regression tests for shallow mining heading pivot and 挖3填1 burrow trap/escape fixes."""

from __future__ import annotations

import tempfile
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import Status
from v2.bt.blackboard import Blackboard
from v2.bt.branches.hard_safety import HardSafetyBranch
from v2.bt.branches.unstuck import PhysicalUnstuckBranch
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.primitives.base import PrimitiveContext
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.mining import MineResourceTask
from v2.tasks.surface import ReturnToSurfaceTask, check_underground_tool_and_wood_guard


class TestShallowMiningAndBurrowTrap(unittest.TestCase):
    def _make_env(self, sim: VirtualMcApiServer, td: str, url: str, name: str):
        db = UnifiedWorldDB.for_scope(td, url, name, "w_hotfix_49")
        client = MinecraftAgentClient(url, name, "pw")
        client.login()
        gw = VirtualWorldGateway(client, db=db)
        journal = PendingTransactionJournal(db)
        return db, client, gw, journal

    def test_shallow_mining_pivots_instead_of_aborting_on_heading_lock(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(1.5, 83.0, 0.5))
        sim.fill(-4, 78, -4, 4, 88, 4, "stone")
        sim.fill(1, 83, 0, 1, 84, 0, "air")
        sim.fill(0, 84, 0, 0, 85, 0, "air")
        # Block East (heading=0) and visited North/South stairs while West/South solid stone remains open
        sim.set_block(2, 82, 0, "lava")
        sim.set_block(2, 83, 0, "lava")
        sim.give("wooden_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "ShallowMineBot")
            try:
                db.save_landmark("overworld", "surface_entry", "latest", (0, 84, 0))
                db.save_landmark("overworld", "mine_shaft", "latest", (0, 84, 0))
                db.save_checkpoint("mining_heading:overworld", {"heading": 0, "bypass": [1, 1, -2]})
                task = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "cobblestone", 3, target_y=56)
                task._tried_mine_shaft = True
                task._descent_site_verified = True
                task._surface_anchor_saved = True
                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory = client.get_inventory()["result"]
                bb.inventory_counts = {"wooden_pickaxe": 1}

                res = task.on_tick(bb)
                self.assertEqual(res, "RUNNING")
                self.assertNotEqual(bb.last_failure_reason, "mine:all_directions_blocked")
            finally:
                client.close()
                db.close()

    def test_shallow_guard_does_not_bounce_just_below_surface(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(3.5, 81.0, 0.5))
        sim.fill(-2, 78, -2, 5, 86, 2, "stone")
        sim.fill(3, 81, 0, 3, 82, 0, "air")
        sim.give("wooden_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "ShallowGuardBot")
            try:
                db.save_landmark("overworld", "surface_entry", "latest", (0, 84, 0))
                task = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "cobblestone", 3, target_y=56)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory = {"items": [{"name": "wooden_pickaxe", "count": 1, "slot": 0, "durability": [20, 59]}]}
                bb.inventory_counts = {"wooden_pickaxe": 1}

                guard_res = check_underground_tool_and_wood_guard(task, PrimitiveContext(gw, journal), TaskCatalogue(), bb, 81, "wooden_pickaxe")
                self.assertIsNone(guard_res)
                self.assertFalse(isinstance(task._active_child, ReturnToSurfaceTask))
            finally:
                client.close()
                db.close()

    def test_burrow_does_not_deepen_already_enclosed_pit(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 85.0, 0.5))
        sim.fill(-2, 80, -2, 2, 88, 2, "stone")
        sim.fill(0, 85, 0, 0, 88, 0, "air")
        sim.give("dirt", 4)
        sim.entities = [{"id": 77, "name": "zombie", "type": "hostile", "pos": [5.5, 88.0, 0.5]}]

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "NoDeepenBot")
            try:
                safety = HardSafetyBranch(gw, journal)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = {
                    **client.get_status()["result"],
                    "time_of_day": 14000,
                    "on_ground": True,
                }
                bb.entities = list(sim.entities)
                bb.inventory_counts = {"dirt": 4}

                self.assertFalse(safety._can_safe_burrow(bb))
                safety._step_emergency_burrow(bb, nearby_threats=[(5.8, sim.entities[0])])
                # Should cap at (0, 87, 0) rather than digging (0, 84, 0)!
                self.assertEqual(sim.blocks.get((0, 84, 0), {}).get("name"), "stone")
            finally:
                client.close()
                db.close()

    def test_unstuck_l3_escapes_open_and_capped_burrow_pit_barehand_with_granite(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 81.0, 0.5))
        sim.fill(-3, 79, -3, 3, 88, 3, "granite")
        sim.fill(-3, 87, -3, 3, 88, 3, "dirt")
        sim.fill(-3, 89, -3, 3, 94, 3, "air")
        sim.fill(0, 81, 0, 0, 88, 0, "air")
        # Simulate leftover dirt burrow cap directly above head
        sim.set_block(0, 83, 0, "dirt")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "PitEscapeBot")
            try:
                unstuck = PhysicalUnstuckBranch(gw, journal)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = {**client.get_status()["result"], "on_ground": True}
                bb.inventory_counts = {}
                bb.set("last_surface_anchor", (-12, 84, 7), writer="test")
                bb.set("unstuck_needed", True, writer="test")
                bb.set("unstuck_level", 3, writer="test")

                # Tick 1: clears overhead dirt cap at (0, 83, 0) even with no pickaxe and open shaft above
                st1 = unstuck.update(bb)
                self.assertEqual(st1, Status.RUNNING)
                self.assertEqual(sim.blocks.get((0, 83, 0), {"name": "air"}).get("name"), "air")

                # Tick 2: with (0, 83, 0) now open to sky, ALL 4 granite walls still block -> digs staircase block!
                bb.begin_tick()
                bb.set("unstuck_needed", True, writer="test")
                bb.set("unstuck_level", 3, writer="test")
                st2 = unstuck.update(bb)
                self.assertEqual(st2, Status.RUNNING)
                self.assertIn(bb.last_action_outcome, ("unstuck_l3_vertical:dig", "unstuck_l3_pit_staircase_dig"))
            finally:
                client.close()
                db.close()

    def test_underground_miner_never_walks_back_up_to_surface_entry(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 70.0, 0.5))
        sim.fill(-4, 65, -4, 4, 86, 4, "stone")
        sim.fill(0, 70, 0, 0, 71, 0, "air")
        sim.fill(23, 84, -9, 23, 85, -9, "air")
        sim.set_block(23, 83, -9, "stone")
        sim.give("stone_pickaxe", 2)
        sim.give("birch_log", 8)
        sim.give("crafting_table", 1)
        sim.give("furnace", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "NoNightClimbBot")
            try:
                db.save_landmark("overworld", "surface_entry", "latest", (23, 84, -9))
                db.save_landmark("overworld", "mine_shaft", "latest", (23, 84, -9))
                task = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "raw_iron", 1, target_y=16)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = {**client.get_status()["result"], "time_of_day": 15000, "on_ground": True}
                bb.inventory = client.get_inventory()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)

                res = task.on_tick(bb)
                self.assertEqual(res, "RUNNING")
                self.assertTrue(task._tried_mine_shaft)
                self.assertTrue(any(ep == "dig" for ep, _ in sim.write_calls))
                move_calls = [p for ep, p in sim.write_calls if ep == "move_to"]
                self.assertFalse(move_calls)
            finally:
                client.close()
                db.close()

    def test_night_underground_miner_does_not_abort_to_surface_proactively(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 34.0, 0.5))
        sim.fill(-3, 30, -3, 3, 62, 3, "stone")
        sim.fill(0, 34, 0, 0, 35, 0, "air")
        sim.give("stone_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "NightStayDeepBot")
            try:
                task = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "raw_iron", 1, target_y=16)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = {**client.get_status()["result"], "time_of_day": 15000}
                bb.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [60, 131]}]}
                bb.inventory_counts = {"stone_pickaxe": 1}

                guard_res = check_underground_tool_and_wood_guard(
                    task, PrimitiveContext(gw, journal), TaskCatalogue(), bb, 34, "stone_pickaxe"
                )
                self.assertIsNone(guard_res)
                self.assertFalse(isinstance(task._active_child, ReturnToSurfaceTask))
            finally:
                client.close()
                db.close()

    def test_unstuck_l3_detects_and_escapes_multi_cell_open_sky_crater_barehand(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 81.0, 0.5))
        sim.fill(-5, 78, -5, 5, 88, 5, "stone")
        sim.fill(-5, 89, -5, 5, 93, 5, "air")
        # Carve a 2-cell open-sky crater: (0, 81..88, 0) AND (-1, 80..88, 0)
        sim.fill(0, 81, 0, 0, 88, 0, "air")
        sim.fill(-1, 80, 0, -1, 88, 0, "air")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "CraterEscapeBot")
            try:
                unstuck = PhysicalUnstuckBranch(gw, journal)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = {**client.get_status()["result"], "on_ground": True}
                bb.inventory_counts = {}
                bb.set("unstuck_needed", True, writer="test")
                bb.set("unstuck_level", 3, writer="test")

                self.assertTrue(unstuck._is_in_enclosed_pit(bb, 0, 81, 0))
                res = unstuck.update(bb)
                self.assertEqual(res, Status.RUNNING)
                self.assertIn(bb.last_action_outcome, ("unstuck_l3_vertical:dig", "unstuck_l3_pit_staircase_dig"))
            finally:
                client.close()
                db.close()

    def test_deep_pick_holder_pivots_heading_instead_of_returning_to_surface(self) -> None:
        from v2.planner.deps_planner import ActiveGoalMount, AsyncLLMReplanNode, DepsPlanner
        from v2.planner.horizon_selector import HorizonSelector
        from v2.planner.intent_compiler import IntentCompiler
        from v2.planner.model_worker import SerialModelWorker

        sim = VirtualMcApiServer(spawn_pos=(0.5, -52.0, 0.5))
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "DeepPivotBot")
            try:
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                compiler = IntentCompiler(ctx, cat, objective="daily")
                planner = DepsPlanner(None, compiler, HorizonSelector(cat, objective="daily"))
                mount = ActiveGoalMount()
                replan = AsyncLLMReplanNode(planner, mount, worker=SerialModelWorker())

                bb = Blackboard()
                bb.begin_tick()
                bb.status = {**client.get_status()["result"], "pos": [0.5, -52.0, 0.5]}
                bb.inventory_counts = {"iron_pickaxe": 1}
                bb.last_failure_reason = "mine:all_directions_blocked"
                replan._mine_blocked_streak = 1
                replan._mine_blocked_pos = (0.5, -52.0, 0.5)

                st = replan.update(bb)
                self.assertEqual(st, Status.RUNNING)
                self.assertIsNone(mount.goal)
                self.assertEqual(bb.last_action_outcome, "mine_deep_rotate_heading")
                self.assertTrue(bb.get("unstuck_needed"))
            finally:
                client.close()
                db.close()

    def test_diamond_pick_underground_low_wood_does_not_abort_to_surface(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 15.0, 0.5))
        sim.fill(-4, 10, -4, 4, 62, 4, "stone")
        sim.fill(0, 15, 0, 0, 16, 0, "air")
        sim.give("diamond_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "DeepDiamGuardBot")
            try:
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                task = MineResourceTask(ctx, cat, "diamond", 1, target_y=-53)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = {**client.get_status()["result"], "time_of_day": 2000}
                bb.inventory = {"items": [{"name": "diamond_pickaxe", "count": 1, "slot": 0, "durability": [1500, 1561]}]}
                bb.inventory_counts = {"diamond_pickaxe": 1}

                res = check_underground_tool_and_wood_guard(task, ctx, cat, bb, 15, "iron_pickaxe")
                self.assertIsNone(res)
                self.assertFalse(isinstance(task._active_child, ReturnToSurfaceTask))
            finally:
                client.close()
                db.close()

    def test_low_hp_surface_guards_sniper_duel_and_boosts_form_obsidian(self) -> None:
        from v2.planner.competition_scheduler import CompetitionScheduler
        from v2.tasks.competition.manager import CompetitionManager

        cat = TaskCatalogue()
        mgr = CompetitionManager(cat)
        mgr.completed_ids.update({
            "minecraft:story/mine_stone",
            "minecraft:story/upgrade_tools",
            "minecraft:story/smelt_iron",
            "minecraft:story/iron_tools",
            "minecraft:story/obtain_armor",
            "minecraft:story/mine_diamond",
            "minecraft:story/shiny_gear",
        })
        sched = CompetitionScheduler(cat, mgr)

        bb = Blackboard()
        bb.begin_tick()
        bb.status = {"dimension": "overworld", "pos": [0.5, 62.0, 0.5], "time_of_day": 15000, "health": 0.7}
        bb.inventory_counts = {"diamond_pickaxe": 1, "bucket": 1, "flint_and_steel": 1}
        bb.entities = [{"id": 9, "name": "skeleton", "type": "hostile", "pos": [6.0, 62.0, 0.5]}]

        cands = [c.item for c in sched.select_top(bb, limit=5)]
        self.assertIn("minecraft:story/form_obsidian", cands)
        self.assertNotIn("minecraft:adventure/sniper_duel", cands[:2])

    def test_obsidian_unreachable_water_retries_and_descends_when_no_lava_on_surface(self) -> None:
        from unittest.mock import patch
        from v2.primitives.base import ActionOutcome
        from v2.tasks.acquire import AcquireItemTask

        sim = VirtualMcApiServer(spawn_pos=(0.5, 62.0, 0.5))
        sim.fill(-12, 58, -12, 12, 61, 12, "stone")
        sim.fill(-12, 62, -12, 12, 66, 12, "air")
        sim.set_block(8, 61, 0, "water", {"level": "0"})
        sim.give("diamond_pickaxe", 1)
        sim.give("water_bucket", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, client, gw, journal = self._make_env(sim, td, srv.base_url, "ObsidianDescentBot")
            try:
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)

                # With water_bucket + diamond_pickaxe and no surface lava/obsidian, starts deep MineResourceTask descent
                task = AcquireItemTask(ctx, cat, "obsidian", 1)
                res = task.on_tick(bb)
                self.assertEqual(res, "RUNNING")
                self.assertIsInstance(task._active_child, MineResourceTask)
                self.assertEqual(task._active_child.target_y, -53)

                # Unreachable water candidate blacklists & continues instead of aborting on 1st FAILED_LOCAL
                sim.consume("water_bucket", 1)
                sim.give("bucket", 1)
                bb.inventory_counts = dict(sim.inventory_counts)
                task_w = AcquireItemTask(ctx, cat, "water_bucket", 1)
                with patch.object(task_w._fluid, "pickup_liquid", return_value=ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="no_3d_path")):
                    res_w = task_w.on_tick(bb)
                self.assertEqual(res_w, "RUNNING")
                self.assertTrue(gw.unreachable.is_blocked("overworld", (8, 61, 0), "fluid_pickup"))
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
