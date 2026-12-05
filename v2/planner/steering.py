"""L4 Operator Steering: blackboard state, candidate pinning/filtering, and compact LLM prompt injection."""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional

from v2.bt.blackboard import Blackboard


def default_steering_state() -> Dict[str, Any]:
    return {
        "pinned": None,
        "banned_goals": [],
        "forbid_surface_return": False,
        "operator_note": "",
        "updated_at": 0.0,
    }


def normalize_steering_state(raw: Any) -> Dict[str, Any]:
    out = default_steering_state()
    if not isinstance(raw, dict):
        return out
    pinned = raw.get("pinned")
    if isinstance(pinned, dict) and str(pinned.get("goal") or "").strip():
        exp = pinned.get("expires_at")
        if exp is None or float(exp) > time.time():
            goal = str(pinned["goal"]).strip()
            item = str(pinned.get("item") or "").strip()
            count = max(1, int(pinned.get("count") or 1))
            target_y = pinned.get("target_y")
            out["pinned"] = {
                "goal": goal,
                "item": item,
                "count": count,
                "target_y": int(target_y) if target_y is not None else None,
                "mode": "force" if str(pinned.get("mode") or "").lower() == "force" else "recommend",
                "expires_at": float(exp) if exp is not None else None,
            }
    banned = raw.get("banned_goals")
    if isinstance(banned, (list, tuple, set)):
        seen: List[str] = []
        for g in banned:
            s = str(g or "").strip()
            if s and s not in seen:
                seen.append(s)
        out["banned_goals"] = seen[:32]
    out["forbid_surface_return"] = bool(raw.get("forbid_surface_return", False))
    out["operator_note"] = str(raw.get("operator_note") or "").strip()[:300]
    out["updated_at"] = float(raw.get("updated_at") or 0.0)
    return out


def get_steering(bb: Blackboard) -> Dict[str, Any]:
    state = normalize_steering_state(bb.get("operator_steering"))
    return state


def set_steering(
    bb: Blackboard,
    data: Optional[Dict[str, Any]],
    *,
    writer: str = "telemetry_control",
) -> Dict[str, Any]:
    state = normalize_steering_state(data)
    state["updated_at"] = time.time()
    bb.set("operator_steering", state, writer=writer)
    bb.set("forbid_surface_return", bool(state["forbid_surface_return"]), writer=writer)
    return state


def is_goal_banned(steering: Dict[str, Any], goal: str, item: str) -> bool:
    banned = set(steering.get("banned_goals") or ())
    if not banned:
        return False
    return bool(
        goal in banned
        or item in banned
        or f"{goal}:{item}" in banned
        or (goal == "select_task" and item in banned)
    )


def format_steering_prompt(bb: Blackboard) -> str:
    """Format a compact <=350-byte OPERATOR_STEERING directive for LLM context, or '' if inactive."""
    st = get_steering(bb)
    parts: List[str] = []
    pinned = st.get("pinned")
    if isinstance(pinned, dict):
        if pinned["goal"] == "select_task":
            parts.append(f'pin=select_task("{pinned["item"]}")')
        else:
            extra = f",y={pinned['target_y']}" if pinned.get("target_y") is not None else ""
            parts.append(f"pin={pinned['goal']}({pinned['item']}x{pinned['count']}{extra})")
    if st.get("forbid_surface_return"):
        parts.append("forbid_surface_return=true")
    if st.get("banned_goals"):
        parts.append("ban=" + ",".join(st["banned_goals"][:8]))
    if st.get("operator_note"):
        parts.append("note=" + json.dumps(st["operator_note"], ensure_ascii=False))
    if not parts:
        return ""
    text = "OPERATOR_STEERING: " + " | ".join(parts)
    if len(text.encode("utf-8")) > 380:
        text = text.encode("utf-8")[:377].decode("utf-8", errors="ignore") + "..."
    return text


