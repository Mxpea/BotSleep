"""L4 DepsPlanner + AsyncLLMReplanNode: <= 6.6KB cognitive loop plugged non-blockingly into L2 BT."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from v2.tasks import tunnel_heading
from v2.bt.blackboard import Blackboard
from v2.bt.goal_mount import ActiveGoalMount
from v2.bt.kernel import Node, Status
from v2.domain import PICKAXE_TIERS, dist3
from v2.planner.compactor import SemanticCompactor
from v2.planner.deps_explainer import DepsExplainer
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.planner.llm_client import LLMResponse, OpenAIBrain
from v2.planner.model_worker import SerialModelWorker
from v2.planner.skill_retriever import BM25SkillRetriever


BASE_SYSTEM_PROMPT = (
    "You are BotSleep v2 cognitive planner. Choose ONE tool call per turn.\n"
    "Rules: never invent tools; respect PendingUnknown freeze (call wait only); "
    "prioritize PORTAL_GATE_READY EnterNether when iron_pickaxe or 4 iron_ingot ready; "
    "in competition mode score only via server /advancements. "
    "In competition mode, when active=None you MUST call select_task(task_id) from CANDIDATES "
    "even with empty inventory (L3 auto-gathers wood/tools); never call update_progress when active=None. "
    "Prioritize deterministic underground mining achievements (smelt_iron -> iron_tools -> obtain_armor -> mine_diamond -> shiny_gear) "
    "over random surface/mob tasks, especially while underground."
)


class DepsPlanner:
    """Assembles <= 6,600-byte DEPS prompt payloads and compiles model decisions into L3 Tasks."""

    MAX_REQUEST_BYTES = 6600

    def __init__(
        self,
        brain: Optional[OpenAIBrain],
        compiler: IntentCompiler,
        horizon: HorizonSelector,
        *,
        retriever: Optional[BM25SkillRetriever] = None,
        explainer: Optional[DepsExplainer] = None,
        compactor: Optional[SemanticCompactor] = None,
    ) -> None:
        self.brain = brain
        self.compiler = compiler
        self.horizon = horizon
        self.retriever = retriever or BM25SkillRetriever()
        self.explainer = explainer or DepsExplainer()
        self.compactor = compactor or SemanticCompactor(keep_pairs=2)
        self._last_opp_scan_at: float = 0.0
        self._last_opp_scan_pos: Optional[Tuple[float, float, float]] = None
        self._last_opp_scan_dim: Optional[str] = None

    @staticmethod
    def _as_coord3(raw: Any) -> Optional[Tuple[int, int, int]]:
        if isinstance(raw, (list, tuple)) and len(raw) == 3:
            return (int(raw[0]), int(raw[1]), int(raw[2]))
        return None

    def _refresh_opportunity_signals(self, bb: Blackboard) -> None:
        """Throttled single-query sensor/loot scanner populating nearby_sculk_sensor and nearby_loot_chest."""
        if bb.get("pending_frozen"):
            return
        ctx = getattr(self.compiler, "ctx", None)
        gw = getattr(ctx, "gateway", None) if ctx is not None else None
        if gw is None or not hasattr(gw, "scan_blocks"):
            return

        now = time.monotonic()
        cur_pos = bb.pos
        if (
            self._last_opp_scan_pos is not None
            and bb.dimension == self._last_opp_scan_dim
            and (now - self._last_opp_scan_at) < 10.0
            and dist3(cur_pos, self._last_opp_scan_pos) < 12.0
        ):
            return

        try:
            rows = gw.scan_blocks(
                bb.dimension,
                ["sculk_sensor", "calibrated_sculk_sensor", "chest", "barrel"],
                radius=24,
                limit=12,
            )
        except Exception:
            return
        if not isinstance(rows, list):
            return

        self._last_opp_scan_at = now
        self._last_opp_scan_pos = cur_pos
        self._last_opp_scan_dim = bb.dimension

        owned: Set[Tuple[int, int, int]] = set()
        for slot in ("outpost_chest", "nether_outpost_chest"):
            c = self._as_coord3(bb.get(slot))
            if c is not None:
                owned.add(c)
        for raw in bb.get("owned_chest_coords") or ():
            c = self._as_coord3(raw)
            if c is not None:
                owned.add(c)
        db = getattr(gw, "db", None)
        if db is not None and hasattr(db, "list_landmarks"):
            for kind in ("outpost_chest", "nether_outpost_chest", "chest"):
                lm_rows = db.list_landmarks(bb.dimension, kind=kind)
                if isinstance(lm_rows, list):
                    for lm in lm_rows:
                        c = self._as_coord3(lm.get("pos") if isinstance(lm, dict) else None)
                        if c is not None:
                            owned.add(c)

        looted: Set[Tuple[int, int, int]] = set()
        now_wall = time.time()
        raw_looted = bb.get("looted_chests")
        if isinstance(raw_looted, dict):
            for key, ts in raw_looted.items():
                if not isinstance(ts, (int, float)):
                    continue
                if isinstance(key, tuple) and len(key) == 2 and isinstance(key[0], str):
                    if key[0] != bb.dimension:
                        continue
                    c = self._as_coord3(key[1])
                else:
                    c = self._as_coord3(key)
                if c is not None and (now_wall - float(ts)) < 600.0:
                    looted.add(c)
        elif isinstance(raw_looted, (list, set, tuple)):
            for item in raw_looted:
                c = self._as_coord3(item)
                if c is not None:
                    looted.add(c)

        has_sculk = False
        has_loot = False
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "")
            if name in {"sculk_sensor", "calibrated_sculk_sensor"}:
                has_sculk = True
            elif name in {"chest", "barrel"}:
                coord = self._as_coord3(row.get("pos"))
                if coord is not None and coord not in owned and coord not in looted:
                    has_loot = True

        bb.set("nearby_sculk_sensor", has_sculk, writer="deps_planner")
        bb.set("nearby_loot_chest", has_loot, writer="deps_planner")

    def _state_tags(self, bb: Blackboard) -> List[str]:
        tags: List[str] = [self.compiler.objective]
        inv = bb.inventory_counts
        if bb.get("pending_frozen"):
            tags.extend(["unknown", "pending", "frozen"])
        if self.horizon.is_portal_gate_ready(bb):
            tags.extend(["portal_ready", "nether", "lava", "speedrun"])
        elif inv.get("stone_pickaxe", 0) > 0:
            tags.extend(["iron", "smelt", "mining"])
        elif inv.get("wooden_pickaxe", 0) > 0:
            tags.extend(["stone", "furnace"])
        else:
            tags.extend(["opening", "wood"])
        if bb.last_failure_reason:
            tags.append(bb.last_failure_reason.split(":")[0])
        return tags

    def _compact_world_snapshot(self, bb: Blackboard) -> str:
        top_inv = sorted(bb.inventory_counts.items(), key=lambda kv: -kv[1])[:12]
        inv_str = ", ".join(f"{k}:{v}" for k, v in top_inv) or "empty"
        pos = [round(v, 1) for v in bb.pos]
        comp_str = ""
        if self.compiler.objective == "competition" and self.compiler.competition is not None:
            snap = self.compiler.competition.snapshot()
            comp_str = f" comp_score={snap['total_score']} active={snap['active_task_id']} comp_done={snap['completed_count']}"
        return (
            f"STATE: dim={bb.dimension} pos={pos} hp={bb.health:.1f} food={bb.food} ox={bb.oxygen}"
            f"{comp_str} inv=[{inv_str}]"
        )

    def build_request_payload(
        self,
        bb: Blackboard,
        *,
        needs_ai: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Build OpenAI (messages, tools) strictly bounded to <= 6,600 serialized UTF-8 bytes."""
        review = bb.get("mining_heading_review")
        if review:
            options = [*review["candidates"], "keep"]
            tool = {"type": "function", "function": {
                "name": "review_mining_heading", "description": "Confirm one safe new heading or keep the current heading.",
                "parameters": {"type": "object", "properties": {
                    "request_id": {"type": "string", "enum": [review["id"]]},
                    "direction": {"type": "string", "enum": options},
                }, "required": ["request_id", "direction"]},
            }}
            return [{"role": "system", "content": "Review the blocked mine face. Change heading only when the current "
                     "course and its short bypass are exhausted. Choose keep if evidence is insufficient. Use the tool."},
                    {"role": "user", "content": json.dumps(review)}], [tool]
        self._refresh_opportunity_signals(bb)
        if self.compiler.objective == "competition":
            has_active_task = bool(
                self.compiler.competition is not None and self.compiler.competition.active_task_id is not None
            )
        else:
            has_active_task = bool(bb.active_goal_name)
        tools = self.compiler.tool_schemas(needs_ai=needs_ai, has_active_task=has_active_task)
        tools_bytes = len(json.dumps(tools, ensure_ascii=False).encode("utf-8"))

        tags = self._state_tags(bb)
        query = f"{bb.dimension} {bb.last_failure_reason} {' '.join(tags)}"
        kb_budget = max(400, min(1400, self.MAX_REQUEST_BYTES - tools_bytes - 2800))
        kb_text = self.retriever.format_context(query, tags=tags, top_k=3, max_bytes=kb_budget)

        sys_text = BASE_SYSTEM_PROMPT
        if kb_text:
            sys_text = f"{BASE_SYSTEM_PROMPT}\n\n{kb_text}"

        snapshot = self._compact_world_snapshot(bb)
        horizon_text = self.horizon.format_top(bb, limit=5)
        card_text = self.compactor.card.to_compact_text(max_bytes=420)
        diag_text = self.explainer.explain(bb) if (needs_ai or bb.last_failure_reason) else ""

        from v2.planner.steering import format_steering_prompt

        user_parts = [snapshot, horizon_text, card_text]
        steer_text = format_steering_prompt(bb)
        if steer_text:
            user_parts.append(steer_text)
        if diag_text:
            user_parts.append(diag_text)
        user_text = "\n".join(user_parts)

        messages: List[Dict[str, Any]] = [{"role": "system", "content": sys_text}]
        messages.extend(self.compactor.history_messages())
        messages.append({"role": "user", "content": user_text})

        # Hard byte-budget enforcement (never breaks tool_call/tool_result pairing!)
        def _payload_bytes(msgs: List[Dict[str, Any]]) -> int:
            return len(json.dumps({"messages": msgs, "tools": tools}, ensure_ascii=False).encode("utf-8"))

        if _payload_bytes(messages) > self.MAX_REQUEST_BYTES:
            # First trim system KB context while preserving exact history pairs
            excess = _payload_bytes(messages) - self.MAX_REQUEST_BYTES + 64
            sys_enc = messages[0]["content"].encode("utf-8")
            keep_sys = max(len(BASE_SYSTEM_PROMPT.encode("utf-8")), len(sys_enc) - excess)
            messages[0]["content"] = sys_enc[:keep_sys].decode("utf-8", errors="ignore")

        if _payload_bytes(messages) > self.MAX_REQUEST_BYTES and len(messages) > 2:
            # Drop oldest complete (assistant, tool) pair atomically if still over budget
            messages = [messages[0], messages[-1]]

        return messages, tools

    def _competition_idle_fallback(
        self,
        bb: Blackboard,
        reason: str,
        *,
        exclude_task_id: Optional[str] = None,
    ) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
        """Auto-mount top executable competition task when LLM stalls in idle."""
        if (
            self.compiler.objective != "competition"
            or self.compiler.competition is None
            or self.compiler.competition.active_task_id is not None
            or bb.active_goal_name
            or bb.get("pending_frozen")
        ):
            return None, None
        cands = self.horizon.select_top(bb, limit=5)
        if not cands:
            exclude = {exclude_task_id} if exclude_task_id else None
            if self.compiler.release_eligible_deferred(bb, exclude=exclude) is not None:
                cands = self.horizon.select_top(bb, limit=5)
        for cand in cands:
            if cand.priority_tag == "OPERATOR_PIN" and cand.goal != "select_task":
                run_args: Dict[str, Any] = {"goal": cand.goal, "item": cand.item, "count": cand.count}
                st_pin = (bb.get("operator_steering") or {}).get("pinned") if isinstance(bb.get("operator_steering"), dict) else None
                if isinstance(st_pin, dict) and st_pin.get("target_y") is not None:
                    run_args["target_y"] = st_pin["target_y"]
                fb_task, fb_res = self.compiler.compile_tool_call("run_goal", run_args, bb)
                if fb_task is not None:
                    return fb_task, {**fb_res, "auto_selected_from": reason}
            if cand.goal == "hunt_food":
                fb_task, fb_res = self.compiler.compile_tool_call(
                    "run_goal",
                    {"goal": "hunt_food", "item": "food", "count": cand.count},
                    bb,
                )
                if fb_task is not None:
                    return fb_task, {**fb_res, "auto_selected_from": reason}
            if cand.goal != "select_task" or (exclude_task_id and cand.item == exclude_task_id):
                continue
            fb_task, fb_res = self.compiler.compile_tool_call("select_task", {"task_id": cand.item}, bb)
            if fb_task is not None:
                return fb_task, {**fb_res, "auto_selected_from": reason}
        # If every visible candidate was excluded or compiler-gated, release an eligible deferred entry and retry.
        exclude = {exclude_task_id} if exclude_task_id else None
        if self.compiler.release_eligible_deferred(bb, exclude=exclude) is not None:
            for cand in self.horizon.select_top(bb, limit=5):
                if cand.goal == "hunt_food":
                    fb_task, fb_res = self.compiler.compile_tool_call(
                        "run_goal",
                        {"goal": "hunt_food", "item": "food", "count": cand.count},
                        bb,
                    )
                    if fb_task is not None:
                        return fb_task, {**fb_res, "auto_selected_from": reason}
                if cand.goal != "select_task" or (exclude_task_id and cand.item == exclude_task_id):
                    continue
                fb_task, fb_res = self.compiler.compile_tool_call("select_task", {"task_id": cand.item}, bb)
                if fb_task is not None:
                    return fb_task, {**fb_res, "auto_selected_from": reason}
        return None, None

    def apply_llm_response(self, resp: LLMResponse, bb: Blackboard) -> Tuple[Optional[Any], Dict[str, Any], LLMResponse]:
        review = bb.get("mining_heading_review")
        call = resp.tool_calls[0] if len(resp.tool_calls) == 1 else None
        if review or (call and call.name == "review_mining_heading"):
            if call and call.name == "review_mining_heading":
                res = tunnel_heading.apply_review(bb, self.compiler.ctx.gateway, call.arguments)
            else:
                res = {"ok": False, "error": "explicit_heading_review_required"}
            return None, res, resp
        if not resp.tool_calls:
            fb_task, fb_res = self._competition_idle_fallback(bb, "empty_tool_calls")
            if fb_task is not None and fb_res is not None:
                return fb_task, fb_res, resp
            return None, {"ok": True, "action": "wait", "content": resp.content[:120]}, resp

        tc = resp.tool_calls[0]
        task, res = self.compiler.compile_tool_call(tc.name, tc.arguments, bb)
        err_code = str(res.get("error") or "")
        _IDLE_FALLBACK_ERRORS = {
            "task_deferred",
            "requires_diamond_pickaxe",
            "requires_nether_dimension",
            "already_completed",
            "no_executable_route",
            "ineligible_or_unknown_task",
        }
        if task is None and (tc.name == "update_progress" or err_code in _IDLE_FALLBACK_ERRORS):
            reason = "idle_update_progress" if tc.name == "update_progress" else err_code
            excl = str(tc.arguments.get("task_id", "") or "") or None if tc.name == "select_task" else None
            fb_task, fb_res = self._competition_idle_fallback(bb, reason, exclude_task_id=excl)
            if fb_task is not None and fb_res is not None:
                task, res = fb_task, fb_res
        elif task is None and tc.name == "end_competition" and res.get("error") == "competition_time_remaining":
            cnt = int(bb.get("early_end_blocked_count", 0) or 0) + 1
            bb.set("early_end_blocked_count", cnt, writer="deps_planner")
            fb_task, fb_res = self._competition_idle_fallback(bb, "early_end_blocked")
            if fb_task is not None and fb_res is not None:
                task, res = fb_task, {**fb_res, "early_end_blocked_count": cnt}
        self.compactor.record_tool_turn(
            call_id=tc.id,
            tool_name=tc.name,
            arguments=tc.arguments,
            result_summary=res,
            succeeded=bool(res.get("ok")),
        )
        return task, res, resp

    def plan_once(self, bb: Blackboard, *, needs_ai: bool = False) -> Tuple[Optional[Any], Dict[str, Any], Optional[LLMResponse]]:
        """Execute one planning step: LLM if enabled, else deterministic HorizonSelector fallback."""
        if self.brain is None and bb.get("mining_heading_review"):
            tunnel_heading.keep_heading(bb)
            return None, {"ok": True, "action": "keep_heading", "reason": "no_model"}, None
        self._refresh_opportunity_signals(bb)
        if self.brain is None:
            top = self.horizon.select_top(bb, limit=1)
            if (
                not top
                and self.compiler.objective == "competition"
                and self.compiler.competition is not None
                and not bb.get("pending_frozen")
            ):
                if self.compiler.release_eligible_deferred(bb) is not None:
                    top = self.horizon.select_top(bb, limit=1)
            if not top:
                return None, {"ok": True, "action": "wait"}, None
            cand = top[0]
            if cand.goal == "select_task":
                task, res = self.compiler.compile_tool_call("select_task", {"task_id": cand.item}, bb)
            else:
                task, res = self.compiler.compile_tool_call("run_goal", {"goal": cand.goal, "item": cand.item, "count": cand.count}, bb)
            return task, res, None

        messages, tools = self.build_request_payload(bb, needs_ai=needs_ai)
        resp = self.brain.chat(messages, tools=tools)
        return self.apply_llm_response(resp, bb)


