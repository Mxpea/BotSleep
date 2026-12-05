"""Regression tests for audited P0/P1 fixes merged into developer-tianya/competition-task-advancements."""

from __future__ import annotations

from contextlib import ExitStack
import math
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import main as botsleep_main
from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.branches.hard_safety import HardSafetyBranch
from v2.bt.branches.local_recovery import LocalRecoveryBranch
from v2.bt.branches.unstuck import PhysicalUnstuckBranch
from v2.bt.kernel import Status
from v2.bt.portable_stations import clear_owned_station, get_owned_station_pos, load_owned_stations, save_owned_station
from v2.gateway.multihop_navigator import NavOutcome
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.intent_compiler import IntentCompiler
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.fluid import FluidPrimitive
from v2.tasks.acquire import AcquireItemTask, SmeltItemTask
from v2.tasks.advancement_actions import CombatAndRangedAdvTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition import CompetitionManager
from v2.tasks.corpse import NearbyDeathDropBranch, RecoverDeathDropTask
from v2.tasks.mining import ApproachLavaSourceTask, MineResourceTask
from v2.tasks.mob_gather import GatherMobDropTask
from v2.tasks.nether_portal import EnterNetherTask
from v2.tasks.surface import ReturnToSurfaceTask


class TestAuditP0P1Fixes(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = VirtualMcApiServer(spawn_pos=(0.5, 40.0, 0.5))
        stack = ExitStack()
        self.addCleanup(stack.close)
        server = stack.enter_context(VirtualMcHttpServer(self.sim))
        td = stack.enter_context(TemporaryDirectory())
        self.db = UnifiedWorldDB.for_scope(td, server.base_url, "AuditBot", "audit")
        self.client = MinecraftAgentClient(server.base_url, "AuditBot", "pw")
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
        self.bb.inventory_counts = dict(self.sim.inventory_counts)
        self.bb.entities = list(self.sim.entities)
        self.bb.recent_events = []

    def test_p0_unstuck_l3_vertical_no_double_write_after_action(self) -> None:
        branch = PhysicalUnstuckBranch(self.gw, self.journal)
        self.bb.last_failure_reason = "surface_escape:no_pickaxe"
        with patch.object(
            branch.navigator,
            "step_toward",
            return_value=NavOutcome("BLOCKED", action_taken="move_to", reason="timeout"),
        ) as nav_mock:
            status = branch._try_l3_vertical_or_canopy(self.bb)
        self.assertIsNone(status)
        self.assertEqual(nav_mock.call_count, 1)
        self.assertEqual(self.bb.writes_this_tick, 1)

    def test_shelter_credit_exhaustion_yields_and_station_preserves_prior(self) -> None:
        save_owned_station(self.bb, self.db, "crafting_table", "overworld", (10, 64, 10), writer="acquire")
        save_owned_station(self.bb, self.db, "crafting_table", "overworld", (1, 40, 0), writer="LocalRecoveryBranch", shelter=True)
        self.assertEqual(get_owned_station_pos(self.bb, self.db, "crafting_table"), (10, 64, 10))
        clear_owned_station(self.bb, self.db, "crafting_table", writer="LocalRecoveryBranch", shelter=True)
        self.assertEqual(load_owned_stations(self.bb, self.db)["crafting_table"]["pos"], [10, 64, 10])

        rec = LocalRecoveryBranch(self.gw, self.journal, enable_auto_sleep=False)
        self.bb.set("in_sealed_burrow", True)
        self.bb.set("sealed_burrow_cap", ("overworld", (0, 42, 0)))
        self.bb.set("shelter_wait_credit_exhausted", True)
        self.assertNotEqual(rec.update(self.bb), Status.RUNNING)

    def test_local_recovery_mixed_planks_not_crafted_into_sticks(self) -> None:
        self.sim.fill(-2, 38, -2, 2, 43, 2, "stone")
        self.sim.fill(0, 40, 0, 0, 41, 0, "air")
        self.sim.give("cobblestone", 3)
        self.sim.give("oak_planks", 1)
        self.sim.give("birch_planks", 1)
        self._sync()
        rec = LocalRecoveryBranch(self.gw, self.journal, enable_auto_sleep=False)
        self.bb.set("in_sealed_burrow", True)
        self.bb.set("sealed_burrow_cap", ("overworld", (0, 42, 0)))
        rec.update(self.bb)
        self.assertEqual([ep for ep, _ in self.sim.write_calls], [])

    def test_hard_safety_side_gallery_wounded_stays_at_night_and_preserves_failed_reopen(self) -> None:
        self.sim.fill(-3, 38, -3, 3, 44, 3, "stone")
        self.sim.fill(0, 40, 0, 0, 41, 0, "air")
        self.sim.time_of_day = 15000
        self.sim.health = 8.0
        self._sync()
        safety = HardSafetyBranch(self.gw, self.journal)
        self.bb.set("in_sealed_burrow", True)
        self.bb.set("sealed_burrow_cap", ("overworld", (0, 42, 0)))
        safety.update(self.bb)
        self.assertTrue(self.bb.get("in_sealed_burrow"))

        self.sim.health = 18.0
        self._sync()
        self.bb.set("placed_burrow_roof", ("overworld", (0, 42, 0), "stone"))
        with patch.object(safety, "_reopen_burrow", return_value=Status.FAILURE):
            res = safety.update(self.bb)
        self.assertEqual(res, Status.FAILURE)
        self.assertTrue(self.bb.get("in_sealed_burrow"))

    def test_competition_math_inf_and_unlimited_persistence_and_cli_rejection(self) -> None:
        mgr = CompetitionManager(self.cat, db=self.db, unlimited=True, reset=True)
        self.assertTrue(mgr.unlimited)
        loaded = CompetitionManager(self.cat, db=self.db)
        self.assertTrue(loaded.unlimited)

        finite_mgr = CompetitionManager(self.cat)
        res = finite_mgr.end_competition("give_up", remaining_seconds=math.inf)
        self.assertFalse(res["ok"])
        self.assertIsNone(res["remaining_seconds"])

        with TemporaryDirectory() as cfg_td:
            cfg_path = f"{cfg_td}\\comp.yaml"
            with open(cfg_path, "w", encoding="utf-8") as fh:
                fh.write(
                    "agent:\n  mode: survival\nsurvival:\n  objective: competition\n"
                    "llm:\n  enabled: true\n  base_url: http://127.0.0.1:9999/v1\n  model: test\n"
                )
            self.assertEqual(botsleep_main.main(["--config", cfg_path, "--unlimited", "--once", "--check-config"]), 1)

        # If --unlimited truly has no candidates selectable even after include_deferred=True, end_competition can complete.
        all_done = CompetitionManager(self.cat, unlimited=True)
        for aid in list(all_done.catalog):
            all_done.completed_ids.add(aid)
        compiler = IntentCompiler(self.ctx, self.cat, objective="competition", competition=all_done)
        _, comp_res = compiler.compile_tool_call("end_competition", {"reason": "done"}, self.bb)
        self.assertTrue(comp_res["ok"])

    def test_acquire_waits_for_smelt_furnace_pickup_and_keeps_water_exit_height(self) -> None:
        self.sim.give("stone_pickaxe", 1)
        self.sim.give("iron_ingot", 1)
        self.sim.set_block(1, 40, 0, "furnace")
        self._sync()
        task = AcquireItemTask(self.ctx, self.cat, "iron_ingot", 1)
        child = SmeltItemTask(self.ctx, self.cat, "iron_ingot", 1)
        child._placed_furnace_pos = (1, 40, 0)
        task._active_child = child
        self.assertFalse(task.is_finished(self.bb))

        # Kill a mob child completion check also waits while active child AcquireItemTask hasn't finished
        km = CombatAndRangedAdvTask(self.ctx, self.cat, "kill_a_mob")
        sword_task = AcquireItemTask(self.ctx, self.cat, "stone_sword", 1)
        sword_task._placed_table_pos = (1, 40, 0)
        self.sim.set_block(1, 40, 0, "crafting_table")
        self.sim.give("stone_sword", 1)
        self._sync()
        km._active_child = sword_task
        with patch.object(km, "run_child", return_value="RUNNING") as rc:
            self.assertEqual(km.step(self.bb), "RUNNING")
            rc.assert_called_once()

    def test_corpse_preemption_below_58_keeps_treads_and_small_defer_unlocks(self) -> None:
        self.sim.pos = (0.5, 45.0, 0.5)
        self._sync()
        trail = {"overworld": {"protected_treads": [[0, 44, 0], [1, 43, 0], [2, 42, 0]]}}
        self.bb.set("mine_trail_state", trail)
        drop = {"id": "d1", "dim": "overworld", "pos": [5.5, 40.0, 0.5], "loaded_elapsed": 0.0, "key_items": ["iron_pickaxe"], "deferred_distance": 4.5}
        self.bb.set("active_corpse_drop", drop)
        self.sim.entities = [{"id": 9, "name": "item", "item": "iron_pickaxe", "pos": [5.5, 40.0, 0.5]}]
        self._sync()

        branch = NearbyDeathDropBranch(self.ctx, self.cat)
        branch.task._blocked_treads.add((1, 44, 0))
        path_tread = branch.task._lower_tread(self.bb, [5.5, 40.0, 0.5])
        self.assertEqual(path_tread, (2, 43, 0))

        self.sim.pos = (2.5, 42.0, 0.5)
        self._sync()
        with patch.object(branch.task, "tick", return_value="RUNNING"):
            self.assertEqual(branch.update(self.bb), Status.RUNNING)
        self.assertNotIn("deferred_distance", drop)

    def test_dig_collect_mob_gather_no_double_write_and_ore_support_cached(self) -> None:
        self.sim.set_block(1, 40, 0, "stone")
        self.sim.entities = [{"id": 11, "name": "item", "item": "raw_ironx1", "pos": [2.2, 40.0, 0.5]}]
        self._sync()
        self.bb.set("pending_drop_pickup", {"pos": [2.2, 40.0, 0.5], "key": "raw_iron@2,40,0", "dim": "overworld", "attempts": 0, "set_tick": 0})
        gather = GatherMobDropTask(self.ctx, "string", 1, ("spider",), catalogue=self.cat)
        with patch.object(gather._dig._nav, "step_to", return_value=ActionOutcome("FAILED_LOCAL", "navigate")):
            def fake_clear(_bb, _dp):
                _bb.writes_this_tick += 1
                return ActionOutcome("FAILED_LOCAL", "dig", reason="blocked")
            with patch.object(gather._dig, "_clear_thin_drop_wall", side_effect=fake_clear):
                out = gather._dig.pickup_pending_drop(self.bb)
        self.assertIsNotNone(out)
        self.assertEqual(out.status, "PROGRESSED")
        self.assertEqual(self.bb.writes_this_tick, 1)

    def test_fluid_timeout_blocks_edge_and_lava_approach_requires_level_match(self) -> None:
        self.sim.pos = (0.5, 20.0, 0.5)
        self._sync()
        lava_task = ApproachLavaSourceTask(self.ctx, self.cat, (0, 11, 0))
        self.sim.pos = (0.5, 14.2, 0.5)
        self._sync()
        self.assertFalse(lava_task.is_finished(self.bb))

        self.sim.pos = (0.5, 12.0, 0.5)
        self._sync()
        self.assertTrue(lava_task.is_finished(self.bb))

        fluid = FluidPrimitive(self.ctx)
        self.sim.fill(-3, 10, -2, 2, 10, 2, "stone")
        self.sim.set_block(1, 10, 0, "lava", {"level": "0"})
        self.sim.set_block(1, 11, 0, "stone")
        self.sim.give("stone_pickaxe", 1)
        self.sim.pos = (-1.5, 11.0, 0.5)
        self._sync()
        self.gw.get_block("overworld", (1, 10, 0))
        with patch.object(fluid._nav, "step_to", return_value=ActionOutcome("FAILED_LOCAL", "navigate", reason="timeout")):
            fluid._open_lava_bank(self.bb, (1, 10, 0))
        self.assertTrue(self.gw.unreachable.is_edge_blocked("overworld", (-2, 11, 0), (0, 11, 0)))

    def test_surface_escape_pick_failure_falls_back_cleanly(self) -> None:
        self.sim.pos = (0.5, 30.0, 0.5)
        self.sim.fill(1, 29, -1, 3, 35, 1, "stone")
        self.sim.give("cobblestone", 3)
        self.sim.give("oak_planks", 8)
        self._sync()
        surf = ReturnToSurfaceTask(self.ctx)
        with patch.object(surf, "run_child", return_value="NEEDS_AI"):
            self.assertIsNone(surf._craft_escape_pick(self.bb))
        self.assertTrue(surf._escape_pick_failed)

    def test_local_recovery_declutters_inventory_when_full_or_craft_blocked(self) -> None:
        self.sim.pos = (0.5, 64.0, 0.5)
        self.sim.fill(-2, 60, -2, 2, 63, 2, "dirt")
        self.sim.give("rotten_flesh", 12)
        self.sim.give("diorite", 77)
        self.sim.give("cobblestone", 320)
        self.sim.give("cobbled_deepslate", 256)
        self._sync()
        self.bb.last_failure_reason = "craft:inventory_full"
        rec = LocalRecoveryBranch(self.gw, self.journal, enable_auto_sleep=False)

        # Tick 1: dig top cell of adjacent pit (pit_x, 63, pit_z)
        self.assertEqual(rec.update(self.bb), Status.RUNNING)
        self.assertEqual(self.bb.writes_this_tick, 1)
        ep1, p1 = self.sim.write_calls[-1]
        self.assertEqual(ep1, "dig")
        pit_x, pit_z = int(round(p1["x"])), int(round(p1["z"]))
        self.assertEqual(int(round(p1["y"])), 63)

        # Tick 2: dig second cell (pit_x, 62, pit_z) -> 2 blocks deep
        self._sync()
        self.assertEqual(rec.update(self.bb), Status.RUNNING)
        self.assertEqual(self.bb.writes_this_tick, 1)
        ep2, p2 = self.sim.write_calls[-1]
        self.assertEqual(ep2, "dig")
        self.assertEqual((int(round(p2["x"])), int(round(p2["y"])), int(round(p2["z"]))), (pit_x, 62, pit_z))

        # Tick 3: aim straight into pit
        self._sync()
        self.assertEqual(rec.update(self.bb), Status.RUNNING)
        self.assertEqual(self.bb.writes_this_tick, 1)
        self.assertEqual(self.sim.write_calls[-1][0], "look")

        # Ticks 4..N: batch drop queued trash/rock stacks until queue hits bury
        dropped = []
        buried = False
        for _ in range(10):
            self._sync()
            res = rec.update(self.bb)
            self.assertEqual(res, Status.RUNNING)
            self.assertEqual(self.bb.writes_this_tick, 1)
            ep, payload = self.sim.write_calls[-1]
            if ep == "drop":
                dropped.append((payload["item"], payload["count"]))
                self.assertEqual(self.bb.last_failure_reason, "")
            elif ep == "place":
                self.assertEqual((int(round(payload["x"])), int(round(payload["y"])), int(round(payload["z"]))), (pit_x, 63, pit_z))
                buried = True
                break
        self.assertTrue(buried)
        self.assertIn(("rotten_flesh", 12), dropped)
        self.assertIn(("diorite", 64), dropped)
        self.assertGreaterEqual(
            self.sim.inventory_counts.get("cobblestone", 0) + self.sim.inventory_counts.get("cobbled_deepslate", 0),
            128,
        )
        self.assertEqual(rec._declutter_stage, "")

        # Immediately next tick: 30s declutter cooldown prevents immediate re-digging
        self._sync()
        self.bb.inventory = {"items": [{"name": "cobblestone", "count": 64}] * 34}
        self.assertEqual(rec.update(self.bb), Status.FAILURE)

        # No-pit environment sets 180s spot cooldown so 34-slot pressure without inventory_full never drop-loops
        rec2 = LocalRecoveryBranch(self.gw, self.journal, enable_auto_sleep=False)
        self.sim.fill(-2, 60, -2, 2, 63, 2, "air")
        self.sim.set_block(0, 63, 0, "bedrock")
        self._sync()
        self.bb.inventory = {"items": [{"name": "cobblestone", "count": 64}] * 34}
        self.bb.last_failure_reason = ""
        self.assertEqual(rec2.update(self.bb), Status.FAILURE)
        self.assertIn((0, 64, 0), rec2._declutter_spot_cooldowns)

    def test_cross_task_cycle_guard_and_escape_pick_single_species_check(self) -> None:
        # 1) Global Task.tick call-stack guard stops cross-Task cycles cleanly without RecursionError
        self.sim.pos = (0.5, 20.0, 0.5)
        self.sim.fill(-3, 18, -3, 3, 25, 3, "stone")
        self.sim.set_block(0, 20, 0, "air")
        self.sim.set_block(0, 21, 0, "air")
        self._sync()

        oak_task = AcquireItemTask(self.ctx, self.cat, "oak_log", 1)
        with patch.object(
            ReturnToSurfaceTask,
            "is_finished",
            return_value=False,
        ), patch.object(
            ReturnToSurfaceTask,
            "on_tick",
            lambda surf_self, bb: surf_self.run_child(bb, AcquireItemTask(self.ctx, self.cat, "oak_log", 1)),
        ):
            res = oak_task.tick(self.bb)
        self.assertEqual(res, "NEEDS_AI")
        self.assertTrue(self.bb.last_failure_reason.startswith(("task_cycle:", "underground_surface_gather:")))
        self.assertEqual(self.bb._active_task_stack, [])

        # Even inside ReturnToSurfaceTask stack directly, underground AcquireItemTask refuses nested ReturnToSurfaceTask
        self._sync()
        surf_task = ReturnToSurfaceTask(self.ctx, catalogue=self.cat)
        with patch.object(ReturnToSurfaceTask, "is_finished", return_value=False), patch.object(
            ReturnToSurfaceTask, "on_tick", lambda _s, bb: oak_task.tick(bb)
        ):
            res2 = surf_task.tick(self.bb)
        self.assertEqual(res2, "NEEDS_AI")
        self.assertEqual(self.bb.last_failure_reason, "underground_surface_gather:oak_log")

        # 2) _craft_escape_pick rejects mixed planks (3 oak + 3 birch cannot make crafting_table in 2x2)
        self.sim.inventory_counts = {"oak_planks": 3, "birch_planks": 3, "cobblestone": 3}
        self._sync()
        surf_mixed = ReturnToSurfaceTask(self.ctx, catalogue=self.cat)
        self.assertIsNone(surf_mixed._craft_escape_pick(self.bb))

        # 4 oak + 2 birch + 3 cobblestone DOES satisfy table + sticks + stone_pickaxe in-place
        self.sim.inventory_counts = {"oak_planks": 4, "birch_planks": 2, "cobblestone": 3}
        self._sync()
        surf_ok = ReturnToSurfaceTask(self.ctx, catalogue=self.cat)
        with patch.object(surf_ok, "run_child", return_value="RUNNING") as mock_child:
            self.assertEqual(surf_ok._craft_escape_pick(self.bb), "RUNNING")
            self.assertEqual(mock_child.call_args[0][1].item, "stone_pickaxe")

    def test_waiting_in_shelter_respects_180s_wall_clock_cap_despite_credit_resets(self) -> None:
        self.sim.pos = (0.5, 64.0, 0.5)
        self.sim.time_of_day = 18000
        self.sim.health = 10.0  # injured at night (normally stays inside)
        self.sim.fill(-1, 63, -1, 1, 67, 1, "stone")
        self.sim.set_block(0, 64, 0, "air")
        self.sim.set_block(0, 65, 0, "air")
        self._sync()

        hs = HardSafetyBranch(self.gw, self.journal)
        rec = LocalRecoveryBranch(self.gw, self.journal, enable_auto_sleep=False)
        self.bb.set("in_sealed_burrow", True)
        self.bb.set("sealed_burrow_cap", ("overworld", (0, 66, 0)))
        self.bb.set("burrow_entered_mono", time.monotonic() - 10.0)
        self.bb.set("shelter_wait_credit_exhausted", False)

        # Within 180s -> LocalRecovery waits inside shelter
        self.assertEqual(rec.update(self.bb), Status.RUNNING)
        self.assertEqual(self.bb.last_action_outcome, "waiting_in_shelter")

        # After >=180s -> even if scheduler/task switches reset shelter_wait_credit_exhausted to False, both exit!
        self._sync()
        self.bb.set("burrow_entered_mono", time.monotonic() - 185.0)
        self.bb.set("shelter_wait_credit_exhausted", False)
        self.assertNotEqual(rec.update(self.bb), Status.RUNNING)
        self._sync()
        hs.update(self.bb)
        self.assertFalse(bool(self.bb.get("in_sealed_burrow")))
        self.assertIsNone(self.bb.get("burrow_entered_mono"))

    def test_lava_approach_preps_surface_wood_and_no_pick_return_climbs_open_tread(self) -> None:
        # 1) ApproachLavaSourceTask on surface gathers logs first when wood_eq < 24 and logs are nearby
        self.sim.pos = (0.5, 64.0, 0.5)
        self.sim.fill(-6, 63, -6, 6, 63, 6, "grass_block")
        for y in range(64, 67):
            self.sim.set_block(3, y, 0, "birch_log")
        self.sim.give("stone_pickaxe", 1)
        self._sync()
        lava_task = ApproachLavaSourceTask(self.ctx, self.cat, (0, 11, 0))
        self.assertEqual(lava_task.on_tick(self.bb), "RUNNING")
        self.assertIsInstance(lava_task._active_child, AcquireItemTask)
        self.assertEqual(lava_task._active_child.item, "birch_log")

        # 2) ReturnToSurfaceTask underground with 0 pickaxes climbs open stepped anchor stairs immediately
        self.sim = VirtualMcApiServer(spawn_pos=(0.5, 50.0, 0.5))
        self.sim.fill(-2, 48, -2, 4, 54, 2, "stone")
        self.sim.set_block(0, 50, 0, "air")
        self.sim.set_block(0, 51, 0, "air")
        self.sim.set_block(0, 52, 0, "air")
        self.sim.set_block(1, 51, 0, "air")
        self.sim.set_block(1, 52, 0, "air")
        self.sim.set_block(1, 53, 0, "air")
        srv2 = VirtualMcHttpServer(self.sim)
        with srv2, TemporaryDirectory() as td2:
            db2 = UnifiedWorldDB.for_scope(td2, srv2.base_url, "ClimbBot", "w2")
            cli2 = MinecraftAgentClient(srv2.base_url, "ClimbBot", "pw")
            try:
                cli2.login()
                gw2 = VirtualWorldGateway(cli2, db=db2)
                ctx2 = PrimitiveContext(gw2, PendingTransactionJournal(db2))
                bb2 = Blackboard()
                bb2.begin_tick()
                bb2.status = cli2.get_status()["result"]
                bb2.inventory = {"items": []}
                bb2.inventory_counts = {}
                bb2.set("last_surface_anchor", (2, 62, 0))
                surf = ReturnToSurfaceTask(ctx2, target_y=62)
                def _fake_step(bb, *_a, **_kw):
                    bb.writes_this_tick += 1
                    return ActionOutcome("PROGRESSED", "navigate")
                with patch.object(surf._nav, "step_to", side_effect=_fake_step) as nav_spy:
                    res = surf.on_tick(bb2)
                self.assertEqual(res, "RUNNING")
                nav_spy.assert_called_once()
                self.assertEqual(nav_spy.call_args[0][1], (1.5, 51.0, 0.5))
            finally:
                cli2.close()
                db2.close()

    def test_mining_no_proper_tool_clears_reason_and_does_not_spam_stone_pickaxes(self) -> None:
        self.sim.pos = (0.5, 20.0, 0.5)
        self.sim.give("stone_pickaxe", 2)
        self.sim.give("cobblestone", 6)
        self.sim.give("oak_planks", 8)
        self.sim.give("stick", 4)
        self._sync()
        self.bb.last_failure_reason = "dig:no_proper_tool"
        mine = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=20)
        with patch.object(mine, "_advance_tunnel_step", return_value="RUNNING"):
            res = mine.on_tick(self.bb)
        self.assertEqual(res, "RUNNING")
        self.assertEqual(self.bb.last_failure_reason, "")
        self.assertIsNone(mine._active_child)


if __name__ == "__main__":
    unittest.main()