def apply_steering_candidates(
    candidates: List[Any],
    bb: Blackboard,
    *,
    horizon_cls: Any,
    catalogue: Any,
    competition: Any = None,
    limit: int = 5,
) -> List[Any]:
    """Filter banned candidates and pin any active operator recommendation at #1 (after corpse recovery)."""
    st = get_steering(bb)
    banned = st.get("banned_goals") or []
    filtered = [c for c in candidates if not is_goal_banned(st, c.goal, c.item)] if banned else list(candidates)

    pinned = st.get("pinned")
    if not isinstance(pinned, dict):
        return filtered[:limit]

    p_goal = str(pinned["goal"])
    p_item = str(pinned.get("item") or "")
    p_count = int(pinned.get("count") or 1)

    if is_goal_banned(st, p_goal, p_item):
        return filtered[:limit]

    # Auto-retire completed pinned goal so it does not loop forever once achieved
    if p_goal == "select_task" and competition is not None:
        if p_item in competition.completed_ids:
            st["pinned"] = None
            set_steering(bb, st, writer="steering")
            return filtered[:limit]
        entry = competition.catalog.get(p_item)
        if entry is None or entry.classification == "excluded":
            return filtered[:limit]
        if hasattr(competition, "is_eligible") and not competition.is_eligible(p_item):
            return filtered[:limit]
    elif p_goal in {"acquire", "mine"} and p_item and bb.inventory_counts.get(p_item, 0) >= p_count:
        st["pinned"] = None
        set_steering(bb, st, writer="steering")
        return filtered[:limit]
    elif p_goal == "enter_nether" and bb.dimension == "the_nether":
        st["pinned"] = None
        set_steering(bb, st, writer="steering")
        return filtered[:limit]

    corpse_head = [c for c in filtered if getattr(c, "priority_tag", "") == "CORPSE_RECOVERY"]
    rest = [c for c in filtered if getattr(c, "priority_tag", "") != "CORPSE_RECOVERY"]

    match = next((c for c in rest if c.goal == p_goal and c.item == p_item), None)
    if match is not None:
        rest = [c for c in rest if not (c.goal == p_goal and c.item == p_item)]
        pin_cand = horizon_cls(
            match.goal,
            match.item,
            match.count if p_goal == "select_task" else p_count,
            match.est_steps,
            "OPERATOR_PIN",
            points=match.points,
        )
    else:
        pts = 0
        est = 8
        if p_goal == "select_task" and competition is not None:
            entry = competition.catalog.get(p_item)
            pts = int(entry.points) if entry is not None else 0
            est = 10
        elif p_item:
            est = max(1, int(catalogue.estimate_steps(p_item, p_count, bb.inventory_counts)))
        pin_cand = horizon_cls(p_goal, p_item or p_goal, p_count, est, "OPERATOR_PIN", points=pts)

    return (corpse_head + [pin_cand] + rest)[:limit]


