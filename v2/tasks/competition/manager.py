"""L3b CompetitionManager: exact 5 competition lifecycle tools + server /advancements scoring truth."""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, List, Mapping, Optional, Tuple

from v2.kernel.client import MinecraftAgentClient
from v2.kernel.storage import UnifiedWorldDB
from v2.primitives.base import PrimitiveContext
from v2.tasks.base import Task
from v2.tasks.competition.graph import get_advancement_spec
from v2.tasks.competition.rules import CompetitionEntry, scoring_catalog

if TYPE_CHECKING:
    from v2.tasks.catalogue import TaskCatalogue


COMPETITION_TOOL_NAMES = (
    "select_task",
    "update_progress",
    "finish_task",
    "force_exit_task",
    "end_competition",
)


_CORE_SPINE_ADVANCEMENTS: FrozenSet[str] = frozenset({
    "minecraft:story/mine_stone",
    "minecraft:story/upgrade_tools",
    "minecraft:story/smelt_iron",
    "minecraft:story/iron_tools",
    "minecraft:story/obtain_armor",
    "minecraft:story/mine_diamond",
    "minecraft:story/shiny_gear",
})


_CORE_DEFERRED_RELEASE_ORDER: Dict[str, int] = {
    "minecraft:story/mine_stone": 0,
    "minecraft:story/upgrade_tools": 1,
    "minecraft:story/smelt_iron": 2,
    "minecraft:story/iron_tools": 3,
    "minecraft:story/obtain_armor": 4,
    "minecraft:story/mine_diamond": 5,
    "minecraft:story/shiny_gear": 6,
    "minecraft:story/lava_bucket": 7,
    "minecraft:story/form_obsidian": 8,
    "minecraft:story/enter_the_nether": 9,
    "minecraft:story/enchant_item": 10,
    "minecraft:story/deflect_arrow": 11,
}


