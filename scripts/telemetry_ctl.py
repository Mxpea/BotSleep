"""Remote telemetry inspection & active LLM goal steering CLI for BotSleep v2."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests


def _build_payload(args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    cmd = args.command
    if cmd == "snapshot":
        return None
    if cmd == "recommend":
        payload: Dict[str, Any] = {
            "op": "recommend",
            "goal": args.goal or ("select_task" if ":" in args.target else "acquire"),
            "item": args.target,
            "count": args.count,
            "mode": "force" if args.force else "recommend",
            "interrupt": bool(args.interrupt),
        }
        if args.target_y is not None:
            payload["target_y"] = args.target_y
        if args.note is not None:
            payload["note"] = args.note
        if args.forbid_surface is not None:
            payload["forbid_surface_return"] = args.forbid_surface
        return payload
    if cmd == "note":
        return {"op": "set_note", "note": args.text}
    if cmd == "forbid-surface":
        return {"op": "set_forbid_surface", "enabled": not args.off}
    if cmd == "ban":
        return {"op": "ban_goals", "goals": list(args.goals)}
    if cmd == "unban":
        return {"op": "unban_goals", "goals": list(args.goals)}
    if cmd == "landmark":
        return {
            "op": "add_landmark",
            "kind": args.kind,
            "name": args.name or f"{args.kind}_{args.x}_{args.y}_{args.z}",
            "x": args.x,
            "y": args.y,
            "z": args.z,
            "dimension": args.dimension,
        }
    if cmd == "release-cooldown":
        return {"op": "release_cooldown", "task_id": args.task_id}
    if cmd in {"pause", "resume", "replan", "clear"}:
        op = "clear_steering" if cmd == "clear" else cmd
        return {"op": op}
    raise ValueError(f"unsupported_command:{cmd}")


def _http_call(
    base_url: str,
    payload: Optional[Dict[str, Any]],
    *,
    token: str = "",
    timeout: float = 8.0,
) -> Dict[str, Any]:
    url = base_url.rstrip("/")
    headers: Dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is None:
        resp = requests.get(f"{url}/api/snapshot", headers=headers, timeout=timeout)
    else:
        resp = requests.post(f"{url}/api/control", json=payload, headers=headers, timeout=timeout)
    resp.raise_for_status()
    return dict(resp.json())


def _ssh_http_call(
    ssh_target: str,
    ssh_port: int,
    remote_url: str,
    payload: Optional[Dict[str, Any]],
    *,
    token: str = "",
    password: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Execute HTTP GET/POST cleanly against remote loopback MonitorServer over SSH."""
    parsed = urlparse(remote_url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("remote_url must be loopback on the remote host")
    if payload is None:
        py = (
            "import json,urllib.request; "
            f"print(urllib.request.urlopen({remote_url.rstrip('/') + '/api/snapshot'!r}, timeout=5).read().decode())"
        )
    else:
        body_json = json.dumps(payload, ensure_ascii=False)
        headers_dict: Dict[str, str] = {"Content-Type": "application/json"}
        if token:
            headers_dict["Authorization"] = f"Bearer {token}"
        py = (
            "import json,urllib.request; "
            f"req=urllib.request.Request({remote_url.rstrip('/') + '/api/control'!r}, "
            f"data={body_json!r}.encode('utf-8'), headers={headers_dict!r}, method='POST'); "
            "print(urllib.request.urlopen(req, timeout=5).read().decode())"
        )
    remote_cmd = f"python3 -c {shlex.quote(py)}"
    if password is not None:
        import paramiko

        if "@" in ssh_target:
            user, host = ssh_target.split("@", 1)
        else:
            user, host = None, ssh_target
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(host, port=ssh_port, username=user, password=password, timeout=timeout)
            _, stdout, stderr = client.exec_command(remote_cmd, timeout=timeout)
            out_txt = stdout.read().decode("utf-8", errors="replace").strip()
            err_txt = stderr.read().decode("utf-8", errors="replace").strip()
            if not out_txt and err_txt:
                raise RuntimeError(err_txt)
            return dict(json.loads(out_txt))
        finally:
            client.close()

    proc = subprocess.run(
        ["ssh", "-p", str(ssh_port), ssh_target, remote_cmd],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"ssh_exit_{proc.returncode}")
    return dict(json.loads(proc.stdout.strip()))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="BotSleep v2 Remote Telemetry & LLM Goal Control")
    p.add_argument("--url", default="http://127.0.0.1:18930", help="MonitorServer URL (default loopback)")
    p.add_argument("--ssh", default="", help="Optional SSH host (e.g. tianya@116.233.20.26) to tunnel to remote loopback monitor")
    p.add_argument("--ssh-port", type=int, default=22, help="SSH port when using --ssh")
    p.add_argument("--ssh-pw-env", default="SSH_PW", help="Env var holding SSH password if not using key auth")
    p.add_argument("--token", default=os.environ.get("BOTSLEEP_CONTROL_TOKEN", ""), help="Optional Bearer control token")

    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("snapshot", help="Print live telemetry snapshot JSON")

    rec = sub.add_parser("recommend", help="Recommend or force a goal/task into LLM planner")
    rec.add_argument("target", help="task_id (e.g. minecraft:story/form_obsidian) or item/goal name")
    rec.add_argument("--goal", default="", help="Override goal tool verb (select_task/acquire/mine/enter_nether)")
    rec.add_argument("--count", type=int, default=1)
    rec.add_argument("--target-y", type=int, default=None)
    rec.add_argument("--force", action="store_true", help="Interrupt current task & force-mount immediately")
    rec.add_argument("--interrupt", action="store_true", help="Interrupt current task so LLM immediately replans with this pin")
    rec.add_argument("--note", default=None, help="Optional persistent operator note injected into LLM prompt")
    rec.add_argument("--forbid-surface", dest="forbid_surface", action="store_true", default=None)

    nt = sub.add_parser("note", help="Set or clear ('clear') persistent LLM operator note")
    nt.add_argument("text")

    fs = sub.add_parser("forbid-surface", help="Enable or disable (--off) underground surface-return block")
    fs.add_argument("--off", action="store_true")

    bn = sub.add_parser("ban", help="Ban goal/task IDs from LLM candidates & prompt")
    bn.add_argument("goals", nargs="+")

    ub = sub.add_parser("unban", help="Unban goal/task IDs (or 'all')")
    ub.add_argument("goals", nargs="+")

    lm = sub.add_parser("landmark", help="Inject coordinate landmark live")
    lm.add_argument("x", type=int)
    lm.add_argument("y", type=int)
    lm.add_argument("z", type=int)
    lm.add_argument("--kind", default="lava_cave")
    lm.add_argument("--name", default="")
    lm.add_argument("--dimension", default="overworld")

    rc = sub.add_parser("release-cooldown", help="Release competition deferred cooldown ('all' or task_id)")
    rc.add_argument("task_id", nargs="?", default="all")

    sub.add_parser("pause", help="Pause BT execution safely")
    sub.add_parser("resume", help="Resume BT execution")
    sub.add_parser("replan", help="Exit current task and force immediate LLM replan")
    sub.add_parser("clear", help="Clear all active steering rules")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    payload = _build_payload(args)
    if args.ssh:
        pw = os.environ.get(args.ssh_pw_env)
        res = _ssh_http_call(
            args.ssh,
            args.ssh_port,
            args.url,
            payload,
            token=args.token,
            password=pw,
        )
    else:
        res = _http_call(args.url, payload, token=args.token)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
