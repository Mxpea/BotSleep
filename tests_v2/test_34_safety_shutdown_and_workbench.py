"""Offline tests for P1-3 worker drain before brain.close(), P1-1 water lava guard, and P2 worst-bot bottom-line metrics."""

from __future__ import annotations

import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from scripts import debug_workbench, multi_bot_runner
from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.app import run_v2_session
from v2.bt import BTRuntime, Status
from v2.gateway import MultiHopNavigator, VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.kernel.config import DEFAULTS
from v2.planner.llm_client import OpenAIBrain
from v2.planner.model_worker import SerialModelWorker


class TestSafetyShutdownAndWorkbench(unittest.TestCase):
    def test_run_v2_session_drains_replan_worker_before_brain_close(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 4, 63, 4, "stone")

        events: list[str] = []
        orig_join = SerialModelWorker.join
        orig_close = OpenAIBrain.close

        def tracked_join(self_worker: SerialModelWorker, timeout=5.0) -> None:
            events.append(f"worker_join:{timeout}")
            orig_join(self_worker, timeout=timeout)

        def tracked_close(self_brain: OpenAIBrain) -> None:
            events.append("brain_close")
            orig_close(self_brain)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            cfg = copy.deepcopy(DEFAULTS)
            cfg["mc_api"]["base_url"] = srv.base_url
            cfg["agent"]["name"] = "DrainBot"
            cfg["agent"]["password"] = "pass"
            cfg["agent"]["mode"] = "survival"
            cfg["survival"]["objective"] = "competition"
            cfg["survival"]["world_id"] = "drain_w1"
            cfg["survival"]["state_dir"] = str(Path(td) / "runtime")
            cfg["debug"]["flight_recorder"]["enabled"] = False
            cfg["debug"]["monitor"]["enabled"] = False
            cfg["llm"]["enabled"] = True
            cfg["llm"]["base_url"] = "http://127.0.0.1:9/v1"
            cfg["llm"]["api_key"] = "test-key"
            cfg["llm"]["model"] = "test-model"

            with mock.patch.object(SerialModelWorker, "join", tracked_join), \
                 mock.patch.object(OpenAIBrain, "close", tracked_close), \
                 mock.patch("v2.planner.deps_planner.AsyncLLMReplanNode.update", return_value=mock.DEFAULT):
                rc = run_v2_session(cfg, once=True)

        self.assertEqual(rc, 0)
        self.assertIn("worker_join:8.0", events)
        self.assertIn("brain_close", events)
        self.assertLess(events.index("worker_join:8.0"), events.index("brain_close"))

    def test_unlimited_competition_outlives_both_limits_and_honors_stop(self) -> None:
        sim = VirtualMcApiServer()
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            cfg = copy.deepcopy(DEFAULTS)
            cfg["mc_api"]["base_url"] = srv.base_url
            cfg["agent"].update(name="ContinuousBot", password="pass", mode="survival")
            cfg["survival"].update(state_dir=td, objective="competition", poll_interval_seconds=0)
            cfg["survival"]["competition"].update(max_steps=1, max_seconds=.02)
            cfg["debug"]["monitor"]["enabled"] = False
            cfg["debug"]["flight_recorder"]["enabled"] = False
            remaining = []

            def tick(runtime):
                remaining.append(runtime.bb.get("competition_remaining_seconds"))
                time.sleep(.03)
                return Status.RUNNING

            with mock.patch.object(BTRuntime, "tick_once", tick):
                self.assertEqual(run_v2_session(cfg, unlimited_competition=True,
                                                should_stop=lambda: len(remaining) == 3), 0)
            self.assertEqual(remaining, [None, None, None])

    def test_resume_mounts_unfinished_server_goal_and_stops_between_ticks(self) -> None:
        goal_id = "minecraft:story/iron_tools"
        sim = VirtualMcApiServer()
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            cfg = copy.deepcopy(DEFAULTS)
            cfg["mc_api"]["base_url"] = srv.base_url
            cfg["agent"].update(name="ResumeBot", password="pass", mode="survival")
            cfg["survival"].update(state_dir=td, world_id="w1", objective="competition", poll_interval_seconds=0)
            cfg["debug"]["monitor"]["enabled"] = False
            cfg["debug"]["flight_recorder"]["enabled"] = False
            for already_earned in (False, True):
                with self.subTest(already_earned=already_earned):
                    db = UnifiedWorldDB.for_scope(td, srv.base_url, "ResumeBot", "w1")
                    db.save_checkpoint("competition", {"active_task_id": goal_id})
                    db.close()
                    if already_earned:
                        sim.advancements_state[goal_id] = "completed"
                    mounted = []

                    def observe_tick(rt):
                        goal = rt.goal_mount.goal
                        mounted.append(goal.name if goal else None)
                        return Status.RUNNING

                    with mock.patch.object(BTRuntime, "tick_once", observe_tick):
                        rc = run_v2_session(cfg, resume=True, max_ticks_override=3, should_stop=lambda: bool(mounted))
                    self.assertEqual(rc, 0)
                    self.assertEqual(mounted, [None if already_earned else "acquire:iron_pickaxex1"])

    def test_multihop_water_lateral_dig_skips_lava_above(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 60.0, 0.5))
        sim.fill(-2, 59, -2, 2, 62, 2, "water", {"level": "0"})
        # Soft dirt bank at (1, 60, 0) topped with lava at (1, 61, 0) -> must NOT dig!
        sim.set_block(1, 60, 0, "dirt")
        sim.set_block(1, 61, 0, "lava", {"level": "0"})
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "LavaBankBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "LavaBankBot", "pw")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                nav = MultiHopNavigator(gw, journal)
                st = {"pos": [0.5, 60.0, 0.5], "dimension": "overworld", "in_water": True, "submerged": False, "oxygen": 20}
                nav._try_water_shoreline_recovery("overworld", (0.5, 60.0, 0.5), (4.5, 63.0, 0.5), st, {}, None, stalls=3)
                digs = [pl for ep, pl in sim.write_calls if ep == "dig"]
                self.assertEqual(digs, [])
            finally:
                client.close()
                db.close()

    def test_worst_bot_bottom_line_metrics_and_runner_summary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            run_dir = tmp / "run_p2"
            # bot_1: score=5, 1 adv, 0 deaths
            # bot_2: score=5, 1 adv, 2 deaths (tie-broken worse than bot_1, better than bot_3)
            # bot_3: score=0, 0 adv, 3 deaths -> worst_bot!
            bot_specs = [
                (1, "SleepBot1", "dig:no_proper_tool", False),
                (2, "SleepBot2", "surface_escape:no_pickaxe", True),
                (3, "SleepBot3", "dig:no_proper_tool", True),
            ]
            for idx, pname, fail_reason, block_end in bot_specs:
                bdir = run_dir / f"bot_{idx}"
                bdir.mkdir(parents=True)
                trace_lines = [
                    {"ts_ms": 1700000001000 + idx, "event": "STARTUP", "player": pname, "data": {"username": pname}},
                    {"ts_ms": 1700000002000 + idx, "event": "STATE_TRANSITION", "player": pname, "data": {
                        "tick": 10, "dim": "overworld", "pos": [10.0, 30.0, 10.0], "block": [10, 30, 10],
                        "from": {}, "to": {"branch": "ActiveGoalMount", "task_chain": "Mine(iron)", "goal_status": "RUNNING", "fail": fail_reason},
                        "outcome": "blocked",
                    }},
                ]
                (bdir / "v2_debug_trace_test.jsonl").write_text("\n".join(json.dumps(x) for x in trace_lines) + "\n", encoding="utf-8")
                flight_lines = [
                    {"ts_ms": 1700000001000 + idx, "event": "STARTUP", "data": {"username": pname}},
                    {"ts_ms": 1700000001500 + idx, "event": "COMPETITION_SELECT", "data": {"task_id": "minecraft:story/mine_stone"}},
                    {"ts_ms": 1700000002000 + idx, "event": "TICK_SUMMARY", "data": {
                        "tick": 10, "pos": [10.0, 30.0, 10.0], "dim": "overworld",
                        "branch": "ActiveGoalMount", "goal": "mine:raw_ironx1", "out": "blocked", "fail": fail_reason,
                    }},
                ]
                if block_end:
                    flight_lines.append({
                        "ts_ms": 1700000002500 + idx,
                        "event": "LLM_RESPONSE",
                        "data": {
                            "tool_calls": ["end_competition"],
                            "plan_result": {"ok": False, "error": "competition_time_remaining", "remaining_seconds": 3200.0},
                        },
                    })
                (bdir / "v2_flight_test.jsonl").write_text("\n".join(json.dumps(x) for x in flight_lines) + "\n", encoding="utf-8")

            srv_log = tmp / "server_events.jsonl"
            srv_lines = [
                {"ts_ms": 1700000003000, "event": "ADVANCEMENT", "player": "SleepBot1", "dim": "overworld", "data": {"key": "minecraft:story/mine_stone"}},
                {"ts_ms": 1700000003100, "event": "ADVANCEMENT", "player": "SleepBot2", "dim": "overworld", "data": {"key": "minecraft:story/mine_stone"}},
                {"ts_ms": 1700000004000, "event": "PLAYER_DEATH", "player": "SleepBot2", "dim": "overworld", "data": {"message": "d1"}},
                {"ts_ms": 1700000004100, "event": "PLAYER_DEATH", "player": "SleepBot2", "dim": "overworld", "data": {"message": "d2"}},
                {"ts_ms": 1700000004200, "event": "PLAYER_DEATH", "player": "SleepBot3", "dim": "overworld", "data": {"message": "d3"}},
            ]
            srv_log.write_text("\n".join(json.dumps(x) for x in srv_lines) + "\n", encoding="utf-8")

            json_out = tmp / "wb.json"
            md_out = tmp / "wb.md"
            rc = debug_workbench.main([
                str(run_dir),
                "--server-log", str(srv_log),
                "--md-out", str(md_out),
                "--json-out", str(json_out),
            ])
            self.assertEqual(rc, 0)
            wb_data = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(wb_data["worst_bot"]["bot_id"], "bot_3")
            self.assertEqual(wb_data["min_score"], 0)
            self.assertEqual(wb_data["min_achievements"], 0)
            self.assertEqual(wb_data["tool_break_locks"], 3)
            self.assertEqual(wb_data["early_end_blocked"], 2)

            md_txt = md_out.read_text(encoding="utf-8")
            self.assertIn("worst_bot", md_txt)
            self.assertIn("min_score", md_txt)
            self.assertIn("min_achievements", md_txt)
            self.assertIn("tool_break_locks", md_txt)
            self.assertIn("early_end_blocked", md_txt)

            # Tie-breaking check: same score=5 and adv_count=1 -> more deaths is worst_bot!
            (run_dir / "bot_3").rename(tmp / "bot_3_backup")
            summary = multi_bot_runner.summarize_run_bottom_line(run_dir, server_log_path=srv_log, write_files=True)
            self.assertEqual(summary["worst_bot"]["bot_id"], "bot_2")
            self.assertEqual(summary["min_score"], 5)
            self.assertEqual(summary["min_achievements"], 1)
            self.assertEqual(summary["tool_break_locks"], 2)
            self.assertEqual(summary["early_end_blocked"], 1)
            self.assertTrue((run_dir / "summary.json").is_file())
            self.assertTrue((run_dir / "summary.md").is_file())

            # Stdout check when --md-out omitted
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                debug_workbench.main([str(run_dir), "--server-log", str(srv_log)])
            out_s = buf.getvalue()
            self.assertIn("worst_bot", out_s)
            self.assertIn("tool_break_locks", out_s)


if __name__ == "__main__":
    unittest.main()