class AsyncLLMReplanNode(Node):
    """Non-blocking L2 BT leaf that polls SerialModelWorker and mounts compiled L3 Tasks."""

    def __init__(
        self,
        planner: DepsPlanner,
        goal_mount: ActiveGoalMount,
        worker: Optional[SerialModelWorker] = None,
    ) -> None:
        super().__init__("AsyncLLMReplanNode")
        self.planner = planner
        self.goal_mount = goal_mount
        self.worker = worker or SerialModelWorker()
        self._context_version: int = 0
        self.last_response: Optional[LLMResponse] = None
        self._error_streak: int = 0
        self._next_retry_at: float = 0.0
        self._last_replan_pos: Optional[Tuple[float, float, float]] = None
        self._last_replan_inv: Optional[Tuple[Tuple[str, int], ...]] = None
        self._same_pos_replan_streak: int = 0
        self._same_pos_cooldown_until: float = 0.0
        self._last_submit_pos: Optional[Tuple[float, float, float]] = None
        self._last_submit_inv: Optional[Tuple[Tuple[str, int], ...]] = None
        self._submit_same_pos_streak: int = 0
        self._submit_cooldown_until: float = 0.0
        self._in_flight_inv: Optional[Tuple[Tuple[str, int], ...]] = None
        self._last_stop_reason: str = ""
        self._last_discarded_info: Optional[Dict[str, Any]] = None
        self._failed_goal_streaks: Dict[str, int] = {}
        self._failed_goal_pos: Optional[Tuple[float, float, float]] = None
        self._failed_goal_inv: Optional[Tuple[Tuple[str, int], ...]] = None
        self._cooldown_unstuck_until: float = 0.0
        self._same_pos_l4_streak: int = 0
        self._same_pos_l4_pos: Optional[Tuple[float, float, float]] = None
        self._mine_blocked_streak: int = 0
        self._mine_blocked_pos: Optional[Tuple[float, float, float]] = None
        self._awaiting_l4_or_mine_attempt: bool = False

    def bump_context_version(self) -> None:
        self._context_version += 1

    @staticmethod
    def _inventory_signature(bb: Blackboard) -> Tuple[Tuple[str, int], ...]:
        return tuple(sorted((k, int(v)) for k, v in bb.inventory_counts.items() if v > 0))

    def _record_completed_replan(self, bb: Blackboard) -> None:
        cur_pos = bb.pos
        inv_sig = self._inventory_signature(bb)
        if (
            self._last_replan_pos is not None
            and dist3(cur_pos, self._last_replan_pos) <= 2.5
            and inv_sig == self._last_replan_inv
        ):
            self._same_pos_replan_streak += 1
            cooldown = min(20.0, 4.0 * float(2 ** (self._same_pos_replan_streak - 1)))
            self._same_pos_cooldown_until = time.monotonic() + cooldown
        else:
            self._same_pos_replan_streak = 0
            self._same_pos_cooldown_until = 0.0
        self._last_replan_pos = cur_pos
        self._last_replan_inv = inv_sig

    def update(self, bb: Blackboard) -> Status:
        if bb.get("pending_frozen"):
            return Status.RUNNING

        # 1) Check if an async model result is ready (compile & record on main BT thread!)
        ready = self.worker.poll(expected_context_version=self._context_version)
        discarded = self.worker.pop_discarded() if hasattr(self.worker, "pop_discarded") else None
        if discarded is not None:
            info = {
                "job_id": discarded.job_id,
                "submitted_ctx_ver": discarded.context_version,
                "current_ctx_ver": self._context_version,
                "stop_reason": self._last_stop_reason,
                "active_branch": bb.active_branch,
                "outcome": bb.last_action_outcome,
                "ok": discarded.ok,
                "ts_ms": int(time.time() * 1000),
            }
            bb.set("last_llm_discarded", info, writer=self.name)
            self._last_discarded_info = info
            rec = getattr(self.planner.brain, "recorder", None)
            if rec is not None:
                rec.record("WARN", "v2.llm", "LLM_DISCARDED", info)
        if ready is not None:
            self._in_flight_inv = None
            if ready.ok and isinstance(ready.value, LLMResponse):
                task, res, llm_resp = self.planner.apply_llm_response(ready.value, bb)
                self.last_response = llm_resp
                self._error_streak = 0
                self._next_retry_at = 0.0
                self._record_completed_replan(bb)
                bb.set("last_plan_result", res, writer=self.name)
                if task is not None:
                    self._awaiting_l4_or_mine_attempt = False
                    self.goal_mount.mount(task, bb)
                    bb.last_failure_reason = ""
                    return Status.SUCCESS
            elif ready.ok and isinstance(ready.value, tuple):
                task, res, llm_resp = ready.value
                self.last_response = llm_resp
                self._error_streak = 0
                self._next_retry_at = 0.0
                self._record_completed_replan(bb)
                bb.set("last_plan_result", res, writer=self.name)
                if task is not None:
                    self._awaiting_l4_or_mine_attempt = False
                    self.goal_mount.mount(task, bb)
                    bb.last_failure_reason = ""
                    return Status.SUCCESS
            elif ready.error is not None:
                self._error_streak += 1
                self._next_retry_at = time.monotonic() + min(30.0, float(2 ** min(5, self._error_streak)))
                bb.set("last_llm_error", str(ready.error), writer=self.name)
            return Status.RUNNING

        # 2) If worker is still thinking, return RUNNING without blocking BT safety ticks!
        if self.worker.is_busy:
            bb.last_action_outcome = "llm_thinking_async"
            return Status.RUNNING

        # Track repeated consecutive goal failures at same position/inv and cool them down in HorizonSelector
        now = time.monotonic()
        failed_goal = str(bb.get("last_failed_goal_name") or "")
        fail_reason = str(bb.last_failure_reason or "")
        if fail_reason.startswith("surface_escape:"):
            raw_cd = bb.get("failed_goal_cooldowns")
            cooldowns = dict(raw_cd) if isinstance(raw_cd, dict) else {}
            cooldowns["acquire:stone_pickaxex1"] = now + 75.0
            cooldowns["acquire:wooden_pickaxex1"] = now + 75.0
            if failed_goal:
                cooldowns[failed_goal] = now + 75.0
            bb.set("failed_goal_cooldowns", cooldowns, writer=self.name)
            bb.set("unstuck_needed", True, writer=self.name)
            bb.set("unstuck_level", max(int(bb.get("unstuck_level", 0) or 0), 3), writer=self.name)
        if (
            fail_reason in {"surface_escape:no_pickaxe", "unstuck_l4_exhausted"}
            and bb.pos[1] < 54.0
            and not any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
            and self._same_pos_replan_streak >= 2
        ):
            self._same_pos_cooldown_until = max(self._same_pos_cooldown_until, now + 45.0)
        if failed_goal and (bb.goal_status in {"NEEDS_AI", "FAILED_LOCAL"} or fail_reason.startswith("pacing_oscillation@")):
            cur_p = bb.pos
            inv_s = self._inventory_signature(bb)
            if (
                self._failed_goal_pos is not None
                and dist3(cur_p, self._failed_goal_pos) <= 3.0
                and inv_s == self._failed_goal_inv
            ):
                streak = self._failed_goal_streaks.get(failed_goal, 0) + 1
            else:
                self._failed_goal_streaks.clear()
                streak = 1
            self._failed_goal_streaks[failed_goal] = streak
            self._failed_goal_pos = cur_p
            self._failed_goal_inv = inv_s
            bb.set("last_failed_goal_name", "", writer=self.name)
            if streak >= 2 or fail_reason.startswith("pacing_oscillation@") or fail_reason == "unstuck_l4_exhausted":
                raw_cd = bb.get("failed_goal_cooldowns")
                cooldowns = dict(raw_cd) if isinstance(raw_cd, dict) else {}
                cd_sec = 120.0 if fail_reason == "unstuck_l4_exhausted" else 75.0
                cooldowns[failed_goal] = now + cd_sec
                bb.set("failed_goal_cooldowns", cooldowns, writer=self.name)

        if fail_reason not in {"unstuck_l4_exhausted", "mine:all_directions_blocked"}:
            self._awaiting_l4_or_mine_attempt = False

        if self._same_pos_l4_pos is not None and dist3(bb.pos, self._same_pos_l4_pos) > 3.0:
            self._same_pos_l4_streak = 0
            self._same_pos_l4_pos = None
            self._awaiting_l4_or_mine_attempt = False
        if self._mine_blocked_pos is not None and dist3(bb.pos, self._mine_blocked_pos) > 3.0:
            self._mine_blocked_streak = 0
            self._mine_blocked_pos = None
            self._awaiting_l4_or_mine_attempt = False

        entered_repeat_cooldown = False
        if not self._awaiting_l4_or_mine_attempt:
            if fail_reason == "unstuck_l4_exhausted":
                if self._same_pos_l4_pos is not None and dist3(bb.pos, self._same_pos_l4_pos) <= 3.0:
                    self._same_pos_l4_streak += 1
                else:
                    self._same_pos_l4_streak = 1
                    self._same_pos_l4_pos = bb.pos
                self._awaiting_l4_or_mine_attempt = True
                if self._same_pos_l4_streak >= 2:
                    self._same_pos_cooldown_until = max(self._same_pos_cooldown_until, now + 20.0)
                    entered_repeat_cooldown = True
            elif fail_reason == "mine:all_directions_blocked":
                if self._mine_blocked_pos is not None and dist3(bb.pos, self._mine_blocked_pos) <= 3.0:
                    self._mine_blocked_streak += 1
                else:
                    self._mine_blocked_streak = 1
                    self._mine_blocked_pos = bb.pos
                self._awaiting_l4_or_mine_attempt = True
                if self._mine_blocked_streak >= 2:
                    self._same_pos_cooldown_until = max(self._same_pos_cooldown_until, now + 20.0)
                    entered_repeat_cooldown = True

        # Preserve single-use force_replan_break_cooldown (never permanently break on stale unstuck_l4_exhausted),
        # while suppressing repeat-storm breaks on consecutive same-spot L4 / mine-blocked stalls.
        repeat_cd_active = (
            entered_repeat_cooldown
            or (fail_reason == "unstuck_l4_exhausted" and self._same_pos_l4_streak >= 2)
            or (fail_reason == "mine:all_directions_blocked" and self._mine_blocked_streak >= 2)
        )
        break_cd = False if repeat_cd_active else bool(bb.get("force_replan_break_cooldown"))

        # 2.5) Water cooldown lock & wet-flicker hysteresis: never spam LLM replans until dry footing stabilizes
        in_water = bool(bb.status.get("in_water") or bb.status.get("submerged"))
        if in_water:
            water_wait_start = bb.get("llm_water_wait_started_mono")
            if water_wait_start is None:
                water_wait_start = now
                bb.set("llm_water_wait_started_mono", water_wait_start, writer=self.name)
            water_wait_elapsed = now - float(water_wait_start)
        else:
            if bb.get("llm_water_wait_started_mono") is not None:
                bb.set("llm_water_wait_started_mono", None, writer=self.name)
            water_wait_elapsed = 0.0
        allow_water_replan = (
            break_cd
            or water_wait_elapsed >= 12.0
            or fail_reason.startswith(("comp_timeout:", "pacing_oscillation@", "unstuck_l4_exhausted"))
        )
        water_lock_until = float(bb.get("water_replan_lock_until", 0.0) or 0.0)
        dry_footing_streak = int(bb.get("dry_footing_streak", 0) or 0)
        last_wet_at = float(bb.get("last_wet_at", 0.0) or 0.0)
        if not allow_water_replan and (
            in_water
            or (now < water_lock_until and dry_footing_streak < 2)
            or (last_wet_at > 0.0 and (now - last_wet_at) < 10.0 and dry_footing_streak < 3)
        ):
            bb.last_action_outcome = "llm_wait_dry_footing"
            return Status.RUNNING

        # 3) Submit a new background planning job (or run deterministic HorizonSelector instantaneously)
        needs_ai = bb.goal_status in {"NEEDS_AI", "FAILED_LOCAL"} or bool(bb.get("watchdog_stalled"))
        cur_pos = bb.pos
        inv_sig = self._inventory_signature(bb)
        if self._last_replan_pos is not None and (
            dist3(cur_pos, self._last_replan_pos) > 2.5 or inv_sig != self._last_replan_inv
        ):
            self._same_pos_replan_streak = 0
            self._same_pos_cooldown_until = 0.0
        if self._last_submit_pos is not None and (
            dist3(cur_pos, self._last_submit_pos) > 2.5 or inv_sig != self._last_submit_inv
        ):
            self._submit_same_pos_streak = 0
            self._submit_cooldown_until = 0.0

        was_same_pos_cooldown = now < self._same_pos_cooldown_until or now < self._submit_cooldown_until
        if break_cd:
            self._same_pos_cooldown_until = 0.0
            self._submit_cooldown_until = 0.0
            self._same_pos_replan_streak = 0
            self._submit_same_pos_streak = 0
            bb.set("force_replan_break_cooldown", False, writer=self.name)
            in_same_pos_cooldown = False
        else:
            in_same_pos_cooldown = was_same_pos_cooldown
        has_pick = any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
        forbid_surface = bool(bb.get("forbid_surface_return"))
        if (
            bb.dimension == "overworld"
            and (bb.pos[1] <= 16.0 or (forbid_surface and bb.pos[1] < 54.0))
            and not bb.active_goal_name
            and has_pick
            and fail_reason == "mine:all_directions_blocked"
            and self._mine_blocked_streak >= 2
        ):
            from v2.tasks import tunnel_heading

            gw = self.planner.compiler.ctx.gateway
            cur_heading = tunnel_heading.course(bb, gw).get("heading")
            next_heading = (int(cur_heading) + 1) % 4 if isinstance(cur_heading, int) else 0
            tunnel_heading.switch_heading(bb, gw, next_heading)
            self._mine_blocked_streak = 0
            self._same_pos_l4_streak = 0
            self._awaiting_l4_or_mine_attempt = True
            bb.set("unstuck_needed", True, writer=self.name)
            bb.last_action_outcome = "mine_deep_rotate_heading"
            return Status.RUNNING
        if (
            bb.dimension == "overworld"
            and bb.pos[1] < 54.0
            and not bb.active_goal_name
            and (
                (
                    not has_pick
                    and (
                        bb.get("underground_unstuck_escape_needed")
                        or ((in_same_pos_cooldown or was_same_pos_cooldown) and fail_reason in {"surface_escape:no_pickaxe", "unstuck_l4_exhausted"})
                    )
                )
                or (
                    fail_reason == "mine:all_directions_blocked"
                    and self._mine_blocked_streak >= 2
                    and (not has_pick or (bb.pos[1] > 16.0 and not forbid_surface))
                )
                or (
                    fail_reason == "unstuck_l4_exhausted"
                    and self._same_pos_l4_streak >= 3
                    and (not has_pick or (bb.pos[1] > 16.0 and not forbid_surface))
                )
            )
        ):
            from v2.tasks.surface import ReturnToSurfaceTask

            bb.set("underground_unstuck_escape_needed", False, writer=self.name)
            self._mine_blocked_streak = 0
            self._same_pos_l4_streak = 0
            self._awaiting_l4_or_mine_attempt = False
            escape_task = ReturnToSurfaceTask(self.planner.compiler.ctx, catalogue=self.planner.compiler.catalogue)
            self.goal_mount.mount(escape_task, bb)
            bb.set("last_plan_result", {"ok": True, "mounted": "return_to_surface", "auto_escape": True}, writer=self.name)
            bb.last_failure_reason = ""
            return Status.SUCCESS

        if self.planner.brain is None:
            task, res, _ = self.planner.plan_once(bb, needs_ai=needs_ai)
            bb.set("last_plan_result", res, writer=self.name)
            if task is not None:
                self.goal_mount.mount(task, bb)
                bb.last_failure_reason = ""
                return Status.SUCCESS
            return Status.RUNNING

        if now < self._next_retry_at:
            bb.last_action_outcome = "llm_error_backoff"
            return Status.RUNNING

        if in_same_pos_cooldown:
            should_unstuck = (
                self._same_pos_replan_streak >= 2
                or self._mine_blocked_streak >= 2
                or self._same_pos_l4_streak >= 2
            )
            if not bb.get("mining_heading_review") and should_unstuck and not bb.get("unstuck_needed") and now >= self._cooldown_unstuck_until:
                self._cooldown_unstuck_until = now + 8.0
                bb.set("unstuck_needed", True, writer=self.name)
                bb.set("unstuck_level", min(4, max(1, int(bb.get("unstuck_level", 0) or 0) + 1)), writer=self.name)
            bb.last_action_outcome = "llm_same_pos_cooldown"
            return Status.RUNNING

        messages, tools = self.planner.build_request_payload(bb, needs_ai=needs_ai)
        brain = self.planner.brain
        job_id = uuid.uuid4().hex[:8]
        ctx_ver = self._context_version
        if self.worker.submit(job_id, ctx_ver, lambda m=messages, t=tools, b=brain: b.chat(m, tools=t)):
            self._awaiting_l4_or_mine_attempt = False
            if (
                self._last_submit_pos is not None
                and dist3(cur_pos, self._last_submit_pos) <= 2.5
                and inv_sig == self._last_submit_inv
            ):
                self._submit_same_pos_streak += 1
                submit_cooldown = min(30.0, 4.0 * float(2 ** (self._submit_same_pos_streak - 1)))
                self._submit_cooldown_until = now + submit_cooldown
            else:
                self._submit_same_pos_streak = 0
                self._submit_cooldown_until = 0.0
            self._last_submit_pos = cur_pos
            self._last_submit_inv = inv_sig
            self._in_flight_inv = inv_sig
        bb.last_action_outcome = "llm_submitted_async"
        return Status.RUNNING

    def stop(self, bb: Blackboard) -> None:
        """Pure-memory stop: preserve in-flight future on brief benign recovery/unstuck when inventory unchanged."""
        inv_unchanged = self._in_flight_inv is not None and self._inventory_signature(bb) == self._in_flight_inv
        benign_preempt = (
            not bb.get("pending_frozen")
            and bb.active_branch != "HardSafetyBranch"
            and not bb.last_action_outcome.startswith("safety_")
            and bb.last_action_outcome.startswith(("recovery_", "unstuck_"))
        )
        if not (inv_unchanged and benign_preempt):
            self._context_version += 1
            self._last_stop_reason = (
                f"preempted_by:{bb.active_branch}|out:{bb.last_action_outcome}|frozen:{bool(bb.get('pending_frozen'))}"
            )
            self._in_flight_inv = None
        super().stop(bb)
