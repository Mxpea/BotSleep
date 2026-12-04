"""Regression tests for Round-1 live fixes: burrow proximity guard, Nether/obsidian gates, watchdog & occluded face."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Blackboard
from v2.bt.watchdog import LoopWatchdogNode
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.intent_compiler import IntentCompiler
from v2.primitives.base import PrimitiveContext
from v2.tasks import tunnel_heading
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition.manager import CompetitionManager
from v2.tasks.mining import MineResourceTask


class TestRound1SafetyNetherAndMining(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        tmp = self._stack.enter_context(TemporaryDirectory())
        self.sim = VirtualMcApiServer()
        self.srv = self._stack.enter_context(VirtualMcHttpServer(self.sim))
        self.db = UnifiedWorldDB.for_scope(tmp, self.srv.base_url, "R1FixBot", "w_45")
        self.client = MinecraftAgentClient(self.srv.base_url, "R1FixBot", "pw")
        self.client.login(max_wait_seconds=5.0)
        self.journal = PendingTransactionJournal(self.db)
        self.gw = VirtualWorldGateway(self.client, db=self.db)
        self.ctx = PrimitiveContext(self.gw, self.journal)
        self.cat = TaskCatalogue()
        self.bb = Blackboard()

    def tearDown(self) -> None:
        self.db.close()
        self.client.close()
        self._stack.close()

    def observe(self) -> None:
        self.bb.begin_tick()
        self.bb.status = self.client.get_status()["result"]
        self.bb.inventory = self.client.get_inventory()
        self.bb.inventory_counts = dict(self.sim.inventory_counts)
        self.bb.entities = list(self.sim.entities)
        self.bb.recent_events = []
        self.gw.ingest_status_stance(self.bb.status)

    def test_can_safe_burrow_refuses_point_blank_mob_even_with_cobblestone(self) -> None:
        self.sim.pos = [0.5, 64.0, 0.5]
        self.sim.fill(-4, 60, -4, 4, 63, 4, "dirt")
        self.sim.give("cobblestone", 16)
        rt = BTRuntime(self.gw, self.journal, enable_auto_sleep=False)
        rt.observe.update(rt.bb)
        rt.hard_safety._last_all_near = [(2.5, {"id": 1, "name": "zombie", "pos": [3.0, 64.0, 0.5]})]
        self.assertFalse(rt.hard_safety._can_safe_burrow(rt.bb))
        rt.hard_safety._last_all_near = [(5.0, {"id": 2, "name": "zombie", "pos": [5.5, 64.0, 0.5]})]
        self.assertTrue(rt.hard_safety._can_safe_burrow(rt.bb))

    def test_select_task_rejects_nether_in_overworld_and_obsidian_without_diamond_pick(self) -> None:
        mgr = CompetitionManager(self.cat)
        comp = IntentCompiler(self.ctx, self.cat, objective="competition", competition=mgr)
        self.observe()

        _, res_anchor = comp.compile_tool_call("select_task", {"task_id": "minecraft:nether/charge_respawn_anchor"}, self.bb)
        self.assertFalse(res_anchor["ok"])
        self.assertEqual(res_anchor["error"], "requires_nether_dimension")
        self.assertIsNone(mgr.active_task_id)

        self.sim.give("iron_pickaxe", 1)
        self.observe()
        _, res_obs = comp.compile_tool_call("select_task", {"task_id": "minecraft:story/form_obsidian"}, self.bb)
        self.assertFalse(res_obs["ok"])
        self.assertEqual(res_obs["error"], "requires_diamond_pickaxe")

        self.sim.give("diamond_pickaxe", 1)
        self.observe()
        task_obs, res_obs_ok = comp.compile_tool_call("select_task", {"task_id": "minecraft:story/form_obsidian"}, self.bb)
        self.assertTrue(res_obs_ok["ok"])
        self.assertIsNotNone(task_obs)

    def test_watchdog_ignores_single_write_followed_by_five_scans_and_water_swim(self) -> None:
        wd = LoopWatchdogNode(max_repeats=6)
        bb = Blackboard()
        bb.active_goal_name = "enter_nether"
        bb.status = {"dimension": "overworld", "pos": [0.5, 16.0, 0.5]}

        bb.begin_tick()
        bb.writes_this_tick = 1
        bb.last_action_outcome = "window/act:ok@(0, 16, 0)"
        wd.update(bb)
        self.assertFalse(bb.get("watchdog_stalled"))

        for _ in range(5):
            bb.begin_tick()
            bb.writes_this_tick = 0
            bb.last_action_outcome = "window/act:ok@(0, 16, 0)"
            wd.update(bb)
            self.assertFalse(bb.get("watchdog_stalled"))

        # Water control swimming in the same block is policed by Bounding-Sphere, not max_repeats=6
        wd.reset()
        bb.status = {"dimension": "overworld", "pos": [0.5, 62.0, 0.5], "in_water": True}
        for _ in range(7):
            bb.begin_tick()
            bb.writes_this_tick = 1
            bb.last_action_outcome = "nav:progressed:control"
            wd.update(bb)
            self.assertFalse(bb.get("watchdog_stalled"))

    def test_occluded_buried_neighbor_allows_review_and_surface_miner_unlocks_four_dirs(self) -> None:
        self.sim.pos = [0.5, 16.0, 0.5]
        self.sim.fill(-4, 12, -4, 4, 21, 4, "stone")
        self.sim.fill(0, 16, 0, 0, 17, 0, "air")
        self.sim.fill(1, 16, 0, 1, 17, 0, "bedrock")
        self.sim.set_block(2, 16, 0, "occluded")
        self.sim.set_block(2, 17, 0, "occluded")
        self.observe()
        tunnel_heading.note_step(self.bb, self.gw, 0, 0, 0, 0)
        self.assertEqual(tunnel_heading.face_blocker(self.bb, self.gw, (0, 16, 0), 0, 0), "bedrock")

        # Surface descent: saved east heading blocked by water must still try other 3 cardinal dirs
        self.sim.pos = [0.5, 64.0, 0.5]
        self.sim.fill(-4, 60, -4, 4, 63, 4, "stone")
        self.sim.fill(-4, 64, -4, 4, 70, 4, "air")
        self.sim.set_block(1, 63, 0, "water", {"level": "0"})
        self.sim.give("stone_pickaxe", 1)
        self.observe()
        miner = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=16)
        miner._primary_dir_idx = 0
        res = miner._advance_tunnel_step(self.bb, 0, 64, 0, set(), False, descending=True, avoid_caves=False)
        self.assertIsNotNone(res)


if __name__ == "__main__":
    unittest.main()
