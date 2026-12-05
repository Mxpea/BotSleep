"""Regression tests: cross-task pick guard, mine_ascent_spine, anti-IDLE watchdog, multi-shaft reuse, barehand block."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.branches.unstuck import PhysicalUnstuckBranch
from v2.bt.kernel import Status
from v2.bt.runtime import BTRuntime
from v2.bt.watchdog import LoopWatchdogNode
from v2.gateway.multihop_navigator import NavOutcome
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.tasks.acquire import AcquireItemTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.mining import MineResourceTask
from v2.tasks.nether_portal import EnterNetherTask
from v2.tasks.surface import ReturnToSurfaceTask


class TestUndergroundSpineAndShaftReuse(unittest.TestCase):
    def _make_env(
        self, sim: VirtualMcApiServer, username: str
    ) -> tuple[UnifiedWorldDB, MinecraftAgentClient, VirtualWorldGateway, PendingTransactionJournal]:
        stack = ExitStack()
        self.addCleanup(stack.close)
        srv = stack.enter_context(VirtualMcHttpServer(sim))
        td = stack.enter_context(TemporaryDirectory())
        db = UnifiedWorldDB.for_scope(td, srv.base_url, username, "w_41")
        client = MinecraftAgentClient(srv.base_url, username, "pw")
        self.addCleanup(db.close)
        self.addCleanup(client.close)
        client.login()
        gw = VirtualWorldGateway(client, db=db)
        journal = PendingTransactionJournal(db)
        return db, client, gw, journal

    def test_cross_task_guard_escalates_acquire_and_nether_underground_without_recursion(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 34.0, 0.5))
        sim.fill(-4, 30, -4, 8, 61, 4, "stone")
        sim.fill(0, 34, 0, 0, 35, 0, "air")
        sim.give("stone_pickaxe", 1)
        _db, client, gw, journal = self._make_env(sim, "CrossTaskGuardBot")
        ctx = PrimitiveContext(gw, journal)
        cat = TaskCatalogue()

        # 1) AcquireItemTask("iron_boots") at Y=34 with worn stone_pickaxe (dur=50) & 0 wood -> ReturnToSurfaceTask
        t_boots = AcquireItemTask(ctx, cat, "iron_boots", 1)
        bb1 = Blackboard()
        bb1.begin_tick()
        bb1.status = client.get_status()["result"]
        bb1.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [50, 131]}]}
        bb1.inventory_counts = {"stone_pickaxe": 1}
        self.assertEqual(t_boots.on_tick(bb1), "RUNNING")
        self.assertIsInstance(t_boots._active_child, ReturnToSurfaceTask)
        self.assertTrue(any(evt.op == "underground_return_margin_abort" for evt in bb1.activity))

        # 2) AcquireItemTask("iron_boots") at Y=34 with healthy explicit dur (125) & 0 wood -> low_wood_abort
        t_boots2 = AcquireItemTask(ctx, cat, "iron_boots", 1)
        bb2 = Blackboard()
        bb2.begin_tick()
        bb2.status = client.get_status()["result"]
        bb2.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [125, 131]}]}
        bb2.inventory_counts = {"stone_pickaxe": 1}
        self.assertEqual(t_boots2.on_tick(bb2), "RUNNING")
        self.assertIsInstance(t_boots2._active_child, ReturnToSurfaceTask)
        self.assertTrue(any(evt.op == "underground_low_wood_abort" for evt in bb2.activity))

        # 3) AcquireItemTask("raw_iron") at Y=34 with 0 pickaxes & 0 wood -> ReturnToSurfaceTask
        t_raw = AcquireItemTask(ctx, cat, "raw_iron", 1)
        bb3 = Blackboard()
        bb3.begin_tick()
        bb3.status = client.get_status()["result"]
        bb3.inventory = {"items": []}
        bb3.inventory_counts = {}
        self.assertEqual(t_raw.on_tick(bb3), "RUNNING")
        self.assertIsInstance(t_raw._active_child, ReturnToSurfaceTask)

        # 4) Escape pickaxe inside ReturnToSurfaceTask does NOT recurse back into ReturnToSurfaceTask
        sim.consume("stone_pickaxe", sim.inventory_counts.get("stone_pickaxe", 0))
        sim.set_block(1, 34, 0, "crafting_table")
        sim.give("oak_planks", 4)
        sim.give("stick", 2)
        sim.give("cobblestone", 3)
        t_escape = AcquireItemTask(ctx, cat, "stone_pickaxe", 1)
        bb4 = Blackboard()
        bb4.begin_tick()
        bb4.status = client.get_status()["result"]
        bb4.inventory = {"items": []}
        bb4.inventory_counts = dict(sim.inventory_counts)
        bb4._active_task_stack = ("return_to_surface",)  # type: ignore[attr-defined]
        res4 = t_escape.on_tick(bb4)
        self.assertEqual(res4, "RUNNING")
        self.assertNotIsInstance(t_escape._active_child, ReturnToSurfaceTask)

        # 5) EnterNetherTask underground at Y=34 without portal frame -> ReturnToSurfaceTask
        t_nether = EnterNetherTask(ctx, cat)
        bb5 = Blackboard()
        bb5.begin_tick()
        bb5.status = client.get_status()["result"]
        bb5.inventory = {"items": [{"name": "stone_pickaxe", "count": 1, "slot": 0, "durability": [40, 131]}]}
        bb5.inventory_counts = {"stone_pickaxe": 1}
        self.assertEqual(t_nether.on_tick(bb5), "RUNNING")
        self.assertIsInstance(t_nether._active_child, ReturnToSurfaceTask)

    def test_persistent_ascent_spine_preserves_full_staircase_and_guides_pickless_return(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 8, -4, 48, 66, 4, "stone")
        sim.give("iron_pickaxe", 4)
        sim.give("oak_log", 16)
        db, client, gw, journal = self._make_env(sim, "AscentSpineBot")
        ctx = PrimitiveContext(gw, journal)
        cat = TaskCatalogue()
        mine = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
        bb = Blackboard()
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.set("last_surface_anchor", (0, 64, 0), writer="test")
        mine._ensure_trail_loaded(bb)

        # Walk down a staircase from Y=64 to Y=16, then tunnel 520 blocks at Y=16 to force spine eviction (>512)
        stair_coords = []
        for idx, y in enumerate(range(64, 15, -1)):
            c = (idx, y, 0)
            stair_coords.append(c)
            sim.fill(idx, y, 0, idx, y + 2, 0, "air")
            mine._record_step_and_protect(idx, y, 0, underground=(y < 58))
        for step in range(len(stair_coords), len(stair_coords) + 520):
            mine._record_step_and_protect(step, 16, 0, underground=True)
        mine._sync_trail_to_bb_and_db(bb)

        # Spine is bounded <= 512 and retains upper staircase Y=64..17 while evicting deep Y=16 branch tips!
        self.assertLessEqual(len(mine._ascent_spine), MineResourceTask.ASCENT_SPINE_MAX)
        spine_ys = {c[1] for c in mine._ascent_spine}
        for y in range(17, 65):
            self.assertIn(y, spine_ys, f"Missing upper staircase level Y={y} from ascent spine")
        self.assertIsNotNone(bb.get("mine_ascent_spine"))
        saved = db.load_checkpoint("mine_trail")
        self.assertIsInstance(saved, dict)
        self.assertTrue(saved["overworld"]["ascent_spine"])

        # Pickless ReturnToSurfaceTask on a fresh Blackboard loads spine from DB and walks up upper staircase!
        sim.pos = (48.5, 16.0, 0.5)
        gw.invalidate_unknown_radius("overworld", (48, 16, 0), radius=4)
        bb_ret = Blackboard()
        bb_ret.begin_tick()
        bb_ret.status = client.get_status()["result"]
        bb_ret.inventory = {"items": []}
        bb_ret.inventory_counts = {}
        surf = ReturnToSurfaceTask(ctx, target_y=62)
        surf._surface_relay_failed = True
        # Ensure we only see the upper staircase via spine (clear visited_air near top!)
        with patch.object(surf, "_follow_open_tread", return_value=None):
            def _fake_step(_bb, *_a, **_kw):
                _bb.writes_this_tick += 1
                return ActionOutcome("PROGRESSED", "navigate")
            with patch.object(surf._nav, "step_to", side_effect=_fake_step) as nav_spy:
                res = surf.on_tick(bb_ret)
        self.assertEqual(res, "RUNNING")
        nav_spy.assert_called_once()
        # Stepped up onto (47, 17, 0) from (48, 16, 0) using merged mine_ascent_spine!
        self.assertEqual(nav_spy.call_args[0][1], (47.5, 17.0, 0.5))

    def test_underground_idle_watchdog_and_l4_unstuck_escape_flag(self) -> None:
        # 1) LoopWatchdogNode triggers bounding_sphere even when active_goal_name == "" underground (fy < 54),
        #    while surface IDLE (fy >= 54) remains exempt.
        wd = LoopWatchdogNode(sphere_window=5, sphere_radius=1.6, escalation_ticks=3)
        bb_surf = Blackboard()
        bb_surf.active_goal_name = ""
        for _ in range(6):
            bb_surf.begin_tick()
            bb_surf.status = {"pos": [0.5, 64.0, 0.5], "dimension": "overworld", "in_water": False}
            wd.update(bb_surf)
        self.assertFalse(bool(bb_surf.get("bounding_sphere_stalled")))
        self.assertFalse(bool(bb_surf.get("unstuck_needed")))

        wd.reset()
        bb_ug = Blackboard()
        bb_ug.active_goal_name = ""
        for tick in range(5):
            bb_ug.begin_tick()
            bb_ug.status = {"pos": [0.5, 34.0 + (0.1 if tick % 2 else 0.0), 0.5], "dimension": "overworld", "in_water": False}
            wd.update(bb_ug)
        self.assertTrue(bool(bb_ug.get("bounding_sphere_stalled")))
        self.assertTrue(bool(bb_ug.get("unstuck_needed")))
        self.assertEqual(bb_ug.get("unstuck_level"), 1)

        # 2) PhysicalUnstuckBranch L4 exhaustion underground without pickaxe rotates bearing and sets escape flag
        sim = VirtualMcApiServer(spawn_pos=(0.5, 30.0, 0.5))
        _db, client, gw, journal = self._make_env(sim, "L4EscapeFlagBot")
        unstuck = PhysicalUnstuckBranch(gw, journal)
        unstuck.navigator.step_toward = lambda *a, **kw: NavOutcome(  # type: ignore[method-assign]
            "BLOCKED", action_taken="move_to_fallback_3d", reason="no_3d_path"
        )
        bb_l4 = Blackboard()
        bb_l4.begin_tick()
        bb_l4.status = client.get_status()["result"]
        bb_l4.inventory = {"items": []}
        bb_l4.inventory_counts = {}
        bb_l4.active_goal_name = "acquire:raw_ironx1"
        bb_l4.set("unstuck_level", 4, writer="test")
        bb_l4.set("unstuck_needed", True, writer="test")
        self.assertEqual(unstuck.update(bb_l4), Status.RUNNING)
        bearing_before = unstuck._l4_bearing_idx
        bb_l4.begin_tick()
        bb_l4.set("unstuck_level", 4, writer="test")
        bb_l4.set("unstuck_needed", True, writer="test")
        unstuck.update(bb_l4)
        self.assertEqual(bb_l4.last_failure_reason, "unstuck_l4_exhausted")
        self.assertEqual(bb_l4.goal_status, "NEEDS_AI")
        self.assertTrue(bool(bb_l4.get("underground_unstuck_escape_needed")))
        self.assertNotEqual(unstuck._l4_bearing_idx, bearing_before)

    def test_multi_shaft_reuse_and_tightened_death_drop_avoidance(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 70.0, 0.5))
        sim.fill(-8, 60, -8, 60, 69, 10, "stone")
        sim.give("iron_pickaxe", 2)
        sim.give("oak_log", 16)
        sim.give("crafting_table", 1)
        sim.give("furnace", 1)
        db, client, gw, journal = self._make_env(sim, "MultiShaftBot")
        ctx = PrimitiveContext(gw, journal)
        cat = TaskCatalogue()

        # Save 3 slots: slot 0 at (20,70,0)->(20,30,0), slot 1 at (80,70,0)->(80,30,0)
        db.save_landmark("overworld", "surface_entry", "latest", (20, 70, 0))
        db.save_landmark("overworld", "mine_shaft", "latest", (20, 30, 0))
        db.save_landmark("overworld", "surface_entry", "surface_entry_0", (20, 70, 0))
        db.save_landmark("overworld", "mine_shaft", "mine_shaft_0", (20, 30, 0))
        db.save_landmark("overworld", "surface_entry", "surface_entry_1", (80, 70, 0))
        db.save_landmark("overworld", "mine_shaft", "mine_shaft_1", (80, 30, 0))

        # 1) Surface death 10m away from slot 0 (>6m) does NOT avoid slot 0!
        db.save_landmark("overworld", "death_drop", "surf_far", (10, 70, 0))
        t1 = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
        bb1 = Blackboard()
        bb1.begin_tick()
        bb1.status = client.get_status()["result"]
        bb1.inventory_counts = dict(sim.inventory_counts)
        with patch.object(t1._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as nav1:
            t1.on_tick(bb1)
        self.assertEqual(nav1.call_args[0][1], (20.5, 70.0, 0.5))

        # 2) Underground death (<54) near slot 0 within <180s avoids slot 0 and falls back to slot 1!
        db.save_landmark("overworld", "death_drop", "ug_recent", (22, 30, 0))
        t2 = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
        bb2 = Blackboard()
        bb2.begin_tick()
        bb2.status = client.get_status()["result"]
        bb2.inventory_counts = dict(sim.inventory_counts)
        with patch.object(t2._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as nav2:
            t2.on_tick(bb2)
        self.assertEqual(nav2.call_args[0][1], (80.5, 70.0, 0.5))
        self.assertTrue(any(evt.op == "avoided_recent_death_at_shaft" for evt in bb2.activity))

        # 3) _push_shaft_slot keeps up to 3 pairs (0..2) plus latest
        t3 = MineResourceTask(ctx, cat, "raw_iron", 1, target_y=16)
        bb3 = Blackboard()
        bb3.begin_tick()
        t3._push_shaft_slot(db, bb3, (300, 70, 0), (300, 20, 0))
        slots = t3._load_shaft_slots(db, "overworld")
        self.assertEqual(len(slots), 3)
        self.assertEqual(slots[0], ((300, 70, 0), (300, 20, 0)))
        self.assertEqual(slots[1], ((20, 70, 0), (20, 30, 0)))
        self.assertEqual(slots[2], ((80, 70, 0), (80, 30, 0)))

    def test_barehand_hard_rock_dig_blocked_locally_unless_escape_opted_in(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-3, 63, -3, 3, 63, 3, "stone")
        sim.set_block(1, 64, 0, "stone")
        sim.set_block(1, 65, 0, "deepslate_iron_ore")
        sim.set_block(0, 64, 1, "obsidian")
        sim.set_block(-1, 64, 0, "dirt")
        _db, client, gw, journal = self._make_env(sim, "NoBarehandRockBot")
        ctx = PrimitiveContext(gw, journal)
        dig = DigCollectPrimitive(ctx)
        bb = Blackboard()
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.inventory = {"items": []}
        bb.inventory_counts = {}

        # Hard rocks blocked locally with 0 HTTP dig writes
        for pos in ((1, 64, 0), (1, 65, 0), (0, 64, 1)):
            out = dig.dig_block(bb, pos, collect=True)
            self.assertEqual(out.status, "FAILED_LOCAL")
            self.assertEqual(out.reason, "no_proper_tool")
            self.assertEqual(bb.last_failure_reason, "dig:no_proper_tool")
        self.assertEqual([w for w in sim.write_calls if w[0] == "dig"], [])

        # Soft block (dirt) still digs normally without pickaxe
        out_dirt = dig.dig_block(bb, (-1, 64, 0), collect=False)
        self.assertEqual(out_dirt.status, "OK")
        self.assertEqual(len([w for w in sim.write_calls if w[0] == "dig"]), 1)

        # allow_barehand_escape=True explicitly permits emergency dig
        out_esc = dig.dig_block(bb, (1, 64, 0), collect=False, allow_barehand_escape=True)
        self.assertEqual(out_esc.status, "OK")
        self.assertEqual(len([w for w in sim.write_calls if w[0] == "dig"]), 2)

    def test_acquire_y54_hillside_hysteresis_retains_return_to_surface(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 52.0, 0.5))
        sim.fill(-4, 50, -4, 4, 81, 4, "stone")
        sim.fill(0, 52, 0, 0, 55, 0, "air")
        sim.give("oak_planks", 1)
        sim.give("stick", 4)
        _db, client, gw, journal = self._make_env(sim, "HillsideHysteresisBot")
        ctx = PrimitiveContext(gw, journal)
        cat = TaskCatalogue()

        bb = Blackboard()
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.inventory = {"items": [{"name": "oak_planks", "count": 1}, {"name": "stick", "count": 4}]}
        bb.inventory_counts = dict(sim.inventory_counts)
        bb.set("last_surface_anchor", (0, 82, 0), writer="test")

        task = AcquireItemTask(ctx, cat, "diamond", 1)
        with patch.object(ReturnToSurfaceTask, "on_tick", return_value=Status.RUNNING):
            st1 = task.on_tick(bb)
        self.assertEqual(st1, Status.RUNNING)
        self.assertIsInstance(task._active_child, ReturnToSurfaceTask)
        self.assertEqual(task._active_child.target_y, 82)

        # Unstuck bumps bot from Y=52 to Y=54 inside the Y=82 hillside: child must stay active.
        sim.pos = (0.5, 54.0, 0.5)
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.inventory = {"items": [{"name": "oak_planks", "count": 1}, {"name": "stick", "count": 4}]}
        bb.inventory_counts = dict(sim.inventory_counts)
        with patch.object(ReturnToSurfaceTask, "on_tick", return_value=Status.RUNNING):
            st2 = task.on_tick(bb)
        self.assertEqual(st2, Status.RUNNING)
        self.assertIsInstance(task._active_child, ReturnToSurfaceTask)
        self.assertEqual(task._active_child.target_y, 82)

        # Fresh AcquireItemTask starting at Y=54 under the hillside roof must escalate immediately.
        fresh = AcquireItemTask(ctx, cat, "diamond", 1)
        with patch.object(ReturnToSurfaceTask, "on_tick", return_value=Status.RUNNING):
            st3 = fresh.on_tick(bb)
        self.assertEqual(st3, Status.RUNNING)
        self.assertIsInstance(fresh._active_child, ReturnToSurfaceTask)
        self.assertEqual(fresh._active_child.target_y, 82)

    def test_return_to_surface_open_or_soft_skips_barehand_stone_dig(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 58.0, 0.5))
        sim.fill(-3, 57, -3, 3, 62, 3, "stone")
        sim.fill(0, 58, 0, 0, 59, 0, "air")
        sim.set_block(0, 58, 1, "dirt")
        sim.set_block(0, 59, 1, "dirt")
        sim.set_block(0, 60, 1, "air")
        sim.set_block(0, 61, 1, "air")
        sim.set_block(0, 62, 1, "air")
        _db, client, gw, journal = self._make_env(sim, "SoftOverStoneBot")
        ctx = PrimitiveContext(gw, journal)

        bb = Blackboard()
        bb.begin_tick()
        bb.status = client.get_status()["result"]
        bb.inventory = {"items": []}
        bb.inventory_counts = {}

        ret = ReturnToSurfaceTask(ctx, target_y=62)
        for _ in range(4):
            bb.begin_tick()
            bb.status = client.get_status()["result"]
            st = ret.on_tick(bb)
            if st == Status.SUCCESS:
                break
        dig_targets = [
            (int(w[1]["x"]), int(w[1]["y"]), int(w[1]["z"]))
            for w in sim.write_calls
            if w[0] == "dig" and isinstance(w[1], dict) and "x" in w[1]
        ]
        self.assertNotIn((1, 58, 0), dig_targets)
        self.assertNotIn((1, 59, 0), dig_targets)
        self.assertEqual(int(bb.get("surface_no_pick_hard_digs", 0) or 0), 0)


if __name__ == "__main__":
    unittest.main()
