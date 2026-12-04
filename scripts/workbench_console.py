"""Interactive test workbench console: mixed LLM/API/MC log stream, stop, restart, and unlocked savelog."""

from __future__ import annotations

from collections import deque
import ctypes
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

_BOT_DIR_RE = re.compile(r"^bot_(\d+)$")
_FLIGHT_RE = re.compile(r"^v2_flight_.*\.jsonl$")

_VALID_FILTERS = frozenset({"all", "llm", "api", "mc", "bot", "quiet"})

if os.name == "nt":
    _GENERIC_READ = 0x80000000
    _FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
    _OPEN_EXISTING = 3
    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def _fmt_ts(ts_ms: Optional[int] = None) -> str:
    if ts_ms and ts_ms > 0:
        try:
            return datetime.fromtimestamp(float(ts_ms) / 1000.0).strftime("%H:%M:%S")
        except Exception:
            pass
    return datetime.now().strftime("%H:%M:%S")


def resolve_bot_index(token: str, valid_indices: Iterable[int], *, bot_prefix: str = "SleepBot") -> Optional[int]:
    """Parse `bot_8`, `8`, or `SleepBot8` into integer bot index if present in `valid_indices`."""
    raw = str(token or "").strip()
    if not raw:
        return None
    low = raw.lower()
    valid = set(int(i) for i in valid_indices)
    if low.isdigit():
        idx = int(low)
        return idx if idx in valid else None
    m = _BOT_DIR_RE.match(low)
    if m:
        idx = int(m.group(1))
        return idx if idx in valid else None
    pref = str(bot_prefix or "SleepBot").lower()
    if low.startswith(pref) and low[len(pref) :].isdigit():
        idx = int(low[len(pref) :])
        return idx if idx in valid else None
    return None


