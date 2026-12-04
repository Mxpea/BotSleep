"""Run N isolated BotSleep agents against a single mc-agent-api >= 1.3.13 endpoint.

mc-agent-api 1.3.13+ isolates each logged-in bot inside its own Node worker
process (roughly 220 MB per bot), removing the need for a row of separate
API ports (18901..18909). One shared API base_url serves all bots while
BotSleep keeps per-bot state_dir, world_id, session_file, logs, and optional
read-only monitor ports strictly isolated.
"""

import argparse
import copy
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.analyze_heatmap import load_run_heatmaps
from scripts.debug_workbench import (
    DEFAULT_MC_PLUGINS_RUNS,
    classify_anomalies,
    detect_pacing_episodes,
    load_client_traces,
    load_server_events,
    render_workbench_markdown,
    summarize_competition_scores,
)
from scripts.workbench_console import InteractiveWorkbench
from v2.kernel.client import MinecraftAgentClient

try:
    from mcrcon import MCRcon as _MCRcon
except ImportError:
    _MCRcon = None  # type: ignore[assignment]


class RconManager:
    """Thin RCON command wrapper for multi-bot arena staging."""

    def __init__(self, host: str = "127.0.0.1", port: int = 25575, password: str = "") -> None:
        self.host = str(host)
        self.port = int(port)
        self.password = str(password)

    def command(self, cmd: str) -> str:
        if _MCRcon is None:
            raise RuntimeError("mcrcon package is not installed")
        with _MCRcon(self.host, self.password, port=self.port) as rcon:
            return str(rcon.command(cmd))

    def execute(self, cmd: str) -> str:
        return self.command(cmd)

    def disconnect(self) -> None:
        return None

DEFAULT_SPREAD_GRID: Tuple[Tuple[int, int], ...] = (
    (0, 0),
    (2000, 0),
    (-2000, 0),
    (0, 2000),
    (0, -2000),
    (4000, 0),
    (2000, -2000),
    (-2000, 2000),
    (-2000, -2000),
)


def compute_min_horizontal_distance(positions: Mapping[str, Sequence[float]]) -> float:
    """Return minimum pairwise horizontal distance among logged bot coordinates."""
    names = list(positions)
    if len(names) < 2:
        return math.inf
    return min(
        math.hypot(float(positions[names[i]][0]) - float(positions[names[j]][0]),
                   float(positions[names[i]][2]) - float(positions[names[j]][2]))
        for i in range(len(names))
        for j in range(i + 1, len(names))
    )


def build_spread_grid(count: int, step: int = 2000) -> List[Tuple[int, int]]:
    """Return at least `count` horizontal anchors spaced across distinct map regions."""
    if count <= 0:
        raise ValueError("count must be positive")
    if step == 2000 and count <= len(DEFAULT_SPREAD_GRID):
        return list(DEFAULT_SPREAD_GRID[:count])
    anchors: List[Tuple[int, int]] = []
    ring = 0
    while len(anchors) < count:
        if ring == 0:
            anchors.append((0, 0))
        else:
            for dx in range(-ring, ring + 1):
                for dz in range(-ring, ring + 1):
                    if max(abs(dx), abs(dz)) == ring:
                        anchors.append((dx * step, dz * step))
                        if len(anchors) >= count:
                            return anchors
        ring += 1
    return anchors


