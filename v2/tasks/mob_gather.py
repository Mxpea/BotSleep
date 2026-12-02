"""L3b GatherMobDropTask: acquire mob/spider/squid drops via shear, cobweb dig, or safe combat."""

from __future__ import annotations

import time
from typing import Optional, Sequence, Tuple

from v2.bt.blackboard import Blackboard
from v2.domain import HOSTILE_MOBS, WOOL_ITEMS, dist3
from v2.primitives.base import PrimitiveContext
from v2.primitives.combat import CombatPrimitive
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.navigate import NavigatePrimitive
from v2.tasks.acquire import AcquireItemTask, convertible_planks
from v2.tasks.base import Task
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.surface import ReturnToSurfaceTask, is_underground


class GatherMobDropTask(Task):
    """Acquire animal/mob drops (wool, string, bone, feather, leather, glow_ink_sac) with bounded retries."""

    def __init__(
        self,
        ctx: PrimitiveContext,
        item: str,
        count: int,
        mob_names: Sequence[str],
        *,
        max_steps: int = 28,
        catalogue: Optional[TaskCatalogue] = None,
    ) -> None:
        super().__init__(f"gather_mob:{item}x{count}")
        self.ctx = ctx
        self.item = str(item)
        self.count = max(1, int(count))
        self.mob_names = tuple(mob_names)
        self.max_steps = max(6, int(max_steps))
        self.catalogue = catalogue
        self._combat = CombatPrimitive(ctx)
        self._dig = DigCollectPrimitive(ctx)
        self._nav = NavigatePrimitive(ctx)
        self._steps: int = 0
        self._explore_steps: int = 0
        self._wander_heading: int = 0

    def stop(self, bb: Blackboard) -> None:
        self._steps = 0
        self._explore_steps = 0
        super().stop(bb)

    def _has_target_wool_or_item(self, bb: Blackboard) -> bool:
        if bb.inventory_counts.get(self.item, 0) >= self.count:
            return True
        if self.item == "white_wool":
            return any(bb.inventory_counts.get(w, 0) >= self.count for w in WOOL_ITEMS)
        return False

    def is_finished(self, bb: Blackboard) -> bool:
        child = self._active_child
        return self._has_target_wool_or_item(bb) and not (
            isinstance(child, AcquireItemTask) and child.item.endswith("_sword") and not child.is_finished(bb)
        )

    def _find_target_mob(self, bb: Blackboard) -> Optional[dict]:
        now = time.time()
        failed = bb.get("failed_combat_entities") or {}
        cands = [
            e for e in bb.entities
            if isinstance(e, dict)
            and str(e.get("name") or "") in self.mob_names
            and isinstance(e.get("pos"), list)
            and len(e["pos"]) == 3
            and failed.get(e.get("id"), 0) <= now
            and (self.item not in {"string", "white_wool"} or abs(e["pos"][1] - bb.pos[1]) <= 8)
        ]
        if not cands:
            return None
        cands.sort(key=lambda e: dist3(bb.pos, e["pos"]))
        return cands[0]

    def _find_recon_pos(self, bb: Blackboard) -> Optional[Tuple[float, float, float]]:
        recon = bb.get("island_recon")
        if not isinstance(recon, dict):
            return None
        now = time.time()
        failed = bb.get("failed_combat_entities") or {}
        for m in self.mob_names:
            rows = recon.get(m)
            if not isinstance(rows, list):
                continue
            for row in reversed(rows):
                if not isinstance(row, dict) or row.get("dim", bb.dimension) != bb.dimension:
                    continue
                pos = row.get("pos")
                if not isinstance(pos, (list, tuple)) or len(pos) != 3:
                    continue
                if self.item in {"string", "white_wool"} and (
                    abs(pos[1] - bb.pos[1]) > 8 or dist3(bb.pos, pos) > 32
                    or now - float(row.get("ts") or 0) > 60
                ):
                    continue
                if failed.get(row.get("id"), 0) > now or any(
                    failed.get(e.get("id"), 0) > now and e.get("name") == m
                    and isinstance(e.get("pos"), list) and len(e["pos"]) == 3 and dist3(pos, e["pos"]) <= 2
                    for e in bb.entities
                ):
                    continue
                return (float(pos[0]), float(pos[1]), float(pos[2]))
        return None

    def on_tick(self, bb: Blackboard) -> str:
        if isinstance(self._active_child, AcquireItemTask) and self._active_child.item.endswith("_sword"):
            if not self._active_child.is_finished(bb):
                return self.run_child(bb, self._active_child)
            self._clear_child(bb)

        if self._has_target_wool_or_item(bb):
            return "COMPLETED"
        self._steps += 1
        if self._steps > self.max_steps:
            bb.last_failure_reason = f"gather_mob_timeout:{self.item}"
            return "NEEDS_AI"

        # 1) Pick up any dropped item right nearby first
        writes_before = bb.writes_this_tick
        drop_out = self._dig.pickup_pending_drop(bb)
        if bb.writes_this_tick > writes_before or (drop_out is not None and drop_out.status in {"OK", "PROGRESSED", "UNKNOWN"}):
            return "UNKNOWN" if (drop_out is not None and drop_out.status == "UNKNOWN") else "RUNNING"

        # 2) Safe cobweb harvest shortcut for string
        if self.item == "string":
            web_out = self._dig.dig_nearest_of_types(bb, ("cobweb",), radius=16, collect=True)
            if web_out.status in {"OK", "PROGRESSED", "UNKNOWN"}:
                return "UNKNOWN" if web_out.status == "UNKNOWN" else "RUNNING"

        if (self.item == "white_wool" and bb.dimension == "overworld" and bb.pos[1] >= 58
                and int(bb.status.get("time_of_day", 1000)) % 24000 >= 12000
                and not any(n and it.endswith(("_sword", "_axe")) for it, n in bb.inventory_counts.items())):
            bb.last_failure_reason = "wool:unarmed_at_night"
            return "NEEDS_AI"

        # 3) If hunting surface passive mobs while underground, return to surface first
        need_surface_passive = all(m not in HOSTILE_MOBS and m != "glow_squid" for m in self.mob_names)
        if need_surface_passive and is_underground(bb, self.ctx.gateway):
            return self.run_child(bb, ReturnToSurfaceTask(self.ctx))

        ent = self._find_target_mob(bb)
        recon_pos = self._find_recon_pos(bb) if ent is None else None
        if bb.dimension == "overworld" and self.item == "string" and (ent is not None or recon_pos is not None):
            inv = bb.inventory_counts
            if not any(n.endswith(("_sword", "_axe")) and cnt for n, cnt in inv.items()):
                stone = inv.get("cobblestone", 0) >= 2
                plank_cost = (0 if inv.get("crafting_table") else 4) + (0 if inv.get("stick") else 2) + (0 if stone else 2)
                if bb.health < 10 or convertible_planks(inv) < plank_cost:
                    bb.last_failure_reason = "spider_hunt:no_safe_melee_kit"
                    return "NEEDS_AI"
                if self.catalogue is None:
                    self.catalogue = TaskCatalogue()
                sword = "stone_sword" if stone else "wooden_sword"
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, sword, 1))
        if ent is None:
            if recon_pos is not None and dist3(bb.pos, recon_pos) > 8.0:
                nav = self._nav.step_to(bb, recon_pos, tolerance=6.0)
                if nav.status == "UNKNOWN":
                    return "UNKNOWN"
                if nav.status in {"OK", "PROGRESSED"}:
                    return "RUNNING"

            if self.mob_names == ("glow_squid",):
                bb.last_failure_reason = "mob_not_found:glow_squid"
                return "NEEDS_AI"

            self._explore_steps += 1
            # In a mine, blind horizontal exploration can route all the way up the old stairs.
            underground_string = self.item == "string" and bb.dimension == "overworld" and bb.pos[1] < 54
            if self._explore_steps > 4 or underground_string:
                bb.last_failure_reason = f"mob_not_found:{self.item}"
                if self.item == "string":
                    bb.set("string_search_miss", (bb.dimension, bb.pos, time.monotonic()), writer=self.name)
                return "NEEDS_AI"
            dirs = ((18.0, 0.0), (0.0, 18.0), (-18.0, 0.0), (0.0, -18.0))
            dx, dz = dirs[self._wander_heading % 4]
            self._wander_heading += 1
            tgt = (bb.pos[0] + dx, bb.pos[1], bb.pos[2] + dz)
            nav = self._nav.step_to(bb, tgt, tolerance=4.0, xz_only=True)
            if nav.status == "UNKNOWN":
                return "UNKNOWN"
            return "RUNNING"

        eid = int(ent.get("id", -1))
        epos = [float(v) for v in ent["pos"]]
        ename = str(ent.get("name") or "")

        # 4) Safety abort before picking a fight with a hostile while low HP
        if ename in HOSTILE_MOBS and bb.health < 10.0:
            bb.last_failure_reason = f"low_hp_for_mob:{ename}"
            return "NEEDS_AI"

        # 5) Non-lethal shears shortcut for sheep wool
        if self.item == "white_wool" and ename == "sheep" and bb.inventory_counts.get("shears", 0) > 0:
            if dist3(bb.pos, epos) > 3.2:
                nav = self._nav.step_to(bb, epos, tolerance=2.5)
                if nav.status == "UNKNOWN":
                    return "UNKNOWN"
                return "RUNNING"
            out = self.ctx.execute_write(
                bb,
                "interact",
                {"entity_id": eid, "item": "shears"},
                lambda _id=eid: self.ctx.client.interact(entity_id=_id, item="shears"),
            )
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            return "RUNNING"

        # 6) Approach & melee strike
        if (bb.get("failed_combat_entities") or {}).get(eid, 0.0) > time.time():
            bb.last_failure_reason = f"mob_unreachable:{ename}"
            return "NEEDS_AI"
        pursue = (self.item == "string" and bb.health >= 14 and abs(epos[1] - bb.pos[1]) <= 3
                  and dist3(bb.pos, epos) <= 12 and not self.ctx.gateway.entity_sight_blocked(bb.dimension, bb.pos, epos))
        out = self._combat.melee_step(bb, eid, epos, max_hits=3, pursue=pursue)
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        if out.status == "FAILED_LOCAL":
            self._explore_steps += 2
        return "RUNNING"