def copy_file_unlocked(src: Path, dst: Path) -> Tuple[bool, str]:
    """Copy a potentially open/locked log file cleanly using shared read access on Windows."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        return False, f"missing: {src}"
    try:
        with src.open("rb") as rf, dst.open("wb") as wf:
            shutil.copyfileobj(rf, wf, length=1024 * 256)
        return True, ""
    except PermissionError as exc:
        if os.name != "nt":
            return False, str(exc)
    except OSError as exc:
        if os.name != "nt":
            return False, str(exc)

    # Windows fallback: explicit CreateFileW with FILE_SHARE_READ|WRITE|DELETE
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.CreateFileW(
        str(src),
        _GENERIC_READ,
        _FILE_SHARE_ALL,
        None,
        _OPEN_EXISTING,
        0x00000080,
        None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        err_code = ctypes.get_last_error()
        return False, f"CreateFileW failed winerr={err_code}"
    try:
        buf = ctypes.create_string_buffer(1024 * 256)
        bytes_read = ctypes.c_ulong(0)
        with dst.open("wb") as wf:
            while True:
                ok = kernel32.ReadFile(handle, buf, len(buf), ctypes.byref(bytes_read), None)
                if not ok:
                    err_code = ctypes.get_last_error()
                    if err_code == 109:  # ERROR_BROKEN_PIPE
                        break
                    return False, f"ReadFile failed winerr={err_code}"
                n = int(bytes_read.value)
                if n <= 0:
                    break
                wf.write(buf.raw[:n])
        return True, ""
    finally:
        kernel32.CloseHandle(handle)


def backup_sqlite_unlocked(src_db: Path, dst_db: Path) -> Tuple[bool, str]:
    """Create a standalone, unlocked, WAL-merged SQLite snapshot without touching live locks."""
    if not src_db.is_file():
        return False, f"missing: {src_db}"
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    if dst_db.exists():
        dst_db.unlink()
    src_conn = None
    dst_conn = None
    try:
        uri = src_db.resolve().as_uri() + "?mode=ro"
        src_conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        dst_conn = sqlite3.connect(str(dst_db), timeout=5.0)
        src_conn.backup(dst_conn)
        dst_conn.commit()
        return True, ""
    except Exception as exc:
        if dst_db.exists():
            try:
                dst_db.unlink()
            except Exception:
                pass
        return copy_file_unlocked(src_db, dst_db) if not isinstance(exc, FileNotFoundError) else (False, str(exc))
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass


def create_unlocked_snapshot(
    target_dir: Path,
    *,
    run_log_dir: Path,
    runtime_run_dir: Path,
    server_log_path: Optional[Path] = None,
    mc_log_path: Optional[Path] = None,
    mixed_lines: Sequence[str] = (),
    summarizer: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Export an unlocked snapshot of logs, SQLite DBs, mixed log, and summary files into `target_dir`."""
    snap = Path(target_dir)
    snap.mkdir(parents=True, exist_ok=True)
    copied: List[str] = []
    warnings: List[str] = []

    if run_log_dir.is_dir():
        for item in sorted(run_log_dir.iterdir()):
            if item.name == "snapshots" or item.name == "restarts":
                continue
            if item.is_file():
                ok, err = copy_file_unlocked(item, snap / item.name)
                if ok:
                    copied.append(item.name)
                else:
                    warnings.append(f"{item.name}: {err}")
            elif item.is_dir() and _BOT_DIR_RE.match(item.name):
                dst_bdir = snap / item.name
                dst_bdir.mkdir(parents=True, exist_ok=True)
                for sub in sorted(item.iterdir()):
                    if sub.is_file():
                        ok, err = copy_file_unlocked(sub, dst_bdir / sub.name)
                        if ok:
                            copied.append(f"{item.name}/{sub.name}")
                        else:
                            warnings.append(f"{item.name}/{sub.name}: {err}")

    if mc_log_path is not None and mc_log_path.is_file() and not (snap / "mc_server.log").exists():
        ok, err = copy_file_unlocked(mc_log_path, snap / "mc_server.log")
        if ok:
            copied.append("mc_server.log")
        else:
            warnings.append(f"mc_server.log: {err}")

    snap_srv: Optional[Path] = None
    if server_log_path is not None and server_log_path.is_file():
        snap_srv = snap / "server_events.jsonl"
        ok, err = copy_file_unlocked(server_log_path, snap_srv)
        if ok:
            copied.append("server_events.jsonl")
        else:
            warnings.append(f"server_events.jsonl: {err}")
            snap_srv = None

    if runtime_run_dir.is_dir():
        rt_snap = snap / "runtime_state"
        for sub in sorted(runtime_run_dir.iterdir()):
            if sub.name == "configs" and sub.is_dir():
                cfg_dst = rt_snap / "configs"
                for cf in sorted(sub.glob("*.yaml")):
                    ok, err = copy_file_unlocked(cf, cfg_dst / cf.name)
                    if ok:
                        copied.append(f"runtime_state/configs/{cf.name}")
                    else:
                        warnings.append(f"configs/{cf.name}: {err}")
            elif sub.is_dir() and _BOT_DIR_RE.match(sub.name):
                b_dst = rt_snap / sub.name
                for sf in sorted(sub.iterdir()):
                    if not sf.is_file():
                        continue
                    if sf.suffix in {".db", ".sqlite3"}:
                        ok, err = backup_sqlite_unlocked(sf, b_dst / sf.name)
                        if ok:
                            copied.append(f"runtime_state/{sub.name}/{sf.name}")
                        else:
                            warnings.append(f"{sub.name}/{sf.name}: {err}")
                    elif sf.suffix in {".db-wal", ".db-shm", ".sqlite3-wal", ".sqlite3-shm"} or sf.name.endswith(".instance.lock"):
                        # WAL is merged into standalone sqlite backup; skip OS lockfiles.
                        continue
                    else:
                        ok, err = copy_file_unlocked(sf, b_dst / sf.name)
                        if ok:
                            copied.append(f"runtime_state/{sub.name}/{sf.name}")
                        else:
                            warnings.append(f"{sub.name}/{sf.name}: {err}")

    if mixed_lines:
        (snap / "mixed_live.log").write_text("\n".join(mixed_lines) + "\n", encoding="utf-8")
        copied.append("mixed_live.log")

    if summarizer is not None:
        try:
            summarizer(snap, server_log_path=snap_srv, write_files=True)
            for name in ("summary.md", "summary.json"):
                if (snap / name).is_file() and name not in copied:
                    copied.append(name)
        except Exception as exc:
            warnings.append(f"summary: {exc}")

    manifest = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "source_log_dir": str(run_log_dir),
        "source_runtime_dir": str(runtime_run_dir),
        "snapshot_dir": str(snap),
        "file_count": len(copied),
        "files": copied,
        "warnings": warnings,
    }
    (snap / "snapshot_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest


class _FileLineTailer:
    """Incrementally tail complete UTF-8 lines from an appending file."""

    def __init__(self, path: Path, *, seek_end: bool = False) -> None:
        self.path = Path(path)
        self.offset = 0
        self._buf = ""
        self._initialized = False
        self._seek_end = seek_end

    def reset(self) -> None:
        self.offset = 0
        self._buf = ""
        self._initialized = False

    def poll_lines(self) -> List[str]:
        if not self.path.is_file():
            return []
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if not self._initialized:
            self._initialized = True
            if self._seek_end:
                self.offset = size
                return []
        if size < self.offset:
            self.offset = 0
            self._buf = ""
        if size == self.offset:
            return []
        try:
            with self.path.open("rb") as fh:
                fh.seek(self.offset)
                chunk = fh.read()
                self.offset = fh.tell()
        except OSError:
            return []
        if not chunk:
            return []
        text = self._buf + chunk.decode("utf-8", errors="replace")
        lines = text.splitlines(keepends=True)
        out: List[str] = []
        self._buf = ""
        for ln in lines:
            if ln.endswith(("\n", "\r")):
                stripped = ln.rstrip("\r\n")
                if stripped:
                    out.append(stripped)
            else:
                self._buf = ln
        return out


class MixedLogHub:
    """Aggregate live LLM, API, Bot, and MC server logs into one ordered terminal stream."""

    def __init__(
        self,
        *,
        run_log_dir: Path,
        bot_indices: Sequence[int],
        bot_prefix: str = "SleepBot",
        server_log_path: Optional[Path] = None,
        mc_log_path: Optional[Path] = None,
        history_size: int = 3000,
    ) -> None:
        self.run_log_dir = Path(run_log_dir)
        self.bot_prefix = str(bot_prefix or "SleepBot")
        self.player_to_bot = {f"{self.bot_prefix}{i}": f"bot_{i}" for i in bot_indices}
        self.api_tailer = _FileLineTailer(self.run_log_dir / "api.log", seek_end=False)
        self.mc_tailer = _FileLineTailer(mc_log_path, seek_end=True) if mc_log_path else None
        self.srv_tailer = _FileLineTailer(server_log_path, seek_end=False) if server_log_path else None
        self.flight_tailers: Dict[int, Tuple[Optional[Path], _FileLineTailer]] = {
            int(i): (None, _FileLineTailer(self.run_log_dir / f"bot_{i}", seek_end=False))
            for i in bot_indices
        }
        self.bot_states: Dict[int, Dict[str, Any]] = {int(i): {} for i in bot_indices}
        self._last_summary_emit: Dict[int, Tuple[float, str, str]] = {}
        self.filter_mode: str = "all"
        self.watch_bot: Optional[int] = None
        self.history: Deque[str] = deque(maxlen=history_size)

    def reset_bot(self, idx: int) -> None:
        self.flight_tailers[int(idx)] = (None, _FileLineTailer(self.run_log_dir / f"bot_{idx}", seek_end=False))
        self.bot_states[int(idx)] = {}
        self._last_summary_emit.pop(int(idx), None)

    def _discover_flight_file(self, idx: int) -> Optional[_FileLineTailer]:
        cur_path, tailer = self.flight_tailers[idx]
        bdir = self.run_log_dir / f"bot_{idx}"
        if not bdir.is_dir():
            return None
        matches = sorted(p for p in bdir.iterdir() if p.is_file() and _FLIGHT_RE.match(p.name))
        if not matches:
            return None
        newest = matches[-1]
        if cur_path != newest:
            tailer = _FileLineTailer(newest, seek_end=False)
            self.flight_tailers[idx] = (newest, tailer)
        return tailer

    def _passes_filter(self, cat: str, bot_idx: Optional[int] = None) -> bool:
        if self.filter_mode == "quiet":
            return False
        if self.watch_bot is not None and bot_idx is not None and bot_idx != self.watch_bot:
            return False
        if self.filter_mode == "all":
            return True
        if self.filter_mode == "llm":
            return cat in {"LLM", "CMP"}
        if self.filter_mode == "api":
            return cat in {"API"}
        if self.filter_mode == "mc":
            return cat in {"MC"}
        if self.filter_mode == "bot":
            return cat in {"BOT", "CMP", "LLM"}
        return True

    def _emit(self, bucket: List[str], cat: str, tag: str, msg: str, *, ts_ms: Optional[int] = None, bot_idx: Optional[int] = None) -> None:
        line = f"[{_fmt_ts(ts_ms)}] [{tag:<4}] {msg}"
        self.history.append(line)
        if self._passes_filter(cat, bot_idx=bot_idx):
            bucket.append(line)

    def poll(self) -> List[str]:
        out: List[str] = []
        now = time.monotonic()

        # 1) mc-agent-api stdout lines (suppress high-frequency read-only OK poll noise)
        for raw in self.api_tailer.poll_lines():
            low = raw.lower()
            if "get /api/v1/status" in low and "200" in low:
                continue
            if any(
                tag in low
                for tag in (
                    "api status ok",
                    "api get_block ok",
                    "api find_blocks ok",
                    "api get_section ok",
                    "api advancements ok",
                    "api inventory ok",
                    "api get_entities ok",
                    "api events ok",
                )
            ):
                continue
            self._emit(out, "API", "API", raw)

        # 2) Leaves MC server console log lines
        if self.mc_tailer is not None:
            for raw in self.mc_tailer.poll_lines():
                if "Thread RCON Client" in raw:
                    continue
                if "[Server thread/" in raw or "WARN" in raw or "ERROR" in raw or "Can't keep up" in raw or "joined the game" in raw or "left the game" in raw or "advancement" in raw or "[Rcon:" in raw or self.bot_prefix in raw:
                    self._emit(out, "MC", "MC", raw)

        # 3) BotSleepDebug server_events.jsonl (high-signal ground truth events)
        if self.srv_tailer is not None:
            for raw in self.srv_tailer.poll_lines():
                try:
                    ev_obj = json.loads(raw)
                except ValueError:
                    continue
                ev = str(ev_obj.get("event") or "")
                if ev not in {"ADVANCEMENT", "PLAYER_DEATH", "PLAYER_RESPAWN", "BUCKET_FILL", "PLAYER_QUIT", "PLAYER_JOIN"}:
                    continue
                player = str(ev_obj.get("player") or "")
                bid = self.player_to_bot.get(player, player)
                b_idx = resolve_bot_index(bid, self.flight_tailers.keys(), bot_prefix=self.bot_prefix)
                d = ev_obj.get("data") or {}
                ts_ms = int(ev_obj.get("ts_ms") or 0)
                if ev == "ADVANCEMENT":
                    key = str(d.get("key") or "")
                    if key.startswith("minecraft:recipes/"):
                        continue
                    self._emit(out, "MC", "MC!", f"[{bid}] ADVANCEMENT {key}", ts_ms=ts_ms, bot_idx=b_idx)
                elif ev == "PLAYER_DEATH":
                    self._emit(out, "MC", "MC!", f"[{bid}] DEATH {d.get('message', '')} pos={d.get('pos')}", ts_ms=ts_ms, bot_idx=b_idx)
                elif ev == "PLAYER_RESPAWN":
                    self._emit(out, "MC", "MC", f"[{bid}] RESPAWN pos={d.get('pos')}", ts_ms=ts_ms, bot_idx=b_idx)
                elif ev == "BUCKET_FILL":
                    self._emit(out, "MC", "MC", f"[{bid}] BUCKET_FILL {d.get('block')} pos={d.get('pos')}", ts_ms=ts_ms, bot_idx=b_idx)
                else:
                    self._emit(out, "MC", "MC", f"[{bid}] {ev} {d.get('reason', '')}", ts_ms=ts_ms, bot_idx=b_idx)

        # 4) Per-bot v2_flight_*.jsonl (LLM + API errors/slow + competition + periodic bot state)
        for idx in sorted(self.flight_tailers):
            tailer = self._discover_flight_file(idx)
            if tailer is None:
                continue
            bid = f"bot_{idx}"
            for raw in tailer.poll_lines():
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                ev = str(obj.get("event") or "")
                d = obj.get("data") or {}
                ts_ms = int(obj.get("ts_ms") or 0)
                if ev == "LLM_RESPONSE":
                    pr = d.get("plan_result") or {}
                    self._emit(
                        out,
                        "LLM",
                        "LLM",
                        f"[{bid}] route={d.get('route')} model={d.get('confirmed_model')} {d.get('latency_ms')}ms "
                        f"tok={d.get('prompt_tokens')}/{d.get('completion_tokens')} tools={d.get('tool_calls')} ok={pr.get('ok')}",
                        ts_ms=ts_ms,
                        bot_idx=idx,
                    )
                elif ev == "LLM_ERROR":
                    self._emit(out, "LLM", "LLM!", f"[{bid}] LLM_ERROR {d.get('error')}", ts_ms=ts_ms, bot_idx=idx)
                elif ev == "LLM_DISCARDED":
                    self._emit(out, "LLM", "LLM!", f"[{bid}] LLM_DISCARDED {d.get('stop_reason')}", ts_ms=ts_ms, bot_idx=idx)
                elif ev == "COMPETITION_SELECT":
                    self._emit(out, "CMP", "CMP", f"[{bid}] SELECT {d.get('task_id')} score={d.get('score')}", ts_ms=ts_ms, bot_idx=idx)
                elif ev == "COMPETITION_SCORE":
                    self._emit(
                        out,
                        "CMP",
                        "CMP+",
                        f"[{bid}] SCORE total={d.get('total_score')} completed={d.get('newly_completed')}",
                        ts_ms=ts_ms,
                        bot_idx=idx,
                    )
                elif ev == "COMPETITION_TIMEOUT":
                    self._emit(out, "CMP", "CMP!", f"[{bid}] TIMEOUT {d.get('task_id')}", ts_ms=ts_ms, bot_idx=idx)
                elif ev == "API_ERROR":
                    self._emit(
                        out,
                        "API",
                        "API!",
                        f"[{bid}] {d.get('method', 'POST')} /{d.get('endpoint')} -> {d.get('code')}: {str(d.get('message') or '')[:80]}",
                        ts_ms=ts_ms,
                        bot_idx=idx,
                    )
                elif ev == "API_TIMING" and float(d.get("duration_ms") or 0.0) >= 2500.0:
                    self._emit(
                        out,
                        "API",
                        "API~",
                        f"[{bid}] SLOW {d.get('method')} /{d.get('endpoint')} {d.get('duration_ms')}ms ok={d.get('ok')}",
                        ts_ms=ts_ms,
                        bot_idx=idx,
                    )
                elif ev in {"STARTUP", "CONNECTED"}:
                    self._emit(out, "BOT", "BOT", f"[{bid}] {ev} {json.dumps(d, ensure_ascii=False)[:140]}", ts_ms=ts_ms, bot_idx=idx)
                elif ev == "TICK_SUMMARY":
                    self.bot_states[idx] = d
                    branch = str(d.get("branch") or "")
                    goal = str(d.get("goal") or "")
                    last_t, last_b, last_g = self._last_summary_emit.get(idx, (0.0, "", ""))
                    if (branch != last_b or goal != last_g) or (now - last_t >= 20.0):
                        self._last_summary_emit[idx] = (now, branch, goal)
                        pos = [round(float(v), 1) for v in (d.get("pos") or [])[:3]]
                        self._emit(
                            out,
                            "BOT",
                            "BOT",
                            f"[{bid}] tick={d.get('tick')} pos={pos} hp={d.get('hp')} food={d.get('food')} "
                            f"score={d.get('comp_score')} {branch}({goal}) out={d.get('out')} fail={d.get('fail')}",
                            ts_ms=ts_ms,
                            bot_idx=idx,
                        )
        return out


class InteractiveWorkbench:
    """Interactive terminal controller for multi_bot_runner.py."""

    def __init__(
        self,
        *,
        run_id: str,
        root_dir: Path,
        log_root: Path,
        runtime_root: Path,
        bot_prefix: str,
        bot_entries: Sequence[Tuple[int, Dict[str, Any], Path, Path, Path]],
        bot_procs: Dict[int, subprocess.Popen],
        bot_logs: Dict[int, Any],
        results: Dict[int, int],
        anchors: Sequence[Tuple[int, int]],
        spread: bool,
        min_dist: float,
        keep_connected: bool,
        server_log_path: Optional[Path],
        mc_log_path: Optional[Path],
        summarizer: Callable[..., Dict[str, Any]],
        rcon_cls: Any = None,
        client_cls: Any = None,
        locate_biome_fn: Any = None,
        verify_safe_fn: Any = None,
    ) -> None:
        self.run_id = run_id
        self.root_dir = Path(root_dir)
        self.log_root = Path(log_root)
        self.runtime_root = Path(runtime_root)
        self.bot_prefix = bot_prefix
        self.bot_entries = {int(idx): (cfg, sd, ld, cfg_path) for idx, cfg, sd, ld, cfg_path in bot_entries}
        self.bot_procs = bot_procs
        self.bot_logs = bot_logs
        self.results = results
        self.anchors = {int(idx): anchors[i] for i, (idx, *_rest) in enumerate(bot_entries)}
        self.spread = bool(spread)
        self.min_dist = float(min_dist)
        self.keep_connected = bool(keep_connected)
        self.server_log_path = server_log_path
        self.mc_log_path = mc_log_path
        self.summarizer = summarizer
        self.rcon_cls = rcon_cls
        self.client_cls = client_cls
        self.locate_biome_fn = locate_biome_fn
        self.verify_safe_fn = verify_safe_fn

        self.hub = MixedLogHub(
            run_log_dir=self.log_root / self.run_id,
            bot_indices=sorted(self.bot_entries),
            bot_prefix=self.bot_prefix,
            server_log_path=server_log_path,
            mc_log_path=mc_log_path,
        )
        self.stop_requested = False
        self._cmd_queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stdin_started = False

    def start_stdin_reader(self) -> None:
        if self._stdin_started:
            return
        self._stdin_started = True

        def _reader() -> None:
            while not self.stop_requested:
                try:
                    line = sys.stdin.readline()
                except Exception:
                    self._cmd_queue.put(None)
                    break
                if line == "":
                    self._cmd_queue.put(None)
                    break
                self._cmd_queue.put(line.rstrip("\r\n"))

        t = threading.Thread(target=_reader, name="wb-stdin", daemon=True)
        t.start()

    def print_banner(self) -> None:
        print(
            "============================================================================\n"
            f"[BotSleep Test Workbench] run_id={self.run_id} | bots={len(self.bot_entries)}\n"
            "  Commands:\n"
            "    stop                  - Stop all bots and exit cleanly\n"
            "    stop <bot_ID>         - Stop one bot (e.g. stop bot_8)\n"
            "    restart <bot_ID>      - Wipe bot state/data & restart fresh (e.g. restart bot_8)\n"
            "    savelog [path]        - Export unlocked snapshot (logs, SQLite DBs, summary)\n"
            "    status                - Show live status table for all bots\n"
            "    filter <all|llm|api|mc|bot|quiet> | watch <all|bot_ID> | help\n"
            "============================================================================",
            flush=True,
        )

    def _terminate_bot(self, idx: int, timeout_s: float = 5.0) -> None:
        proc = self.bot_procs.get(idx)
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
            deadline = time.time() + timeout_s
            while time.time() < deadline and proc.poll() is None:
                time.sleep(0.2)
            if proc.poll() is None:
                if os.name == "nt" and getattr(proc, "pid", None):
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(int(proc.pid))],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=10,
                        check=False,
                    )
                else:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    pass
        fh = self.bot_logs.pop(idx, None)
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass

    def _reset_ingame_and_respread(self, idx: int, cfg: Dict[str, Any]) -> str:
        if not self.spread or self.rcon_cls is None or self.client_cls is None:
            return "rcon_skipped"
        rcfg = dict(cfg.get("rcon") or {})
        agent_cfg = cfg["agent"]
        api_cfg = cfg["mc_api"]
        bot_name = str(agent_cfg["name"])
        rcon = self.rcon_cls(
            str(rcfg.get("host") or "127.0.0.1"),
            int(rcfg.get("port") or 25575),
            str(rcfg.get("password") or ""),
        )
        client = self.client_cls(
            api_cfg["base_url"],
            username=bot_name,
            password=agent_cfg.get("password", ""),
            timeout_seconds=float(api_cfg.get("timeout_seconds", 15)),
        )
        try:
            rcon.command(f"clear {bot_name}")
            rcon.command(f"effect clear {bot_name}")
            rcon.command(f"xp set {bot_name} 0 levels")
            rcon.command(f"xp set {bot_name} 0 points")
            rcon.command(f"advancement revoke {bot_name} everything")
            status = client.login(max_wait_seconds=35, retry_rate_limit=True, max_login_attempts=5)
            gx, gz = self.anchors.get(idx, (0, 0))
            other_positions = [
                st.get("pos")
                for oid, st in self.hub.bot_states.items()
                if oid != idx and isinstance(st.get("pos"), (list, tuple)) and len(st.get("pos")) >= 3
            ]
            candidates: List[Tuple[int, int]] = []
            if self.locate_biome_fn is not None:
                for biome in ("minecraft:forest", "minecraft:birch_forest", "minecraft:taiga", "minecraft:plains"):
                    loc = self.locate_biome_fn(rcon, gx, gz, biome)
                    if loc is not None:
                        candidates.append(loc)
            candidates.extend([(gx, gz), (gx + 500, gz + 500), (gx - 500, gz - 500), (6000, 0), (-6000, 0), (0, 6000), (0, -6000)])
            chosen_pos = status.get("pos")
            for require_trees in (True, False):
                found = False
                for cx, cz in candidates:
                    if any(
                        ((cx - float(p[0])) ** 2 + (cz - float(p[2])) ** 2) ** 0.5 < self.min_dist
                        for p in other_positions
                    ):
                        continue
                    for mr, ox, oz in ((20, 0, 0), (36, 12, 0), (48, 0, -16), (96, 24, 24)):
                        resp = rcon.command(f"spreadplayers {cx + ox} {cz + oz} 2 {mr} false {bot_name}")
                        if "Spread" in resp:
                            time.sleep(0.8)
                            st_after = client.get_status(timeout_seconds=10).get("result", {})
                            landed = st_after.get("pos")
                            if isinstance(landed, (list, tuple)) and len(landed) >= 3 and any(
                                ((float(landed[0]) - float(p[0])) ** 2 + (float(landed[2]) - float(p[2])) ** 2) ** 0.5 < self.min_dist
                                for p in other_positions
                            ):
                                continue
                            if self.verify_safe_fn is None or self.verify_safe_fn(client, st_after, require_trees=require_trees):
                                chosen_pos = landed or chosen_pos
                                found = True
                                break
                    if found:
                        break
                if found:
                    break
            if isinstance(chosen_pos, (list, tuple)) and len(chosen_pos) >= 3:
                import math

                rcon.command(
                    f"spawnpoint {bot_name} {int(math.floor(float(chosen_pos[0])))} "
                    f"{int(math.ceil(float(chosen_pos[1])))} {int(math.floor(float(chosen_pos[2])))}"
                )
            client.save_session(api_cfg["session_file"])
            return f"pos={chosen_pos}"
        except Exception as exc:
            return f"rcon_warn={exc}"
        finally:
            try:
                client.close()
            except Exception:
                pass
            try:
                rcon.disconnect()
            except Exception:
                pass

    def restart_bot(self, idx: int) -> str:
        """Stop `bot_i`, wipe its local SQLite/session/log state, reset in-game state, and relaunch."""
        if idx not in self.bot_entries:
            return f"[RESTART] Unknown bot index: {idx}"
        cfg, state_dir, log_dir, cfg_path = self.bot_entries[idx]
        bot_name = f"{self.bot_prefix}{idx}"
        print(f"[RESTART] Stopping bot_{idx} ({bot_name})...", flush=True)
        self._terminate_bot(idx)
        self.results.pop(idx, None)

        # Wipe persisted SQLite/WAL/session state
        if state_dir.exists():
            shutil.rmtree(state_dir, ignore_errors=True)
        state_dir.mkdir(parents=True, exist_ok=True)

        # Archive old logs out of bot_i/ so restarted run starts clean without stale files
        if log_dir.is_dir():
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            archive_dir = self.log_root / self.run_id / "restarts" / f"bot_{idx}_{ts}"
            moved = 0
            for item in list(log_dir.iterdir()):
                if item.is_file():
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(item), str(archive_dir / item.name))
                    moved += 1

        self.hub.reset_bot(idx)
        ingame_info = self._reset_ingame_and_respread(idx, cfg)

        log_dir.mkdir(parents=True, exist_ok=True)
        fh = (log_dir / "stdout.log").open("w", encoding="utf-8", buffering=1)
        self.bot_logs[idx] = fh
        cmd = [sys.executable, "-u", "main.py", "--config", str(cfg_path)]
        if self.keep_connected:
            cmd.append("--keep-connected")
        proc = subprocess.Popen(cmd, cwd=str(self.root_dir), stdout=fh, stderr=subprocess.STDOUT)
        self.bot_procs[idx] = proc
        msg = f"[RESTART] bot_{idx} ({bot_name}) wiped & restarted pid={proc.pid} ({ingame_info})"
        print(msg, flush=True)
        return msg

    def handle_command(self, line: str) -> None:
        parts = line.strip().split(None, 1)
        if not parts:
            return
        cmd = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in {"help", "?"}:
            self.print_banner()
            return

        if cmd in {"stop", "quit", "exit"}:
            if arg and cmd == "stop":
                idx = resolve_bot_index(arg, self.bot_entries.keys(), bot_prefix=self.bot_prefix)
                if idx is None:
                    print(f"[STOP] Unknown bot: {arg}", flush=True)
                    return
                self._terminate_bot(idx)
                self.results[idx] = 0
                print(f"[STOP] Stopped bot_{idx} ({self.bot_prefix}{idx})", flush=True)
                return
            print("[STOP] Stopping all bots and exiting workbench...", flush=True)
            self.stop_requested = True
            for idx in sorted(list(self.bot_procs)):
                self._terminate_bot(idx)
                self.results.setdefault(idx, 0)
            return

        if cmd == "restart":
            if not arg:
                print("[RESTART] Usage: restart <bot_ID> (e.g. restart bot_8)", flush=True)
                return
            idx = resolve_bot_index(arg, self.bot_entries.keys(), bot_prefix=self.bot_prefix)
            if idx is None:
                print(f"[RESTART] Unknown bot: {arg}", flush=True)
                return
            self.restart_bot(idx)
            return

        if cmd == "savelog":
            if arg:
                raw_path = arg.strip("\"'")
                p = Path(raw_path)
                target = p if p.is_absolute() else (self.root_dir / p)
            else:
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                target = self.log_root / self.run_id / "snapshots" / f"snap_{ts}"
            print(f"[SAVELOG] Exporting unlocked snapshot -> {target} ...", flush=True)
            manifest = create_unlocked_snapshot(
                target,
                run_log_dir=self.log_root / self.run_id,
                runtime_run_dir=self.runtime_root / self.run_id,
                server_log_path=self.server_log_path,
                mc_log_path=self.mc_log_path,
                mixed_lines=list(self.hub.history),
                summarizer=self.summarizer,
            )
            print(
                f"[SAVELOG] Ready (unlocked): {manifest['snapshot_dir']} "
                f"(files={manifest['file_count']}, warnings={len(manifest['warnings'])})",
                flush=True,
            )
            if manifest["warnings"]:
                for w in manifest["warnings"][:5]:
                    print(f"[SAVELOG WARN] {w}", flush=True)
            return

        if cmd in {"status", "ps"}:
            print("=== LIVE BOT STATUS ===", flush=True)
            for idx in sorted(self.bot_entries):
                proc = self.bot_procs.get(idx)
                rc = proc.poll() if proc is not None else self.results.get(idx)
                state = f"ALIVE pid={proc.pid}" if (proc is not None and rc is None) else f"EXITED rc={rc}"
                st = self.hub.bot_states.get(idx) or {}
                pos = [round(float(v), 1) for v in (st.get("pos") or [])[:3]]
                print(
                    f"  bot_{idx} ({self.bot_prefix}{idx}): {state} | score={st.get('comp_score', 0)} "
                    f"| hp={st.get('hp', '?')} food={st.get('food', '?')} | pos={pos} "
                    f"| {st.get('branch', '-')}: {st.get('goal', '-')} | out={st.get('out', '-')}",
                    flush=True,
                )
            return

        if cmd == "filter":
            mode = arg.lower() or "all"
            if mode not in _VALID_FILTERS:
                print(f"[FILTER] Choose one of: {', '.join(sorted(_VALID_FILTERS))}", flush=True)
                return
            self.hub.filter_mode = mode
            print(f"[FILTER] mode={mode}", flush=True)
            return

        if cmd == "watch":
            if not arg or arg.lower() == "all":
                self.hub.watch_bot = None
                print("[WATCH] Showing all bots", flush=True)
                return
            idx = resolve_bot_index(arg, self.bot_entries.keys(), bot_prefix=self.bot_prefix)
            if idx is None:
                print(f"[WATCH] Unknown bot: {arg}", flush=True)
                return
            self.hub.watch_bot = idx
            print(f"[WATCH] Focused on bot_{idx}", flush=True)
            return

        print(f"[WORKBENCH] Unknown command '{cmd}'. Type 'help' for commands.", flush=True)

    def poll_step(self) -> None:
        while True:
            try:
                item = self._cmd_queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                continue
            self.handle_command(item)
            if self.stop_requested:
                return
        for ln in self.hub.poll():
            print(ln, flush=True)