def build_bot_config(
    base_cfg: Mapping[str, Any],
    *,
    index: int,
    run_id: str,
    api_base_url: str,
    runtime_root: Path,
    log_root: Path,
    bot_prefix: str = "SleepBot",
    monitor_base_port: int = 18930,
    max_runtime_seconds: Optional[int] = None,
    max_steps: Optional[int] = None,
) -> Tuple[Dict[str, Any], Path, Path]:
    """Build an isolated per-bot YAML payload sharing one single mc-agent-api URL."""
    if index < 1:
        raise ValueError("index must be >= 1")
    cfg = copy.deepcopy(dict(base_cfg))
    bot_name = f"{bot_prefix}{index}"
    state_dir = runtime_root / run_id / f"bot_{index}"
    log_dir = log_root / run_id / f"bot_{index}"
    sess_path = state_dir / f"session_{bot_name}.json"

    agent = cfg.setdefault("agent", {})
    agent["name"] = bot_name

    mc_api = cfg.setdefault("mc_api", {})
    mc_api["base_url"] = api_base_url.rstrip("/")
    mc_api["session_file"] = str(sess_path)

    survival = cfg.setdefault("survival", {})
    survival["state_dir"] = str(state_dir)
    survival["world_id"] = f"{run_id}_bot_{index}"
    comp = survival.setdefault("competition", {})
    if max_runtime_seconds is not None:
        survival["max_runtime_seconds"] = int(max_runtime_seconds)
        comp["max_seconds"] = int(max_runtime_seconds)
    if max_steps is not None:
        survival["max_steps"] = min(10000, int(max_steps))
        comp["max_steps"] = int(max_steps)

    debug = cfg.setdefault("debug", {})
    recorder = debug.setdefault("flight_recorder", {})
    recorder["output_dir"] = str(log_dir)
    monitor = debug.setdefault("monitor", {})
    monitor["port"] = int(monitor_base_port) + index
    monitor["console"] = False

    return cfg, state_dir, log_dir


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Launch multiple BotSleep processes sharing one mc-agent-api port")
    parser.add_argument("--config", default=str(ROOT / "config.yaml"), help="Template YAML config file")
    parser.add_argument("--count", type=int, default=9, help="Number of bots to spawn (default: 9)")
    parser.add_argument("--run-id", default=time.strftime("multi_%Y%m%d_%H%M%S"), help="Run identifier for state/logs")
    parser.add_argument("--api-url", default="http://127.0.0.1:18900/api/v1", help="Single shared mc-agent-api base URL")
    parser.add_argument("--bot-prefix", default="SleepBot", help="Username prefix (default: SleepBot)")
    parser.add_argument("--start-api", action="store_true", help="Also spawn and manage one mc-agent-api server process")
    parser.add_argument("--api-dir", default=str(ROOT.parent / "mc-agent-api"), help="Path to mc-agent-api directory")
    parser.add_argument("--api-config", default=None, help="Optional config JSON path for --start-api")
    parser.add_argument("--spread", action="store_true", help="Spread bots via RCON and clear inventory before launch")
    parser.add_argument("--min-dist", type=float, default=1500.0, help="Minimum horizontal spread distance check (blocks)")
    parser.add_argument("--login-delay", type=float, default=1.0, help="Delay between bot logins in seconds")
    parser.add_argument("--launch-delay", type=float, default=2.0, help="Delay between launching bot subprocesses")
    parser.add_argument("--max-runtime-seconds", type=int, default=None, help="Override survival.max_runtime_seconds")
    parser.add_argument("--max-steps", type=int, default=None, help="Override survival.max_steps")
    parser.add_argument("--keep-connected", action="store_true", help="Pass --keep-connected to each bot worker")
    parser.add_argument("--server-log", default="", help="Optional BotSleepDebug server_events.jsonl for post-run summary")
    parser.add_argument("--mc-log", default="", help="Optional Leaves mc_server.log path for live workbench tailing")
    parser.add_argument("--interactive", dest="interactive", action="store_true", default=None, help="Enable interactive workbench console and mixed live log")
    parser.add_argument("--no-interactive", dest="interactive", action="store_false", help="Disable interactive workbench stdin reader")
    parser.add_argument("--dry-run", action="store_true", help="Generate per-bot configs without connecting or running")
    return parser.parse_args(argv)


