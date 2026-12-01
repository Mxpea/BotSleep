"""Regression tests: sealed underground bare-hand escape & underground low-wood/return-margin guards."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.branches.unstuck import PhysicalUnstuckBranch
from v2.bt.kernel import Status
from v2.bt.observe_node import SyncBlackboardNode
from v2.bt.runtime import BTRuntime
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.mining import ApproachLavaSourceTask, MineResourceTask
from v2.tasks.surface import ReturnToSurfaceTask


class TestSealedBarehandAndReturnMargin(unittest.TestCase):
    def _make_env(self, sim: VirtualMcApiServer, username: str) -> tuple[UnifiedWorldDB, MinecraftAgentClient, VirtualWorldGateway, PendingTransactionJournal]:
        stack = ExitStack()
        self.addCleanup(stack.close)
        srv = stack.enter_context(VirtualMcHttpServer(sim))
        td = stack.enter_context(TemporaryDirectory())
        db = UnifiedWorldDB.for_scope(td, srv.base_url, username, "w_39")
        client = MinecraftAgentClient(srv.base_url, username, "pw")
        self.addCleanup(db.close)
        self.addCleanup(client.close)
        client.login()
        gw = VirtualWorldGateway(client, db=db)
        journal = PendingTransactionJournal(db)
        return db, client, gw, journal

    def test_sealed_underground_return_to_surface_climbs_past_two_barehand_digs_and_resets_per_level(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 40.0, 0.5))
        sim.fill(-4, 38, -6, 12, 46, 6, "stone")
        sim.set_block(0, 40, 0, "air")
        sim.set_block(0, 41, 0, "air")
        _db, client, gw, journal = self._make_env(sim, "SealedSurfaceBot")
        ctx = PrimitiveContext(gw, journal)
        rt = BTRuntime(gw, journal, enable_auto_sleep=False)
        task = ReturnToSurfaceTask(ctx)
        rt.mount_goal(task)

        orig_dig = client.dig

        def _warn_dig(pos, collect=True):
            res = orig_dig(pos, collect=collect)
            res.setdefault("result", {})["warning"] = "no proper tool: block drops nothing"
            return res

        with patch.object(client, "dig", side_effect=_warn_dig):
            for _ in range(18):
                rt.tick_once()
                if sim.pos[1] >= 42.0 and task._sealed_barehand_level_digs > 0:
                    break

        digs = [w for w in sim.write_calls if w[0] == "dig"]
        self.assertGreater(len(digs), 2)
        self.assertGreaterEqual(sim.pos[1], 42.0)
        self.assertEqual(rt.bb.goal_status, "RUNNING")
        self.assertTrue(any(evt.op == "sealed_barehand_climb_dig" for evt in rt.bb.activity))
        self.assertLessEqual(task._sealed_barehand_level_digs, 3)

    def test_sealed_underground_barehand_cap_still_escalates_on_unbreakable_stall(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 40.0, 0.5))
        sim.fill(-3, 38, -3, 3, 45, 3, "stone")
        sim.set_block(0, 40, 0, "air")
        sim.set_block(0, 41, 0, "air")
        _db, client, gw, journal = self._make_env(sim, "CappedSealedBot")
        ctx = PrimitiveContext(gw, journal)
        task = ReturnToSurfaceTask(ctx)
        bb = Blackboard()

        with patch.object(task._dig, "dig_block", return_value=ActionOutcome("OK", "dig")):
            res = "RUNNING"
            for _ in range(ReturnToSurfaceTask.SEALED_BAREHAND_DIGS_PER_LEVEL + 2):
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)
                res = task.on_tick(bb)
                if res == "NEEDS_AI":
                    break

        self.assertEqual(res, "NEEDS_AI")
        self.assertEqual(bb.last_failure_reason, "surface_escape:no_pickaxe")
        self.assertEqual(task._sealed_barehand_level_digs, ReturnToSurfaceTask.SEALED_BAREHAND_DIGS_PER_LEVEL)

    def test_unstuck_l3_breaks_sealed_underground_stone_even_after_l4_exhausted(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 30.0, 0.5))
        sim.fill(-3, 28, -3, 6, 36, 6, "stone")
        sim.set_block(0, 30, 0, "air")
        sim.set_block(0, 31, 0, "air")
        _db, client, gw, journal = self._make_env(sim, "L3L4OverwrittenBot")
        gw.prefetch_blocks(
            "overworld",
            [(x, y, z) for x in range(-2, 4) for y in range(29, 35) for z in range(-2, 4)],
        )
        bb = Blackboard()
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.inventory_counts = {}
        bb.last_failure_reason = "unstuck_l4_exhausted"
        bb.set("unstuck_needed", True, writer="test")
        bb.set("unstuck_level", 3, writer="test")

        unstuck = PhysicalUnstuckBranch(gw, journal)
        for _ in range(4):
            bb.begin_tick()
            bb.status = client.get_status()["result"]
            bb.set("unstuck_needed", True, writer="test")
            bb.set("unstuck_level", 3, writer="test")
            st = unstuck.update(bb)
            self.assertEqual(st, Status.RUNNING)

        digs = [w for w in sim.write_calls if w[0] == "dig"]
        self.assertGreater(len(digs), 2)
        self.assertTrue(any(evt.op == "unstuck_l3_sealed_barehand_dig" for evt in bb.activity))
        # Ascending Y resets per-level barehand budget on next L3 cycle.
        sim.pos = [sim.pos[0], 31.0, sim.pos[2]]
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.set("unstuck_needed", True, writer="test")
        bb.set("unstuck_level", 3, writer="test")
        unstuck.update(bb)
        self.assertLessEqual(unstuck._l3_no_pick_digs, 1)

        # Surface (fy >= 58) must still strictly refuse bare-hand stone walls.
        sim_surf = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_surf.fill(-2, 63, -2, 6, 63, 6, "stone")
        for x in (-2, 2):
            for z in range(-2, 3):
                sim_surf.set_block(x, 64, z, "stone")
                sim_surf.set_block(x, 65, z, "stone")
        for z in (-2, 2):
            for x in range(-2, 3):
                sim_surf.set_block(x, 64, z, "stone")
                sim_surf.set_block(x, 65, z, "stone")
        _db2, client2, gw2, journal2 = self._make_env(sim_surf, "SurfStillRefusesBot")
        unstuck2 = PhysicalUnstuckBranch(gw2, journal2)
        bb2 = Blackboard()
        bb2.begin_tick()
        bb2.status = client2.get_status()["result"]
        bb2.inventory_counts = {}
        bb2.last_failure_reason = "unstuck_l4_exhausted"
        bb2.set("unstuck_needed", True, writer="test")
        bb2.set("unstuck_level", 3, writer="test")
        unstuck2.update(bb2)
        self.assertEqual([w for w in sim_surf.write_calls if w[0] == "dig"], [])

    def test_underground_return_margin_aborts_early_without_wood_and_exempts_corpse_recovery(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 34.0, 0.5))
        sim.fill(-4, 14, -4, 12, 61, 4, "stone")
        sim.fill(0, 34, 0, 0, 35, 0, "air")
        sim.give("stone_pickaxe", 1)
        _db, client, gw, journal = self._make_env(sim, "MarginGuardBot")
        ctx = PrimitiveContext(gw, journal)
        cat = TaskCatalogue()

        # 1) Worn stone_pickaxe (dur=60 > old 25, < Y=34 return margin) & 0 wood -> early ReturnToSurfaceTask
        t1 = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
        bb1 = Blackboard()
        bb1.begin_tick()
        bb1.status = client.get_status()["result"]
        bb1.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [60, 131]}]}
        bb1.inventory_counts = {"stone_pickaxe": 1}
        self.assertEqual(t1.on_tick(bb1), "RUNNING")
        self.assertIsInstance(t1._active_child, ReturnToSurfaceTask)
        self.assertTrue(any(evt.op == "underground_low_wood_warning" for evt in bb1.activity))
        self.assertTrue(any(evt.op == "underground_return_margin_abort" for evt in bb1.activity))

        # 2) Healthy stone_pickaxe (dur=125) & 0 wood in normal mining flow -> disallowed -> ReturnToSurfaceTask
        t2 = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
        bb2 = Blackboard()
        bb2.begin_tick()
        bb2.status = client.get_status()["result"]
        bb2.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [125, 131]}]}
        bb2.inventory_counts = {"stone_pickaxe": 1}
        self.assertEqual(t2.on_tick(bb2), "RUNNING")
        self.assertIsInstance(t2._active_child, ReturnToSurfaceTask)
        self.assertTrue(any(evt.op == "underground_low_wood_abort" for evt in bb2.activity))

        # 3) Corpse recovery exemption -> logs exempt event and continues instead of aborting
        t3 = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
        bb3 = Blackboard()
        bb3.begin_tick()
        bb3.status = client.get_status()["result"]
        bb3.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [60, 131]}]}
        bb3.inventory_counts = {"stone_pickaxe": 1}
        bb3.active_goal_name = "recover_corpse"
        bb3.set("active_corpse_drop", {"dim": "overworld", "pos": [4.5, 34.0, 0.5], "loaded_elapsed": 10.0}, writer="test")
        t3.on_tick(bb3)
        self.assertFalse(isinstance(t3._active_child, ReturnToSurfaceTask))
        self.assertTrue(any(evt.op == "underground_low_wood_corpse_exempt" for evt in bb3.activity))

        # 4) Replacement wood + cobble carried -> mines normally even with dur=60
        t4 = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
        bb4 = Blackboard()
        bb4.begin_tick()
        bb4.status = client.get_status()["result"]
        bb4.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [60, 131]}]}
        bb4.inventory_counts = {"stone_pickaxe": 1, "oak_log": 4, "cobblestone": 8}
        t4.on_tick(bb4)
        self.assertFalse(isinstance(t4._active_child, ReturnToSurfaceTask))

    def test_observe_node_warns_underground_low_wood_and_exempts_corpse(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 34.0, 0.5))
        sim.give("stone_pickaxe", 1)
        _db, _client, gw, _journal = self._make_env(sim, "ObsWarnBot")
        obs = SyncBlackboardNode(gw)

        bb = Blackboard()
        bb.begin_tick()
        obs.update(bb)
        self.assertTrue(bb.get("underground_low_wood"))
        self.assertTrue(any(evt.op == "underground_low_wood_warning" for evt in bb.activity))

        bb.set("active_corpse_drop", {"dim": "overworld", "pos": [5.0, 34.0, 0.0], "loaded_elapsed": 5.0}, writer="test")
        bb.tick_index = 25
        obs.update(bb)
        self.assertFalse(bb.get("underground_low_wood"))
        self.assertTrue(any(evt.op == "underground_low_wood_corpse_exempt" for evt in bb.activity))

    def test_approach_lava_source_respects_underground_return_margin(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 20.0, 0.5))
        sim.fill(-4, 14, -4, 12, 61, 4, "stone")
        sim.fill(0, 20, 0, 0, 21, 0, "air")
        sim.set_block(6, 15, 0, "lava")
        sim.give("stone_pickaxe", 1)
        _db, client, gw, journal = self._make_env(sim, "LavaMarginBot")
        ctx = PrimitiveContext(gw, journal)
        task = ApproachLavaSourceTask(ctx, TaskCatalogue(), (6, 15, 0))
        bb = Blackboard()
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [60, 131]}]}
        bb.inventory_counts = {"stone_pickaxe": 1}
        self.assertEqual(task.on_tick(bb), "RUNNING")
        self.assertIsInstance(task._active_child, ReturnToSurfaceTask)


if __name__ == "__main__":
    unittest.main()
