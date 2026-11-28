"""Regression tests for P0-2 (grounded 4-step tree-trunk harvesting) and P0-5 (universal portable stations)."""

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Blackboard
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.primitives import ActionOutcome, PrimitiveContext
from v2.tasks import AcquireItemTask, SmeltItemTask, TaskCatalogue


class TestTreeAndPortableStations(unittest.TestCase):
    def test_p0_2_grounded_tree_trunk_4step_harvesting_ignores_floating_and_no_canopy_climb(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 12, 63, 4, "grass_block")
        sim.set_block(8, 63, 0, "dirt")
        # Floating / leaf-supported canopy log closer than real trunk — must be ignored in Step 1!
        sim.set_block(1, 67, 0, "oak_leaves")
        sim.set_block(1, 68, 0, "oak_log")

        # Real grounded oak tree #1 at (4, 64..69, 0) with eye-level lateral leaf occluder at (3, 65, 0)
        for y in range(64, 70):
            sim.set_block(4, y, 0, "oak_log")
        sim.set_block(3, 65, 0, "oak_leaves")
        sim.set_block(3, 67, 0, "oak_leaves")
        sim.set_block(5, 67, 0, "oak_leaves")

        # Real grounded oak tree #2 at (8, 64..66, 0)
        for y in range(64, 67):
            sim.set_block(8, y, 0, "oak_log")

        sim.give("dirt", 4)  # ensure scaffold exists so we prove NO pillaring occurs

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "TreeBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "TreeBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = AcquireItemTask(ctx, cat, "oak_log", 7)
                rt.mount_goal(task)

                max_y = sim.pos[1]
                for _ in range(25):
                    rt.tick_once()
                    max_y = max(max_y, sim.pos[1])
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertGreaterEqual(sim.inventory_counts.get("oak_log", 0), 7)
                # Floating leaf-supported log was never targeted
                self.assertEqual(sim.block_name(1, 68, 0), "oak_log")
                # Never pillared or climbed onto canopy
                self.assertEqual([ep for ep, _ in sim.write_calls if ep == "place"], [])
                self.assertLessEqual(max_y, 65.0)
                # Bottom two logs of tree #1 were dug before upper trunk logs
                dig_coords = [(pl["x"], pl["y"], pl["z"]) for ep, pl in sim.write_calls if ep == "dig"]
                self.assertIn((4, 64, 0), dig_coords)
                self.assertIn((4, 65, 0), dig_coords)
                self.assertLess(dig_coords.index((4, 64, 0)), dig_coords.index((4, 66, 0)))
                self.assertLess(dig_coords.index((4, 65, 0)), dig_coords.index((4, 66, 0)))
                # Tree #2 was harvested after tree #1's reachable logs finished
                self.assertIn((8, 64, 0), dig_coords)
            finally:
                client.close()
                db.close()

    def test_p0_2_attached_2x2_trunk_and_floating_fixture_fallback(self) -> None:
        # Part A: 2x2 spruce trunk on podzol harvests attached trunk logs bottom-up
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 6, 63, 4, "podzol")
        for y in range(64, 67):
            for dx in (0, 1):
                for dz in (0, 1):
                    sim.set_block(3 + dx, y, dz, "spruce_log")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "BigTreeBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "BigTreeBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(AcquireItemTask(ctx, cat, "spruce_log", 8))

                for _ in range(20):
                    rt.tick_once()
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertGreaterEqual(sim.inventory_counts.get("spruce_log", 0), 8)
                self.assertEqual([ep for ep, _ in sim.write_calls if ep == "place"], [])
            finally:
                client.close()
                db.close()

        # Part B: Synthetic 1-block floating log (air below) falls back cleanly to dig_nearest_of_types(max_dy=4.0)
        sim_float = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_float.set_block(0, 63, 0, "stone")
        sim_float.set_block(1, 63, 0, "stone")
        sim_float.set_block(2, 64, 0, "oak_log")  # air at (2, 63, 0)!

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_float) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "FloatBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "FloatBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(AcquireItemTask(ctx, cat, "oak_log", 1))

                for _ in range(6):
                    rt.tick_once()
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertEqual(sim_float.inventory_counts.get("oak_log", 0), 1)
            finally:
                client.close()
                db.close()

    def test_p0_5_crafting_table_recovered_at_nonzero_depth_and_reentry_across_db_restart(self) -> None:
        # Part A: _depth=1 places and recovers crafting_table on finish
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 8, 63, 4, "stone")
        sim.give("crafting_table", 1)
        sim.give("cobblestone", 3)
        sim.give("stick", 2)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "Depth1TableBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "Depth1TableBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = AcquireItemTask(ctx, cat, "stone_pickaxe", 1, _depth=1)
                rt.mount_goal(task)

                saw_station_recorded = False
                for _ in range(10):
                    rt.tick_once()
                    st_map = rt.bb.get("owned_portable_stations") or {}
                    if "crafting_table" in st_map:
                        saw_station_recorded = True
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertTrue(saw_station_recorded)
                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertEqual(sim.inventory_counts.get("stone_pickaxe", 0), 1)
                self.assertEqual(sim.inventory_counts.get("crafting_table", 0), 1)
                self.assertNotIn("crafting_table", rt.bb.get("owned_portable_stations") or {})
                self.assertNotIn("crafting_table", db.load_checkpoint("owned_portable_stations") or {})
            finally:
                client.close()
                db.close()

        # Part B: Preemption -> stop() preserves owned_portable_stations (0 DB/HTTP writes) -> new task recovers at 5.0m!
        sim2 = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim2.fill(-4, 63, -4, 10, 63, 4, "stone")
        sim2.give("crafting_table", 1)
        sim2.give("cobblestone", 3)
        sim2.give("stick", 2)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim2) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "PreemptTableBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "PreemptTableBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                t1 = AcquireItemTask(ctx, cat, "stone_pickaxe", 1, _depth=2)
                rt.mount_goal(t1)

                # Tick 1 places crafting_table and records checkpoint
                rt.tick_once()
                saved = db.load_checkpoint("owned_portable_stations")
                self.assertIsNotNone(saved)
                self.assertIn("crafting_table", saved)
                placed_pos = tuple(saved["crafting_table"]["pos"])

                # Preempt via stop(): zero HTTP calls, zero DB save_checkpoint calls, station NOT cleared!
                reads_before = len(sim2.read_calls)
                writes_before = len(sim2.write_calls)
                with mock.patch.object(db, "save_checkpoint", wraps=db.save_checkpoint) as save_spy:
                    t1.stop(rt.bb)
                self.assertEqual(save_spy.call_count, 0)
                self.assertEqual(len(sim2.read_calls), reads_before)
                self.assertEqual(len(sim2.write_calls), writes_before)
                self.assertIn("crafting_table", db.load_checkpoint("owned_portable_stations") or {})

                # Move bot to ~5.0m away (<= 6.0m), simulate process restart with fresh Blackboard & new task
                sim2.pos = [placed_pos[0] + 5.0, 64.0, placed_pos[2] + 0.5]
                sim2.set_block(placed_pos[0] + 6, 64, placed_pos[2], "stone")
                rt2 = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt2.mount_goal(AcquireItemTask(ctx, cat, "cobblestone", 1))
                for _ in range(8):
                    rt2.tick_once()
                    if rt2.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt2.bb.goal_status, "COMPLETED")
                self.assertEqual(sim2.inventory_counts.get("crafting_table", 0), 1)
                self.assertEqual(sim2.block_name(*placed_pos), "air")
                self.assertNotIn("crafting_table", db.load_checkpoint("owned_portable_stations") or {})
            finally:
                client.close()
                db.close()

    def test_p0_5_smelt_furnace_persists_across_preemption_and_recovers_only_when_empty(self) -> None:
        # Part A: Preemption mid-smelt preserves owned_portable_stations["furnace"]; resumed task finishes and digs furnace back
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 8, 63, 4, "stone")
        sim.smelt_ticks_required = 2
        sim.give("furnace", 1)
        sim.give("raw_iron", 2)
        sim.give("coal", 1)
        sim.give("stone_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "SmeltPreemptBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "SmeltPreemptBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                t1 = SmeltItemTask(ctx, cat, "iron_ingot", 2, poll_interval_seconds=0.0)
                rt.mount_goal(t1)

                # Tick 1 places furnace and saves owned_portable_stations["furnace"]
                rt.tick_once()
                saved = db.load_checkpoint("owned_portable_stations") or {}
                self.assertIn("furnace", saved)
                fpos = tuple(saved["furnace"]["pos"])

                # Tick 2 inspects, Tick 3 loads raw_iron + coal
                rt.tick_once()
                rt.tick_once()

                # Preempt via stop(): zero HTTP/DB writes, checkpoint preserved
                reads_before = len(sim.read_calls)
                writes_before = len(sim.write_calls)
                with mock.patch.object(db, "save_checkpoint", wraps=db.save_checkpoint) as save_spy:
                    t1.stop(rt.bb)
                self.assertEqual(save_spy.call_count, 0)
                self.assertEqual(len(sim.read_calls), reads_before)
                self.assertEqual(len(sim.write_calls), writes_before)
                self.assertIn("furnace", db.load_checkpoint("owned_portable_stations") or {})

                # Fresh Blackboard & fresh SmeltItemTask after preemption
                rt2 = BTRuntime(gw, journal, enable_auto_sleep=False)
                t2 = SmeltItemTask(ctx, cat, "iron_ingot", 2, poll_interval_seconds=0.0)
                rt2.mount_goal(t2)
                for _ in range(15):
                    rt2.tick_once()
                    if rt2.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt2.bb.goal_status, "COMPLETED")
                self.assertEqual(sim.inventory_counts.get("iron_ingot", 0), 2)
                self.assertEqual(sim.inventory_counts.get("furnace", 0), 1)
                self.assertEqual(sim.block_name(*fpos), "air")
                self.assertNotIn("furnace", db.load_checkpoint("owned_portable_stations") or {})
            finally:
                client.close()
                db.close()

        # Part B: Already finished smelting (iron_ingot>=2) but preempted before pickup -> inspects & digs furnace back at <=6.0m
        sim2 = VirtualMcApiServer(spawn_pos=(5.5, 64.0, 0.5))
        sim2.fill(-4, 63, -4, 8, 63, 4, "stone")
        sim2.set_block(0, 64, 0, "furnace")
        sim2.containers[(0, 64, 0)] = {"type": "furnace", "input": None, "fuel": None, "output": None, "remaining_ticks": 0}
        sim2.give("iron_ingot", 2)
        sim2.give("stone_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim2) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "SmeltReentryBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "SmeltReentryBot", "pass")
            try:
                client.login()
                db.save_checkpoint("owned_portable_stations", {"furnace": {"dim": "overworld", "pos": [0, 64, 0]}})
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = SmeltItemTask(ctx, cat, "iron_ingot", 2, poll_interval_seconds=0.0)
                rt.mount_goal(task)

                for _ in range(8):
                    rt.tick_once()
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertEqual(sim2.inventory_counts.get("furnace", 0), 1)
                self.assertEqual(sim2.block_name(0, 64, 0), "air")
                self.assertNotIn("furnace", db.load_checkpoint("owned_portable_stations") or {})
            finally:
                client.close()
                db.close()

        # Part C: Furnace still holds input/output -> NOT dug back; missing in world -> checkpoint cleared cleanly
        sim3 = VirtualMcApiServer(spawn_pos=(2.5, 64.0, 0.5))
        sim3.fill(-4, 63, -4, 6, 63, 4, "stone")
        sim3.set_block(0, 64, 0, "furnace")
        sim3.containers[(0, 64, 0)] = {
            "type": "furnace",
            "input": {"name": "raw_iron", "count": 2},
            "fuel": None,
            "output": None,
            "remaining_ticks": 0,
        }
        sim3.give("iron_ingot", 2)
        sim3.give("stone_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim3) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NonEmptyFurnaceBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "NonEmptyFurnaceBot", "pass")
            try:
                client.login()
                db.save_checkpoint("owned_portable_stations", {"furnace": {"dim": "overworld", "pos": [0, 64, 0]}})
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(SmeltItemTask(ctx, cat, "iron_ingot", 2, poll_interval_seconds=0.0))

                for _ in range(5):
                    rt.tick_once()
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertEqual(sim3.block_name(0, 64, 0), "furnace")
                self.assertEqual(sim3.inventory_counts.get("furnace", 0), 0)
                self.assertIn("furnace", db.load_checkpoint("owned_portable_stations") or {})

                # Now break the furnace in world -> next completion cleans up stale checkpoint
                sim3.set_block(0, 64, 0, "air")
                gw.invalidate_unknown_radius("overworld", (0, 64, 0), radius=1)
                rt2 = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt2.mount_goal(SmeltItemTask(ctx, cat, "iron_ingot", 2, poll_interval_seconds=0.0))
                rt2.tick_once()
                self.assertEqual(rt2.bb.goal_status, "COMPLETED")
                self.assertNotIn("furnace", db.load_checkpoint("owned_portable_stations") or {})
            finally:
                client.close()
                db.close()

    def test_p0_5_hotfix_auditor_progressed_does_not_abandon_station(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 4, 63, 4, "stone")
        sim.set_block(2, 64, 0, "crafting_table")
        sim.give("stone_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ProgressedBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ProgressedBot", "pass")
            try:
                client.login()
                db.save_checkpoint("owned_portable_stations", {"crafting_table": {"dim": "overworld", "pos": [2, 64, 0]}})
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                task = AcquireItemTask(ctx, cat, "stone_pickaxe", 1, _depth=1)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = {"stone_pickaxe": 1}

                # First tick: dig_block returns PROGRESSED -> must NOT complete or clear station!
                with mock.patch.object(
                    task._dig,
                    "dig_block",
                    return_value=ActionOutcome("PROGRESSED", "navigate", reason="approaching"),
                ):
                    res1 = task.tick(bb)
                self.assertEqual(res1, "RUNNING")
                self.assertFalse(task._table_pickup_attempted)
                self.assertIn("crafting_table", db.load_checkpoint("owned_portable_stations") or {})

                # Second tick: dig_block returns OK -> completes & clears station
                bb.begin_tick()
                res2 = task.tick(bb)
                self.assertEqual(res2, "COMPLETED")
                self.assertEqual(sim.block_name(2, 64, 0), "air")
                self.assertNotIn("crafting_table", db.load_checkpoint("owned_portable_stations") or {})
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
