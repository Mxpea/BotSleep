"""Regression tests for Round-2 live fixes: obsidian scheduler gate, unstuck cooldown, watchdog move_to/window, burrow step, portal water pit & place:occupied retry."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import time
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Blackboard
from v2.bt.kernel import Status
from v2.bt.watchdog import LoopWatchdogNode
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.competition_scheduler import CompetitionScheduler
from v2.planner.deps_planner import ActiveGoalMount, AsyncLLMReplanNode, DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.planner.llm_client import LLMResponse, LLMToolCall
from v2.primitives.base import PrimitiveContext
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition.manager import CompetitionManager
from v2.tasks.nether_portal import EnterNetherTask


class _NoopBrain:
    def chat(self, messages, tools=None):  # pragma: no cover - never invoked in unit test
        raise AssertionError("Should not invoke LLM while in cooldown")


class TestRound2LiveFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        tmp = self._stack.enter_context(TemporaryDirectory())
        self.sim = VirtualMcApiServer()
        self.srv = self._stack.enter_context(VirtualMcHttpServer(self.sim))
        self.db = UnifiedWorldDB.for_scope(tmp, self.srv.base_url, "R2FixBot", "w_46")
        self.client = MinecraftAgentClient(self.srv.base_url, "R2FixBot", "pw")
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

    def test_scheduler_skips_form_obsidian_without_diamond_pick_and_fallback_recovers(self) -> None:
        mgr = CompetitionManager(self.cat)
        comp = IntentCompiler(self.ctx, self.cat, objective="competition", competition=mgr)
        self.sim.give("iron_pickaxe", 1)
        self.observe()

        cands = CompetitionScheduler(self.cat, mgr).select_top(self.bb, limit=40)
        self.assertNotIn("minecraft:story/form_obsidian", [c.item for c in cands])

        # LLM still calling form_obsidian should trigger idle fallback and mount a valid task
        planner = DepsPlanner(None, comp, HorizonSelector(self.cat, objective="competition", competition=mgr))
        bad_resp = LLMResponse(
            requested_model="test-model",
            confirmed_model="test-model",
            content="",
            tool_calls=[LLMToolCall(id="c1", name="select_task", arguments={"task_id": "minecraft:story/form_obsidian"})],
        )
        task, res, _ = planner.apply_llm_response(bad_resp, self.bb)
        self.assertIsNotNone(task)
        self.assertTrue(res.get("ok"))
        self.assertNotEqual(res.get("active_task_id"), "minecraft:story/form_obsidian")

    def test_stale_unstuck_l4_exhausted_does_not_wipe_cooldown_forever(self) -> None:
        mgr = CompetitionManager(self.cat)
        comp = IntentCompiler(self.ctx, self.cat, objective="competition", competition=mgr)
        planner = DepsPlanner(_NoopBrain(), comp, HorizonSelector(self.cat, objective="competition", competition=mgr))
        node = AsyncLLMReplanNode(planner, ActiveGoalMount())
        self.observe()

        self.bb.goal_status = "IDLE"
        self.bb.last_failure_reason = "unstuck_l4_exhausted"
        self.bb.set("force_replan_break_cooldown", True, writer="test")
        node._last_replan_pos = self.bb.pos
        node._last_replan_inv = node._inventory_signature(self.bb)
        node._same_pos_cooldown_until = time.monotonic() + 20.0
        node._submit_cooldown_until = time.monotonic() + 20.0

        # First tick consumes one-shot break flag; subsequent tick with active cooldown stays in cooldown!
        node._same_pos_cooldown_until = time.monotonic() + 20.0
        node._submit_cooldown_until = time.monotonic() + 20.0
        self.bb.set("force_replan_break_cooldown", False, writer="test")
        status = node.update(self.bb)
        self.assertEqual(status, Status.RUNNING)
        self.assertEqual(self.bb.last_action_outcome, "llm_same_pos_cooldown")

    def test_watchdog_quantizes_nav_progressed_and_relaxes_window_ops(self) -> None:
        wd = LoopWatchdogNode(max_repeats=6)
        bb = Blackboard()
        bb.active_goal_name = "enter_nether"

        # 0.30m steps inside same block must NOT trigger nav:progressed:move_to false stall
        for i in range(7):
            bb.begin_tick()
            bb.status = {"dimension": "overworld", "pos": [0.1 + i * 0.3, 62.0, 0.5]}
            bb.writes_this_tick = 1
            bb.last_action_outcome = "nav:progressed:move_to"
            wd.update(bb)
            self.assertFalse(bb.get("watchdog_stalled"))

        # 7 window/act writes (e.g. smelting batch) must NOT trip at 6
        wd.reset()
        bb.status = {"dimension": "overworld", "pos": [0.5, 16.0, 0.5]}
        for _ in range(7):
            bb.begin_tick()
            bb.writes_this_tick = 1
            bb.last_action_outcome = "window/act:ok@(0, 16, 0)"
            wd.update(bb)
            self.assertFalse(bb.get("watchdog_stalled"))

    def test_find_adjacent_burrow_step_leaves_shallow_dirt_over_stone(self) -> None:
        self.sim.pos = [0.5, 64.0, 0.5]
        self.sim.fill(-3, 60, -3, 3, 61, 3, "stone")
        self.sim.fill(-3, 62, -3, 3, 63, 3, "dirt")
        # Standing column has stone at y=62 (1-dirt-over-stone), neighbor (1,64,0) has 2 dirt layers (y=63,62)
        self.sim.set_block(0, 62, 0, "stone")
        self.sim.fill(-3, 64, -3, 3, 67, 3, "air")
        rt = BTRuntime(self.gw, self.journal, enable_auto_sleep=False)
        rt.observe.update(rt.bb)
        step = rt.hard_safety._find_adjacent_burrow_step(rt.bb)
        self.assertIsNotNone(step)
        self.assertNotEqual((step[0], step[2]), (0, 0))

    def test_portal_water_pit_clears_headspace_and_place_occupied_retries(self) -> None:
        anchor = (10, 12, 10)
        self.sim.pos = [10.5, 11.0, 12.5]
        self.sim.fill(5, 7, 5, 16, 16, 16, "stone")
        # Pit candidate at (10, 10, 14) with solid floor at y=9 and 4 stone sides, solid stone overhead at y=11
        self.sim.set_block(10, 10, 14, "air")
        self.observe()
        task = EnterNetherTask(self.ctx, self.cat)
        mode, spot = task._find_or_prepare_water_pit(self.bb, anchor)
        self.assertEqual(mode, "DIG")
        self.assertEqual(spot, (10, 11, 14))

        # place:occupied transient retry returns RUNNING instead of immediate FAILED_LOCAL
        self.sim.give("cobblestone", 8)
        self.sim.set_block(10, 11, 13, "cobblestone")
        # Make cell non-air / fail occupied by placing non-solid snow_layer or using fail_once mock:
        orig_place = self.client.place_block
        def _occ_once(*args, **kwargs):
            return {"ok": False, "error": "place_failed", "reason": "occupied"}
        self.client.place_block = _occ_once  # type: ignore[assignment]
        try:
            self.sim.set_block(10, 11, 11, "air")
            self.sim.set_block(10, 10, 11, "stone")
            self.observe()
            res = task._place_cobble_safe(self.bb, anchor, (10, 11, 11))
            self.assertEqual(res, "RUNNING")
        finally:
            self.client.place_block = orig_place  # type: ignore[assignment]


if __name__ == "__main__":
    unittest.main()