def summarize_run_bottom_line(
    run_log_dir: Path,
    *,
    server_log_path: Optional[Path] = None,
    write_files: bool = True,
) -> Dict[str, Any]:
    """Compute post-run fleet bottom-line metrics and optionally write summary.json / summary.md."""
    run_log_dir = Path(run_log_dir)
    srv_path = server_log_path
    if srv_path is None:
        auto_srv = DEFAULT_MC_PLUGINS_RUNS / run_log_dir.name / "server_events.jsonl"
        if auto_srv.is_file():
            srv_path = auto_srv

    heatmap = load_run_heatmaps(run_log_dir)
    client = load_client_traces(run_log_dir)
    server = load_server_events(srv_path)
    comp = summarize_competition_scores(heatmap, client, server)
    pacing = detect_pacing_episodes(server, client)
    anomalies = classify_anomalies(heatmap, client, server, pacing=pacing)

    summary: Dict[str, Any] = {
        "run_id": run_log_dir.name,
        "bot_count": len(comp["rows"]),
        "total_ticks": heatmap["total_ticks"],
        "stuck_pct": heatmap["stuck_pct"],
        "worst_bot": comp["worst_bot"],
        "min_score": comp["min_score"],
        "min_achievements": comp["min_achievements"],
        "mean_score": comp["mean_score"],
        "max_score": comp["max_score"],
        "tool_break_locks": comp["tool_break_locks"],
        "early_end_blocked": comp["early_end_blocked"],
        "bots": comp["rows"],
        "competition": comp,
    }
    if write_files:
        (run_log_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        md = render_workbench_markdown(heatmap, client, server, anomalies, pacing=pacing)
        (run_log_dir / "summary.md").write_text(md, encoding="utf-8")
    return summary


_SAFE_SPAWN_GROUND = frozenset({"grass_block", "dirt", "coarse_dirt", "podzol", "stone", "sand", "gravel"})
_SPAWN_TREE_LOGS = ["oak_log", "birch_log", "spruce_log", "dark_oak_log", "acacia_log", "cherry_log", "pale_oak_log"]


def _locate_biome_xz(rcon: RconManager, cx: int, cz: int, biome: str) -> Optional[Tuple[int, int]]:
    import re
    try:
        resp = rcon.command(f"execute positioned {cx} 80 {cz} run locate biome {biome}")
    except Exception:
        return None
    m = re.search(r"\[\s*(-?\d+)\s*,\s*[^,\]]+\s*,\s*(-?\d+)\s*\]", str(resp or ""))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _verify_safe_spawn_spot(client: MinecraftAgentClient, status: Mapping[str, Any], *, require_trees: bool = True) -> bool:
    pos = status.get("pos")
    if not isinstance(pos, (list, tuple)) or len(pos) < 3:
        return False
    if status.get("in_water") or status.get("in_lava") or not 62.0 <= float(pos[1]) <= 92.0:
        return False
    fx = int(math.floor(float(pos[0])))
    fy = int(math.floor(float(pos[1]) - 0.1))
    fz = int(math.floor(float(pos[2])))
    try:
        ground = client.get_block([fx, fy, fz], timeout_seconds=5).get("result", {})
        if ground.get("name") not in _SAFE_SPAWN_GROUND:
            return False
        feet = client.get_block([fx, fy + 1, fz], timeout_seconds=5).get("result", {})
        head = client.get_block([fx, fy + 2, fz], timeout_seconds=5).get("result", {})
        passable = {"air", "cave_air", "void_air", "short_grass", "tall_grass", "fern", "dandelion", "poppy", "leaf_litter"}
        if feet.get("name") not in passable or head.get("name") not in passable:
            return False
        if require_trees:
            logs = client.get_blocks(radius=24, types=_SPAWN_TREE_LOGS, limit=2)
            if not logs:
                return False
        return True
    except Exception:
        return False


def _prepare_and_spread(
    bot_entries: Sequence[Tuple[int, Dict[str, Any], Path, Path]],
    anchors: Sequence[Tuple[int, int]],
    *,
    spread: bool,
    min_dist: float,
    login_delay: float,
    run_id: str = "",
) -> None:
    positions: Dict[str, List[float]] = {}
    rcon = None
    first_rcon = dict(bot_entries[0][1].get("rcon") or {}) if bot_entries else {}
    if spread:
        rcon = RconManager(
            str(first_rcon.get("host") or "127.0.0.1"),
            int(first_rcon.get("port") or 25575),
            str(first_rcon.get("password") or ""),
        )
        if run_id:
            try:
                rcon.command(f"bsdebug run {run_id}")
            except Exception:
                pass
    try:
        for (idx, cfg, _state_dir, _log_dir), (gx, gz) in zip(bot_entries, anchors):
            agent_cfg = cfg["agent"]
            api_cfg = cfg["mc_api"]
            client = MinecraftAgentClient(
                api_cfg["base_url"],
                username=agent_cfg["name"],
                password=agent_cfg.get("password", ""),
                timeout_seconds=float(api_cfg.get("timeout_seconds", 15)),
            )
            try:
                status = client.login(max_wait_seconds=35, retry_rate_limit=True, max_login_attempts=5)
                if spread and rcon is not None:
                    bot_name = agent_cfg["name"]
                    rcon.command(f"clear {bot_name}")
                    rcon.command(f"xp set {bot_name} 0 levels")
                    rcon.command(f"xp set {bot_name} 0 points")
                    rcon.command(f"effect clear {bot_name}")
                    candidates: List[Tuple[int, int]] = []
                    for biome in ("minecraft:forest", "minecraft:birch_forest", "minecraft:taiga", "minecraft:plains"):
                        located = _locate_biome_xz(rcon, gx, gz, biome)
                        if located is not None:
                            candidates.append(located)
                    candidates.extend([
                        (gx, gz),
                        (gx + 500, gz + 500),
                        (gx - 500, gz - 500),
                        (6000, 0),
                        (-6000, 0),
                        (0, 6000),
                        (0, -6000),
                        (6000, 6000),
                        (-6000, -6000),
                        (6000, -6000),
                        (-6000, 6000),
                    ])
                    st_after: Dict[str, Any] = {}
                    remaining_anchors = [a for a in anchors[idx:]]
                    best_spaced_pos: Optional[List[float]] = None
                    safe_found = False
                    for require_trees in (True, False):
                        for cx, cz in candidates:
                            if any(math.hypot(cx - float(p[0]), cz - float(p[2])) < min_dist for p in positions.values()):
                                continue
                            if (cx, cz) != (gx, gz) and any(math.hypot(cx - ax, cz - az) < min_dist for ax, az in remaining_anchors):
                                continue
                            for mr, off_x, off_z in ((20, 0, 0), (36, 12, 0), (36, -12, 12), (48, 0, -16), (96, 24, 24)):
                                tx, tz = cx + off_x, cz + off_z
                                if any(math.hypot(tx - float(p[0]), tz - float(p[2])) < min_dist for p in positions.values()):
                                    continue
                                resp = rcon.command(f"spreadplayers {tx} {tz} 2 {mr} false {bot_name}")
                                if "Spread" in resp:
                                    time.sleep(0.8)
                                    st_after = client.get_status(timeout_seconds=10).get("result", {})
                                    landed = st_after.get("pos")
                                    if (
                                        isinstance(landed, (list, tuple))
                                        and len(landed) >= 3
                                        and any(
                                            math.hypot(float(landed[0]) - float(p[0]), float(landed[2]) - float(p[2])) < min_dist
                                            for p in positions.values()
                                        )
                                    ):
                                        continue
                                    if isinstance(landed, (list, tuple)) and len(landed) >= 3 and best_spaced_pos is None:
                                        best_spaced_pos = list(landed)
                                    if _verify_safe_spawn_spot(client, st_after, require_trees=require_trees):
                                        safe_found = True
                                        if isinstance(landed, (list, tuple)) and len(landed) >= 3:
                                            best_spaced_pos = list(landed)
                                        break
                            if safe_found:
                                break
                        if safe_found:
                            break
                    pos = best_spaced_pos or st_after.get("pos") or status.get("pos")
                    if not safe_found and best_spaced_pos is not None and len(best_spaced_pos) >= 3:
                        try:
                            rcon.command(f"tp {bot_name} {best_spaced_pos[0]} {best_spaced_pos[1]} {best_spaced_pos[2]}")
                        except Exception:
                            pass
                    if pos and len(pos) >= 3:
                        rcon.command(
                            f"spawnpoint {bot_name} {int(math.floor(float(pos[0])))} "
                            f"{int(math.ceil(float(pos[1])))} {int(math.floor(float(pos[2])))}"
                        )
                else:
                    pos = status.get("pos")
                client.save_session(api_cfg["session_file"])
                if pos:
                    positions[agent_cfg["name"]] = list(pos)
                print(f"[{idx}] {agent_cfg['name']} ready on {api_cfg['base_url']} pos={pos}", flush=True)
            finally:
                client.close()
            if login_delay > 0 and idx < len(bot_entries):
                time.sleep(login_delay)
    finally:
        if rcon is not None:
            rcon.disconnect()

    if spread and len(positions) >= 2:
        actual_min = compute_min_horizontal_distance(positions)
        print(f"Verified single-API multi-bot spacing; min_dist={actual_min:.1f}", flush=True)
        if actual_min < min_dist:
            raise SystemExit(f"Spacing check failed: {actual_min:.1f} < {min_dist:.1f}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    base_cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    if not isinstance(base_cfg, dict):
        raise SystemExit("Invalid base config YAML")

    runtime_root = ROOT / "runtime"
    log_root = ROOT / "logs"
    run_cfg_dir = runtime_root / args.run_id / "configs"
    run_cfg_dir.mkdir(parents=True, exist_ok=True)

    anchors = build_spread_grid(args.count)
    bot_entries: List[Tuple[int, Dict[str, Any], Path, Path, Path]] = []
    for idx in range(1, args.count + 1):
        cfg, state_dir, log_dir = build_bot_config(
            base_cfg,
            index=idx,
            run_id=args.run_id,
            api_base_url=args.api_url,
            runtime_root=runtime_root,
            log_root=log_root,
            bot_prefix=args.bot_prefix,
            max_runtime_seconds=args.max_runtime_seconds,
            max_steps=args.max_steps,
        )
        state_dir.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = run_cfg_dir / f"bot_{idx}.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8")
        bot_entries.append((idx, cfg, state_dir, log_dir, cfg_path))

    if args.dry_run:
        print(f"Prepared {len(bot_entries)} single-API bot configs at {run_cfg_dir} -> {args.api_url}")
        return 0

    api_proc = None
    api_log = None
    bot_procs: Dict[int, subprocess.Popen] = {}
    bot_logs: Dict[int, Any] = {}
    try:
        if args.start_api:
            api_dir = Path(args.api_dir)
            cmd = ["node", "src/index.js"]
            if args.api_config:
                cmd.append(str(args.api_config))
            api_log = (log_root / args.run_id / "api.log").open("w", encoding="utf-8", buffering=1)
            api_proc = subprocess.Popen(cmd, cwd=str(api_dir), stdout=api_log, stderr=subprocess.STDOUT)
            print(f"Started single mc-agent-api pid={api_proc.pid} url={args.api_url}", flush=True)
            time.sleep(2.5)

        if args.spread or args.login_delay > 0:
            _prepare_and_spread(
                [(i, cfg, sd, ld) for i, cfg, sd, ld, _ in bot_entries],
                anchors,
                spread=args.spread,
                min_dist=args.min_dist,
                login_delay=args.login_delay,
                run_id=args.run_id,
            )

        for idx, _cfg, _sd, log_dir, cfg_path in bot_entries:
            fh = (log_dir / "stdout.log").open("w", encoding="utf-8", buffering=1)
            bot_logs[idx] = fh
            cmd = [sys.executable, "-u", "main.py", "--config", str(cfg_path)]
            if args.keep_connected:
                cmd.append("--keep-connected")
            proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT)
            bot_procs[idx] = proc
            print(f"Started {args.bot_prefix}{idx} pid={proc.pid}", flush=True)
            if args.launch_delay > 0 and idx < len(bot_entries):
                time.sleep(args.launch_delay)

        results: Dict[int, int] = {}
        interactive = bool(args.interactive) if args.interactive is not None else bool(sys.stdin and sys.stdin.isatty())
        srv_path = Path(args.server_log) if getattr(args, "server_log", "") else None
        mc_path = Path(args.mc_log) if getattr(args, "mc_log", "") else (log_root / args.run_id / "mc_server.log")
        workbench = None
        if interactive:
            workbench = InteractiveWorkbench(
                run_id=args.run_id,
                root_dir=ROOT,
                log_root=log_root,
                runtime_root=runtime_root,
                bot_prefix=args.bot_prefix,
                bot_entries=bot_entries,
                bot_procs=bot_procs,
                bot_logs=bot_logs,
                results=results,
                anchors=anchors,
                spread=args.spread,
                min_dist=args.min_dist,
                keep_connected=args.keep_connected,
                server_log_path=srv_path,
                mc_log_path=mc_path,
                summarizer=summarize_run_bottom_line,
                rcon_cls=RconManager,
                client_cls=MinecraftAgentClient,
                locate_biome_fn=_locate_biome_xz,
                verify_safe_fn=_verify_safe_spawn_spot,
            )
            workbench.print_banner()
            workbench.start_stdin_reader()

        try:
            while len(results) < len(bot_entries):
                for idx, proc in list(bot_procs.items()):
                    if idx in results:
                        continue
                    rc = proc.poll()
                    if rc is not None:
                        results[idx] = rc
                        print(f"{args.bot_prefix}{idx} exited rc={rc}", flush=True)
                if workbench is not None:
                    workbench.poll_step()
                    if workbench.stop_requested:
                        break
                    time.sleep(0.5)
                else:
                    time.sleep(2.0)
        except KeyboardInterrupt:
            print("\n[WORKBENCH] Interrupted; stopping all bots cleanly...", flush=True)
        print("ALL_DONE", results, flush=True)
        run_log_dir = log_root / args.run_id
        if run_log_dir.is_dir():
            try:
                summary = summarize_run_bottom_line(run_log_dir, server_log_path=srv_path, write_files=True)
                wb = summary.get("worst_bot") or {}
                wb_label = wb.get("bot_id") or "-"
                print(
                    f"WORST_BOT_SUMMARY worst_bot={wb_label} min_score={summary['min_score']} "
                    f"min_achievements={summary['min_achievements']} tool_break_locks={summary['tool_break_locks']} "
                    f"early_end_blocked={summary['early_end_blocked']}",
                    flush=True,
                )
            except Exception as exc:
                print(f"SUMMARY_WARN {exc}", flush=True)
        return 0
    finally:
        for proc in list(bot_procs.values()):
            if proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        if api_proc is not None:
            if os.name == "nt" and getattr(api_proc, "pid", None):
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(int(api_proc.pid))],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                except Exception:
                    pass
            if api_proc.poll() is None:
                try:
                    api_proc.terminate()
                except Exception:
                    pass
        for fh in list(bot_logs.values()):
            try:
                fh.close()
            except Exception:
                pass
        if api_log is not None:
            try:
                api_log.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
