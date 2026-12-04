"""Helper CLI for Windows local multi-bot runner batch scripts."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set


def _read_server_properties(path: Path) -> Dict[str, str]:
    props: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        props[key.strip()] = value.strip()
    return props


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) == 0:
                return False
            return int(code.value) == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def cmd_calc_seconds(hours_str: str, bots_str: str) -> int:
    try:
        sec = int(round(float(hours_str) * 3600.0))
        bots = int(bots_str)
    except ValueError as exc:
        print(f"Invalid numeric argument: {exc}", file=sys.stderr)
        return 1
    if not 15 <= sec <= 28800:
        print(f"Duration out of bounds (15s..28800s): {sec}", file=sys.stderr)
        return 1
    if not 1 <= bots <= 9:
        print(f"Bot count out of bounds (1..9): {bots}", file=sys.stderr)
        return 1
    print(sec)
    return 0


def cmd_set_seed(props_path: Path, seed: str) -> int:
    lines = props_path.read_text(encoding="utf-8").splitlines()
    out = []
    found = False
    for line in lines:
        if line.startswith("level-seed="):
            out.append(f"level-seed={seed}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"level-seed={seed}")
    props_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return 0


def cmd_wait_rcon(props_path: Path, pid_file: Path, timeout_seconds: float) -> int:
    from mcrcon import MCRcon

    props = _read_server_properties(props_path)
    port = int(props.get("rcon.port", "25575"))
    pw = props.get("rcon.password", "")
    pid = int(pid_file.read_text(encoding="utf-8").strip())

    deadline = time.time() + float(timeout_seconds)
    while time.time() < deadline:
        if not _pid_alive(pid):
            print("Leaves server exited early; check mc_server.log", file=sys.stderr)
            return 2
        try:
            with MCRcon("127.0.0.1", pw, port=port, timeout=10) as rcon:
                rcon.command("list")
            print("RCON ready!")
            return 0
        except Exception:
            time.sleep(2.0)
    print("Timed out waiting for Leaves RCON", file=sys.stderr)
    return 1


def cmd_stop_rcon(props_path: Path) -> int:
    from mcrcon import MCRcon

    props = _read_server_properties(props_path)
    port = int(props.get("rcon.port", "25575"))
    pw = props.get("rcon.password", "")
    try:
        with MCRcon("127.0.0.1", pw, port=port, timeout=10) as rcon:
            print("RCON stop:", rcon.command("stop"))
    except Exception:
        pass
    return 0


def cmd_start_server(
    java_exe: str,
    server_dir: Path,
    log_path: Path,
    err_path: Path,
    pid_file: Path,
    xms: str,
    xmx: str,
) -> int:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        java_exe,
        f"-Xms{xms}",
        f"-Xmx{xmx}",
        "-XX:+UseG1GC",
        "-jar",
        "server.jar",
        "--nogui",
    ]
    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    with log_path.open("w", encoding="utf-8") as out_fh, err_path.open("w", encoding="utf-8") as err_fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(server_dir),
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            close_fds=True,
            creationflags=creationflags,
        )
    pid_file.write_text(f"{proc.pid}\n", encoding="ascii")
    return 0


def _norm_cmd(text: Any) -> str:
    return str(text or "").replace("\\", "/").lower()


def classify_local_processes(
    procs: Sequence[Mapping[str, Any]],
    listen_pids_by_port: Mapping[int, Sequence[int]],
    *,
    botsleep_dir: Path,
    server_dir: Path,
    api_dir: Path,
    pid_file_pids: Sequence[int] = (),
) -> Dict[str, List[int]]:
    """Classify local BotSleep test processes while ignoring unrelated Java/Node/Python apps."""
    bs_norm = _norm_cmd(botsleep_dir)
    api_norm = _norm_cmd(api_dir)
    srv_norm = _norm_cmd(server_dir)
    runner_pids: Set[int] = set()
    bot_pids: Set[int] = set()
    api_pids: Set[int] = set(int(p) for p in listen_pids_by_port.get(18900, ()) if int(p) > 0)
    server_pids: Set[int] = set(
        int(p)
        for p in (
            list(listen_pids_by_port.get(25565, ()))
            + list(listen_pids_by_port.get(25575, ()))
            + list(pid_file_pids)
        )
        if int(p) > 0
    )

    for row in procs:
        pid = int(row.get("pid") or 0)
        if pid <= 0 or pid == os.getpid():
            continue
        name = _norm_cmd(row.get("name"))
        cmd = _norm_cmd(row.get("cmd"))
        if "local_mc_ctl.py" in cmd:
            continue
        if "python" in name:
            if "multi_bot_runner.py" in cmd and (bs_norm in cmd or "scripts/multi_bot_runner.py" in cmd):
                runner_pids.add(pid)
            elif "main.py" in cmd and "/runtime/" in cmd and (bs_norm in cmd or "/configs/bot_" in cmd):
                bot_pids.add(pid)
        elif "node" in name:
            if (
                api_norm in cmd
                or "mc-agent-api/src/index.js" in cmd
                or "mc-agent-api/src/worker.js" in cmd
            ):
                api_pids.add(pid)
        elif "java" in name:
            if "quarkus" in cmd or "knotclient" in cmd or "fabric" in cmd:
                continue
            if ("-jar" in cmd and "server.jar" in cmd and "--nogui" in cmd) or (srv_norm and srv_norm in cmd):
                server_pids.add(pid)

    changed = True
    while changed:
        changed = False
        for row in procs:
            pid = int(row.get("pid") or 0)
            ppid = int(row.get("ppid") or 0)
            name = _norm_cmd(row.get("name"))
            if pid <= 0 or pid == os.getpid():
                continue
            if ppid in runner_pids and "python" in name and pid not in runner_pids and pid not in bot_pids:
                bot_pids.add(pid)
                changed = True
            if ppid in api_pids and "node" in name and pid not in api_pids:
                api_pids.add(pid)
                changed = True

    return {
        "runners": sorted(runner_pids),
        "bots": sorted(bot_pids),
        "apis": sorted(api_pids),
        "servers": sorted(server_pids),
    }


def _query_windows_processes_and_listeners() -> tuple[List[Dict[str, Any]], Dict[int, List[int]]]:
    ps_script = (
        "$procs = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^(python|node|java)(\\.exe)?$' } | "
        "ForEach-Object { @{ pid=[int]$_.ProcessId; ppid=[int]$_.ParentProcessId; name=[string]$_.Name; cmd=[string]$_.CommandLine } });"
        "$ports = @{};"
        "foreach ($pt in @(25565, 25575, 18900)) {"
        "  $ports[[string]$pt] = @(Get-NetTCPConnection -LocalPort $pt -State Listen -ErrorAction SilentlyContinue | "
        "Select-Object -ExpandProperty OwningProcess -Unique)"
        "};"
        "@{ procs=$procs; ports=$ports } | ConvertTo-Json -Depth 4 -Compress"
    )
    res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    raw = (res.stdout or "").strip()
    if not raw:
        return [], {}
    payload = json.loads(raw)
    procs = list(payload.get("procs") or [])
    ports_raw = payload.get("ports") or {}
    listen_pids: Dict[int, List[int]] = {}
    for k, v in ports_raw.items():
        if isinstance(v, list):
            listen_pids[int(k)] = [int(x) for x in v if int(x) > 0]
        elif isinstance(v, int) and v > 0:
            listen_pids[int(k)] = [int(v)]
        else:
            listen_pids[int(k)] = []
    return procs, listen_pids


def _collect_pid_files(botsleep_dir: Path) -> List[int]:
    pids: List[int] = []
    logs_dir = botsleep_dir / "logs"
    if not logs_dir.is_dir():
        return pids
    for pid_file in logs_dir.glob("*/mc_server.pid"):
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except Exception:
            continue
        if _pid_alive(pid):
            pids.append(pid)
    return pids


def _kill_pid(pid: int, *, tree: bool = True) -> None:
    if pid <= 0 or not _pid_alive(pid):
        return
    if os.name == "nt":
        cmd = ["taskkill", "/F"]
        if tree:
            cmd.append("/T")
        cmd.extend(["/PID", str(int(pid))])
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False)
        return
    try:
        os.kill(pid, 15)
    except OSError:
        pass


def cmd_stop_local(
    props_path: Path,
    botsleep_dir: Path,
    server_dir: Path,
    api_dir: Path,
    wait_seconds: float = 25.0,
) -> int:
    if os.name == "nt":
        procs, listen_pids = _query_windows_processes_and_listeners()
    else:
        procs, listen_pids = [], {}
    pid_file_pids = _collect_pid_files(botsleep_dir)
    classified = classify_local_processes(
        procs,
        listen_pids,
        botsleep_dir=botsleep_dir,
        server_dir=server_dir,
        api_dir=api_dir,
        pid_file_pids=pid_file_pids,
    )

    stopped_bots = 0
    for pid in classified["runners"] + classified["bots"]:
        if _pid_alive(pid):
            _kill_pid(pid, tree=True)
            stopped_bots += 1

    stopped_apis = 0
    for pid in classified["apis"]:
        if _pid_alive(pid):
            _kill_pid(pid, tree=True)
            stopped_apis += 1

    server_pids = [pid for pid in classified["servers"] if _pid_alive(pid)]
    if props_path.is_file() and (server_pids or listen_pids.get(25575)):
        cmd_stop_rcon(props_path)

    deadline = time.time() + float(wait_seconds)
    while time.time() < deadline:
        alive_srv = [pid for pid in server_pids if _pid_alive(pid)]
        if not alive_srv:
            if os.name == "nt":
                _, cur_ports = _query_windows_processes_and_listeners()
                if not cur_ports.get(25565) and not cur_ports.get(25575):
                    break
            else:
                break
        time.sleep(0.5)

    forced_servers = 0
    for pid in server_pids:
        if _pid_alive(pid):
            _kill_pid(pid, tree=True)
            forced_servers += 1

    logs_dir = botsleep_dir / "logs"
    if logs_dir.is_dir():
        for pid_file in logs_dir.glob("*/mc_server.pid"):
            try:
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                if not _pid_alive(pid):
                    pid_file.unlink(missing_ok=True)
            except Exception:
                pass

    remaining_ports: List[int] = []
    if os.name == "nt":
        check_deadline = time.time() + 5.0
        while time.time() < check_deadline:
            _, final_ports = _query_windows_processes_and_listeners()
            remaining_ports = [pt for pt in (25565, 25575, 18900) if final_ports.get(pt)]
            if not remaining_ports:
                break
            time.sleep(0.5)

    print(
        f"Stopped runners/bots={stopped_bots} apis={stopped_apis} "
        f"servers={len(server_pids)} (forced={forced_servers})"
    )
    if remaining_ports:
        print(f"[WARN] Ports still listening: {remaining_ports}", file=sys.stderr)
        return 1
    print("Local ports 25565, 25575, 18900 are clear.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Local Minecraft server helper for run_9bot_local.bat")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_calc = sub.add_parser("calc-seconds")
    p_calc.add_argument("hours")
    p_calc.add_argument("bots")

    sub.add_parser("timestamp")

    p_seed = sub.add_parser("set-seed")
    p_seed.add_argument("properties")
    p_seed.add_argument("seed", nargs="?", default="")

    p_wait = sub.add_parser("wait-rcon")
    p_wait.add_argument("properties")
    p_wait.add_argument("pid_file")
    p_wait.add_argument("--timeout", type=float, default=180.0)

    p_stop = sub.add_parser("stop-rcon")
    p_stop.add_argument("properties")

    p_start = sub.add_parser("start-server")
    p_start.add_argument("--java", required=True)
    p_start.add_argument("--server-dir", required=True)
    p_start.add_argument("--log", required=True)
    p_start.add_argument("--err-log", required=True)
    p_start.add_argument("--pid-file", required=True)
    p_start.add_argument("--xms", default="2G")
    p_start.add_argument("--xmx", default="4G")

    p_stop_local = sub.add_parser("stop-local")
    p_stop_local.add_argument("--properties", required=True)
    p_stop_local.add_argument("--botsleep-dir", required=True)
    p_stop_local.add_argument("--server-dir", required=True)
    p_stop_local.add_argument("--api-dir", required=True)
    p_stop_local.add_argument("--wait-seconds", type=float, default=25.0)

    args = parser.parse_args(argv)
    if args.cmd == "calc-seconds":
        return cmd_calc_seconds(args.hours, args.bots)
    if args.cmd == "timestamp":
        print(time.strftime("%Y%m%d_%H%M%S"))
        return 0
    if args.cmd == "set-seed":
        return cmd_set_seed(Path(args.properties), args.seed)
    if args.cmd == "wait-rcon":
        return cmd_wait_rcon(Path(args.properties), Path(args.pid_file), args.timeout)
    if args.cmd == "stop-rcon":
        return cmd_stop_rcon(Path(args.properties))
    if args.cmd == "start-server":
        return cmd_start_server(
            args.java,
            Path(args.server_dir),
            Path(args.log),
            Path(args.err_log),
            Path(args.pid_file),
            args.xms,
            args.xmx,
        )
    if args.cmd == "stop-local":
        return cmd_stop_local(
            Path(args.properties),
            Path(args.botsleep_dir),
            Path(args.server_dir),
            Path(args.api_dir),
            args.wait_seconds,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