class CompetitionManager:
    """Manages scoring eligibility, server /advancements truth, and TaskCatalogue route binding."""

    def __init__(
        self,
        catalogue: TaskCatalogue,
        *,
        eligibility_overrides: Optional[Mapping[str, bool]] = None,
        db: Optional[UnifiedWorldDB] = None,
        defer_seconds: float = 300.0,
        reset: bool = False,
        allow_early_end: bool = False,
        unlimited: bool = False,
    ) -> None:
        self.catalogue = catalogue
        self.catalog: Dict[str, CompetitionEntry] = scoring_catalog(eligibility_overrides)
        self.db = db
        self.defer_seconds = float(defer_seconds)
        self.unlimited = unlimited
        self.allow_early_end: bool = bool(allow_early_end)
        self.completed_ids: set[str] = set()
        self.active_task_id: Optional[str] = None
        self.progress_note: str = ""
        self.deferred_until: Dict[str, float] = {}
        self.failure_counts: Dict[str, int] = {}
        self.ended: bool = False
        self.end_reason: str = ""
        if reset:
            self._persist()
        else:
            self._load_persisted()

    def _load_persisted(self) -> None:
        if self.db is None:
            return
        saved = self.db.load_checkpoint("competition")
        if not isinstance(saved, dict):
            return
        for aid in saved.get("completed_ids") or []:
            if isinstance(aid, str) and aid in self.catalog:
                self.completed_ids.add(aid)
        self.progress_note = str(saved.get("progress_note") or "")
        raw_def = saved.get("deferred_until")
        if isinstance(raw_def, dict):
            self.deferred_until = {str(k): float(v) for k, v in raw_def.items() if isinstance(v, (int, float))}
        active = saved.get("active_task_id")
        if isinstance(active, str) and active in self.catalog and active not in self.completed_ids:
            if self.deferred_until.get(active, 0.0) <= time.time():
                self.active_task_id = active
        raw_fail = saved.get("failure_counts")
        if isinstance(raw_fail, dict):
            self.failure_counts = {str(k): max(0, int(v)) for k, v in raw_fail.items() if isinstance(v, (int, float))}
        self.ended = bool(saved.get("ended", False))
        self.end_reason = str(saved.get("end_reason") or "")
        if not self.unlimited and "unlimited" in saved:
            self.unlimited = bool(saved.get("unlimited"))

    def sync_server_advancements(self, client: MinecraftAgentClient) -> Dict[str, Any]:
        """Server `/advancements` (`status == 'completed'`) is the ONLY scoring truth."""
        env = client.advancements(status="completed")
        rows = env.get("result", {}).get("advancements", [])
        for row in rows:
            if row.get("status") == "completed" and isinstance(row.get("id"), str):
                adv_id = row["id"]
                if adv_id in self.catalog:
                    self.completed_ids.add(adv_id)
                    self.failure_counts.pop(adv_id, None)
        if self.active_task_id in self.completed_ids:
            self.active_task_id = None
        self._persist()
        return self.snapshot()

    def is_executable(self, adv_id: str) -> bool:
        return adv_id in self.catalog and self.catalogue.advancement_route(adv_id) is not None

    def get_timeout_seconds(self, adv_id: str) -> float:
        spec = get_advancement_spec(adv_id)
        return float(spec.timeout_seconds) if spec is not None else 240.0

    def build_task(self, ctx: PrimitiveContext, adv_id: str) -> Optional[Task]:
        if adv_id not in self.catalog:
            return None
        route = self.catalogue.advancement_route(adv_id)
        if route is None:
            return None
        kind, target = route
        if kind == "enter_nether":
            from v2.tasks.nether_portal import EnterNetherTask

            return EnterNetherTask(ctx, self.catalogue)
        if kind == "avoid_vibration":
            from v2.tasks.loot import AvoidVibrationTask

            return AvoidVibrationTask(ctx)
        if kind == "acquire":
            from v2.tasks.acquire import AcquireItemTask

            return AcquireItemTask(ctx, self.catalogue, target, 1)
        from v2.tasks.advancement_actions import (
            CombatAndRangedAdvTask,
            InteractBlockAdvTask,
            InteractEntityAdvTask,
            StructureBuildAdvTask,
            UseItemAndFishAdvTask,
            WindowActionAdvTask,
        )
        if kind == "interact_block":
            return InteractBlockAdvTask(ctx, self.catalogue, target)
        if kind == "interact_entity":
            return InteractEntityAdvTask(ctx, self.catalogue, target)
        if kind == "use_item":
            return UseItemAndFishAdvTask(ctx, self.catalogue, target)
        if kind == "combat_ranged":
            return CombatAndRangedAdvTask(ctx, self.catalogue, target)
        if kind == "window_action":
            return WindowActionAdvTask(ctx, self.catalogue, target)
        if kind == "structure_build":
            return StructureBuildAdvTask(ctx, self.catalogue, target)
        return None

    # ---- Exact 5 Competition Lifecycle Tools ----

    def select_task(self, task_id: str) -> Dict[str, Any]:
        if self.ended:
            return {"ok": False, "error": "competition_ended"}
        if task_id not in self.catalog:
            return {"ok": False, "error": "ineligible_or_unknown_task"}
        if task_id in self.completed_ids:
            return {"ok": False, "error": "already_completed"}
        if not self.is_executable(task_id):
            return {"ok": False, "error": "no_executable_route"}
        if self.deferred_until.get(task_id, 0.0) > time.time():
            return {"ok": False, "error": "task_deferred", "task_id": task_id}
        self.active_task_id = task_id
        self.progress_note = "selected"
        self._persist()
        return {"ok": True, "active_task_id": task_id, "points": self.catalog[task_id].points}

    def update_progress(self, note: str) -> Dict[str, Any]:
        if self.active_task_id is None:
            return {"ok": False, "error": "no_active_task"}
        self.progress_note = str(note)[:200]
        self._persist()
        return {"ok": True, "active_task_id": self.active_task_id, "note": self.progress_note}

    def finish_task(self, client: MinecraftAgentClient) -> Dict[str, Any]:
        """Verify completion exclusively against fresh server `/advancements`."""
        target = self.active_task_id
        if target is None:
            return {"ok": False, "error": "no_active_task"}
        self.sync_server_advancements(client)
        if target in self.completed_ids:
            self.active_task_id = None
            self._persist()
            return {"ok": True, "verified": True, "task_id": target, "score": self.total_score}
        return {"ok": False, "verified": False, "error": "advancement_not_confirmed_by_server", "task_id": target}

    def force_exit_task(self, reason: str = "deferred") -> Dict[str, Any]:
        target = self.active_task_id
        if target is None:
            return {"ok": False, "error": "no_active_task"}
        fails = self.failure_counts.get(target, 0) + 1
        self.failure_counts[target] = fails
        backoff = min(1800.0, self.defer_seconds * float(2 ** max(0, fails - 1)))
        if target in _CORE_SPINE_ADVANCEMENTS:
            if fails == 1:
                backoff = min(backoff, 90.0)
            elif fails == 2:
                backoff = min(backoff, 120.0)
        self.deferred_until[target] = time.time() + backoff
        self.active_task_id = None
        self.progress_note = reason
        self._persist()
        return {"ok": True, "exited": target, "reason": reason, "fails": fails, "defer_seconds": backoff}

    def _has_uncompleted_executable(self) -> bool:
        return any(aid not in self.completed_ids and self.is_executable(aid) for aid in self.catalog)

    def release_earliest_deferred(self, now: Optional[float] = None, *, force: bool = False, eligible: Optional[set[str]] = None) -> Optional[str]:
        """Clear the earliest-expiring deferred entry when no selectable tasks remain (tie-breaking to core story/mining)."""
        ts = time.time() if now is None else float(now)
        if not force and self.selectable_tasks(now=ts):
            return None
        cands = [
            (aid, float(exp))
            for aid, exp in self.deferred_until.items()
            if (eligible is None or aid in eligible) and aid in self.catalog and aid not in self.completed_ids and self.is_executable(aid)
        ]
        if not cands:
            return None

        def _release_key(item: Tuple[str, float]) -> Tuple[float, int, int, int, str]:
            aid, exp = item
            core_rank = _CORE_DEFERRED_RELEASE_ORDER.get(aid, 50 if aid.startswith("minecraft:story/") else 100)
            entry = self.catalog[aid]
            return (exp, core_rank, -entry.points, entry.difficulty, aid)

        chosen_aid, _ = min(cands, key=_release_key)
        self.deferred_until.pop(chosen_aid, None)
        self._persist()
        return chosen_aid

    def end_competition(
        self,
        reason: str = "completed",
        *,
        remaining_seconds: Optional[float] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        rem_val: Optional[float] = None
        if remaining_seconds is not None:
            try:
                rem_val = float(remaining_seconds)
            except (TypeError, ValueError):
                rem_val = None
        is_inf_remaining = rem_val is not None and math.isinf(rem_val) and rem_val > 0
        if (
            not self.allow_early_end
            and not force
            and (self.unlimited or is_inf_remaining or (rem_val is not None and math.isfinite(rem_val) and rem_val > 60.0))
            and self._has_uncompleted_executable()
        ):
            return {
                "ok": False,
                "error": "competition_time_remaining",
                "remaining_seconds": None if (self.unlimited or is_inf_remaining) else round(rem_val, 1),
            }
        self.ended = True
        self.end_reason = reason
        self.active_task_id = None
        self._persist()
        return {"ok": True, "ended": True, "score": self.total_score, "reason": reason}

    @property
    def total_score(self) -> int:
        return sum(self.catalog[aid].points for aid in self.completed_ids if aid in self.catalog)

    def selectable_tasks(self, *, now: Optional[float] = None) -> List[CompetitionEntry]:
        ts = time.time() if now is None else now
        out = [
            e for aid, e in self.catalog.items()
            if aid not in self.completed_ids
            and self.is_executable(aid)
            and self.deferred_until.get(aid, 0.0) <= ts
        ]
        out.sort(key=lambda e: (-e.points, e.difficulty, e.id))
        return out

    def snapshot(self) -> Dict[str, Any]:
        return {
            "active_task_id": self.active_task_id,
            "completed_count": len(self.completed_ids),
            "total_score": self.total_score,
            "eligible_count": len(self.catalog),
            "executable_count": sum(1 for aid in self.catalog if self.is_executable(aid)),
            "ended": self.ended,
            "end_reason": self.end_reason,
        }

    def _persist(self) -> None:
        if self.db is not None:
            self.db.save_checkpoint("competition", {
                "completed_ids": sorted(self.completed_ids),
                "active_task_id": self.active_task_id,
                "progress_note": self.progress_note,
                "deferred_until": self.deferred_until,
                "failure_counts": self.failure_counts,
                "ended": self.ended,
                "end_reason": self.end_reason,
                "unlimited": self.unlimited,
            })