def apply_control_command(
    cmd: Dict[str, Any],
    *,
    bb: Blackboard,
    db: Any = None,
    compiler: Any = None,
    comp_mgr: Any = None,
    goal_mount: Any = None,
    replan_node: Any = None,
) -> Dict[str, Any]:
    """Execute one queued telemetry control command synchronously on the BT main thread."""
    op = str(cmd.get("op") or cmd.get("action") or "").strip().lower()
    st = get_steering(bb)

    def _persist() -> None:
        nonlocal st
        st = set_steering(bb, st, writer="telemetry_control")
        if db is not None:
            db.save_checkpoint("operator_steering", st)

    if op == "pause":
        bb.paused = True
        return {"ok": True, "op": op, "paused": True}

    if op == "resume":
        bb.paused = False
        return {"ok": True, "op": op, "paused": False}

    if op == "clear_steering":
        st = default_steering_state()
        _persist()
        return {"ok": True, "op": op, "steering": st}

    if op == "set_note":
        note = str(cmd.get("note") or "").strip()
        st["operator_note"] = "" if note.lower() == "clear" else note[:300]
        _persist()
        return {"ok": True, "op": op, "operator_note": st["operator_note"]}

    if op == "set_forbid_surface":
        st["forbid_surface_return"] = bool(cmd.get("enabled", True))
        _persist()
        return {"ok": True, "op": op, "forbid_surface_return": st["forbid_surface_return"]}

    if op == "ban_goals":
        raw_goals = cmd.get("goals") or []
        if isinstance(raw_goals, str):
            raw_goals = [raw_goals]
        banned = list(st.get("banned_goals") or [])
        for g in raw_goals:
            s = str(g or "").strip()
            if s and s not in banned:
                banned.append(s)
        st["banned_goals"] = banned[:32]
        _persist()
        return {"ok": True, "op": op, "banned_goals": st["banned_goals"]}

    if op == "unban_goals":
        raw_goals = cmd.get("goals") or []
        if isinstance(raw_goals, str):
            raw_goals = [raw_goals]
        if "all" in raw_goals:
            st["banned_goals"] = []
        else:
            drop = {str(g or "").strip() for g in raw_goals}
            st["banned_goals"] = [g for g in (st.get("banned_goals") or []) if g not in drop]
        _persist()
        return {"ok": True, "op": op, "banned_goals": st["banned_goals"]}

    if op == "release_cooldown":
        tid = str(cmd.get("task_id") or "all").strip()
        if comp_mgr is not None:
            if tid == "all":
                comp_mgr.deferred_until.clear()
            else:
                comp_mgr.deferred_until.pop(tid, None)
            if hasattr(comp_mgr, "_persist"):
                comp_mgr._persist()
        return {"ok": True, "op": op, "task_id": tid}

    if op == "add_landmark":
        kind = str(cmd.get("kind") or "lava_cave").strip()
        name = str(cmd.get("name") or f"{kind}_{int(time.time())}").strip()
        dim = str(cmd.get("dimension") or bb.dimension or "overworld").strip()
        pos = (int(cmd["x"]), int(cmd["y"]), int(cmd["z"]))
        if db is not None:
            db.save_landmark(dim, kind, name, pos)
            if kind == "lava_cave":
                db.save_landmark(dim, "lava_cave", "latest", pos)
        return {"ok": True, "op": op, "kind": kind, "name": name, "pos": list(pos), "dim": dim}

    if op == "replan":
        if comp_mgr is not None and comp_mgr.active_task_id is not None:
            comp_mgr.force_exit_task("telemetry_replan")
        if goal_mount is not None:
            goal_mount.mount(None, bb)
        bb.set("force_replan_break_cooldown", True, writer="telemetry_control")
        if replan_node is not None:
            replan_node._submit_cooldown_until = 0.0
            replan_node._same_pos_cooldown_until = 0.0
        return {"ok": True, "op": op, "unmounted": True}

    if op in {"recommend", "steer", "force"}:
        goal = str(cmd.get("goal") or "").strip()
        item = str(cmd.get("item") or cmd.get("task_id") or "").strip()
        if not goal:
            goal = "select_task" if ":" in item else "acquire"
        if goal == "select_task" and not item:
            return {"ok": False, "op": op, "error": "missing_task_id"}
        count = max(1, int(cmd.get("count") or 1))
        mode = "force" if (op == "force" or str(cmd.get("mode") or "").lower() == "force") else "recommend"
        target_y = cmd.get("target_y")
        ttl_s = cmd.get("ttl_seconds")
        expires_at = (time.time() + float(ttl_s)) if ttl_s is not None else None
        st["pinned"] = {
            "goal": goal,
            "item": item,
            "count": count,
            "target_y": int(target_y) if target_y is not None else None,
            "mode": mode,
            "expires_at": expires_at,
        }
        if "note" in cmd and cmd["note"] is not None:
            st["operator_note"] = str(cmd["note"]).strip()[:300]
        if "forbid_surface_return" in cmd:
            st["forbid_surface_return"] = bool(cmd["forbid_surface_return"])
        if goal == "select_task" and comp_mgr is not None:
            comp_mgr.deferred_until.pop(item, None)
        _persist()

        res: Dict[str, Any] = {"ok": True, "op": op, "mode": mode, "pinned": st["pinned"]}
        if mode == "force" and compiler is not None and goal_mount is not None:
            if goal == "select_task":
                if comp_mgr is not None and comp_mgr.active_task_id is not None and comp_mgr.active_task_id != item:
                    comp_mgr.force_exit_task("telemetry_force_switch")
                goal_mount.mount(None, bb)
                task, c_res = compiler.compile_tool_call("select_task", {"task_id": item}, bb)
            else:
                if comp_mgr is not None and comp_mgr.active_task_id is not None:
                    comp_mgr.force_exit_task("telemetry_force_goal")
                goal_mount.mount(None, bb)
                args: Dict[str, Any] = {"goal": goal, "item": item, "count": count}
                if target_y is not None:
                    args["target_y"] = int(target_y)
                task, c_res = compiler.compile_tool_call("run_goal", args, bb)
            if task is not None:
                goal_mount.mount(task, bb)
                bb.last_failure_reason = ""
            res["compile_result"] = c_res
        elif bool(cmd.get("interrupt")):
            if comp_mgr is not None and comp_mgr.active_task_id is not None:
                comp_mgr.force_exit_task("telemetry_interrupt_recommend")
            if goal_mount is not None:
                goal_mount.mount(None, bb)
            bb.set("force_replan_break_cooldown", True, writer="telemetry_control")
            if replan_node is not None:
                replan_node._submit_cooldown_until = 0.0
                replan_node._same_pos_cooldown_until = 0.0
        return res

    return {"ok": False, "op": op, "error": f"unknown_op:{op}"}
