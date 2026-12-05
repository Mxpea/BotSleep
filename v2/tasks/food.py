"""L3b HuntFoodTask & EmergencyFoodBranch: daytime passive-animal hunting, crop foraging, and low-food preemption."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Set, Tuple

from v2.bt.blackboard import Blackboard
from v2.bt.kernel import Node, Status
from v2.domain import FOOD_ITEMS, HOSTILE_MOBS, PASSIVE_ANIMALS, dist3, needs_food_to_regenerate
from v2.primitives.base import PrimitiveContext
from v2.primitives.combat import CombatPrimitive
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.navigate import NavigatePrimitive
from v2.tasks.base import Task
from v2.tasks.explore import ExploreUntilTask
from v2.tasks.surface import is_underground

EDIBLE_FOOD_BLOCKS: Tuple[str, ...] = ("melon", "carrots")


def _edible_food_count(counts: Dict[str, int]) -> int:
    return sum(int(counts.get(name, 0)) for name in FOOD_ITEMS if name != "rotten_flesh")


def _find_nearby_food_blocks(ctx: PrimitiveContext, bb: Blackboard, radius: int = 16) -> List[Tuple[int, int, int]]:
    rows = ctx.gateway.scan_blocks(
        bb.dimension,
        list(EDIBLE_FOOD_BLOCKS),
        radius=radius,
        limit=6,
    )
    coords: List[Tuple[int, int, int]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        pos = row.get("pos")
        if isinstance(pos, (list, tuple)) and len(pos) == 3:
            c = (int(pos[0]), int(pos[1]), int(pos[2]))
            if abs(c[1] - bb.pos[1]) <= 6 and not ctx.gateway.unreachable.is_blocked(bb.dimension, c, "dig"):
                coords.append(c)
    coords.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)))
    return coords


def nearby_food_animals(bb: Blackboard, *, radius: Optional[float] = None) -> List[Dict[str, Any]]:
    if radius is None:
        daylight = int(bb.status.get("time_of_day", 1000)) % 24000 < 10000
        longer_trip = daylight and bb.dimension == "overworld" and bb.pos[1] >= 58 and needs_food_to_regenerate(bb.health, bb.food)
        if longer_trip and bb.health < 10:
            longer_trip = not any(
                (e.get("name") in HOSTILE_MOBS or e.get("type") == "hostile")
                and isinstance(e.get("pos"), (list, tuple)) and len(e["pos"]) == 3
                and abs(e["pos"][1] - bb.pos[1]) <= 8 and dist3(bb.pos, e["pos"]) <= 32
                for e in bb.entities
            )
        radius = 32.0 if longer_trip else 16.0
    now = time.time()
    cooldowns = bb.get("failed_combat_entities") or {}
    return [
        ent for ent in bb.entities
        if ent.get("name") in PASSIVE_ANIMALS and isinstance(ent.get("pos"), list) and len(ent["pos"]) == 3
        and abs(ent["pos"][1] - bb.pos[1]) <= 5 and dist3(bb.pos, ent["pos"]) <= radius
        and cooldowns.get(int(ent.get("id", -1)), 0.0) <= now
    ]


def _extract_food_drops(bb: Blackboard, ignored: Set[int], radius: float = 8.0) -> List[Tuple[float, int, List[float]]]:
    drops: List[Tuple[float, int, List[float]]] = []
    for ent in bb.entities:
        if not isinstance(ent, dict):
            continue
        is_item = str(ent.get("type") or "") == "item" or str(ent.get("name") or "") == "item"
        if not is_item:
            continue
        eid = int(ent.get("id", -1))
        if eid in ignored:
            continue
        item_field = ent.get("item")
        if isinstance(item_field, str) and item_field:
            item_name = item_field.split("x", 1)[0]
            if item_name not in FOOD_ITEMS:
                continue
        elif str(ent.get("name") or "") not in ("", "item") and str(ent.get("name")) not in FOOD_ITEMS:
            continue
        epos = ent.get("pos")
        if not isinstance(epos, (list, tuple)) or len(epos) != 3:
            continue
        coords = [float(epos[0]), float(epos[1]), float(epos[2])]
        d = dist3(bb.pos, coords)
        if d <= radius:
            drops.append((d, eid, coords))
    drops.sort(key=lambda row: row[0])
    return drops


class HuntFoodTask(Task):
    """Collects nearby meat drops or hunts overworld daytime passive animals."""

    def __init__(
        self,
        ctx: PrimitiveContext,
        *,
        min_food_items: int = 4,
        max_steps: int = 16,
        search_pasture: bool = False,
    ) -> None:
        super().__init__("hunt_food")
        self.ctx = ctx
        self.min_food_items = max(1, int(min_food_items))
        self.max_steps = max(1, int(max_steps))
        self.search_pasture = search_pasture
        self._combat = CombatPrimitive(ctx)
        self._dig = DigCollectPrimitive(ctx)
        self._nav = NavigatePrimitive(ctx)
        self._steps: int = 0
        self._ignored_drops: Set[int] = set()

    def stop(self, bb: Blackboard) -> None:
        self._steps = 0
        self._ignored_drops.clear()
        self._dig.clear_cache()
        super().stop(bb)

    def is_finished(self, bb: Blackboard) -> bool:
        return _edible_food_count(bb.inventory_counts) >= self.min_food_items

    def on_tick(self, bb: Blackboard) -> str:
        if _edible_food_count(bb.inventory_counts) >= self.min_food_items:
            return "COMPLETED"

        tod = int(bb.status.get("time_of_day", 1000)) % 24000
        if bb.dimension != "overworld" or (12541 <= tod <= 23458):
            bb.last_failure_reason = "hunt_food:not_overworld_daytime"
            return "FAILED_LOCAL"

        if self._steps >= self.max_steps:
            bb.last_failure_reason = "hunt_food:max_steps_exhausted"
            return "NEEDS_AI"
        self._steps += 1

        drops = _extract_food_drops(bb, self._ignored_drops, radius=8.0)
        if drops:
            d, eid, dpos = drops[0]
            out = self._nav.step_to(bb, dpos, tolerance=1.0)
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            if out.status == "FAILED_LOCAL" or (out.status == "OK" and bb.writes_this_tick == 0 and d <= 1.2):
                self._ignored_drops.add(eid)
            return "RUNNING"

        animals = nearby_food_animals(bb, radius=32.0 if self.search_pasture else None)
        if animals:
            animals.sort(key=lambda e: dist3(bb.pos, e["pos"]))
            target = animals[0]
            epos = [float(v) for v in target["pos"]]
            if dist3(bb.pos, epos) > 3.0:
                out = self._nav.step_to(bb, epos, tolerance=2.5)
                return "UNKNOWN" if out.status == "UNKNOWN" else "RUNNING"

            out = self._combat.melee_step(bb, int(target["id"]), epos, max_hits=4)
            return "UNKNOWN" if out.status == "UNKNOWN" else "RUNNING"

        food_blocks = _find_nearby_food_blocks(self.ctx, bb, radius=16)
        if food_blocks:
            bpos = food_blocks[0]
            center = [bpos[0] + 0.5, bpos[1] + 0.5, bpos[2] + 0.5]
            if dist3(bb.pos, center) > 4.0:
                out = self._nav.step_to(bb, center, tolerance=2.5)
            else:
                out = self._dig.dig_block(bb, bpos, collect=True)
            return "UNKNOWN" if out.status == "UNKNOWN" else "RUNNING"

        if self.search_pasture:
            return self.run_child(bb, ExploreUntilTask(
                self.ctx,
                lambda state, _: (
                    bool(nearby_food_animals(state, radius=32.0))
                    or bool(_find_nearby_food_blocks(self.ctx, state, radius=16))
                ),
                name="find_food_animals",
                step_distance=12.0,
                max_steps=2,
            ))
        bb.last_failure_reason = "hunt_food:no_animals_or_drops"
        return "FAILED_LOCAL"


class EmergencyFoodBranch(Node):
    """Preempt active goals on the overworld daytime surface to gather food when critically hungry/low HP."""

    def __init__(
        self,
        ctx: PrimitiveContext,
        *,
        min_food_items: int = 3,
        max_steps: int = 20,
        cooldown_seconds: float = 90.0,
    ) -> None:
        super().__init__("EmergencyFood")
        self.ctx = ctx
        self.min_food_items = max(1, int(min_food_items))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.task = HuntFoodTask(
            ctx,
            min_food_items=self.min_food_items,
            max_steps=max_steps,
            search_pasture=True,
        )
        self._active: bool = False
        self._cooldown_until: float = 0.0
        self._cooldown_pos: Optional[Tuple[float, float, float]] = None

    def update(self, bb: Blackboard) -> Status:
        if (
            bb.paused
            or bb.dimension != "overworld"
            or bb.pos[1] < 54.0
            or is_underground(bb, self.ctx.gateway, min_surface_y=int(bb.pos[1]) + 1)
        ):
            if self._active:
                self._active = False
                self.task.stop(bb)
            return Status.FAILURE

        tod = int(bb.status.get("time_of_day", 1000)) % 24000
        if 12541 <= tod <= 23458:
            if self._active:
                self._active = False
                self.task.stop(bb)
            return Status.FAILURE

        edible = _edible_food_count(bb.inventory_counts)
        if self._active:
            if edible >= self.min_food_items:
                self._active = False
                self.task.stop(bb)
                bb.last_action_outcome = "emergency_food_stocked"
                return Status.SUCCESS
        else:
            critically_hungry = (bb.food <= 12) or (bb.health <= 10.0 and bb.food < 18)
            if not (edible < 2 and critically_hungry):
                return Status.FAILURE
            now = time.monotonic()
            if now < self._cooldown_until:
                if self._cooldown_pos is not None and dist3(bb.pos, self._cooldown_pos) >= 24.0:
                    self._cooldown_until = 0.0
                    self._cooldown_pos = None
                else:
                    return Status.FAILURE
            if bb.health <= 8.0 and any(
                (e.get("name") in HOSTILE_MOBS or e.get("type") == "hostile")
                and isinstance(e.get("pos"), (list, tuple))
                and len(e["pos"]) == 3
                and abs(e["pos"][1] - bb.pos[1]) <= 8
                and dist3(bb.pos, e["pos"]) <= 14.0
                for e in bb.entities
            ):
                return Status.FAILURE
            self._active = True
            self.task.stop(bb)

        outcome = self.task.tick(bb)
        if outcome == "UNKNOWN":
            bb.set("pending_frozen", True, writer=self.name)
            return Status.RUNNING
        if outcome == "RUNNING":
            return Status.RUNNING
        if outcome == "COMPLETED":
            self._active = False
            self.task.stop(bb)
            bb.last_action_outcome = "emergency_food_stocked"
            return Status.SUCCESS

        self._active = False
        self.task.stop(bb)
        self._cooldown_until = time.monotonic() + self.cooldown_seconds
        self._cooldown_pos = (float(bb.pos[0]), float(bb.pos[1]), float(bb.pos[2]))
        bb.log_event(self.name, "emergency_food_cooldown", bb.last_failure_reason or outcome)
        return Status.FAILURE

    def stop(self, bb: Blackboard) -> None:
        self._active = False
        self.task.stop(bb)
        super().stop(bb)
