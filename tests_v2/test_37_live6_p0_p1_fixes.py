"""Regression tests for P0/P1 fixes from the 6-bot 2h automated live benchmark."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.goal_mount import ActiveGoalMount
from v2.bt.kernel import Status
from v2.bt.branches.unstuck import PhysicalUnstuckBranch
from v2.gateway.multihop_navigator import NavOutcome
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.deps_planner import AsyncLLMReplanNode, DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.planner.model_worker import SerialModelWorker
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.tasks.acquire import AcquireItemTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition.graph import get_advancement_spec
from v2.tasks.mining import (
    MIN_DESCENT_LOGS,
    MIN_DESCENT_WOOD_EQ,
    RECOMMENDED_DEEP_LOGS,
    RECOMMENDED_DEEP_WOOD_EQ,
    MineResourceTask,
)
from v2.tasks.surface import ReturnToSurfaceTask, load_anchor_landmark


class TestLive6P0P1Fixes(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        stack = ExitStack()
        self.addCleanup(stack.close)
        server = stack.enter_context(VirtualMcHttpServer(self.sim))
        td = stack.enter_context(TemporaryDirectory())
        self.db = UnifiedWorldDB.for_scope(td, server.base_url, "Live6Bot", "w_live6")
        self.client = MinecraftAgentClient(server.base_url, "Live6Bot", "pw")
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
        self.bb.entities = self.client.get_entities()

    def test_surface_descent_requires_16_to_32_logs_and_carried_table_furnace(self) -> None:
        self.assertEqual(MIN_DESCENT_LOGS, 16)
        self.assertEqual(MIN_DESCENT_WOOD_EQ, 64)
        self.assertEqual(RECOMMENDED_DEEP_LOGS, 32)
        self.assertEqual(RECOMMENDED_DEEP_WOOD_EQ, 128)

        self.sim.fill(-12, 63, -12, 12, 63, 12, "grass_block")
        for x in (3, 5, 7, 9, 11):
            for y in range(64, 68):
                self.sim.set_block(x, y, 0, "oak_log")

        # 1) Iron miner with 8 logs (32 < 64) gathers up to 16 logs before descending
        self.sim.give("stone_pickaxe", 1)
        self.sim.give("oak_log", 8)
        self._sync()
        mine_iron = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=16)
        self.assertEqual(mine_iron.on_tick(self.bb), "RUNNING")
        self.assertIsInstance(mine_iron._active_child, AcquireItemTask)
        self.assertEqual(mine_iron._active_child.item, "oak_log")
        self.assertEqual(mine_iron._active_child.count, 16)

        # 2) Once >= 16 logs carried (64 wood_eq) without crafting_table, grabs crafting_table before furnace/descent
        self.sim.give("oak_log", 8)  # total 16 logs = 64 wood_eq
        self._sync()
        mine_iron._clear_child(self.bb)
        self.assertEqual(mine_iron.on_tick(self.bb), "RUNNING")
        self.assertIsInstance(mine_iron._active_child, AcquireItemTask)
        self.assertEqual(mine_iron._active_child.item, "crafting_table")

        # 3) With table + >= 8 cobblestone carried, ensures furnace before descending
        self.sim.give("crafting_table", 1)
        self.sim.give("cobblestone", 8)
        self._sync()
        self.assertEqual(mine_iron.on_tick(self.bb), "RUNNING")
        self.assertIsInstance(mine_iron._active_child, AcquireItemTask)
        self.assertEqual(mine_iron._active_child.item, "furnace")

        # 4) Deep diamond miner (target_y < 0) with 24 logs (< 32 logs / 128 wood_eq) caps up toward 32 logs
        self.sim.give("furnace", 1)
        self.sim.give("iron_pickaxe", 2)
        self.sim.give("oak_log", 8)  # 24 logs = 96 wood_eq < 128
        self._sync()
        mine_dia = MineResourceTask(self.ctx, self.cat, "diamond", 1)
        self.assertEqual(mine_dia.on_tick(self.bb), "RUNNING")
        self.assertIsInstance(mine_dia._active_child, AcquireItemTask)
        self.assertEqual(mine_dia._active_child.item, "oak_log")
        target_wood_eq = (
            sum(self.bb.inventory_counts.get(k, 0) for k in ("oak_planks",))
            + 4 * mine_dia._active_child.count
        )
        self.assertGreaterEqual(target_wood_eq, RECOMMENDED_DEEP_WOOD_EQ)

    def test_no_pickaxe_return_retraces_recorded_trail_l4_anchors_surface_and_replan_throttles(self) -> None:
        # 1) Recorded mining trail BFS steps upward cleanly with 0 pickaxes and zero stone digging
        self.sim.pos = (0.5, 40.0, 0.5)
        self.sim.fill(-2, 38, -2, 6, 46, 2, "stone")
        self.sim.fill(0, 40, 0, 0, 42, 0, "air")
        self.sim.fill(1, 41, 0, 1, 43, 0, "air")
        self.sim.fill(2, 42, 0, 2, 44, 0, "air")
        self._sync()
        self.bb.set("last_surface_anchor", (5, 62, 0))
        self.bb.set("mining_protected_treads", [(0, 39, 0), (1, 40, 0), (2, 41, 0)])
        self.bb.set("mining_visited_air", [(0, 40, 0), (1, 41, 0), (2, 42, 0)])

        surf = ReturnToSurfaceTask(self.ctx, target_y=62)
        surf._surface_relay_failed = True
        with patch.object(surf, "_follow_open_tread", return_value=None):
            def _fake_step(bb, *_a, **_kw):
                bb.writes_this_tick += 1
                return ActionOutcome("PROGRESSED", "navigate")
            with patch.object(surf._nav, "step_to", side_effect=_fake_step) as nav_spy:
                res = surf.on_tick(self.bb)
        self.assertEqual(res, "RUNNING")
        nav_spy.assert_called_once()
        self.assertEqual(nav_spy.call_args[0][1], (1.5, 41.0, 0.5))

        # 2) Underground PhysicalUnstuckBranch L4 routes toward last_surface_anchor with xz_only=False
        self.sim.pos = (0.5, 30.0, 0.5)
        self._sync()
        self.bb.set("last_surface_anchor", (12, 64, -8))
        self.bb.set("unstuck_needed", True)
        self.bb.set("unstuck_level", 4)
        unstuck = PhysicalUnstuckBranch(self.gw, self.journal)
        with patch.object(unstuck.navigator, "step_toward", return_value=NavOutcome("PROGRESSED", action_taken="move_to")) as l4_spy:
            unstuck.update(self.bb)
        l4_spy.assert_called_once()
        self.assertEqual(l4_spy.call_args[0][0], (12.5, 64.0, -7.5))
        self.assertFalse(l4_spy.call_args.kwargs["xz_only"])

        # 3) AsyncLLMReplanNode extends cooldown to 45s after repeated no_pickaxe stalls underground
        planner = DepsPlanner(None, IntentCompiler(self.ctx, self.cat), HorizonSelector(self.cat, objective="daily"))
        replan = AsyncLLMReplanNode(planner, ActiveGoalMount(), worker=SerialModelWorker())
        self.bb.pos  # keep initialized
        self.bb.last_failure_reason = "surface_escape:no_pickaxe"
        self.bb.set("last_failed_goal_name", "acquire:stone_pickaxex1")
        replan._same_pos_replan_streak = 2
        before = time.monotonic()
        replan.update(self.bb)
        self.assertGreaterEqual(replan._same_pos_cooldown_until, before + 40.0)

    def test_cave_avoidance_torch_interval_6_and_tunnel_breach_isolation(self) -> None:
        self.assertEqual(MineResourceTask.TORCH_INTERVAL_STEPS, 6)
        self.sim.pos = (0.5, 20.0, 0.5)
        self.sim.fill(-4, 18, -4, 6, 24, 4, "stone")
        self.sim.fill(-1, 20, 0, 0, 21, 0, "air")
        self.sim.give("iron_pickaxe", 2)
        self.sim.give("cobblestone", 32)
        self.sim.give("torch", 8)
        self._sync()
        mine = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=20)
        mine._visited_air.add((0, 20, 0))
        mine._visited_air.add((-1, 20, 0))

        # 1) Side 2-high air breach triggers _direction_opens_into_cave
        self.sim.set_block(1, 20, 1, "air")
        self.sim.set_block(1, 21, 1, "air")
        self.assertTrue(mine._direction_opens_into_cave(self.bb, 0, 20, 0, 1, 0, descending=False))
        self.sim.set_block(1, 20, 1, "stone")
        self.sim.set_block(1, 21, 1, "stone")

        # 2) Hostile ahead in tunnel direction triggers _direction_opens_into_cave
        self.sim.add_entity(401, "creeper", [8.5, 20.0, 0.5], kind="hostile")
        self._sync()
        self.assertTrue(mine._direction_opens_into_cave(self.bb, 0, 20, 0, 1, 0, descending=False))

        # 3) _try_seal_tunnel_breach places bulkhead toward approaching hostile in open tunnel
        self.sim.set_block(1, 20, 0, "air")
        self.sim.set_block(1, 21, 0, "air")
        self.gw.invalidate_unknown_radius("overworld", (1, 20, 0), radius=1)
        self._sync()
        res_bulk = mine._try_seal_tunnel_breach(self.bb, 0, 20, 0)
        self.assertEqual(res_bulk, "RUNNING")
        self.assertEqual(self.sim.block_name(1, 21, 0), "cobblestone")

        # 4) Remove hostile and verify unvisited 2-high side-cavern breach is sealed
        self.sim.entities = []
        self.sim.set_block(0, 20, 1, "air")
        self.sim.set_block(0, 21, 1, "air")
        self.sim.set_block(0, 20, 2, "air")
        self.sim.set_block(0, 21, 2, "air")
        self._sync()
        res_side = mine._try_seal_tunnel_breach(self.bb, 0, 20, 0)
        self.assertEqual(res_side, "RUNNING")
        self.assertEqual(self.sim.block_name(0, 20, 1), "cobblestone")

        # 5) Deep torch placement triggers after 6 steps with only 1 coal in inventory (requires crafting stick/torch)
        self.sim.inventory_counts.pop("torch", None)
        self.sim.give("coal", 1)
        self.sim.give("stick", 3)
        self._sync()
        mine._last_step_cell = (-1, 20, 0)
        mine._steps_since_torch = 6
        self.assertEqual(mine._try_place_torch(self.bb, 0, 20, 0), "RUNNING")
        self.assertEqual(self.sim.write_calls[-1][0], "craft")

    def test_shaft_160m_reuse_and_path_not_found_fast_fallback(self) -> None:
        # 1) Saving anchor at (0, 70, 0) then digging a second mine at (120, 66, 0) preserves surface_entry <= 160m
        self.db.save_landmark("overworld", "surface_entry", "latest", (0, 70, 0))
        self.db.save_landmark("overworld", "mine_shaft", "latest", (0, 20, 0))
        mine = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=16)
        mine._update_mining_anchors(self.bb, 120, 66, 0)
        self.assertEqual(load_anchor_landmark(self.db, self.bb, "last_surface_anchor", "surface_entry"), (0, 70, 0))

        # 2) ReturnToSurfaceTask switches immediately to _surface_relay_failed on path_not_found
        self.sim.pos = (0.5, 40.0, 0.5)
        self.sim.fill(-2, 38, -2, 4, 45, 2, "stone")
        self.sim.fill(0, 40, 0, 0, 42, 0, "air")
        self._sync()
        self.bb.set("last_surface_anchor", (20, 64, 0))
        surf = ReturnToSurfaceTask(self.ctx, target_y=62)
        with patch.object(surf._nav, "step_to", return_value=ActionOutcome("FAILED_LOCAL", "move_to", reason="path_not_found")):
            res = surf.on_tick(self.bb)
        self.assertEqual(res, "RUNNING")
        self.assertTrue(surf._surface_relay_failed)
        self.assertEqual(surf._surface_route_stalls, 3)

    def test_form_obsidian_gate_nether_timeout_and_lava_water_cast(self) -> None:
        form_spec = get_advancement_spec("minecraft:story/form_obsidian")
        nether_spec = get_advancement_spec("minecraft:story/enter_the_nether")
        self.assertIsNotNone(form_spec)
        self.assertIsNotNone(nether_spec)
        assert form_spec is not None and nether_spec is not None
        self.assertIn("diamond_pick", form_spec.capabilities_req)
        self.assertEqual(nether_spec.timeout_seconds, 600.0)

        # AcquireItemTask("obsidian") with diamond_pickaxe + water_bucket pours adjacent to stationary lava
        self.sim.pos = (0.5, 11.0, 0.5)
        self.sim.fill(-4, 9, -4, 6, 15, 4, "stone")
        self.sim.fill(-1, 11, -1, 2, 13, 1, "air")
        self.sim.set_block(3, 10, 0, "lava", {"level": "0"})
        self.sim.set_block(3, 11, 0, "air")
        self.sim.set_block(2, 11, 0, "air")
        self.sim.set_block(2, 10, 0, "stone")
        self.sim.give("diamond_pickaxe", 1)
        self.sim.give("water_bucket", 1)
        self._sync()

        acq_obs = AcquireItemTask(self.ctx, self.cat, "obsidian", 1)
        with patch.object(acq_obs._fluid, "pour_liquid", return_value=ActionOutcome("OK", "interact")) as pour_spy:
            res = acq_obs.on_tick(self.bb)
        self.assertEqual(res, "RUNNING")
        pour_spy.assert_called_once()
        self.assertEqual(pour_spy.call_args[0][1], (2, 11, 0))
        self.assertEqual(pour_spy.call_args.kwargs["bucket_item"], "water_bucket")


if __name__ == "__main__":
    unittest.main()
