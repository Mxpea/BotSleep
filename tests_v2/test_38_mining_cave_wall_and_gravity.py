"""Regression tests: 2-block cave wall ranking, ore anti-breach, gravity clearing and sky-exposed roof cap."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.mining import MineResourceTask


class TestMiningCaveWallAndGravity(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = VirtualMcApiServer(spawn_pos=(0.5, 20.0, 0.5))
        self.sim.fill(-8, 14, -8, 8, 30, 12, "stone")
        self.sim.fill(0, 20, 0, 0, 21, 0, "air")
        stack = ExitStack()
        self.addCleanup(stack.close)
        server = stack.enter_context(VirtualMcHttpServer(self.sim))
        td = stack.enter_context(TemporaryDirectory())
        self.db = UnifiedWorldDB.for_scope(td, server.base_url, "CaveBot", "w_cave")
        self.client = MinecraftAgentClient(server.base_url, "CaveBot", "pw")
        self.addCleanup(self.db.close)
        self.addCleanup(self.client.close)
        self.client.login()
        self.gw = VirtualWorldGateway(self.client, db=self.db)
        self.ctx = PrimitiveContext(self.gw, PendingTransactionJournal(self.db))
        self.cat = TaskCatalogue()
        self.bb = Blackboard()
        self.task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=16)
        self.sim.give("iron_pickaxe", 1)
        self.sim.give("cobblestone", 16)
        self._sync()

    def _sync(self) -> None:
        self.bb.begin_tick()
        self.bb.status = self.client.get_status()["result"]
        self.bb.inventory = self.client.get_inventory()
        self.bb.inventory_counts = dict(self.sim.inventory_counts)
        self.bb.entities = self.client.get_entities()

    def _open_row(self, x: int, y: int, z: int) -> None:
        self.sim.set_block(x, y, z, "air")
        self.sim.set_block(x, y + 1, z, "air")

    def test_high_ground_shallow_mining_counts_as_underground_and_detects_cave_wall(self) -> None:
        self.sim.pos = (0.5, 68.0, 0.5)
        self.sim.fill(-4, 66, -4, 6, 72, 4, "stone")
        self.sim.fill(0, 68, 0, 0, 69, 0, "air")
        self.sim.set_block(2, 68, 0, "air")
        self.sim.set_block(2, 69, 0, "air")
        self.db.save_landmark("overworld", "surface_entry", "latest", (0, 70, 0))
        self._sync()
        self.assertTrue(self.task._is_mining_underground(self.bb, 0, 68, 0))
        _, east_breach, east_vol = self.task._assess_direction_cave_risk(self.bb, 0, 68, 0, 1, 0, descending=False)
        _, west_breach, _ = self.task._assess_direction_cave_risk(self.bb, 0, 68, 0, -1, 0, descending=False)
        self.assertTrue(east_breach)
        self.assertGreaterEqual(east_vol, 2)
        self.assertFalse(west_breach)

    def test_two_block_wall_prefers_solid_then_small_pocket_and_refuses_large_cavern(self) -> None:
        # north: solid with an open step; east: 3-cell bubble; south: large cavern
        self._open_row(0, 20, -1)
        self._open_row(1, 20, 0)
        self.sim.set_block(2, 20, 0, "air")
        self.sim.set_block(2, 21, 0, "air")
        self.sim.set_block(3, 20, 0, "air")
        self._open_row(0, 20, 1)
        self.sim.fill(-3, 20, 3, 3, 23, 8, "air")
        self.sim.set_block(-2, 20, 0, "lava")
        self._sync()

        _, n_breach, _ = self.task._assess_direction_cave_risk(self.bb, 0, 20, 0, 0, -1, descending=False)
        _, e_breach, e_vol = self.task._assess_direction_cave_risk(self.bb, 0, 20, 0, 1, 0, descending=False)
        _, s_breach, s_vol = self.task._assess_direction_cave_risk(self.bb, 0, 20, 0, 0, 1, descending=False)
        self.assertFalse(n_breach)
        self.assertTrue(e_breach)
        self.assertTrue(s_breach)
        self.assertLessEqual(e_vol, self.task.CAVE_SMALL_ALLOW_MAX)
        self.assertGreater(s_vol, self.task.CAVE_SMALL_ALLOW_MAX)

        def _fake_step(bb, target, **_kw):
            bb.writes_this_tick += 1
            return ActionOutcome("PROGRESSED", "navigate")

        with patch.object(self.task._nav, "step_to", side_effect=_fake_step) as nav:
            res = self.task._advance_tunnel_step(
                self.bb, 0, 20, 0, set(), False, descending=False, avoid_caves=True
            )
        self.assertEqual(res, "RUNNING")
        self.assertEqual(nav.call_args[0][1], (0.5, 20.0, -0.5))

        # Block north: strict pass has no clean wall, small-pocket pass picks east, never the cavern
        self.task._blocked_approaches.add((0, 20, -1))
        with patch.object(self.task._nav, "step_to", side_effect=_fake_step) as nav_strict:
            strict = self.task._advance_tunnel_step(
                self.bb, 0, 20, 0, set(), False, descending=False, avoid_caves=True
            )
        self.assertIsNone(strict)
        nav_strict.assert_not_called()
        with patch.object(self.task._nav, "step_to", side_effect=_fake_step) as nav_small:
            small = self.task._advance_tunnel_step(
                self.bb, 0, 20, 0, set(), False, descending=False, avoid_caves=True, allow_small_cave=True
            )
        self.assertEqual(small, "RUNNING")
        self.assertEqual(nav_small.call_args[0][1], (1.5, 20.0, 0.5))

    def test_ore_dig_rejects_cave_backed_ore_but_allows_solid_backed_ore(self) -> None:
        self.sim.set_block(1, 20, 0, "diamond_ore")
        self._sync()
        self.task._visited_air.update({(0, 20, 0), (0, 21, 0)})
        self.assertTrue(self.task._is_safe_to_dig(self.bb, (1, 20, 0), avoid_cave_breach=True))

        self.sim.fill(2, 20, 0, 4, 21, 0, "air")
        self.gw.invalidate_unknown_radius("overworld", (2, 20, 0), radius=3)
        self._sync()
        self.assertFalse(self.task._is_safe_to_dig(self.bb, (1, 20, 0), avoid_cave_breach=True))
        # Default (surface) behaviour is unchanged
        self.assertTrue(self.task._is_safe_to_dig(self.bb, (1, 20, 0)))

        with patch.object(
            self.task._dig, "dig_nearest_of_types", return_value=ActionOutcome("FAILED_LOCAL", "dig", reason="none")
        ) as spy:
            self.task._mine_opportunistic_ores(self.bb, 20)
        flt = spy.call_args_list[0].kwargs["candidate_filter"]
        self.assertFalse(flt((1, 20, 0)))

    def test_gravel_column_is_cleared_without_stepping_under_falling_blocks(self) -> None:
        self.sim.set_block(1, 20, 0, "air")
        for y in (21, 22):
            self.sim.set_block(1, y, 0, "gravel")
        self._sync()
        self.task._gravity_clear_cell = (1, 20, 0)
        self.task._gravity_clear_next_cell = (1, 20, 0)
        self.task._gravity_clear_top_y = 22
        self.task._gravity_clear_count = 1

        def _no_step(*_a, **_kw):
            raise AssertionError("must not step while gravel is still overhead")

        with patch.object(self.task._nav, "step_to", side_effect=_no_step):
            for _ in range(2):
                self._sync()
                self.assertEqual(self.task._handle_gravity_clear(self.bb, 0, 20, 0, set(), True), "RUNNING")
                self.assertEqual(self.bb.writes_this_tick, 0)
            self._sync()
            self.assertEqual(self.task._handle_gravity_clear(self.bb, 0, 20, 0, set(), True), "RUNNING")
            self.assertEqual(self.sim.write_calls[-1][0], "dig")
            self.assertEqual(int(round(self.sim.write_calls[-1][1]["y"])), 21)
            # Simulated gravity dropped (1, 22, 0) gravel down into (1, 20, 0); clear it before moving
            self._sync()
            self.assertEqual(self.task._handle_gravity_clear(self.bb, 0, 20, 0, set(), True), "RUNNING")
            self.assertEqual(self.sim.write_calls[-1][0], "dig")
            self.assertEqual(int(round(self.sim.write_calls[-1][1]["y"])), 20)
            # Column fully cleared -> gravity state resets and a roof check is scheduled
            self._sync()
            self.assertIsNone(self.task._handle_gravity_clear(self.bb, 0, 20, 0, set(), True))
        self.assertIsNone(self.task._gravity_clear_cell)
        self.assertEqual(self.task._pending_roof_check, (1, 22, 0))

    def test_sky_exposed_ceiling_after_gravel_clear_is_capped(self) -> None:
        self.sim.set_block(2, 22, 0, "stone")
        self.sim.set_block(1, 21, 0, "air")
        self.sim.set_block(1, 22, 0, "air")
        self.sim.fill(1, 23, 0, 1, 40, 0, "air")
        self._sync()
        self.task._pending_roof_check = (1, 22, 0)
        res = self.task._try_cap_exposed_roof(self.bb, 0, 20, 0)
        self.assertEqual(res, "RUNNING")
        self.assertEqual(self.sim.block_name(1, 22, 0), "cobblestone")
        self.assertIsNone(self.task._pending_roof_check)

        # A solid ceiling above needs no cap
        self.sim.set_block(1, 22, 0, "air")
        self.sim.set_block(1, 26, 0, "stone")
        self.gw.invalidate_unknown_radius("overworld", (1, 24, 0), radius=4)
        self._sync()
        self.task._pending_roof_check = (1, 22, 0)
        before = len(self.sim.write_calls)
        self.assertIsNone(self.task._try_cap_exposed_roof(self.bb, 0, 20, 0))
        self.assertEqual(len(self.sim.write_calls), before)


if __name__ == "__main__":
    unittest.main()
