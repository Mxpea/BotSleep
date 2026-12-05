"""Targeted regression tests for local 9-bot live issues and pending handoff fixes."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Status
from v2.bt.blackboard import Blackboard
from v2.bt.branches.hard_safety import HardSafetyBranch
from v2.bt.branches.local_recovery import LocalRecoveryBranch
from v2.bt.branches.unstuck import PhysicalUnstuckBranch
from v2.bt.portable_stations import save_owned_station
from v2.gateway.multihop_navigator import NavOutcome
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.primitives.base import PrimitiveContext
from v2.primitives.craft import CraftPrimitive
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.tasks.acquire import AcquireItemTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.mining import MineResourceTask, ensure_surface_portable_stations
from v2.tasks.surface import ReturnToSurfaceTask, select_in_place_replacement_pickaxe


class TestLiveLocalFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        self.sim.fill(-10, 56, -10, 10, 63, 10, "stone")
        stack = ExitStack()
        self.addCleanup(stack.close)
        server = stack.enter_context(VirtualMcHttpServer(self.sim))
        td = stack.enter_context(TemporaryDirectory())
        self.db = UnifiedWorldDB.for_scope(td, server.base_url, "LiveFixBot", "w_fix")
        self.client = MinecraftAgentClient(server.base_url, "LiveFixBot", "pw")
        self.addCleanup(self.db.close)
        self.addCleanup(self.client.close)
        self.client.login()
        self.gw = VirtualWorldGateway(self.client, db=self.db)
        self.journal = PendingTransactionJournal(self.db)
        self.ctx = PrimitiveContext(self.gw, self.journal)
        self.cat = TaskCatalogue()
        self.bb = Blackboard()
        self._sync()

    def _sync(self) -> None:
        self.bb.begin_tick()
        self.bb.status = self.client.get_status()["result"]
        self.bb.inventory = self.client.get_inventory()
        self.bb.inventory_counts = dict(self.sim.inventory_counts)
        self.bb.entities = list(self.sim.entities)
        self.bb.recent_events = []

    def test_portable_stations_no_table_preemption_during_furnace_craft(self) -> None:
        self.sim.give("crafting_table", 1)
        self.sim.give("cobblestone", 8)
        self._sync()
        mine = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=16)

        saw_placed_table = False
        for _ in range(10):
            self._sync()
            res = ensure_surface_portable_stations(mine, self.ctx, self.cat, self.bb, 64)
            if self.sim.inventory_counts.get("crafting_table", 0) == 0 and self.sim.inventory_counts.get("furnace", 0) == 0:
                saw_placed_table = True
                self.assertEqual(res, "RUNNING")
                self.assertEqual(mine._active_child.item, "furnace")
            if res is None and self.sim.inventory_counts.get("furnace", 0) >= 1 and self.sim.inventory_counts.get("crafting_table", 0) >= 1:
                break
        self.assertTrue(saw_placed_table)
        self.assertEqual(self.sim.inventory_counts.get("furnace", 0), 1)
        self.assertEqual(self.sim.inventory_counts.get("crafting_table", 0), 1)

    def test_select_in_place_replacement_pickaxe_no_obsidian_stone_loop(self) -> None:
        self.sim.give("crafting_table", 1)
        self.sim.give("cobblestone", 16)
        self.sim.give("oak_planks", 8)
        self.sim.give("stick", 4)
        self.sim.give("stone_pickaxe", 2)
        self._sync()
        self.assertIsNone(select_in_place_replacement_pickaxe(self.bb, self.ctx, "diamond_pickaxe"))
        self.assertIsNone(select_in_place_replacement_pickaxe(self.bb, self.ctx, "netherite_pickaxe"))
        self.sim.give("diamond", 3)
        self._sync()
        self.assertEqual(select_in_place_replacement_pickaxe(self.bb, self.ctx, "diamond_pickaxe"), "diamond_pickaxe")

    def test_craft_reuses_adjacent_table_even_low_hp_underground(self) -> None:
        self.sim.pos = (0.5, 24.0, 0.5)
        self.sim.health = 6.5
        self.sim.fill(-3, 22, -3, 3, 27, 3, "stone")
        self.sim.fill(0, 24, 0, 0, 25, 0, "air")
        # Alcove table at (-1, 24, 0) with stone block directly above at (-1, 25, 0)
        self.sim.set_block(-1, 24, 0, "crafting_table")
        self.sim.give("oak_log", 4)
        self._sync()
        craft = CraftPrimitive(self.ctx)
        self.assertFalse(craft.avoid_buried_table(self.bb, (-1, 24, 0)))
        self.assertEqual(craft.find_nearby_table(self.bb), (-1, 24, 0))

    def test_declutter_aims_pit_top_waits_half_sec_and_ignores_drop_zone(self) -> None:
        self.sim.fill(-2, 60, -2, 2, 63, 2, "dirt")
        self.sim.give("rotten_flesh", 8)
        self.sim.give("cobblestone", 8)
        self._sync()
        self.bb.last_failure_reason = "craft:inventory_full"
        rec = LocalRecoveryBranch(self.gw, self.journal, enable_auto_sleep=False)

        # dig1, dig2, look
        for _ in range(3):
            self._sync()
            self.assertEqual(rec.update(self.bb), Status.RUNNING)
        ep_look, look_payload = self.sim.write_calls[-1]
        self.assertEqual(ep_look, "look")
        self.assertGreater(look_payload["y"], 64.0)  # pit top (64.25), not pit bottom (62.5)

        # drop
        self._sync()
        self.assertEqual(rec.update(self.bb), Status.RUNNING)
        self.assertEqual(self.sim.write_calls[-1][0], "drop")
        pit_x = int(round(look_payload["x"] - 0.5))
        pit_z = int(round(look_payload["z"] - 0.5))

        # bury sleeps up to 0.5s when triggered immediately after drop
        self._sync()
        with patch("v2.bt.branches.local_recovery.time.sleep") as sleep_mock:
            self.assertEqual(rec.update(self.bb), Status.RUNNING)
            self.assertEqual(self.sim.write_calls[-1][0], "place")
            sleep_mock.assert_called_once()

        # DigCollectPrimitive ignores trash drops inside declutter_drop_zones
        self.sim.entities = [
            {"id": 901, "name": "item", "item": "rotten_fleshx8", "pos": [pit_x + 0.5, 62.5, pit_z + 0.5]},
            {"id": 902, "name": "item", "item": "raw_ironx1", "pos": [pit_x + 4.0, 64.0, pit_z + 0.5]},
        ]
        self._sync()
        dig = DigCollectPrimitive(self.ctx)
        drops = dig._extract_item_drops(self.bb)
        self.assertTrue(all(key != "overworld:901" for _, _, key in drops))

    def test_unarmored_night_respawn_burrows_and_holds_until_dawn(self) -> None:
        self.sim.fill(-8, 59, -8, 8, 63, 8, "dirt")
        self.sim.time_of_day = 15000
        self.sim.health = 20.0
        self._sync()
        rt = BTRuntime(self.gw, self.journal, enable_auto_sleep=False)
        rt.bb.death_positions.append(("overworld", [2.0, 64.0, 2.0]))
        for _ in range(6):
            rt.tick_once()
            if rt.bb.get("in_sealed_burrow"):
                break
        self.assertTrue(rt.bb.get("in_sealed_burrow"))
        self.assertEqual(self.sim.pos[1], 61.0)  # dig 3 blocks, cap 1

        # Even at full HP and no mobs right on top, recent night death keeps unarmored bot sealed until dawn
        self.sim.entities.clear()
        rt.tick_once()
        self.assertTrue(rt.bb.get("in_sealed_burrow"))

        # Dawn arrives -> exits burrow cleanly
        self.sim.time_of_day = 1000
        rt.tick_once()
        self.assertFalse(rt.bb.get("in_sealed_burrow"))

    def test_survey_ore_rejects_large_cavern_and_clean_descent_avoids_water(self) -> None:
        # 1) Underground ore on a large cavern wall (volume >= 8) is rejected in favor of embedded vein
        self.sim.pos = (0.5, 16.0, 0.5)
        self.sim.fill(-12, 10, -12, 12, 26, 12, "stone")
        self.sim.fill(0, 16, 0, 0, 17, 0, "air")
        # Large cavern with roof at y=22..26
        self.sim.fill(4, 15, -2, 8, 19, 2, "air")
        self.sim.set_block(9, 16, 0, "iron_ore")
        # Small enclosed vein on opposite side
        self.sim.set_block(-5, 16, 0, "iron_ore")
        self.sim.set_block(-6, 16, 0, "air")
        self._sync()
        mine = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=16)
        self.assertEqual(mine._survey_nearby_ore(self.bb, (0, 16, 0), ("iron_ore",)), (-5, 16, 0))

        # 2) Clean descent site selection rejects water-adjacent spot and moves to dry solid site
        self.sim.pos = (0.5, 64.0, 0.5)
        self.sim.fill(-12, 54, -12, 12, 63, 12, "stone")
        self.sim.set_block(2, 63, 0, "water", {"level": "0"})
        self._sync()
        mine_surf = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=16)
        self.assertIsNone(mine_surf._evaluate_descent_site(self.bb, 0, 64, 0))
        res = mine_surf._select_clean_descent_site(self.bb, 0, 64, 0)
        self.assertEqual(res, "RUNNING")
        self.assertIsNotNone(mine_surf._descent_site_target)
        tx, ty, tz = mine_surf._descent_site_target
        self.assertGreater(abs(tx - 2) + abs(tz - 0), 3)

    def test_dig_block_enforces_ore_pickaxe_tier(self) -> None:
        self.sim.pos = (0.5, 16.0, 0.5)
        self.sim.set_block(1, 16, 0, "diamond_ore")
        self.sim.give("stone_pickaxe", 1)
        self._sync()
        dig = DigCollectPrimitive(self.ctx)
        out = dig.dig_block(self.bb, (1, 16, 0))
        self.assertEqual(out.status, "FAILED_LOCAL")
        self.assertEqual(out.reason, "no_proper_tool")
        self.assertEqual(self.sim.block_name(1, 16, 0), "diamond_ore")

        self.sim.give("iron_pickaxe", 1)
        self._sync()
        out_ok = dig.dig_block(self.bb, (1, 16, 0))
        self.assertEqual(out_ok.status, "OK")
        self.assertEqual(self.sim.block_name(1, 16, 0), "air")

    def test_high_altitude_hillside_cave_recognized_by_surface_and_unstuck_l3(self) -> None:
        self.sim.pos = (0.5, 66.0, 0.5)
        self.sim.fill(-3, 64, -3, 3, 72, 3, "stone")
        self.sim.fill(0, 66, 0, 0, 67, 0, "air")
        self._sync()
        self.bb.set("last_surface_anchor", (0, 74, 0))

        unstuck = PhysicalUnstuckBranch(self.gw, self.journal)
        self.assertTrue(unstuck._is_enclosed_underground(self.bb, 0, 66, 0))
        with patch.object(
            unstuck.navigator,
            "step_toward",
            return_value=NavOutcome("BLOCKED", action_taken="none", reason="no_path"),
        ) as nav_spy:
            unstuck._try_l3_vertical_or_canopy(self.bb)
        self.assertEqual(nav_spy.call_count, 3)  # attempted barehand climb fallback above y=58

        surf = ReturnToSurfaceTask(self.ctx, target_y=74)
        surf._surface_route_exhausted = True
        with patch.object(surf._dig, "dig_block") as dig_spy:
            from v2.primitives.base import ActionOutcome
            dig_spy.return_value = ActionOutcome("OK", "dig")
            res = surf.on_tick(self.bb)
        self.assertEqual(res, "RUNNING")
        self.assertTrue(dig_spy.call_args.kwargs.get("allow_barehand_escape"))


if __name__ == "__main__":
    unittest.main()
