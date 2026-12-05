"""Regression tests for P0-4 mining durability/prep/trail/lava_cave and P1-2 ReturnToSurfaceTask cave avoidance."""

from __future__ import annotations

import tempfile
import unittest
from unittest import mock

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime
from v2.bt.blackboard import Blackboard
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.primitives import PrimitiveContext
from v2.tasks import AcquireItemTask, EnterNetherTask, MineResourceTask, ReturnToSurfaceTask, TaskCatalogue
from v2.tasks.mining import _pickaxe_effective_durability


class TestMiningDurabilityAndTrail(unittest.TestCase):
    def test_portal_miner_uses_spare_diamonds_for_a_replacement_pick(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 2, 0.5))
        sim.fill(-8, 1, -8, 8, 1, 8, "stone")
        for item, count in {"diamond": 3, "stone_pickaxe": 1, "crafting_table": 1,
                            "birch_log": 4, "birch_planks": 2, "stick": 1, "bucket": 1}.items():
            sim.give(item, count)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "PortalReplacement", "w1")
            client = MinecraftAgentClient(srv.base_url, "PortalReplacement", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                rt.mount_goal(EnterNetherTask(ctx, TaskCatalogue()))
                for _ in range(20):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if sim.inventory_counts.get("diamond_pickaxe"):
                        break
                self.assertEqual(sim.inventory_counts.get("diamond_pickaxe", 0), 1, (rt.bb.last_failure_reason, rt.bb.last_action_outcome, sim.write_calls[-5:]))
                self.assertEqual(sim.inventory_counts.get("diamond", 0), 0)
            finally:
                client.close()
                db.close()

    def test_new_iron_pick_and_carried_workbench_allow_lower_mine_departure(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 20, 0.5))
        sim.fill(-4, 10, -4, 12, 25, 4, "stone")
        sim.fill(0, 20, 0, 0, 21, 0, "air")
        for item, count in {"iron_pickaxe": 1, "stone_pickaxe": 1, "crafting_table": 1, "birch_log": 4,
                            "birch_planks": 2, "stick": 3, "coal": 3, "torch": 1, "cobblestone": 399}.items():
            sim.give(item, count)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "EquippedIronMiner", "w1")
            client = MinecraftAgentClient(srv.base_url, "EquippedIronMiner", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                mine = MineResourceTask(ctx, TaskCatalogue(), "diamond", 4)
                rt.mount_goal(mine)
                for _ in range(6):
                    rt.tick_once()
                    self.assertIsNone(mine._active_child)
                self.assertLess(sim.pos[1], 20)
                pick = next(e for e in rt.bb.inventory["items"] if e["name"] == "iron_pickaxe")
                pick["durability_used"] = 55
                rt.bb.begin_tick()
                self.assertEqual(mine.tick(rt.bb), "RUNNING")
                self.assertIsNone(mine._active_child)
                pick["durability_used"] = 205
                rt.bb.begin_tick()
                self.assertEqual(mine.tick(rt.bb), "RUNNING")
                self.assertEqual(mine._active_child.item, "iron_pickaxe")
            finally:
                client.close()
                db.close()

    def test_hungry_woodcutter_pursues_a_seen_same_level_pig_before_reentering_the_mine(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 80, 0.5))
        sim.fill(-6, 79, -5, 36, 79, 5, "grass_block")
        sim.fill(-3, 80, 0, -3, 84, 0, "birch_log")
        sim.give("stone_pickaxe", 1)
        sim.give("birch_log", 7)
        sim.health, sim.food, sim.time_of_day = 15.33, 17, 2018
        sim.add_entity(510, "pig", [7.5, 91, 0.5], kind="passive")
        sim.add_entity(511, "pig", [31.5, 80, 0.5], kind="passive")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "FoodOnWoodTrip", "w1")
            client = MinecraftAgentClient(srv.base_url, "FoodOnWoodTrip", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                task = AcquireItemTask(ctx, TaskCatalogue(), "birch_log", 10)
                rt.mount_goal(task)
                rt.tick_once()
                self.assertIsNotNone(task._active_child)
                self.assertEqual(task._active_child.name, "hunt_food")
                for _ in range(8):
                    rt.tick_once()
                    if any(ep == "attack" for ep, _ in sim.write_calls):
                        break
                self.assertEqual([req["entity_id"] for ep, req in sim.write_calls if ep == "attack"], [511])
            finally:
                client.close()
                db.close()

    def test_unarmed_miner_makes_an_axe_for_a_threatened_surface_wood_trip(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 76, 0.5))
        sim.fill(-6, 75, -4, 18, 75, 4, "grass_block")
        sim.fill(3, 76, 0, 3, 80, 0, "birch_log")
        sim.give("birch_log", 4)
        sim.give("stone_pickaxe", 1)
        sim.add_entity(508, "zombie", [17.5, 76, 0.5], kind="hostile")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "WoodTripAxe", "w1")
            client = MinecraftAgentClient(srv.base_url, "WoodTripAxe", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                rt.mount_goal(AcquireItemTask(ctx, TaskCatalogue(), "birch_log", 10))
                for _ in range(14):
                    rt.tick_once()
                    if sim.inventory_counts.get("wooden_axe"):
                        break
                self.assertEqual(sim.inventory_counts.get("wooden_axe"), 1)
                self.assertEqual(sim.block_name(3, 76, 0), "birch_log")
            finally:
                client.close()
                db.close()

    def test_equipped_night_miner_uses_carried_logs_instead_of_climbing_for_two_more(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 52, 0.5))
        sim.fill(-4, 47, -4, 4, 57, 4, "stone")
        sim.fill(0, 52, 0, 0, 53, 0, "air")
        sim.time_of_day = 19800
        for item, count in {"birch_log": 6, "birch_planks": 2, "iron_pickaxe": 1,
                            "stone_pickaxe": 1, "stick": 1, "cobblestone": 34}.items():
            sim.give(item, count)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NightMiner", "w1")
            client = MinecraftAgentClient(srv.base_url, "NightMiner", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                mine = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "diamond", 1)
                rt.mount_goal(mine)
                rt.tick_once()
                self.assertIsNone(mine._active_child)
                self.assertTrue(any(ep == "dig" for ep, _ in sim.write_calls))
                self.assertLessEqual(sim.pos[1], 52)
            finally:
                client.close()
                db.close()

    def test_surface_diamond_trip_budgets_for_the_missing_iron_pick(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 76, 0.5))
        sim.fill(-5, 75, -5, 5, 75, 5, "grass_block")
        sim.fill(3, 76, 0, 3, 79, 0, "birch_log")
        sim.give("stone_pickaxe", 1)
        sim.give("birch_log", 6)
        sim.give("birch_planks", 3)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepTrip", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeepTrip", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                task = AcquireItemTask(ctx, TaskCatalogue(), "diamond", 1)
                rt.mount_goal(task)
                rt.tick_once()
                self.assertEqual(task._active_child.item, "birch_log")
                self.assertEqual(task._active_child.count, 10)
                sim.give("birch_log", 4)
                rt.tick_once()
                self.assertEqual(task._active_child.item, "iron_pickaxe")
            finally:
                client.close()
                db.close()

    def test_requested_pickaxe_on_ground_preempts_its_rebuild(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 72, 0.5))
        sim.fill(-4, 71, -4, 21, 71, 4, "grass_block")
        sim.add_entity(301, "item", [2.5, 72, 0.5], kind="object")
        sim.entities[-1]["item"] = "wooden_pickaxex1"
        sim.add_entity(302, "item", [17.5, 72, 0.5], kind="object")
        sim.entities[-1]["item"] = "iron_pickaxex1"
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DroppedTool", "w1")
            client = MinecraftAgentClient(srv.base_url, "DroppedTool", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                task = AcquireItemTask(ctx, TaskCatalogue(), "iron_pickaxe", 1)
                rt.mount_goal(task)
                rt.tick_once()
                self.assertTrue(any(ep == "move_to" and p["x"] > 2.5 for ep, p in sim.write_calls))
                self.assertIsNone(task._active_child)
                self.assertEqual(rt.bb.goal_status, "RUNNING")
                sim.entities.clear()
                sim.give("iron_pickaxe", 1)
                rt.tick_once()
                self.assertEqual(rt.bb.goal_status, "COMPLETED")
            finally:
                client.close()
                db.close()

    def test_critically_injured_tool_builder_hunts_before_rebuilding(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 78, 0.5))
        sim.fill(-6, 77, -6, 6, 77, 6, "grass_block")
        sim.health, sim.food, sim.time_of_day = 3.33, 17, 106
        sim.add_entity(303, "pig", [3, 78, 0.5], kind="passive")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "InjuredBuilder", "w1")
            client = MinecraftAgentClient(srv.base_url, "InjuredBuilder", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(AcquireItemTask(ctx, TaskCatalogue(), "iron_pickaxe", 1))
                rt.tick_once()
                self.assertEqual([p["entity_id"] for ep, p in sim.write_calls if ep == "attack"], [303])
                self.assertEqual(rt.bb.writes_this_tick, 1)
            finally:
                client.close()
                db.close()

    def test_wounded_miner_takes_nearby_food_before_descending(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 65, 0.5))
        sim.fill(-5, 64, -3, 5, 64, 3, "grass_block")
        sim.health, sim.food, sim.time_of_day = 9, 16, 3000
        sim.add_entity(301, "sheep", [2.5, 65, 0.5], kind="passive")
        sim.give("stone_pickaxe", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "FedMiner", "w1")
            client = MinecraftAgentClient(srv.base_url, "FedMiner", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(MineResourceTask(ctx, TaskCatalogue(), "raw_iron", 3))
                rt.tick_once()
                self.assertEqual([a["entity_id"] for ep, a in sim.write_calls if ep == "attack"], [301])
                self.assertLessEqual(rt.bb.writes_this_tick, 1)
            finally:
                client.close()
                db.close()

    def test_partial_health_miner_restarts_regeneration_before_descending(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 75, 0.5))
        sim.fill(-5, 74, -5, 5, 74, 5, "grass_block")
        sim.health, sim.food, sim.time_of_day = 16.33, 17, 11332
        sim.give("stone_pickaxe", 1)
        sim.add_entity(305, "chicken", [2.5, 75, 0.5], kind="passive")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "RecoverBeforeMine", "w1")
            client = MinecraftAgentClient(srv.base_url, "RecoverBeforeMine", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                rt.mount_goal(MineResourceTask(ctx, TaskCatalogue(), "lapis_lazuli", 1))
                rt.tick_once()
                self.assertTrue(any(ep == "attack" and req["entity_id"] == 305 for ep, req in sim.write_calls))
                sim.give("cooked_chicken", 1)
                rt.tick_once()
                self.assertEqual(sim.write_calls[-1][0], "use_item")
                self.assertGreaterEqual(sim.food, 18)
            finally:
                client.close()
                db.close()

    def test_hungry_miner_searches_a_small_daylight_pasture_before_descending(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 74, 0.5))
        sim.fill(-32, 73, -32, 32, 73, 32, "grass_block")
        sim.health, sim.food, sim.time_of_day = 13, 11, 10400
        sim.give("stone_pickaxe", 1)
        sim.give("birch_log", 8)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "PastureMiner", "w1")
            client = MinecraftAgentClient(srv.base_url, "PastureMiner", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                task = MineResourceTask(ctx, TaskCatalogue(), "raw_iron", 3)
                rt.mount_goal(task)
                rt.tick_once()
                self.assertIsNotNone(task._active_child)
                self.assertEqual(task._active_child.name, "hunt_food")
                self.assertEqual(task._active_child._active_child.name, "find_food_animals")
                sim.add_entity(302, "pig", [sim.pos[0]+2, 74, sim.pos[2]], kind="passive")
                rt.tick_once()
                self.assertTrue(any(ep == "attack" and req["entity_id"] == 302 for ep, req in sim.write_calls))
            finally:
                client.close()
                db.close()

    def test_pickaxe_effective_durability_parses_items_held_and_synthetic_defaults(self) -> None:
        bb = Blackboard()
        # 1) Deduplicates held vs items on same slot, ignores lower-tier stone_pickaxe for iron_pickaxe
        bb.inventory = {
            "items": [
                {"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [18, 250]},
                {"name": "iron_pickaxe", "count": 1, "slot": 1, "durability": [210, 250]},
                {"name": "stone_pickaxe", "count": 1, "slot": 2, "durability": [120, 131]},
            ],
            "held": {"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [18, 250]},
        }
        bb.inventory_counts = {"iron_pickaxe": 2, "stone_pickaxe": 1}
        self.assertEqual(_pickaxe_effective_durability(bb, "iron_pickaxe"), 228)
        self.assertEqual(_pickaxe_effective_durability(bb, "stone_pickaxe"), 348)

        # 2) Held-only entry without items list
        bb2 = Blackboard()
        bb2.inventory = {"items": [], "held": {"name": "diamond_pickaxe", "count": 1, "durability": [19, 1561]}}
        bb2.inventory_counts = {"diamond_pickaxe": 1}
        self.assertEqual(_pickaxe_effective_durability(bb2, "iron_pickaxe"), 19)

        # 3) Zero durability handled explicitly (not treated as falsy/missing)
        bb2.inventory = {"items": [{"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [0, 250]}]}
        bb2.inventory_counts = {"iron_pickaxe": 1}
        self.assertEqual(_pickaxe_effective_durability(bb2, "iron_pickaxe"), 0)

        # 4) Absent durability key returns conservative per-pickaxe default
        bb3 = Blackboard()
        bb3.inventory = {"items": [{"name": "iron_pickaxe", "count": 1, "slot": 0}]}
        bb3.inventory_counts = {"iron_pickaxe": 1}
        eff = _pickaxe_effective_durability(bb3, "iron_pickaxe")
        self.assertGreaterEqual(eff, 220)
        self.assertLessEqual(eff, 250)

    def test_surface_descent_prep_uses_nearest_log_species_and_clears_stale_child(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-6, 63, -6, 12, 63, 6, "grass_block")
        # Nearest tree is birch_log at x=3, farther oak_log at x=10
        for y in range(64, 67):
            sim.set_block(3, y, 0, "birch_log")
            sim.set_block(10, y, 0, "oak_log")
        sim.give("stone_pickaxe", 1)
        sim.give("oak_planks", 12)  # < 64 wood_eq so surface descent prep triggers!
        sim.give("crafting_table", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "BirchPrepBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "BirchPrepBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                task = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)

                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory = client.get_inventory()
                bb.inventory_counts = dict(sim.inventory_counts)

                res = task.on_tick(bb)
                self.assertEqual(res, "RUNNING")
                self.assertIsInstance(task._active_child, AcquireItemTask)
                self.assertEqual(task._active_child.item, "birch_log")

                # Once wood_eq reaches >= 64 via another species (and table carried), stale AcquireItemTask child is cleared
                sim.give("spruce_log", 13)  # +52 => wood_eq = 64
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory = client.get_inventory()
                bb.inventory_counts = dict(sim.inventory_counts)
                # Ensure stone below so mining proceeds
                sim.fill(-2, 58, -2, 4, 62, 2, "stone")
                task.on_tick(bb)
                self.assertIsNone(task._active_child)
            finally:
                client.close()
                db.close()

    def test_deep_deepslate_gate_enforces_wood_pickaxe_readiness_and_crafting_capacity(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 10.0, 0.5))
        sim.fill(-3, -2, -3, 3, 12, 3, "stone")
        sim.set_block(0, 10, 0, "air")
        sim.set_block(0, 11, 0, "air")
        sim.give("iron_pickaxe", 1)
        sim.give("oak_log", 6)  # 24 wood_eq (< 32)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepGateBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeepGateBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                task = MineResourceTask(ctx, cat, "diamond", 1)  # target_y = -53 < 0, fy = 10 >= 0

                def _make_bb(items=None, counts=None):
                    bb = Blackboard()
                    bb.begin_tick()
                    bb.status = client.get_status()["result"]
                    bb.inventory = items or {"items": []}
                    bb.inventory_counts = counts or {}
                    return bb

                # 1) wood_eq < 32 -> requests nearest/oak_log fallback (and does not descend below y=10)
                bb1 = _make_bb(counts={"iron_pickaxe": 1, "oak_log": 6})
                self.assertEqual(task.on_tick(bb1), "RUNNING")
                self.assertIsInstance(task._active_child, AcquireItemTask)
                self.assertEqual(task._active_child.item, "oak_log")
                self.assertIsInstance(task._active_child._active_child, ReturnToSurfaceTask)
                self.assertGreaterEqual(sim.pos[1], 10.0)
                sim.write_calls.clear()

                # 2) wood_eq >= 32, 1 iron pickaxe with durability < 220 and iron_ingot < 3 -> requests 2nd iron_pickaxe
                task2 = MineResourceTask(ctx, cat, "diamond", 1)
                bb2 = _make_bb(
                    items={"items": [{"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [150, 250]}]},
                    counts={"iron_pickaxe": 1, "oak_log": 8, "iron_ingot": 2},
                )
                self.assertEqual(task2.on_tick(bb2), "RUNNING")
                self.assertIsInstance(task2._active_child, AcquireItemTask)
                self.assertEqual(task2._active_child.item, "iron_pickaxe")
                self.assertEqual(task2._active_child.count, 2)

                # While the replacement is being funded the older pick can cross the wear threshold.
                bb2.begin_tick()
                bb2.inventory["items"][0]["durability"] = [23, 250]
                bb2.inventory_counts.update({"stone_pickaxe": 2, "cobblestone": 80, "crafting_table": 1})
                resumed = MineResourceTask(ctx, cat, "diamond", 1)
                resumed.on_tick(bb2)
                self.assertIsInstance(resumed._active_child, AcquireItemTask)
                self.assertEqual(resumed._active_child.item, "iron_pickaxe")
                self.assertEqual(resumed._active_child.count, 2)

                # 3) 64 sticks (wood_eq=32) with 0 crafting_table and 0 planks/logs -> requests crafting_table
                task3 = MineResourceTask(ctx, cat, "diamond", 1)
                bb3 = _make_bb(
                    items={"items": [{"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [230, 250]}]},
                    counts={"iron_pickaxe": 1, "stick": 64},
                )
                self.assertEqual(task3.on_tick(bb3), "RUNNING")
                self.assertIsInstance(task3._active_child, AcquireItemTask)
                self.assertEqual(task3._active_child.item, "crafting_table")

                # 4) 1 iron_pickaxe (dur 120) + 3 iron_ingot backup + 8 oak_log -> passes deep gate & digs!
                task4 = MineResourceTask(ctx, cat, "diamond", 1)
                bb4 = _make_bb(
                    items={"items": [{"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [120, 250]}]},
                    counts={"iron_pickaxe": 1, "iron_ingot": 3, "oak_log": 8},
                )
                self.assertEqual(task4.on_tick(bb4), "RUNNING")
                self.assertIsNone(task4._active_child)
                self.assertTrue([w for w in sim.write_calls if w[0] == "dig"])

                # A provisioned miner at Y=10 has already turned part of the surface stock into tools.
                equipped = MineResourceTask(ctx, cat, "diamond", 1)
                bb5 = _make_bb(
                    items={"items": [{"name": "iron_pickaxe", "count": 1, "durability": [215, 250]}]},
                    counts={"iron_pickaxe": 1, "stone_pickaxe": 1, "birch_log": 4,
                            "crafting_table": 1, "coal": 3, "stick": 3},
                )
                sim.pos = [0.5, 10, 0.5]
                bb5.status["pos"] = list(sim.pos)
                equipped.on_tick(bb5)
                self.assertIsNone(equipped._active_child)
            finally:
                client.close()
                db.close()

    def test_underground_tool_break_stoploss_crafts_in_place_or_escalates_to_surface(self) -> None:
        # 1) Low durability (< 25) with wood + iron_ingot -> crafts replacement pickaxe in place
        sim1 = VirtualMcApiServer(spawn_pos=(0.5, -20.0, 0.5))
        sim1.fill(-2, -22, -2, 2, -18, 2, "deepslate")
        sim1.set_block(0, -20, 0, "air")
        sim1.set_block(0, -19, 0, "air")
        sim1.set_block(1, -20, 0, "air")
        sim1.give("iron_pickaxe", 1)
        sim1.give("iron_ingot", 3)
        sim1.give("oak_planks", 8)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim1) as srv1:
            db1 = UnifiedWorldDB.for_scope(td, srv1.base_url, "InPlacePickBot", "w1")
            client1 = MinecraftAgentClient(srv1.base_url, "InPlacePickBot", "pass")
            try:
                client1.login()
                journal1 = PendingTransactionJournal(db1)
                gw1 = VirtualWorldGateway(client1, db=db1)
                ctx1 = PrimitiveContext(gw1, journal1)
                cat1 = TaskCatalogue()
                task1 = MineResourceTask(ctx1, cat1, "diamond", 1)
                bb1 = Blackboard()
                bb1.begin_tick()
                bb1.status = client1.get_status()["result"]
                bb1.inventory = {
                    "items": [{"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [12, 250]}],
                    "held": {"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [12, 250]},
                }
                bb1.inventory_counts = dict(sim1.inventory_counts)

                res = task1.on_tick(bb1)
                self.assertEqual(res, "RUNNING")
                self.assertIsInstance(task1._active_child, AcquireItemTask)
                self.assertEqual(task1._active_child.item, "iron_pickaxe")
                self.assertEqual(task1._active_child.count, 2)
                self.assertEqual([w for w in sim1.write_calls if w[0] == "dig"], [])
                with mock.patch.object(task1, "_select_in_place_replacement_pickaxe", side_effect=AssertionError("replacement already in progress")):
                    for _ in range(12):
                        bb1.begin_tick()
                        bb1.inventory_counts = dict(sim1.inventory_counts)
                        if bb1.inventory_counts.get("iron_pickaxe") == 2:
                            bb1.inventory = {"items": [{"name": "iron_pickaxe", "count": 2}]}
                        task1.on_tick(bb1)
                        if sim1.inventory_counts.get("iron_pickaxe") == 2 and sim1.inventory_counts.get("crafting_table"):
                            break
                self.assertEqual(sim1.inventory_counts.get("iron_pickaxe"), 2)
                self.assertEqual(sim1.inventory_counts.get("crafting_table"), 1)
            finally:
                client1.close()
                db1.close()

        # 2) Low durability (< 25) or dig:no_proper_tool without materials -> immediately escalates to ReturnToSurfaceTask
        sim2 = VirtualMcApiServer(spawn_pos=(0.5, -20.0, 0.5))
        sim2.fill(-2, -22, -2, 2, -5, 2, "deepslate")
        sim2.set_block(0, -20, 0, "air")
        sim2.set_block(0, -19, 0, "air")
        sim2.give("iron_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim2) as srv2:
            db2 = UnifiedWorldDB.for_scope(td, srv2.base_url, "EscapePickBot", "w1")
            client2 = MinecraftAgentClient(srv2.base_url, "EscapePickBot", "pass")
            try:
                client2.login()
                journal2 = PendingTransactionJournal(db2)
                gw2 = VirtualWorldGateway(client2, db=db2)
                ctx2 = PrimitiveContext(gw2, journal2)
                cat2 = TaskCatalogue()

                task2a = MineResourceTask(ctx2, cat2, "diamond", 1)
                bb2a = Blackboard()
                bb2a.begin_tick()
                bb2a.status = client2.get_status()["result"]
                bb2a.inventory = {"items": [{"name": "iron_pickaxe", "count": 1, "slot": 0, "durability": [10, 250]}]}
                bb2a.inventory_counts = {"iron_pickaxe": 1}
                self.assertEqual(task2a.on_tick(bb2a), "RUNNING")
                self.assertIsInstance(task2a._active_child, ReturnToSurfaceTask)

                # Even with healthy/missing durability key, dig:no_proper_tool triggers stop-loss escalation
                task2b = MineResourceTask(ctx2, cat2, "diamond", 1)
                bb2b = Blackboard()
                bb2b.begin_tick()
                bb2b.status = client2.get_status()["result"]
                bb2b.inventory = {"items": []}
                bb2b.inventory_counts = {"iron_pickaxe": 1}
                bb2b.last_failure_reason = "dig:no_proper_tool"
                self.assertEqual(task2b.on_tick(bb2b), "RUNNING")
                self.assertIsInstance(task2b._active_child, ReturnToSurfaceTask)
            finally:
                client2.close()
                db2.close()

    def test_persistent_trail_checkpoint_stop_purity_and_torch_passthrough(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 20.0, 0.5))
        sim.fill(-4, 14, -4, 32, 24, 4, "stone")
        sim.set_block(0, 20, 0, "air")
        sim.set_block(0, 21, 0, "air")
        sim.set_block(1, 20, 0, "torch")
        sim.set_block(1, 21, 0, "air")
        sim.give("iron_pickaxe", 1)
        sim.give("cobblestone", 16)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "TrailBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "TrailBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                task = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=20)
                bb = Blackboard()

                # 1) Hotfix-auditor #3: crossing a torched cell (1, 20, 0) must step forward without digging the torch!
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory = client.get_inventory()
                bb.inventory_counts = dict(sim.inventory_counts)
                res = task.on_tick(bb)
                self.assertEqual(res, "RUNNING")
                self.assertEqual(sim.block_name(1, 20, 0), "torch")
                self.assertEqual([w for w in sim.write_calls if w[0] == "dig"], [])

                # 2) Throttled DB save every >= 8 steps + bounded 64 treads / 128 visited_air
                with mock.patch.object(db, "save_checkpoint", wraps=db.save_checkpoint) as save_spy:
                    for step in range(1, 75):
                        sim.pos = [float(step) + 0.5, 20.0, 0.5]
                        sim.set_block(step, 20, 0, "air")
                        sim.set_block(step, 21, 0, "air")
                        bb.begin_tick()
                        bb.status = client.get_status()["result"]
                        task.on_tick(bb)
                    self.assertLessEqual(len(task._protected_treads), 64)
                    self.assertLessEqual(len(task._visited_air), 128)
                    self.assertGreaterEqual(save_spy.call_count, 8)
                    self.assertLessEqual(save_spy.call_count, 11)

                    # 3) stop() is strictly pure-memory (zero HTTP calls, zero DB writes) and preserves trail!
                    reads_before = len(sim.read_calls)
                    writes_before = len(sim.write_calls)
                    saves_before = save_spy.call_count
                    treads_before = set(task._protected_treads)
                    visited_before = set(task._visited_air)
                    task.stop(bb)
                    self.assertEqual(len(sim.read_calls), reads_before)
                    self.assertEqual(len(sim.write_calls), writes_before)
                    self.assertEqual(save_spy.call_count, saves_before)
                    self.assertEqual(task._protected_treads, treads_before)
                    self.assertEqual(task._visited_air, visited_before)
                    self.assertIsNotNone(bb.get("mine_trail_state"))

                # 4) Switching tasks on same Blackboard preserves trail protection
                task_switch = MineResourceTask(ctx, cat, "diamond", 1, target_y=-53)
                task_switch._ensure_trail_loaded(bb)
                sample_tread = next(iter(treads_before))
                self.assertIn(sample_tread, task_switch._protected_treads)
                self.assertFalse(task_switch._is_safe_to_dig(bb, sample_tread))

                # 5) Fresh Blackboard after restart loads persisted checkpoint from UnifiedWorldDB
                task_restart = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
                bb_fresh = Blackboard()
                bb_fresh.begin_tick()
                bb_fresh.status = client.get_status()["result"]
                task_restart._ensure_trail_loaded(bb_fresh)
                self.assertTrue(task_restart._protected_treads)
                self.assertTrue(task_restart._visited_air)
            finally:
                client.close()
                db.close()

    def test_injured_water_carrier_uses_spare_raw_iron_to_make_a_shield(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(.5, 64, .5))
        sim.fill(-8, 63, -8, 8, 63, 8, "stone")
        sim.health, sim.food = 6.5, 15
        for item, qty in {"water_bucket": 1, "flint_and_steel": 1, "stone_pickaxe": 1,
                          "raw_iron": 1, "coal": 7, "cobblestone": 32, "birch_log": 2,
                          "crafting_table": 1}.items():
            sim.give(item, qty)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ShieldCarrier", "w1")
            client = MinecraftAgentClient(srv.base_url, "ShieldCarrier", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                portal = EnterNetherTask(ctx, TaskCatalogue())
                rt.mount_goal(portal)
                rt.tick_once()
                self.assertEqual(getattr(portal._active_child, "item", None), "shield")
                for _ in range(90):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if sim.inventory_counts.get("shield") or rt.bb.shield_equipped:
                        break
                self.assertTrue(sim.inventory_counts.get("shield") or rt.bb.shield_equipped)
                self.assertEqual(sim.inventory_counts.get("water_bucket"), 1)
            finally:
                client.close()
                db.close()

    def test_miner_in_water_seeks_a_dry_landing_before_reusing_a_high_shaft(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(.5, 62, .5))
        sim.fill(-3, 60, -3, 14, 60, 3, "stone")
        sim.fill(-2, 61, -2, 2, 62, 2, "water")
        sim.give("iron_pickaxe", 2)
        sim.give("birch_log", 12)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "WetShaft", "w1")
            client = MinecraftAgentClient(srv.base_url, "WetShaft", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                task = MineResourceTask(ctx, TaskCatalogue(), "raw_iron", 4)
                bb = Blackboard()
                bb.status = dict(client.get_status()["result"], in_water=True)
                bb.inventory_counts = dict(sim.inventory_counts)
                bb.set("last_surface_anchor", (12, 75, 0), writer="test")
                bb.set("last_mine_anchor", (12, 40, 0), writer="test")
                self.assertEqual(task.tick(bb), "RUNNING")
                self.assertEqual(bb.get("mining_shore_goal"), (bb.dimension, bb.active_goal_name))
                self.assertEqual(bb.writes_this_tick, 0)
                self.assertFalse(task._entry_reached)
            finally:
                client.close()
                db.close()

    def test_injured_portal_carrier_approaches_a_distant_mine_entrance_in_short_hops(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(.5, 75, .5))
        sim.fill(-3, 74, -3, 40, 74, 3, "grass_block")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "PortalHillside", "w1")
            client = MinecraftAgentClient(srv.base_url, "PortalHillside", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                task = EnterNetherTask(ctx, TaskCatalogue())
                bb = Blackboard()
                bb.begin_tick()
                bb.status = dict(client.get_status()["result"], health=6.5, food=15)
                bb.inventory_counts = {"water_bucket": 1, "stone_pickaxe": 1}
                bb.set("last_lava_cave_anchor", (66, -20, 40), writer="test")
                bb.set("last_surface_anchor", (38, 79, 0), writer="test")
                self.assertEqual(task._try_navigate_lava_cave_landmark(bb), "RUNNING")
                move = next(body for ep,body in sim.write_calls if ep == "move_to")
                self.assertLessEqual(move["x"] - .5, 8.01)
                self.assertGreater(move["x"], .5)
                self.assertIsNone(move.get("y"))
                self.assertFalse(task._lava_cave_entry_reached)
            finally:
                client.close()
                db.close()

    def test_opportunistic_lava_cave_landmark_saved_and_used_by_enter_nether(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16.0, 0.5))
        sim.fill(-4, 12, -4, 24, 20, 4, "stone")
        # Carve tunnel and exposed lava cave pocket at x=16, y=14, z=2
        sim.fill(0, 16, 0, 18, 17, 0, "air")
        sim.fill(16, 14, 1, 18, 16, 3, "air")
        sim.set_block(17, 14, 2, "lava", {"level": "0"})
        sim.give("iron_pickaxe", 1)
        sim.give("cobblestone", 16)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "LavaCaveBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "LavaCaveBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                task = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
                bb = Blackboard()

                for x in range(17):
                    sim.pos = [float(x) + 0.5, 16.0, 0.5]
                    bb.begin_tick()
                    bb.status = client.get_status()["result"]
                    bb.inventory_counts = dict(sim.inventory_counts)
                    task.on_tick(bb)

                lms = db.list_landmarks("overworld", kind="lava_cave")
                self.assertTrue(lms)
                self.assertEqual(lms[0]["pos"], (17, 14, 2))
                self.assertEqual(bb.get("last_lava_cave_anchor"), (17, 14, 2))

                # EnterNetherTask far from lava (>64m) considers saved lava_cave landmark instead of random sectors
                sim.pos = [90.5, 16.0, 0.5]
                sim.fill(25, 15, -1, 92, 18, 1, "stone")
                sim.fill(19, 16, 0, 91, 17, 0, "air")
                sim.give("flint_and_steel", 1)
                sim.give("water_bucket", 1)
                ent_task = EnterNetherTask(ctx, cat)
                bb_ent = Blackboard()
                bb_ent.begin_tick()
                bb_ent.status = client.get_status()["result"]
                bb_ent.inventory_counts = dict(sim.inventory_counts)
                writes_before = len(sim.write_calls)
                res = ent_task.on_tick(bb_ent)
                self.assertEqual(res, "RUNNING")
                move_calls = [p for ep, p in sim.write_calls[writes_before:] if ep == "move_to"]
                self.assertTrue(move_calls)
                self.assertLess(float(move_calls[0]["x"]), 90.0)
                self.assertFalse(ent_task._lava_cave_exhausted)

                # EnterNetherTask.stop() is pure-memory
                reads_b = len(sim.read_calls)
                writes_b = len(sim.write_calls)
                ent_task.stop(bb_ent)
                self.assertEqual(len(sim.read_calls), reads_b)
                self.assertEqual(len(sim.write_calls), writes_b)
            finally:
                client.close()
                db.close()

    def test_return_to_surface_prefers_enclosed_rock_over_cave_and_falls_back_when_all_open(self) -> None:
        # 1) +X opens into a monster cavern, +Z is solid enclosed rock -> prefers +Z!
        sim = VirtualMcApiServer(spawn_pos=(0.5, 30.0, 0.5))
        sim.fill(-4, 28, -4, 6, 36, 6, "stone")
        sim.set_block(0, 30, 0, "air")
        sim.set_block(0, 31, 0, "air")
        # Open cavern in +X direction
        sim.fill(1, 30, -2, 5, 34, 2, "air")
        sim.give("iron_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "SafeClimbBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "SafeClimbBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                task = ReturnToSurfaceTask(ctx, target_y=62)
                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)

                res = task.on_tick(bb)
                self.assertEqual(res, "RUNNING")
                digs = [p for ep, p in sim.write_calls if ep == "dig"]
                self.assertTrue(digs)
                # Must NOT break into +X cave; rotates to enclosed +Z (0, 32, 1) or overhead (0, 32, 0)
                self.assertNotEqual(task._dir_idx % 4, 0)
            finally:
                client.close()
                db.close()

        # 2) All 4 directions open into caves with solid floor -> falls back cleanly instead of NEEDS_AI
        sim2 = VirtualMcApiServer(spawn_pos=(0.5, 30.0, 0.5))
        sim2.fill(-4, 29, -4, 4, 30, 4, "stone")
        sim2.fill(-4, 31, -4, 4, 34, 4, "air")
        sim2.fill(-4, 35, -4, 4, 36, 4, "stone")
        sim2.set_block(0, 30, 0, "air")
        sim2.give("iron_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim2) as srv2:
            db2 = UnifiedWorldDB.for_scope(td, srv2.base_url, "FallbackCaveBot", "w1")
            client2 = MinecraftAgentClient(srv2.base_url, "FallbackCaveBot", "pass")
            try:
                client2.login()
                journal2 = PendingTransactionJournal(db2)
                gw2 = VirtualWorldGateway(client2, db=db2)
                ctx2 = PrimitiveContext(gw2, journal2)
                task2 = ReturnToSurfaceTask(ctx2, target_y=62)
                bb2 = Blackboard()
                bb2.begin_tick()
                bb2.status = client2.get_status()["result"]
                bb2.inventory_counts = dict(sim2.inventory_counts)

                res2 = task2.on_tick(bb2)
                self.assertEqual(res2, "RUNNING")
                self.assertGreater(sim2.pos[1], 30.0)
            finally:
                client2.close()
                db2.close()


if __name__ == "__main__":
    unittest.main()
