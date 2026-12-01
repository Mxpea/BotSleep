"""R5 tests: unreachable exponent clamp, in-water place guard, adaptive collectDrops stall circuit-breaker, surface no-pickaxe guard, SmeltItemTask material/fuel gating, opportunistic underground mining, and mid/late HorizonSelector ladder."""

from __future__ import annotations

import itertools
import tempfile
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime
from v2.bt.blackboard import Blackboard
from v2.gateway import BlockUnreachableTracker, VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.planner import HorizonSelector
from v2.primitives import DigCollectPrimitive, PlaceBuildPrimitive, PrimitiveContext
from v2.tasks import MineResourceTask, ReturnToSurfaceTask, SmeltItemTask, TaskCatalogue


class TestFastDigSmeltAndMidgame(unittest.TestCase):
    def test_unreachable_tracker_clamps_huge_count_without_overflow(self) -> None:
        tr = BlockUnreachableTracker(base_ttl_seconds=60.0, max_ttl_seconds=600.0)
        for _ in range(1500):
            cnt = tr.record_failure("overworld", (10, 69, -4), "move_to", "canopy_stall", now=1000.0)
        self.assertEqual(cnt, 1500)
        self.assertTrue(tr.is_blocked("overworld", (10, 69, -4), "move_to", now=1599.0))
        self.assertFalse(tr.is_blocked("overworld", (10, 69, -4), "move_to", now=1601.0))

    def test_place_near_player_rejects_in_water_without_http_write(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 62.0, 0.5))
        sim.fill(-3, 60, -3, 3, 62, 3, "water", {"level": "0"})
        sim.give("crafting_table", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "WaterPlaceBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "WaterPlaceBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                place = PlaceBuildPrimitive(PrimitiveContext(gw, journal))
                bb = Blackboard()
                bb.begin_tick()
                bb.status = {"pos": [0.5, 62.0, 0.5], "dimension": "overworld", "in_water": True, "submerged": False}
                bb.inventory_counts = {"crafting_table": 1}

                out = place.place_near_player(bb, "crafting_table")
                self.assertEqual(out.status, "FAILED_LOCAL")
                self.assertEqual(out.reason, "in_water_no_support")
                self.assertEqual(bb.writes_this_tick, 0)
                self.assertEqual([w for w in sim.write_calls if w[0] == "place"], [])
            finally:
                client.close()
                db.close()

    def test_adaptive_collect_circuit_breaker_trips_after_slow_overhead(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 6, 63, 4, "stone")
        sim.set_block(1, 64, 0, "iron_ore")
        sim.set_block(2, 64, 0, "iron_ore")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CollectBreakBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "CollectBreakBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                dig = DigCollectPrimitive(PrimitiveContext(gw, journal))
                bb = Blackboard()

                # First dig: simulate normal collect=True (0 overhead) -> stays collect=True
                bb.begin_tick()
                bb.status = {"pos": [0.5, 64.0, 0.5], "dimension": "overworld", "in_water": False}
                out1 = dig.dig_block(bb, (1, 64, 0), collect=True)
                self.assertEqual(out1.status, "OK")
                self.assertTrue(sim.write_calls[-1][1]["collect"])

                # Simulate an 8s upstream collectDrops stall on dig #2 via monotonic clock delta
                sim.set_block(1, 64, 1, "iron_ore")
                ticks = itertools.chain([100.0, 100.0, 106.5, 106.5], itertools.repeat(107.0))
                with patch("v2.primitives.dig_collect.time.monotonic", side_effect=lambda: next(ticks)):
                    bb.begin_tick()
                    out2 = dig.dig_block(bb, (1, 64, 1), collect=True)
                    self.assertEqual(out2.status, "OK")
                    self.assertTrue(sim.write_calls[-1][1]["collect"])

                    # Dig #3 within skip window MUST flip upstream collect=False!
                    bb.begin_tick()
                    out3 = dig.dig_block(bb, (2, 64, 0), collect=True)
                    self.assertEqual(out3.status, "OK")
                    self.assertFalse(sim.write_calls[-1][1]["collect"])
            finally:
                client.close()
                db.close()

    def test_return_to_surface_refuses_bare_hand_stone_dig(self) -> None:
        # Above sealed-underground threshold (fy >= 58), bare-hand stone digging still escalates after 2 digs
        sim = VirtualMcApiServer(spawn_pos=(0.5, 58.0, 0.5))
        sim.fill(-3, 56, -3, 3, 63, 3, "stone")
        sim.set_block(0, 58, 0, "air")
        sim.set_block(0, 59, 0, "air")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NoPickSurfaceBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "NoPickSurfaceBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = ReturnToSurfaceTask(ctx, target_y=64)
                rt.mount_goal(task)
                # After 2 bare-hand stone digs reporting 'no proper tool', task must escalate cleanly to NEEDS_AI
                orig_dig = client.dig
                def _warn_dig(pos, collect=True):
                    res = orig_dig(pos, collect=collect)
                    res.setdefault("result", {})["warning"] = "no proper tool: block drops nothing"
                    return res
                with patch.object(client, "dig", side_effect=_warn_dig):
                    rt.tick_once()
                    rt.tick_once()
                    rt.tick_once()
                self.assertEqual(rt.bb.goal_status, "NEEDS_AI")
                self.assertEqual(rt.bb.last_failure_reason, "surface_escape:no_pickaxe")
                self.assertEqual(len([w for w in sim.write_calls if w[0] == "dig"]), 2)
            finally:
                client.close()
                db.close()

    def test_smelt_item_skips_window_view_until_raw_materials_ready(self) -> None:
        # Furnace is 10m away (> 5m), raw_iron < missing (only 1 ore in world) -> 0 window/view before mining fails/completes!
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 14, 63, 4, "stone")
        sim.set_block(10, 64, 0, "furnace")
        sim.give("coal", 1)
        sim.give("stone_pickaxe", 1)
        sim.set_block(2, 64, 0, "iron_ore")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "GateSmeltBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "GateSmeltBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(SmeltItemTask(ctx, TaskCatalogue(), "iron_ingot", 3, poll_interval_seconds=0.0))

                for _ in range(8):
                    rt.tick_once()
                    if sim.inventory_counts.get("raw_iron", 0) >= 1:
                        break

                view_calls = [ep for ep, _ in sim.read_calls if ep == "window/view"]
                self.assertEqual(view_calls, [])
                self.assertEqual(sim.inventory_counts.get("raw_iron", 0), 1)
            finally:
                client.close()
                db.close()

        # Once raw_iron >= missing (3) and fuel ready, even with < 6 ore it smelts immediately without going back underground!
        sim_ready = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_ready.fill(-4, 63, -4, 14, 63, 4, "stone")
        sim_ready.set_block(10, 64, 0, "furnace")
        sim_ready.smelt_ticks_required = 1
        sim_ready.give("raw_iron", 3)
        sim_ready.give("coal", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_ready) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ReadySmeltBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ReadySmeltBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(SmeltItemTask(ctx, TaskCatalogue(), "iron_ingot", 3, poll_interval_seconds=0.0))

                for _ in range(15):
                    rt.tick_once()
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertEqual(sim_ready.inventory_counts.get("iron_ingot", 0), 3)
                self.assertEqual([ep for ep, _ in sim_ready.write_calls if ep == "dig"], [])
            finally:
                client.close()
                db.close()

    def test_new_smelt_order_keeps_mining_after_checking_empty_owned_furnace(self) -> None:
        furnace = (0, 13, 1)
        sim = VirtualMcApiServer(spawn_pos=(0.5, 13, 0.5))
        sim.set_block(*furnace, "furnace")
        sim.fill(-2, 12, -2, 14, 12, 3, "stone")
        sim.give("coal", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "EmptyFurnaceBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "EmptyFurnaceBot", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                cat = TaskCatalogue()
                bb = Blackboard()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)
                bb.set("owned_portable_stations", {"furnace": {"dim": bb.dimension, "pos": list(furnace)}}, writer="test")
                first = SmeltItemTask(ctx, cat, "iron_ingot", 3)
                self.assertEqual(first.tick(bb), "RUNNING")
                self.assertEqual(sim.write_calls[-1][0], "window/view")
                first.stop(bb)
                sim.pos = [12.5, 13.0, 0.5]
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                second = SmeltItemTask(ctx, cat, "iron_ingot", 2)
                with patch.object(second, "run_child", return_value="RUNNING") as mine:
                    self.assertEqual(second.tick(bb), "RUNNING")
                    mine.assert_called_once()
                    self.assertEqual(mine.call_args.args[1].item, "raw_iron")
                    self.assertEqual(bb.writes_this_tick, 0)
                # Loading a new batch must invalidate that earlier empty-window observation.
                sim.pos = [0.5, 13.0, 0.5]
                sim.give("raw_iron", 1)
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)
                placed = first._container.load_furnace(bb, furnace, input_item="raw_iron", input_count=1)
                self.assertEqual(placed.status, "OK")
                self.assertIsNone(bb.get("last_empty_furnace"))
                sim.pos = [12.5, 13.0, 0.5]
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)
                resumed = SmeltItemTask(ctx, cat, "iron_ingot", 2)
                with patch.object(resumed, "run_child") as mine:
                    self.assertEqual(resumed.tick(bb), "RUNNING")
                    mine.assert_not_called()
                    self.assertEqual(sim.write_calls[-1][0], "move_to")
                    self.assertLess(sim.pos[0], 12.5)
            finally:
                client.close()
                db.close()

    def test_smelt_returns_to_furnace_after_mining_shortfall(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 14, 63, 4, "stone")
        sim.set_block(10, 64, 0, "furnace")
        sim.set_block(2, 64, 0, "iron_ore")
        sim.set_block(3, 64, 0, "iron_ore")
        sim.smelt_ticks_required = 1
        sim.give("iron_ingot", 1)
        sim.give("coal", 1)
        sim.give("stone_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ShortfallBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ShortfallBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(SmeltItemTask(ctx, TaskCatalogue(), "iron_ingot", 3, poll_interval_seconds=0))
                for _ in range(25):
                    rt.tick_once()
                    if rt.bb.goal_status == "COMPLETED":
                        break
                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertEqual(sim.inventory_counts.get("iron_ingot"), 3)
                self.assertEqual(sum(ep == "dig" for ep, _ in sim.write_calls), 2)
            finally:
                client.close()
                db.close()

    def test_resume_refuels_loaded_furnace_without_remining_its_input(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 14, 63, 4, "stone")
        furnace = (10, 64, 0)
        sim.set_block(*furnace, "furnace")
        sim.containers[furnace] = {"type": "furnace", "input": {"name": "raw_iron", "count": 3},
                                   "fuel": None, "output": None, "remaining_ticks": 0}
        sim.give("stone_pickaxe", 1)
        sim.give("iron_ingot", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "RelightBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "RelightBot", "pass")
            try:
                client.login()
                db.save_checkpoint("owned_portable_stations", {"furnace": {"dim": "overworld", "pos": list(furnace)}})
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                task = SmeltItemTask(ctx, TaskCatalogue(), "iron_ingot", 4, poll_interval_seconds=0)
                rt.mount_goal(task)
                seeking_coal = 0
                for _ in range(24):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if task._active_child:
                        self.assertNotEqual(task._active_child.name, "acquire:raw_ironx3")
                        if task._active_child.name == "acquire:coalx1":
                            seeking_coal += 1
                            if seeking_coal == 2:
                                sim.give("birch_planks", 2)
                    if rt.bb.goal_status == "COMPLETED":
                        break
                self.assertGreaterEqual(seeking_coal, 2)
                self.assertEqual(sim.inventory_counts.get("iron_ingot"), 4)
                fuel_ops = [op for name, args in sim.write_calls if name == "window/act"
                            for op in args["ops"] if op.get("to") == "fuel"]
                self.assertEqual([(op["item"], op["count"]) for op in fuel_ops], [("birch_planks", 2)])
            finally:
                client.close()
                db.close()

    def test_underground_iron_smelt_with_last_log_keeps_handles_for_iron_pick(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16, 0.5))
        sim.fill(-3, 15, -3, 3, 15, 3, "stone")
        sim.set_block(1, 16, 0, "furnace")
        sim.give("raw_iron", 3)
        sim.give("oak_log", 1)
        sim.give("stone_pickaxe", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "HandleReserveBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "HandleReserveBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(SmeltItemTask(ctx, TaskCatalogue(), "iron_ingot", 3, poll_interval_seconds=0))
                for _ in range(30):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if rt.bb.goal_status == "COMPLETED":
                        break
                self.assertEqual(sim.inventory_counts.get("iron_ingot"), 3)
                self.assertGreaterEqual(sim.inventory_counts.get("stick", 0), 2)
                fuels = [op for name, args in sim.write_calls if name == "window/act"
                         for op in args["ops"] if op.get("to") == "fuel"]
                self.assertEqual([(op["item"], op["count"]) for op in fuels], [("oak_planks", 2)])
            finally:
                client.close()
                db.close()

    def test_mine_resource_opportunistically_harvests_diamond_gold_and_coal(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16.0, 0.5))
        sim.fill(-3, 14, -3, 3, 19, 3, "stone")
        sim.set_block(0, 16, 0, "air")
        sim.set_block(0, 17, 0, "air")
        sim.set_block(2, 16, 0, "deepslate_diamond_ore")
        sim.give("iron_pickaxe", 1)
        sim.give("coal", 4)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "OppMineBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "OppMineBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(MineResourceTask(ctx, TaskCatalogue(), "raw_iron", 4, target_y=16))

                for _ in range(4):
                    rt.tick_once()
                    if sim.inventory_counts.get("diamond", 0) >= 1:
                        break

                self.assertEqual(sim.inventory_counts.get("diamond", 0), 1)
            finally:
                client.close()
                db.close()

    def test_lapis_miner_with_stone_pick_takes_just_enough_exposed_iron_for_upgrade(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16.0, 0.5))
        sim.fill(-3, 15, -3, 3, 15, 3, "stone")
        sim.set_block(1, 16, 0, "iron_ore")
        sim.set_block(2, 16, 0, "deepslate_iron_ore")
        sim.give("stone_pickaxe", 1)
        sim.give("raw_iron", 2)
        sim.give("coal", 4)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "MineUpgradeBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "MineUpgradeBot", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                task = MineResourceTask(ctx, TaskCatalogue(), "lapis_lazuli", 1, target_y=0)
                bb = Blackboard()
                bb.status = {"dimension": "overworld", "pos": [0.5, 16.0, 0.5]}
                bb.begin_tick()
                bb.inventory_counts = dict(sim.inventory_counts)
                self.assertEqual(task._mine_opportunistic_ores(bb, 16), "RUNNING")
                self.assertEqual(sim.inventory_counts.get("raw_iron"), 3)
                bb.begin_tick()
                bb.inventory_counts = dict(sim.inventory_counts)
                self.assertIsNone(task._mine_opportunistic_ores(bb, 16))
                self.assertEqual(bb.writes_this_tick, 0)
            finally:
                client.close()
                db.close()

    def test_horizon_selector_mid_late_armor_gold_diamond_and_equipped_skip(self) -> None:
        hs = HorizonSelector(TaskCatalogue(), objective="daily")
        bb = Blackboard()
        bb.status = {"dimension": "overworld", "pos": [0.5, 16.0, 0.5], "time_of_day": 1000, "food": 20}
        bb.inventory_counts = {"iron_pickaxe": 1, "water_bucket": 1, "flint_and_steel": 1, "shield": 1, "stone_sword": 1, "gold_ingot": 4}
        items = [c.item for c in hs.select_top(bb, limit=8)]
        self.assertIn("iron_chestplate", items)
        self.assertIn("golden_boots", items)
        self.assertIn("diamond", items)

        # Already equipped iron_chestplate should be skipped and legs/helmet/boots unlocked
        bb.inventory = {"armor": {"chest": {"name": "iron_chestplate"}}}
        items_after = [c.item for c in hs.select_top(bb, limit=8)]
        self.assertNotIn("iron_chestplate", items_after)
        self.assertTrue(any(p in items_after for p in ("iron_helmet", "iron_leggings", "iron_boots")))


if __name__ == "__main__":
    unittest.main()
