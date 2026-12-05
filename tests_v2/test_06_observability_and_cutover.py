"""Phase 6 tests: v2 observability, monitor HTTP snapshot, chat debugger, main.py & shims cutover."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import requests
import yaml

import bot_sleep
import client as root_client
import main as root_main
from tests_v2.sim.scenarios import scenario_full_nether_speedrun
from tests_v2.sim.virtual_mc_api import VirtualMcHttpServer
from v2.bt import Blackboard
from v2.kernel import MinecraftAgentClient
from v2.observability import ChatDebugger, FlightRecorder, MonitorServer, read_flight_events


class TestObservabilityAndCutover(unittest.TestCase):
    def test_root_shims_forward_cleanly_to_v2(self) -> None:
        self.assertIs(bot_sleep.main, root_main.main)
        self.assertIs(root_client.MinecraftAgentClient, MinecraftAgentClient)

    def test_main_check_config_with_example_yaml(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        rc = root_main.main(["--config", str(repo_root / "config.example.yaml"), "--check-config"])
        self.assertEqual(rc, 0)

    def test_flight_recorder_redacts_secrets_and_tailer_reads_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fr = FlightRecorder(td, enabled=True, secrets=("super-secret-pass", "sk-token-999"))
            fr.record("INFO", "test", "AUTH", {"msg": "login with super-secret-pass and sk-token-999"})
            self.assertIsNotNone(fr.log_path)
            events = read_flight_events(fr.log_path)
            self.assertEqual(len(events), 1)
            msg = events[0]["data"]["msg"]
            self.assertNotIn("super-secret-pass", msg)
            self.assertNotIn("sk-token-999", msg)
            self.assertIn("[REDACTED]", msg)

    def test_monitor_server_exposes_readonly_snapshot(self) -> None:
        mon = MonitorServer(host="127.0.0.1", port=0).start()
        try:
            mon.update_snapshot(
                bt={"active_branch": "ActiveGoalMount", "active_goal": "enter_nether"},
                gateway={"cache_hit_ratio": 0.875, "cache_hits": 70, "cache_misses": 10},
                llm={"confirmed_model": "qwen3.6-35b-a3b", "prompt_tokens": 2000, "completion_tokens": 100, "ratio": 20.0},
            )
            r = requests.get(f"{mon.address}/api/snapshot", timeout=5)
            self.assertEqual(r.status_code, 200)
            snap = r.json()
            self.assertEqual(snap["engine"], "v2")
            self.assertEqual(snap["bt"]["active_branch"], "ActiveGoalMount")
            self.assertEqual(snap["gateway"]["cache_hit_ratio"], 0.875)
            self.assertEqual(snap["llm"]["ratio"], 20.0)
        finally:
            mon.stop()

    def test_chat_debugger_handles_allowlisted_stop_and_resume(self) -> None:
        bb = Blackboard()
        bb.recent_events = [
            {"type": "chat", "username": "Stranger", "message": "#stop"},
            {"type": "chat", "username": "Admin", "message": "#stop"},
        ]
        dbg = ChatDebugger(allowed_usernames=["Admin"])
        handled = dbg.process_events(bb)
        self.assertEqual(handled, ["stop"])
        self.assertTrue(bb.paused)

        bb.recent_events = [{"type": "chat", "username": "Admin", "message": "#resume"}]
        handled2 = dbg.process_events(bb)
        self.assertEqual(handled2, ["resume"])
        self.assertFalse(bb.paused)

    def test_main_end_to_end_survival_once_against_virtual_http_server(self) -> None:
        sim = scenario_full_nether_speedrun()
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            cfg_path = Path(td) / "test_cfg.yaml"
            cfg_path.write_text(
                yaml.safe_dump({
                    "mc_api": {"base_url": srv.base_url, "timeout_seconds": 5, "login_timeout_seconds": 5},
                    "agent": {"name": "CutoverBot", "password": "pass", "mode": "survival"},
                    "survival": {"objective": "daily", "state_dir": str(Path(td) / "state"), "poll_interval_seconds": 0.05},
                    "debug": {"flight_recorder": {"enabled": True, "output_dir": str(Path(td) / "logs")}},
                }),
                encoding="utf-8",
            )
            rc = root_main.main(["--config", str(cfg_path), "--max-steps", "5"])
            self.assertEqual(rc, 0)
            # Bot actually progressed in survival (mined oak_log / crafted planks!)
            self.assertGreater(len(sim.write_calls), 0)

    def test_monitor_remote_control_queue_auth_and_telemetry_cli(self) -> None:
        from scripts import telemetry_ctl

        mon = MonitorServer(host="127.0.0.1", port=0, control_token="sec-tok").start()
        try:
            r_unauth = requests.post(f"{mon.address}/api/control", json={"op": "pause"}, timeout=5)
            self.assertEqual(r_unauth.status_code, 403)

            rc = telemetry_ctl.main([
                "--url", mon.address,
                "--token", "sec-tok",
                "recommend", "minecraft:story/form_obsidian",
                "--note", "stay underground",
                "--forbid-surface",
            ])
            self.assertEqual(rc, 0)
            cmds = mon.drain_commands()
            self.assertEqual(len(cmds), 1)
            self.assertEqual(cmds[0]["op"], "recommend")
            self.assertEqual(cmds[0]["item"], "minecraft:story/form_obsidian")
            self.assertTrue(cmds[0]["forbid_surface_return"])

            mon.record_command_result(cmds[0]["cmd_id"], {"ok": True, "op": "recommend"})
            r_cand = requests.get(f"{mon.address}/api/candidates", timeout=5)
            self.assertEqual(r_cand.status_code, 200)
            snap = mon.snapshot()
            self.assertEqual(snap["control"]["last_results"][0]["cmd_id"], cmds[0]["cmd_id"])
        finally:
            mon.stop()

    def test_operator_steering_pins_candidate_injects_prompt_and_forces_goal(self) -> None:
        from contextlib import ExitStack
        from v2.gateway import VirtualWorldGateway
        from v2.kernel import PendingTransactionJournal, UnifiedWorldDB
        from v2.planner.deps_planner import ActiveGoalMount, DepsPlanner
        from v2.planner.horizon_selector import HorizonSelector
        from v2.planner.intent_compiler import IntentCompiler
        from v2.planner.steering import apply_control_command, get_steering
        from v2.primitives.base import PrimitiveContext
        from v2.tasks import TaskCatalogue
        from v2.tasks.competition.manager import CompetitionManager
        from v2.tasks.mining import MineResourceTask

        sim = scenario_full_nether_speedrun()
        sim.give("diamond_pickaxe", 1)
        sim.give("bucket", 1)
        with ExitStack() as stack:
            srv = stack.enter_context(VirtualMcHttpServer(sim))
            td = stack.enter_context(tempfile.TemporaryDirectory())
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "SteerBot", "w_steer")
            client = MinecraftAgentClient(srv.base_url, "SteerBot", "pw")
            stack.callback(db.close)
            stack.callback(client.close)
            client.login(max_wait_seconds=5.0)
            gw = VirtualWorldGateway(client, db=db)
            journal = PendingTransactionJournal(db)
            ctx = PrimitiveContext(gw, journal)
            cat = TaskCatalogue()
            mgr = CompetitionManager(cat)
            mgr.deferred_until["minecraft:story/form_obsidian"] = 9e12
            comp = IntentCompiler(ctx, cat, objective="competition", competition=mgr)
            horizon = HorizonSelector(cat, objective="competition", competition=mgr)
            planner = DepsPlanner(None, comp, horizon)
            mount = ActiveGoalMount()

            bb = Blackboard()
            bb.begin_tick()
            bb.status = client.get_status()["result"]
            bb.inventory_counts = dict(sim.inventory_counts)

            # 1) Recommend form_obsidian + ban sniper_duel + forbid_surface_return + note
            res_ban = apply_control_command(
                {"op": "ban_goals", "goals": ["minecraft:adventure/sniper_duel"]},
                bb=bb, db=db, compiler=comp, comp_mgr=mgr, goal_mount=mount,
            )
            self.assertTrue(res_ban["ok"])
            res_rec = apply_control_command(
                {
                    "op": "recommend",
                    "goal": "select_task",
                    "item": "minecraft:story/form_obsidian",
                    "note": "stay underground",
                    "forbid_surface_return": True,
                },
                bb=bb, db=db, compiler=comp, comp_mgr=mgr, goal_mount=mount,
            )
            self.assertTrue(res_rec["ok"])
            self.assertTrue(bb.get("forbid_surface_return"))
            self.assertNotIn("minecraft:story/form_obsidian", mgr.deferred_until)

            top = horizon.select_top(bb, limit=5)
            self.assertEqual(top[0].item, "minecraft:story/form_obsidian")
            self.assertEqual(top[0].priority_tag, "OPERATOR_PIN")
            self.assertNotIn("minecraft:adventure/sniper_duel", [c.item for c in top])

            msgs, _ = planner.build_request_payload(bb)
            user_prompt = msgs[-1]["content"]
            self.assertIn("OPERATOR_STEERING:", user_prompt)
            self.assertIn("minecraft:story/form_obsidian", user_prompt)
            self.assertIn("forbid_surface_return=true", user_prompt)

            # Reloading from SQLite checkpoint preserves steering
            self.assertIsNotNone(db.load_checkpoint("operator_steering"))

            # 2) Force imperative mine(diamond, target_y=-53) even in competition mode
            res_force = apply_control_command(
                {"op": "recommend", "goal": "mine", "item": "diamond", "count": 15, "target_y": -53, "mode": "force"},
                bb=bb, db=db, compiler=comp, comp_mgr=mgr, goal_mount=mount,
            )
            self.assertTrue(res_force["ok"])
            self.assertIsInstance(mount.goal, MineResourceTask)
            self.assertEqual(mount.goal.target_y, -53)

            # 3) Clear steering removes pin & resets forbid_surface_return
            apply_control_command({"op": "clear_steering"}, bb=bb, db=db)
            self.assertFalse(bb.get("forbid_surface_return"))
            self.assertIsNone(get_steering(bb)["pinned"])


if __name__ == "__main__":
    unittest.main()
