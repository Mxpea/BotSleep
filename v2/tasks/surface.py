"""L3b Deterministic ReturnToSurfaceTask: safely staircases out of caves/mines back to open sky."""

from __future__ import annotations

from collections import deque
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from v2.bt.blackboard import Blackboard
from v2.domain import (
    AIR_BLOCKS,
    Coord3,
    GRAVITY_BLOCKS,
    HAZARD_BLOCKS,
    HOSTILE_MOBS,
    LEAF_BLOCKS,
    LIQUID_BLOCKS,
    LOG_BLOCKS,
    NON_SOLID_BLOCKS,
    OVERWORLD_LOG_TYPES,
    PASS_THROUGH_BLOCKS,
    PICKAXE_TIERS,
    PLANK_ITEMS,
    SCAFFOLD_BLOCKS,
    SOFT_OCCLUDERS,
    WATER_BLOCKS,
    block_coord,
    dist2_xz,
    dist3,
    has_in_place_wood_for_pickaxe,
    is_corpse_recovery_exempt,
    pick_best_item,
)
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.primitives.base import PrimitiveContext
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.navigate import NavigatePrimitive
from v2.primitives.place_build import PlaceBuildPrimitive
from v2.tasks.base import Task


def save_anchor_landmark(db: Any, bb: Blackboard, bb_slot: str, kind: str, pos: Coord3, *, writer: str = "surface") -> None:
    """Persist an anchor coordinate to Blackboard and UnifiedWorldDB landmarks (or duck-typed mock)."""
    coord = (int(pos[0]), int(pos[1]), int(pos[2]))
    bb.set(bb_slot, coord, writer=writer)
    if db is None:
        return
    if hasattr(db, "save_landmark"):
        db.save_landmark(bb.dimension, kind, "latest", coord)
    elif hasattr(db, "upsert_landmark"):
        db.upsert_landmark(bb.dimension, kind, "latest", coord)


def load_anchor_landmark(db: Any, bb: Blackboard, bb_slot: str, kind: str, *, writer: str = "surface") -> Optional[Coord3]:
    """Read an anchor coordinate from Blackboard first, falling back to UnifiedWorldDB landmarks."""
    cached = bb.get(bb_slot)
    if isinstance(cached, (list, tuple)) and len(cached) == 3:
        return (int(cached[0]), int(cached[1]), int(cached[2]))
    if db is None:
        return None
    row: Optional[dict] = None
    if hasattr(db, "list_landmarks"):
        rows = db.list_landmarks(bb.dimension, kind=kind)
        row = next((r for r in rows if r.get("name") == "latest"), rows[0] if rows else None)
    elif hasattr(db, "get_landmark"):
        row = db.get_landmark(bb.dimension, kind, "latest")
    if isinstance(row, dict):
        pos = row.get("pos")
        if isinstance(pos, (list, tuple)) and len(pos) == 3:
            coord = (int(pos[0]), int(pos[1]), int(pos[2]))
            bb.set(bb_slot, coord, writer=writer)
            return coord
    return None


_PROTECTED_SURFACE_BLOCKS = frozenset({
    "bedrock", "obsidian", "crafting_table", "furnace", "chest",
    "blast_furnace", "smoker", "nether_portal",
})
_SOFT_SURFACE_DIG_BLOCKS = SOFT_OCCLUDERS | LEAF_BLOCKS | frozenset({
    "sand", "red_sand", "gravel", "clay", "mud", "snow_block",
})


def nearby_surface_height(bb: Blackboard, gateway: VirtualWorldGateway) -> int:
    """Use the known elevation of a nearby mine entrance when leaving a hillside."""
    entry = load_anchor_landmark(gateway.db, bb, "last_surface_anchor", "surface_entry")
    return max(62, entry[1]) if entry is not None and dist2_xz(bb.pos, entry) <= 64 else 62


_NON_UNDERGROUND_OVERHEAD_EXTRA = frozenset({
    "mushroom_stem", "bee_nest", "mangrove_roots", "muddy_mangrove_roots",
})
_NON_UNDERGROUND_OVERHEAD_SUFFIXES = (
    "_log", "_wood", "_stem", "_hyphae", "_leaves", "_mushroom_block",
)


def is_non_underground_overhead(name: str) -> bool:
    """Return True for air, non-solid blocks, and tree/fungus canopy/trunk blocks (not underground rock ceilings)."""
    return (
        name in (AIR_BLOCKS | LEAF_BLOCKS | LOG_BLOCKS | NON_SOLID_BLOCKS | _NON_UNDERGROUND_OVERHEAD_EXTRA)
        or name.endswith(_NON_UNDERGROUND_OVERHEAD_SUFFIXES)
    )


def is_underground(bb: Blackboard, gateway: VirtualWorldGateway, *, min_surface_y: int = 58) -> bool:
    """Return True when overworld bot sits below min_surface_y beneath a solid non-tree ceiling."""
    if bb.dimension != "overworld":
        return False
    fx, fy, fz = block_coord(bb.pos)
    if fy >= min_surface_y:
        return False
    column = [(fx, fy + dy, fz) for dy in range(2, 8)]
    fetched = gateway.prefetch_blocks(bb.dimension, column, max_age=4.0)
    return any(
        (ent := fetched.get(c)) is not None and not is_non_underground_overhead(ent.name)
        for c in column
    )


_PICKAXE_MAX_DURABILITY: Dict[str, int] = {
    "netherite_pickaxe": 2031,
    "diamond_pickaxe": 1561,
    "iron_pickaxe": 250,
    "stone_pickaxe": 131,
    "golden_pickaxe": 32,
    "wooden_pickaxe": 59,
}
_PICKAXE_DEFAULT_DURABILITY: Dict[str, int] = {
    "netherite_pickaxe": 1800,
    "diamond_pickaxe": 1400,
    "iron_pickaxe": 220,
    "stone_pickaxe": 110,
    "golden_pickaxe": 28,
    "wooden_pickaxe": 50,
}


def convertible_planks(inv: Dict[str, int]) -> int:
    """Count total planks available directly or by converting carried overworld logs."""
    return (
        4 * sum(inv.get(log, 0) for log in OVERWORLD_LOG_TYPES)
        + sum(inv.get(plank, 0) for plank in PLANK_ITEMS)
    )


def wood_equivalents(inv: Dict[str, int]) -> int:
    """Count carried mining supplies in planks, including convertible logs and sticks."""
    return convertible_planks(inv) + inv.get("stick", 0) // 2


def qualifying_pickaxes(min_tier: Optional[str]) -> Tuple[str, ...]:
    if min_tier and min_tier in PICKAXE_TIERS:
        return PICKAXE_TIERS[: PICKAXE_TIERS.index(min_tier) + 1]
    return PICKAXE_TIERS


def _extract_item_durability(entry: Dict[str, Any], name: str) -> Optional[int]:
    dur = entry.get("durability")
    if isinstance(dur, (list, tuple)) and len(dur) >= 1 and dur[0] is not None:
        return max(0, int(dur[0]))
    if isinstance(dur, (int, float)) and not isinstance(dur, bool):
        return max(0, int(dur))
    used = entry.get("durability_used")
    if isinstance(used, (int, float)) and not isinstance(used, bool):
        max_d = _PICKAXE_MAX_DURABILITY.get(name, 100)
        return max(0, max_d - int(used))
    return None


def pickaxe_effective_durability(bb: Blackboard, min_tier: Optional[str] = None) -> int:
    """Sum remaining durability across qualifying pickaxes from bb.inventory['items'] & 'held'."""
    qualifying = set(qualifying_pickaxes(min_tier))
    inv_raw = bb.inventory if isinstance(bb.inventory, dict) else {}
    items = inv_raw.get("items") if isinstance(inv_raw.get("items"), list) else []
    held = inv_raw.get("held") if isinstance(inv_raw.get("held"), dict) else None

    records: List[List[Any]] = []  # [name, slot, count, dur_or_none]
    for entry in items:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "")
        if name not in qualifying:
            continue
        cnt = max(1, int(entry.get("count", 1) or 1))
        slot = entry.get("slot")
        dur = _extract_item_durability(entry, name)
        records.append([name, int(slot) if slot is not None else None, cnt, dur])

    if held is not None:
        h_name = str(held.get("name") or "")
        if h_name in qualifying:
            h_slot = int(held["slot"]) if held.get("slot") is not None else None
            h_dur = _extract_item_durability(held, h_name)
            matched = False
            if h_slot is not None:
                for rec in records:
                    if rec[0] == h_name and rec[1] == h_slot:
                        if rec[3] is None and h_dur is not None:
                            rec[3] = h_dur
                        matched = True
                        break
            else:
                for rec in records:
                    if rec[0] == h_name:
                        if rec[3] is None and h_dur is not None:
                            rec[3] = h_dur
                        matched = True
                        break
            if not matched:
                records.append([h_name, h_slot, max(1, int(held.get("count", 1) or 1)), h_dur])

    total = 0
    counted_by_name: Dict[str, int] = {}
    for name, _slot, cnt, dur in records:
        counted_by_name[name] = counted_by_name.get(name, 0) + cnt
        eff = dur if dur is not None else _PICKAXE_DEFAULT_DURABILITY.get(name, 100)
        total += eff * cnt

    for name in qualifying:
        inv_cnt = int(bb.inventory_counts.get(name, 0) or 0)
        rem_cnt = inv_cnt - counted_by_name.get(name, 0)
        if rem_cnt > 0:
            total += rem_cnt * _PICKAXE_DEFAULT_DURABILITY.get(name, 100)
    return total


def has_explicit_pickaxe_durability(bb: Blackboard, min_tier: Optional[str] = None) -> bool:
    """Return True when inventory/held includes explicit durability metadata for a qualifying pickaxe."""
    qualifying = set(qualifying_pickaxes(min_tier))
    inv_raw = bb.inventory if isinstance(bb.inventory, dict) else {}
    items = inv_raw.get("items") if isinstance(inv_raw.get("items"), list) else []
    held = inv_raw.get("held") if isinstance(inv_raw.get("held"), dict) else None
    for entry in items:
        if isinstance(entry, dict) and str(entry.get("name") or "") in qualifying:
            if _extract_item_durability(entry, str(entry["name"])) is not None:
                return True
    if held is not None and str(held.get("name") or "") in qualifying:
        return _extract_item_durability(held, str(held["name"])) is not None
    return False


def underground_return_durability_margin(
    bb: Blackboard,
    gateway: VirtualWorldGateway,
    fy: int,
    min_tier: str,
    *,
    target_y: Optional[int] = None,
) -> int:
    """Compute depth-scaled pickaxe durability margin needed to climb safely back to the surface."""
    surface_y = nearby_surface_height(bb, gateway)
    depth = max(0, surface_y - fy)
    descent_extra = min(20, max(0, fy - target_y)) if target_y is not None else 0
    inv = bb.inventory_counts
    high_tier = (
        min_tier in {"diamond_pickaxe", "iron_pickaxe", "netherite_pickaxe"}
        or int(inv.get("iron_pickaxe", 0) or 0) > 0
        or int(inv.get("diamond_pickaxe", 0) or 0) > 0
        or int(inv.get("netherite_pickaxe", 0) or 0) > 0
    )
    if high_tier:
        return min(180, max(50, 3 * depth + 15 + descent_extra))
    stone_held = int(inv.get("stone_pickaxe", 0) or 0) > 0
    if not stone_held and int(inv.get("wooden_pickaxe", 0) or 0) > 0:
        return min(40, max(25, 2 * depth + 10))
    return min(100, max(40, 3 * depth + 12 + descent_extra))


def select_in_place_replacement_pickaxe(bb: Blackboard, ctx: PrimitiveContext, min_tier: str) -> Optional[str]:
    """Return pickaxe item name to craft in place underground if wood + material exist, else None."""
    from v2.primitives.craft import CraftPrimitive

    inv = bb.inventory_counts
    has_table = inv.get("crafting_table", 0) >= 1 or CraftPrimitive(ctx).find_nearby_table(bb) is not None
    if not has_in_place_wood_for_pickaxe(inv, has_nearby_table=has_table):
        return None
    if min_tier in {"diamond_pickaxe", "netherite_pickaxe"}:
        return "diamond_pickaxe" if inv.get("diamond", 0) >= 3 else None
    if inv.get("iron_ingot", 0) >= 3 or (min_tier == "iron_pickaxe" and inv.get("stone_pickaxe", 0) > 0):
        return "iron_pickaxe"
    has_stone = inv.get("cobblestone", 0) >= 3 or inv.get("cobbled_deepslate", 0) >= 3
    if has_stone:
        if min_tier != "iron_pickaxe":
            return "stone_pickaxe"
        if inv.get("stone_pickaxe", 0) < 1:
            return "stone_pickaxe"
    return None


def handle_active_tool_or_surface_child(
    task: Task,
    bb: Blackboard,
    *,
    durability_fn: Optional[Callable[[Blackboard, Optional[str]], int]] = None,
) -> Optional[str]:
    """Advance or clear active return_to_surface / pickaxe AcquireItemTask child tasks."""
    child = task._active_child
    if child is not None and child.name == "return_to_surface":
        if "return_to_surface" in getattr(bb, "_active_task_stack", ()):
            task._clear_child(bb)
        elif child.is_finished(bb):
            task._clear_child(bb)
            if bb.last_failure_reason == "dig:no_proper_tool":
                bb.last_failure_reason = ""
        else:
            return task.run_child(bb, child)

    child_item = getattr(child, "item", None)
    if child is not None and child_item in PICKAXE_TIERS:
        dur_reader = durability_fn or pickaxe_effective_durability
        if getattr(child, "count", 1) > 1:
            have = bb.inventory_counts.get(child_item, 0)
            if have < child.count - 1:
                healthy = dur_reader(bb, child_item) >= 25
                child.count = max(1, have if healthy else have + 1)
        if child.is_finished(bb):
            task._clear_child(bb)
            if bb.last_failure_reason == "dig:no_proper_tool":
                bb.last_failure_reason = ""
        else:
            return task.run_child(bb, child)
    return None


def check_underground_tool_and_wood_guard(
    task: Task,
    ctx: PrimitiveContext,
    catalogue: Any,
    bb: Blackboard,
    fy: int,
    min_tier: str = "wooden_pickaxe",
    *,
    target_y: Optional[int] = None,
    durability_fn: Optional[Callable[[Blackboard, Optional[str]], int]] = None,
    craft_pick_fn: Optional[Callable[[Blackboard, str], Optional[str]]] = None,
) -> Optional[str]:
    """Enforce cross-task underground low-wood abort and depth-scaled pickaxe return margin."""
    if bb.dimension != "overworld":
        if bb.get("underground_low_wood"):
            bb.set("underground_low_wood", False, writer=task.name)
        return None
    surface_y = max(62, nearby_surface_height(bb, ctx.gateway))
    still_underground = fy < 54 or (
        fy < surface_y - 4
        and is_underground(bb, ctx.gateway, min_surface_y=min(surface_y, fy + 8))
    )
    if not still_underground:
        if bb.get("underground_low_wood"):
            bb.set("underground_low_wood", False, writer=task.name)
        return None
    if "return_to_surface" in getattr(bb, "_active_task_stack", ()):
        return None

    from v2.primitives.craft import CraftPrimitive
    from v2.tasks.acquire import AcquireItemTask

    inv = bb.inventory_counts
    dur_reader = durability_fn or pickaxe_effective_durability
    qual_dur = dur_reader(bb, min_tier)
    no_proper_tool = bb.last_failure_reason == "dig:no_proper_tool"
    corpse_exempt = is_corpse_recovery_exempt(bb)
    has_nearby_table = CraftPrimitive(ctx).find_nearby_table(bb) is not None
    has_wood = has_in_place_wood_for_pickaxe(inv, has_nearby_table=has_nearby_table)
    craft_pick = (
        craft_pick_fn(bb, min_tier)
        if craft_pick_fn is not None
        else select_in_place_replacement_pickaxe(bb, ctx, min_tier)
    )
    explicit_dur = has_explicit_pickaxe_durability(bb, min_tier)

    if not has_wood:
        bb.set("underground_low_wood", not corpse_exempt, writer=task.name)
        last_warn = int(getattr(task, "_last_low_wood_warn_tick", -100))
        if (bb.tick_index - last_warn) >= 20 or last_warn < 0:
            setattr(task, "_last_low_wood_warn_tick", bb.tick_index)
            evt = "underground_low_wood_corpse_exempt" if corpse_exempt else "underground_low_wood_warning"
            bb.log_event(task.name, evt, f"y={fy} wood_eq={wood_equivalents(inv)} dur={qual_dur}")
    elif bb.get("underground_low_wood"):
        bb.set("underground_low_wood", False, writer=task.name)

    min_safe_dur = (
        25
        if (craft_pick is not None or has_wood)
        else underground_return_durability_margin(bb, ctx.gateway, fy, min_tier, target_y=target_y)
    )

    tod = int(bb.status.get("time_of_day", 1000)) % 24000
    is_night = 12541 <= tod <= 23458

    forbid_surface = bool(bb.get("forbid_surface_return"))
    deep_protected_work = (
        not no_proper_tool
        and (
            (forbid_surface and qual_dur >= 12)
            or inv.get("diamond_pickaxe", 0) > 0
            or inv.get("netherite_pickaxe", 0) > 0
            or (
                task.name in {"enter_nether", "acquire:obsidianx1"}
                and (inv.get("iron_pickaxe", 0) > 0 or fy <= 16)
                and qual_dur >= 40
            )
            or (fy <= 16 and qual_dur >= 100)
        )
    )

    if (
        not has_wood
        and not corpse_exempt
        and not deep_protected_work
        and not is_night
        and craft_pick is None
        and explicit_dur
        and wood_equivalents(inv) < 16
        and qual_dur >= min_safe_dur
        and not no_proper_tool
    ):
        bb.log_event(
            task.name,
            "underground_low_wood_abort",
            f"y={fy} surface_y={surface_y} wood_eq={wood_equivalents(inv)} dur={qual_dur}",
        )
        return task.run_child(
            bb,
            ReturnToSurfaceTask(ctx, target_y=surface_y, catalogue=catalogue),
        )

    if qual_dur < min_safe_dur or no_proper_tool:
        if craft_pick is not None:
            if no_proper_tool and inv.get(craft_pick, 0) >= 2 and qual_dur >= 25:
                bb.last_failure_reason = ""
                return None
            res = task.run_child(
                bb,
                AcquireItemTask(ctx, catalogue, craft_pick, inv.get(craft_pick, 0) + 1),
            )
            if res == "COMPLETED" and bb.last_failure_reason == "dig:no_proper_tool":
                bb.last_failure_reason = ""
            return res
        if not corpse_exempt or qual_dur < 25 or no_proper_tool:
            # At night or during deep diamond/obsidian/portal work, keep working while tool durability stays usable.
            if not no_proper_tool and ((is_night and qual_dur >= 12) or (deep_protected_work and qual_dur >= 25)):
                return None
            bb.log_event(
                task.name,
                "underground_return_margin_abort",
                f"y={fy} surface_y={surface_y} dur={qual_dur} margin={min_safe_dur} wood_eq={wood_equivalents(inv)}",
            )
            return task.run_child(
                bb,
                ReturnToSurfaceTask(ctx, target_y=surface_y, catalogue=catalogue),
            )
    return None


class ReturnToSurfaceTask(Task):
    """Steps up a safe 3-high staircase until reaching surface Y or continuous open sky."""

    SEALED_BAREHAND_DIGS_PER_LEVEL = 6
    SEALED_BAREHAND_MAX_TOTAL_DIGS = 120
    MAX_SIDESTEPS_WITHOUT_CLIMB = 8

    def __init__(
        self,
        ctx: PrimitiveContext,
        *,
        target_y: int = 62,
        max_steps: Optional[int] = None,
        catalogue: Optional[Any] = None,
    ) -> None:
        super().__init__("return_to_surface")
        self.ctx = ctx
        self.target_y = int(target_y)
        self.max_steps = 96 if max_steps is None else max(1, int(max_steps))
        self._credit_ascent = max_steps is None
        self._highest_y: Optional[int] = None
        self._dig = DigCollectPrimitive(ctx)
        self._nav = NavigatePrimitive(ctx)
        self._place = PlaceBuildPrimitive(ctx)
        self._dir_idx: int = 0
        self._steps: int = 0
        self._dirs = ((1, 0), (0, 1), (-1, 0), (0, -1))
        self._surface_relay_failed = False
        self._last_ascent_origin: Optional[Coord3] = None
        self._last_trail_step_from: Optional[Coord3] = None
        self._surface_route_exhausted: bool = False
        self._surface_route_stalls: int = 0
        self._surface_route_last_pos: Optional[Tuple[float, float, float]] = None
        self._no_pick_hard_digs: int = 0
        self._escape_pick_failed: bool = False
        self._escape_catalogue: Optional[Any] = catalogue
        self._open_pillar_stalls: int = 0
        self._open_pillar_last_y: Optional[int] = None
        self._sealed_barehand_highest_y: Optional[int] = None
        self._sealed_barehand_level_digs: int = 0
        self._sealed_barehand_total_digs: int = 0
        self._sidestep_visited: Set[Coord3] = set()
        self._sidestep_steps_without_climb: int = 0
        self._sidestep_highest_y: Optional[int] = None

    def stop(self, bb: Blackboard) -> None:
        self._dig.clear_cache()
        self._surface_relay_failed = False
        self._last_ascent_origin = None
        self._last_trail_step_from = None
        self._surface_route_exhausted = False
        self._surface_route_stalls = 0
        self._surface_route_last_pos = None
        self._no_pick_hard_digs = 0
        self._escape_pick_failed = False
        self._open_pillar_stalls = 0
        self._open_pillar_last_y = None
        self._sealed_barehand_highest_y = None
        self._sealed_barehand_level_digs = 0
        self._sealed_barehand_total_digs = 0
        self._sidestep_visited.clear()
        self._sidestep_steps_without_climb = 0
        self._sidestep_highest_y = None
        super().stop(bb)

    def _craft_escape_pick(self, bb: Blackboard) -> Optional[str]:
        from v2.primitives.craft import CraftPrimitive
        from v2.tasks.acquire import AcquireItemTask
        from v2.tasks.catalogue import TaskCatalogue

        if self._escape_pick_failed:
            return None
        if self._escape_catalogue is None:
            self._escape_catalogue = TaskCatalogue()
        inv = bb.inventory_counts
        rem_planks: Dict[str, int] = {}
        for plank in PLANK_ITEMS:
            species = plank.removesuffix("_planks")
            log_item = f"{species}_stem" if species in {"crimson", "warped"} else f"{species}_log"
            total = int(inv.get(plank, 0)) + 4 * int(inv.get(log_item, 0))
            if total > 0:
                rem_planks[plank] = total

        def _reserve_single_species_planks(needed: int) -> bool:
            cand = min((p for p, cnt in rem_planks.items() if cnt >= needed), key=lambda p: rem_planks[p], default=None)
            if cand is None:
                return False
            rem_planks[cand] -= needed
            return True

        has_table = bool(inv.get("crafting_table", 0) > 0 or CraftPrimitive(self.ctx).find_nearby_table(bb) is not None)
        if not has_table and not _reserve_single_species_planks(4):
            return None
        need_sticks = max(0, 2 - int(inv.get("stick", 0)))
        if need_sticks > 0 and not _reserve_single_species_planks(2):
            return None

        check_inv: Dict[str, int] = dict(inv)
        for plank in PLANK_ITEMS:
            species = plank.removesuffix("_planks")
            log_item = f"{species}_stem" if species in {"crimson", "warped"} else f"{species}_log"
            check_inv[plank] = rem_planks.get(plank, 0)
            check_inv[log_item] = 0
        check_inv["stick"] = max(int(inv.get("stick", 0)), 2)

        chosen_pick: Optional[str] = None
        for pick in ("stone_pickaxe", "iron_pickaxe", "wooden_pickaxe"):
            rec = self._escape_catalogue.get_best_recipe(pick, check_inv)
            if rec is None:
                continue
            ok = True
            for ing, qty in rec.ingredients.items():
                if ing == "stick":
                    if check_inv.get("stick", 0) < qty:
                        ok = False
                        break
                elif ing.endswith("_planks"):
                    if rem_planks.get(ing, 0) < qty:
                        ok = False
                        break
                elif int(inv.get(ing, 0)) < qty:
                    ok = False
                    break
            if ok:
                chosen_pick = pick
                break

        if chosen_pick is None:
            return None
        res = self.run_child(bb, AcquireItemTask(self.ctx, self._escape_catalogue, chosen_pick, 1))
        if res in {"FAILED_LOCAL", "NEEDS_AI"}:
            self._clear_child(bb)
            self._escape_pick_failed = True
            return None
        return res

    def _try_plug_water_cell(self, bb: Blackboard, cell: Coord3) -> Optional[str]:
        scaffold = pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS)
        if scaffold is None or self.ctx.gateway.unreachable.is_blocked(bb.dimension, cell, "place"):
            return None
        p_out = self._place.place_at(bb, scaffold, cell)
        if p_out.status == "UNKNOWN":
            return "UNKNOWN"
        if p_out.status in {"OK", "PROGRESSED"}:
            return "RUNNING"
        return "FAILED_WRITE" if bb.writes_this_tick >= 1 else None

    def _find_plug_water_neighbor(self, bb: Blackboard, cell: Coord3) -> Optional[Coord3]:
        """If cell is blocked only by lateral water (no lava / overhead liquid), return that water neighbor to plug."""
        cx, cy, cz = cell
        lateral = [(cx + 1, cy, cz), (cx - 1, cy, cz), (cx, cy, cz + 1), (cx, cy, cz - 1)]
        probe = [(cx, cy, cz), (cx, cy + 1, cz)] + lateral
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
        target_ent = fetched.get((cx, cy, cz))
        if target_ent is not None and (target_ent.name in _PROTECTED_SURFACE_BLOCKS or target_ent.name.endswith("_bed")):
            return None
        overhead = fetched.get((cx, cy + 1, cz))
        if overhead is not None and overhead.name in GRAVITY_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS:
            return None
        if any((ent := fetched.get(c)) is not None and ent.name in HAZARD_BLOCKS for c in lateral):
            return None
        for c in lateral:
            ent = fetched.get(c)
            if ent is not None and ent.name in WATER_BLOCKS:
                return c
        return None

    def is_finished(self, bb: Blackboard) -> bool:
        if bb.dimension != "overworld":
            return True
        fx, fy, fz = block_coord(bb.pos)
        if self.target_y < 62 and fy >= self.target_y:
            return True
        sky_col = [(fx, fy + dy, fz) for dy in range(2, 12)]
        if fy >= self.target_y:
            lat_checks = [
                (fx + dx, fy + dy, fz + dz)
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
                for dy in (1, 2)
            ]
            fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, sky_col + lat_checks, max_age=3.0)
            all_clear = all(
                (ent := fetched.get(c)) is not None and is_non_underground_overhead(ent.name)
                for c in sky_col
            )
            if not all_clear:
                if any(
                    (ent := fetched.get(c)) is not None and is_non_underground_overhead(ent.name)
                    for c in sky_col
                ):
                    return False
                return True
            # Avoid stopping inside a 1x1 skylight hole or 1-wide staircase trench beneath crust walls.
            open_sides = sum(
                1
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
                if all(
                    (ne := fetched.get((fx + dx, fy + dy, fz + dz))) is not None
                    and is_non_underground_overhead(ne.name)
                    for dy in (1, 2)
                )
            )
            return open_sides >= 3
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, sky_col, max_age=3.0)
        return all(
            (ent := fetched.get(c)) is not None and ent.name in (AIR_BLOCKS | LEAF_BLOCKS)
            for c in sky_col
        )

    def _is_safe_to_dig(self, bb: Blackboard, cell: Coord3) -> bool:
        cx, cy, cz = cell
        probe = [(cx, cy, cz), (cx, cy + 1, cz), (cx + 1, cy, cz), (cx - 1, cy, cz), (cx, cy, cz + 1), (cx, cy, cz - 1)]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
        target_ent = fetched.get((cx, cy, cz))
        if target_ent is not None and (
            target_ent.name in _PROTECTED_SURFACE_BLOCKS or target_ent.name.endswith("_bed")
        ):
            return False
        overhead = fetched.get((cx, cy + 1, cz))
        if overhead is not None and overhead.name in GRAVITY_BLOCKS:
            return False
        return not any(
            (ent := fetched.get(c)) is not None and (ent.name in HAZARD_BLOCKS or ent.name in LIQUID_BLOCKS)
            for c in probe
        )

    def _step_out_from_under_gravel(self, bb: Blackboard, origin: Coord3) -> Optional[str]:
        x, y, z = origin
        cap = self.ctx.gateway.get_block(bb.dimension, (x, y + 3, z), allow_fetch=True)
        if cap is None or cap.name not in GRAVITY_BLOCKS:
            return None
        for dx, dz in self._dirs:
            sx, sz = x + dx, z + dz
            cells = [(sx, h, sz) for h in range(y - 2, y + 4)]
            terrain = self.ctx.gateway.prefetch_blocks(bb.dimension, cells, max_age=2.0)
            if any(terrain.get(c) is None for c in cells):
                continue
            for sy in (y, y - 1):
                floor = terrain[(sx, sy - 1, sz)].name
                if floor in NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS:
                    continue
                if any(terrain[(sx, h, sz)].name not in AIR_BLOCKS for h in range(sy, min(y + 4, max(y + 2, sy + 3)))):
                    continue
                cover = terrain[(sx, sy + 3, sz)].name
                if cover in GRAVITY_BLOCKS | LIQUID_BLOCKS:
                    continue
                out = self._nav.step_to(bb, (sx + 0.5, float(sy), sz + 0.5),
                                        tolerance=0.35, avoid_block_breaking=lambda _: True)
                if out.status == "UNKNOWN":
                    return "UNKNOWN"
                if out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                    return "RUNNING"
        return None

    @staticmethod
    def _is_soft_or_wood(name: str) -> bool:
        return name in _SOFT_SURFACE_DIG_BLOCKS or name.endswith(("_log", "_planks"))

    def _has_solid_place_support(self, bb: Blackboard, cell: Coord3) -> Optional[str]:
        """Return best scaffold item if `cell` is placeable against a solid neighbor, else None."""
        scaffold = pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS)
        if scaffold is None or self.ctx.gateway.unreachable.is_blocked(bb.dimension, cell, "place"):
            return None
        nbs = [
            (cell[0] + ox, cell[1] + oy, cell[2] + oz)
            for ox, oy, oz in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))
        ]
        nb_map = self.ctx.gateway.prefetch_blocks(bb.dimension, nbs, max_age=3.0)
        if not any((nb_e := nb_map.get(nb)) is not None and nb_e.name not in NON_SOLID_BLOCKS for nb in nbs):
            return None
        return scaffold

    def _try_pillar_open_chimney(self, bb: Blackboard, fx: int, fy: int, fz: int) -> Tuple[Optional[str], bool]:
        """Attempt 3D scaffold pillar straight up an open chimney (>=4 air blocks above feet)."""
        sky_open = [(fx, fy + 2, fz), (fx, fy + 3, fz), (fx, fy + 4, fz), (fx, fy + 5, fz)]
        sky_cap = (fx, fy + 6, fz)
        sky_map = self.ctx.gateway.prefetch_blocks(bb.dimension, sky_open + [sky_cap], max_age=2.0)
        has_open_sky_chimney = all(
            (e := sky_map.get(c)) is not None and e.name in (AIR_BLOCKS | LEAF_BLOCKS) for c in sky_open
        )
        cap_ent = sky_map.get(sky_cap)
        cap_hazard = cap_ent is not None and cap_ent.name in (LIQUID_BLOCKS | HAZARD_BLOCKS)
        can_scaffold_pillar = (
            has_open_sky_chimney
            and not cap_hazard
            and self._open_pillar_stalls < 3
            and pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS) is not None
        )
        if not can_scaffold_pillar:
            return None, False
        p_nav = self._nav.step_to(
            bb,
            (fx + 0.5, float(fy + 3), fz + 0.5),
            tolerance=0.8,
            prefer_3d=True,
            avoid_hard_rock_without_pick=True,
        )
        if p_nav.status == "UNKNOWN":
            return "UNKNOWN", True
        if p_nav.status in {"OK", "PROGRESSED"}:
            return "RUNNING", True
        self._open_pillar_stalls += 1
        still_can = self._open_pillar_stalls < 3
        if bb.writes_this_tick >= 1:
            return "RUNNING", still_can
        return None, still_can

    def _is_usable_open_or_soft_ascent(
        self, bb: Blackboard, fx: int, fy: int, fz: int, dx: int, dz: int
    ) -> Tuple[bool, bool]:
        """Return (strictly_known_usable, optimistic_for_direction_pick) for pickless soft/open ascent."""
        c_clr = [(fx, fy + 2, fz), (fx + dx, fy + 2, fz + dz), (fx + dx, fy + 1, fz + dz)]
        floor_cell = (fx + dx, fy, fz + dz)
        next_roof = (fx + dx, fy + 3, fz + dz)
        above_roof = (fx + dx, fy + 4, fz + dz)
        c_map = self.ctx.gateway.prefetch_blocks(bb.dimension, c_clr + [floor_cell, next_roof, above_roof], max_age=3.0)

        roof = c_map.get(next_roof)
        covering = c_map.get(above_roof)
        if (
            roof is not None
            and roof.name not in NON_SOLID_BLOCKS
            and covering is not None
            and covering.name in (GRAVITY_BLOCKS | LIQUID_BLOCKS)
        ):
            return False, False

        strict = True
        optimistic = True
        for cc in c_clr:
            e = c_map.get(cc)
            if e is None:
                strict = False
                continue
            if e.name in ((PASS_THROUGH_BLOCKS - HAZARD_BLOCKS) | LEAF_BLOCKS):
                continue
            if (
                self._is_soft_or_wood(e.name)
                and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, cc, "dig")
                and self._is_safe_to_dig(bb, cc)
            ):
                continue
            strict = False
            optimistic = False
            break

        if not optimistic:
            return False, False

        floor_ent = c_map.get(floor_cell)
        if floor_ent is not None and floor_ent.name in HAZARD_BLOCKS:
            return False, False
        if floor_ent is None or floor_ent.name in NON_SOLID_BLOCKS:
            if self._has_solid_place_support(bb, floor_cell) is None:
                return False, False
        return strict, True

    def _record_barehand_escape_dig(
        self,
        bb: Blackboard,
        fy: int,
        cell: Coord3,
        d_out: Any,
        *,
        sealed_underground_no_pick: bool,
        hard_digs: int,
    ) -> None:
        if d_out.status != "OK":
            return
        if sealed_underground_no_pick:
            self._sealed_barehand_level_digs += 1
            self._sealed_barehand_total_digs += 1
            bb.set(
                "surface_sealed_barehand_state",
                (
                    self._sealed_barehand_highest_y,
                    self._sealed_barehand_level_digs,
                    self._sealed_barehand_total_digs,
                ),
                writer="surface",
            )
            bb.log_event(
                self.name,
                "sealed_barehand_climb_dig",
                f"y={fy} cell={cell} level_digs={self._sealed_barehand_level_digs} total={self._sealed_barehand_total_digs}",
            )
        elif (
            isinstance(d_out.details, dict)
            and "no proper tool" in str(d_out.details.get("warning") or "").lower()
        ):
            self._no_pick_hard_digs = hard_digs + 1
            bb.set("surface_no_pick_hard_digs", self._no_pick_hard_digs, writer="surface")

    def _hostile_in_direction(self, bb: Blackboard, fx: int, sy: int, fz: int, dx: int, dz: int) -> bool:
        for ent in bb.entities:
            if not isinstance(ent, dict):
                continue
            if str(ent.get("name") or "") not in HOSTILE_MOBS and str(ent.get("type") or "") != "hostile":
                continue
            epos = ent.get("pos")
            if not isinstance(epos, (list, tuple)) or len(epos) != 3:
                continue
            ex, ey, ez = float(epos[0]), float(epos[1]), float(epos[2])
            if abs(ey - sy) <= 4.0 and dist3(bb.pos, (ex, ey, ez)) <= 12.0 and dx * (ex - fx) + dz * (ez - fz) > 0:
                return True
        return False

    def _try_safe_sidestep(
        self,
        bb: Blackboard,
        origin: Coord3,
        *,
        has_pick: bool,
        sealed_underground_no_pick: bool,
        open_or_soft_available: bool,
    ) -> Tuple[Optional[str], bool]:
        """Move horizontally (or step down 1 block) to escape a blocked overhead column without breaching hazards."""
        fx, fy, fz = origin
        if self._sidestep_steps_without_climb >= self.MAX_SIDESTEPS_WITHOUT_CLIMB:
            return None, False

        hard_digs = max(self._no_pick_hard_digs, int(bb.get("surface_no_pick_hard_digs", 0) or 0))
        no_pick_cap_hit = False
        candidates: List[Tuple[Tuple[int, int, int, int], int, int, int, int, List[Coord3]]] = []

        for sy in (fy, fy - 1):
            for cand_i in range(len(self._dirs)):
                idx = (self._dir_idx + cand_i) % len(self._dirs)
                dx, dz = self._dirs[idx]
                sx, sz = fx + dx, fz + dz
                if (sx, sy, sz) in self._sidestep_visited:
                    continue
                if self._hostile_in_direction(bb, fx, sy, fz, dx, dz):
                    continue

                clearance = (
                    [(sx, fy + 1, sz), (sx, fy, sz)]
                    if sy == fy
                    else [(sx, fy + 1, sz), (sx, fy, sz), (sx, fy - 1, sz)]
                )
                floor_cell = (sx, sy - 1, sz)
                next_overhead = (sx, sy + 2, sz)
                fetched = self.ctx.gateway.prefetch_blocks(
                    bb.dimension, clearance + [floor_cell, next_overhead], max_age=3.0
                )

                oh_ent = fetched.get(next_overhead)
                if oh_ent is not None and oh_ent.name in (HAZARD_BLOCKS | LIQUID_BLOCKS):
                    continue

                floor_ent = fetched.get(floor_cell)
                if floor_ent is None or floor_ent.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS):
                    continue

                dig_cells: List[Coord3] = []
                hard_needed = 0
                soft_needed = 0
                valid = True
                for cell in clearance:
                    ent = fetched.get(cell)
                    if ent is None:
                        valid = False
                        break
                    if ent.name in ((PASS_THROUGH_BLOCKS - HAZARD_BLOCKS) | LEAF_BLOCKS):
                        continue
                    if ent.name in (HAZARD_BLOCKS | LIQUID_BLOCKS):
                        valid = False
                        break
                    if self.ctx.gateway.unreachable.is_blocked(bb.dimension, cell, "dig"):
                        valid = False
                        break
                    if not self._is_safe_to_dig(bb, cell):
                        valid = False
                        break
                    if self._is_soft_or_wood(ent.name):
                        soft_needed += 1
                    else:
                        if not has_pick:
                            if open_or_soft_available and not sealed_underground_no_pick:
                                no_pick_cap_hit = True
                                valid = False
                                break
                            if sealed_underground_no_pick and (
                                self._sealed_barehand_level_digs >= self.SEALED_BAREHAND_DIGS_PER_LEVEL
                                or self._sealed_barehand_total_digs >= self.SEALED_BAREHAND_MAX_TOTAL_DIGS
                            ):
                                no_pick_cap_hit = True
                                valid = False
                                break
                            if not sealed_underground_no_pick and hard_digs >= 2:
                                no_pick_cap_hit = True
                                valid = False
                                break
                        hard_needed += 1
                    dig_cells.append(cell)

                if not valid:
                    continue

                next_climbable = (
                    oh_ent is not None
                    and (
                        oh_ent.name in ((PASS_THROUGH_BLOCKS - HAZARD_BLOCKS) | LEAF_BLOCKS)
                        or self._is_safe_to_dig(bb, next_overhead)
                    )
                )
                score = (
                    0 if sy == fy else 1,
                    0 if next_climbable else 1,
                    hard_needed,
                    soft_needed,
                )
                candidates.append((score, idx, sx, sy, sz, dig_cells))

        if not candidates:
            return None, no_pick_cap_hit

        candidates.sort(key=lambda item: item[0])
        for _score, idx, sx, sy, sz, dig_cells in candidates:
            if dig_cells:
                cell = dig_cells[0]
                ent = self.ctx.gateway.get_block(bb.dimension, cell, allow_fetch=True)
                is_soft = ent is not None and self._is_soft_or_wood(ent.name)
                if not is_soft and not has_pick:
                    replacement = self._craft_escape_pick(bb)
                    if replacement is not None:
                        return replacement, False
                allow_escape = bool(
                    not is_soft
                    and not has_pick
                    and (sealed_underground_no_pick or (not open_or_soft_available and hard_digs < 2))
                )
                d_out = self._dig.dig_block(
                    bb,
                    cell,
                    collect=False,
                    allow_barehand_escape=allow_escape,
                )
                if not is_soft and not has_pick:
                    self._record_barehand_escape_dig(
                        bb,
                        fy,
                        cell,
                        d_out,
                        sealed_underground_no_pick=sealed_underground_no_pick,
                        hard_digs=hard_digs,
                    )
                if d_out.status in {"OK", "PROGRESSED"}:
                    return "RUNNING", False
                if d_out.status == "UNKNOWN":
                    return "UNKNOWN", False
                continue

            n_out = self._nav.step_to(
                bb,
                (sx + 0.5, float(sy), sz + 0.5),
                tolerance=0.6,
                avoid_block_breaking=lambda _: True,
            )
            if n_out.status == "UNKNOWN":
                return "UNKNOWN", False
            if n_out.status in {"OK", "PROGRESSED"}:
                self._sidestep_visited.add(origin)
                self._sidestep_steps_without_climb += 1
                self._dir_idx = idx
                return "RUNNING", False
            self._sidestep_visited.add((sx, sy, sz))
            if bb.writes_this_tick:
                return "RUNNING", False

        return None, no_pick_cap_hit

    def _staircase_opens_into_cave(
        self,
        bb: Blackboard,
        fx: int,
        fy: int,
        fz: int,
        dx: int,
        dz: int,
        *,
        underground_here: bool = False,
    ) -> bool:
        """Return True when upward 3-high staircase step breaks into a natural cavern, cave_air, or hostile mob."""
        if fy >= 58 and not underground_here:
            return False
        for ent in bb.entities:
            if not isinstance(ent, dict):
                continue
            if str(ent.get("name") or "") not in HOSTILE_MOBS and str(ent.get("type") or "") != "hostile":
                continue
            epos = ent.get("pos")
            if not isinstance(epos, (list, tuple)) or len(epos) != 3:
                continue
            ex, ey, ez = float(epos[0]), float(epos[1]), float(epos[2])
            if abs(ey - fy) <= 5.0 and dist3(bb.pos, (ex, ey, ez)) <= 14.0 and dx * (ex - fx) + dz * (ez - fz) > 0:
                return True
        nx, nz = fx + dx, fz + dz
        ny = fy + 1
        lx, lz = -dz, dx
        envelope = [
            (nx + dx, ny, nz + dz),
            (nx + dx, ny + 1, nz + dz),
            (nx + lx, ny, nz + lz),
            (nx + lx, ny + 1, nz + lz),
            (nx - lx, ny, nz - lz),
            (nx - lx, ny + 1, nz - lz),
            (nx, ny + 2, nz),
        ]
        drop_cell = (nx + dx, ny - 1, nz + dz)
        step_cells = [(nx, ny, nz), (nx, ny + 1, nz)]
        probe = envelope + [drop_cell] + step_cells
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
        if any(
            (ent := fetched.get(c)) is not None and (ent.name in HAZARD_BLOCKS or ent.name == "cave_air")
            for c in probe
        ):
            return True
        if any(self.ctx.gateway.section_block_name(bb.dimension, c, max_age=3.0) == "cave_air" for c in envelope):
            return True
        air_count = sum(
            1 for c in envelope if (ent := fetched.get(c)) is not None and ent.name in AIR_BLOCKS
        )
        if air_count >= 3:
            return True
        step_open = all((ent := fetched.get(c)) is not None and ent.name in AIR_BLOCKS for c in step_cells)
        front_open = all((ent := fetched.get(c)) is not None and ent.name in AIR_BLOCKS for c in envelope[:2])
        drop_ent = fetched.get(drop_cell)
        if (step_open or front_open) and drop_ent is not None and drop_ent.name in (AIR_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS):
            return True
        return False

    def _relay_starts_downhill(self, bb: Blackboard, anchor: Coord3) -> bool:
        x, y, z = block_coord(bb.pos)
        if anchor[1] - y < 8 or dist2_xz(bb.pos, anchor) <= 22:
            return False
        dx, dz = max(self._dirs, key=lambda d: d[0] * (anchor[0] - x) + d[1] * (anchor[2] - z))
        steps = [(x + dx * n, y - n, z + dz * n) for n in (1, 2)]
        cells = [(sx, sy + dy, sz) for sx, sy, sz in steps for dy in (-1, 0, 1)]
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, cells, max_age=2.0)
        for sx, sy, sz in steps:
            floor = blocks.get((sx, sy - 1, sz))
            if floor is None or floor.name in NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS:
                return False
            if any((e := blocks.get((sx, sy + dy, sz))) is None or e.name not in AIR_BLOCKS for dy in (0, 1)):
                return False
        return True

    def _follow_open_tread(self, bb: Blackboard, anchor: Coord3) -> Optional[str]:
        origin = block_coord(bb.pos)
        x, y, z = origin
        if self._last_ascent_origin == origin or anchor[1] < y + 2 or bb.status.get("on_ground") is False:
            return None
        above = (x, y + 2, z)
        treads = [(x + dx, y, z + dz) for dx, dz in self._dirs]
        cells = [above] + [(tx, ty + dy, tz) for tx, ty, tz in treads for dy in (0, 1, 2)]
        terrain = self.ctx.gateway.prefetch_blocks(bb.dimension, cells, max_age=2.0)
        walkable = PASS_THROUGH_BLOCKS - HAZARD_BLOCKS - LIQUID_BLOCKS
        if terrain.get(above) is None or terrain[above].name not in walkable:
            return None
        for tx, ty, tz in sorted(treads, key=lambda c: dist3(c, anchor)):
            floor = terrain.get((tx, ty, tz))
            if floor is None or floor.name in NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS:
                continue
            if not all((entry := terrain.get((tx, ty + dy, tz))) is not None and entry.name in walkable for dy in (1, 2)):
                continue
            self._last_ascent_origin = origin
            out = self._nav.step_to(bb, (tx + 0.5, float(ty + 1), tz + 0.5), tolerance=0.6,
                                    avoid_block_breaking=lambda _: True)
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            return "RUNNING" if bb.writes_this_tick else None
        return None

    def _load_known_mining_trail(self, bb: Blackboard) -> Tuple[Set[Coord3], Set[Coord3]]:
        """Read bounded recorded mining treads, visited air, and persistent ascent spine from Blackboard or DB."""
        treads: Set[Coord3] = set()
        visited_air: Set[Coord3] = set()
        raw_treads = bb.get("mining_protected_treads")
        raw_air = bb.get("mining_visited_air")
        raw_spine = bb.get("mine_ascent_spine")
        db = self.ctx.gateway.db
        if (not raw_treads and not raw_air) and db is not None and hasattr(db, "load_checkpoint"):
            saved = db.load_checkpoint(f"mining_trail:{bb.dimension}")
            if isinstance(saved, dict):
                raw_treads = saved.get("protected_treads")
                raw_air = saved.get("visited_air")
                if not raw_spine:
                    raw_spine = saved.get("ascent_spine")

        sources: List[Tuple[Any, Set[Coord3]]] = [
            (raw_treads, treads),
            (raw_air, visited_air),
            (raw_spine, visited_air),
        ]

        trail_state = bb.get("mine_trail_state")
        if not isinstance(trail_state, dict) and db is not None and hasattr(db, "load_checkpoint"):
            loaded_state = db.load_checkpoint("mine_trail")
            if isinstance(loaded_state, dict):
                trail_state = loaded_state
        if isinstance(trail_state, dict):
            dim_data = trail_state.get(bb.dimension)
            if isinstance(dim_data, dict):
                sources.append((dim_data.get("protected_treads"), treads))
                sources.append((dim_data.get("visited_air"), visited_air))
                sources.append((dim_data.get("ascent_spine"), visited_air))

        for src, dst in sources:
            if not src:
                continue
            for item in src:
                if isinstance(item, (list, tuple)) and len(item) == 3:
                    dst.add((int(item[0]), int(item[1]), int(item[2])))
        return treads, visited_air

    def _follow_recorded_trail_upward(self, bb: Blackboard, anchor: Optional[Coord3]) -> Optional[str]:
        """Follow recorded mining treads/visited air upward via bounded BFS without breaking stone."""
        origin = block_coord(bb.pos)
        _, fy, _ = origin
        if self._last_trail_step_from == origin or fy >= self.target_y or bb.status.get("on_ground") is False:
            return None
        treads, visited_air = self._load_known_mining_trail(bb)
        if not treads and not visited_air:
            return None
        walkable_nodes: Set[Coord3] = set(visited_air) | {(tx, ty + 1, tz) for tx, ty, tz in treads}
        if not walkable_nodes:
            return None

        queue: deque[Tuple[Coord3, Optional[Coord3]]] = deque([(origin, None)])
        seen: Set[Coord3] = {origin}
        best_goal: Optional[Tuple[int, float, int, Coord3]] = None
        max_steps = 12
        visited_depth: Dict[Coord3, int] = {origin: 0}
        while queue:
            cur, first_step = queue.popleft()
            depth = visited_depth[cur]
            if cur[1] > fy and first_step is not None:
                a_dist = dist3(cur, anchor) if anchor is not None else 0.0
                cand = (-cur[1], a_dist, depth, first_step)
                if best_goal is None or cand < best_goal:
                    best_goal = cand
            if depth >= max_steps:
                continue
            cx, cy, cz = cur
            for dx, dz in self._dirs:
                for dy in (1, 0, -1):
                    nxt = (cx + dx, cy + dy, cz + dz)
                    if nxt in seen or nxt not in walkable_nodes:
                        continue
                    seen.add(nxt)
                    visited_depth[nxt] = depth + 1
                    queue.append((nxt, first_step or nxt))

        if best_goal is None:
            return None
        step = best_goal[3]
        nx, ny, nz = step
        walkable_air = PASS_THROUGH_BLOCKS - HAZARD_BLOCKS - LIQUID_BLOCKS
        probe: List[Coord3] = [(nx, ny - 1, nz), (nx, ny, nz), (nx, ny + 1, nz)]
        if ny > fy:
            probe.append((origin[0], origin[1] + 2, origin[2]))
        terrain = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=2.0)
        floor = terrain.get((nx, ny - 1, nz))
        feet = terrain.get((nx, ny, nz))
        head = terrain.get((nx, ny + 1, nz))
        if (
            floor is None or floor.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS)
            or feet is None or feet.name not in walkable_air
            or head is None or head.name not in walkable_air
        ):
            return None
        if ny > fy:
            oh = terrain.get((origin[0], origin[1] + 2, origin[2]))
            if oh is None or oh.name not in walkable_air:
                return None
        self._last_trail_step_from = origin
        out = self._nav.step_to(
            bb,
            (nx + 0.5, float(ny), nz + 0.5),
            tolerance=0.6,
            avoid_block_breaking=lambda _: True,
        )
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        return "RUNNING" if bb.writes_this_tick else None

    def on_tick(self, bb: Blackboard) -> str:
        fy_now = block_coord(bb.pos)[1]
        height = fy_now if self.target_y >= 62 else min(fy_now, self.target_y)
        if bb.dimension == "overworld" and block_coord(bb.pos)[1] >= 58 and bb.get("underground_unstuck_escape_needed"):
            bb.set("underground_unstuck_escape_needed", False, writer=self.name)
        if bb.dimension == "overworld" and bb.status.get("on_ground") and bb.health > 0:
            bb.set("active_surface_level", (bb.tick_index, height), writer=self.name)
        if self._credit_ascent and (self._highest_y is None or height > self._highest_y):
            if self._highest_y is not None:
                # A solid staircase needs up to three clearance digs and a move per level.
                self.max_steps += 4 * (height - self._highest_y)
            self._highest_y = height
        self._steps += 1
        if self._steps > self.max_steps:
            bb.last_failure_reason = "surface_escape_budget_exhausted"
            return "NEEDS_AI"

        if self._active_child is not None:
            return self.run_child(bb, self._active_child)

        # 1) Fast-path return via remembered surface_entry within 160m (bounded to max 8 stalled/blocked ticks)
        if not self._surface_route_exhausted:
            anchor = load_anchor_landmark(self.ctx.gateway.db, bb, "last_surface_anchor", "surface_entry", writer="surface")
            if anchor is not None and dist3(bb.pos, anchor) <= 160.0:
                anchor_center = (anchor[0] + 0.5, float(anchor[1]), anchor[2] + 0.5)
                has_any_pick = any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
                if not self._surface_relay_failed and self._relay_starts_downhill(bb, anchor):
                    self._surface_relay_failed = True
                if self._surface_relay_failed or not has_any_pick:
                    ascent = self._follow_open_tread(bb, anchor)
                    if ascent is not None:
                        return ascent
                    if not has_any_pick:
                        trail_ascent = self._follow_recorded_trail_upward(bb, anchor)
                        if trail_ascent is not None:
                            return trail_ascent
                    if self._surface_relay_failed and anchor[1] >= bb.pos[1] + 3 and has_any_pick:
                        # A failed horizontal relay cannot clear this rising tunnel. Cut toward the exit locally.
                        self._surface_route_exhausted = True
                        ox, oz = anchor[0] - bb.pos[0], anchor[2] - bb.pos[2]
                        self._dir_idx = max(range(len(self._dirs)), key=lambda i: self._dirs[i][0] * ox + self._dirs[i][1] * oz)
                if dist3(bb.pos, anchor_center) <= 1.8 and anchor[1] < self.target_y:
                    self._surface_route_exhausted = True
                if not self._surface_route_exhausted:
                    if self._surface_route_last_pos is not None and dist3(self._surface_route_last_pos, bb.pos) < 0.35:
                        self._surface_route_stalls += 1
                    elif self._surface_route_last_pos is not None:
                        self._surface_route_stalls = 0
                    self._surface_route_last_pos = bb.pos
                    if self._surface_route_stalls >= 8:
                        self._surface_route_exhausted = True
                    else:
                        n_out = self._nav.step_to(
                            bb,
                            anchor_center,
                            tolerance=1.5,
                            avoid_hard_rock_without_pick=True,
                        )
                        if bb.last_action_outcome.endswith(":move_to_fallback_3d"):
                            self._surface_relay_failed = True
                        if n_out.status == "UNKNOWN":
                            return "UNKNOWN"
                        if n_out.status == "OK":
                            self._surface_route_exhausted = True
                            if bb.writes_this_tick >= 1:
                                return "RUNNING"
                        elif n_out.status == "PROGRESSED":
                            return "RUNNING"
                        elif n_out.status == "FAILED_LOCAL":
                            if n_out.reason in {"path_not_found", "no_3d_path"}:
                                self._surface_relay_failed = True
                                self._surface_route_stalls += 3
                            else:
                                self._surface_route_stalls += 1
                            if self._surface_route_stalls >= 8:
                                self._surface_route_exhausted = True
                            if bb.writes_this_tick >= 1 or not self._surface_route_exhausted:
                                return "RUNNING"
            else:
                has_any_pick = any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
                if not has_any_pick:
                    trail_ascent = self._follow_recorded_trail_upward(bb, anchor)
                    if trail_ascent is not None:
                        return trail_ascent
                self._surface_route_exhausted = True

        # 2) Conservative 3-high staircase fallback (+ fast water plug before rotating direction)
        fx, fy, fz = block_coord(bb.pos)
        if self._open_pillar_last_y is not None and fy > self._open_pillar_last_y:
            self._open_pillar_stalls = 0
        self._open_pillar_last_y = fy
        if self._sidestep_highest_y is None or fy > self._sidestep_highest_y:
            self._sidestep_highest_y = fy
            self._sidestep_steps_without_climb = 0
            self._sidestep_visited.clear()
        has_pick = any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
        no_pick_origin = bb.get("surface_no_pick_origin")
        if (
            fy >= self.target_y
            or has_pick
            or (no_pick_origin is not None and dist3(bb.pos, no_pick_origin) >= 12.0)
        ):
            if int(bb.get("surface_no_pick_hard_digs", 0) or 0) != 0:
                bb.set("surface_no_pick_hard_digs", 0, writer="surface")
            if no_pick_origin is not None:
                bb.set("surface_no_pick_origin", None, writer="surface")
            if bb.get("surface_sealed_barehand_state") is not None:
                bb.set("surface_sealed_barehand_state", None, writer="surface")
            self._sealed_barehand_highest_y = None
            self._sealed_barehand_level_digs = 0
            self._sealed_barehand_total_digs = 0

        # Without a pickaxe, climb open vertical cave chimneys via scaffold pillar (needs >=4 air above feet so head+1 fits)
        can_scaffold_pillar = False
        if not has_pick and self._surface_route_exhausted:
            pillar_res, can_scaffold_pillar = self._try_pillar_open_chimney(bb, fx, fy, fz)
            if pillar_res is not None:
                return pillar_res

        # Without a pickaxe, scan for any truly usable open/soft-only direction before attempting hard-rock digs
        open_or_soft_available = False
        if not has_pick:
            fallback_open_idx: Optional[int] = None
            for cand_i in range(len(self._dirs)):
                idx = (self._dir_idx + cand_i) % len(self._dirs)
                cdx, cdz = self._dirs[idx]
                strict_ok, opt_ok = self._is_usable_open_or_soft_ascent(bb, fx, fy, fz, cdx, cdz)
                if strict_ok:
                    open_or_soft_available = True
                if opt_ok:
                    if not self._staircase_opens_into_cave(bb, fx, fy, fz, cdx, cdz):
                        self._dir_idx = idx
                        fallback_open_idx = None
                        break
                    if fallback_open_idx is None:
                        fallback_open_idx = idx
            if fallback_open_idx is not None:
                self._dir_idx = fallback_open_idx

        anchor = load_anchor_landmark(self.ctx.gateway.db, bb, "last_surface_anchor", "surface_entry", writer="surface")
        deep_hillside = (
            anchor is not None
            and dist2_xz(bb.pos, anchor) <= 64.0
            and anchor[1] - fy >= 6
            and is_underground(bb, self.ctx.gateway, min_surface_y=anchor[1])
        )
        underground_here = fy < 58 or deep_hillside
        sealed_underground_no_pick = (
            underground_here
            and not has_pick
            and self._surface_route_exhausted
            and not open_or_soft_available
            and not can_scaffold_pillar
        )
        if sealed_underground_no_pick:
            state = bb.get("surface_sealed_barehand_state")
            if isinstance(state, (list, tuple)) and len(state) == 3:
                s_hy, s_ld, s_td = state
                if s_hy is not None:
                    self._sealed_barehand_highest_y = (
                        int(s_hy)
                        if self._sealed_barehand_highest_y is None
                        else max(self._sealed_barehand_highest_y, int(s_hy))
                    )
                self._sealed_barehand_total_digs = max(self._sealed_barehand_total_digs, int(s_td or 0))
                if s_hy is not None and self._sealed_barehand_highest_y is not None and int(s_hy) == self._sealed_barehand_highest_y:
                    self._sealed_barehand_level_digs = max(self._sealed_barehand_level_digs, int(s_ld or 0))
            if self._sealed_barehand_highest_y is None or fy > self._sealed_barehand_highest_y:
                self._sealed_barehand_highest_y = fy
                self._sealed_barehand_level_digs = 0
            bb.set(
                "surface_sealed_barehand_state",
                (self._sealed_barehand_highest_y, self._sealed_barehand_level_digs, self._sealed_barehand_total_digs),
                writer="surface",
            )

        cave_passes = (True, False) if (has_pick and underground_here) else (False,)
        for avoid_caves in cave_passes:
            for _ in range(len(self._dirs)):
                dx, dz = self._dirs[self._dir_idx % len(self._dirs)]
                if avoid_caves and self._staircase_opens_into_cave(bb, fx, fy, fz, dx, dz, underground_here=underground_here):
                    self._dir_idx += 1
                    continue
                # Clear overhead at current column + headroom at next elevated step (fy+1, fy+2)
                clearance = [
                    (fx, fy + 2, fz),
                    (fx + dx, fy + 2, fz + dz),
                    (fx + dx, fy + 1, fz + dz),
                ]
                floor_cell = (fx + dx, fy, fz + dz)
                next_roof = (fx + dx, fy + 3, fz + dz)
                above_roof = (fx + dx, fy + 4, fz + dz)
                fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, clearance + [floor_cell, next_roof, above_roof], max_age=3.0)
                roof = fetched.get(next_roof)
                covering = fetched.get(above_roof)
                if (roof is not None and roof.name not in NON_SOLID_BLOCKS and covering is not None
                        and covering.name in GRAVITY_BLOCKS | LIQUID_BLOCKS):
                    # The next ascent would remove the cap while standing directly underneath.
                    self._dir_idx += 1
                    continue

                blocked = False
                for cell in clearance:
                    ent = fetched.get(cell)
                    if ent is not None and ent.name not in ((PASS_THROUGH_BLOCKS - HAZARD_BLOCKS) | LEAF_BLOCKS):
                        if ent.name in WATER_BLOCKS:
                            plug_res = self._try_plug_water_cell(bb, cell)
                            if plug_res in {"RUNNING", "UNKNOWN"}:
                                return plug_res
                            blocked = True
                            if plug_res == "FAILED_WRITE":
                                self._dir_idx += 1
                                return "RUNNING"
                            break
                        if ent.name in (HAZARD_BLOCKS | LIQUID_BLOCKS) or not self._is_safe_to_dig(bb, cell):
                            water_nb = self._find_plug_water_neighbor(bb, cell)
                            if water_nb is not None:
                                plug_res = self._try_plug_water_cell(bb, water_nb)
                                if plug_res in {"RUNNING", "UNKNOWN"}:
                                    return plug_res
                                blocked = True
                                if plug_res == "FAILED_WRITE":
                                    self._dir_idx += 1
                                    return "RUNNING"
                                break
                            blocked = True
                            break
                        if self.ctx.gateway.unreachable.is_blocked(bb.dimension, cell, "dig"):
                            blocked = True
                            break
                        is_soft_or_wood = self._is_soft_or_wood(ent.name)
                        has_pick = any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
                        hard_digs = max(self._no_pick_hard_digs, int(bb.get("surface_no_pick_hard_digs", 0) or 0))
                        if not is_soft_or_wood and not has_pick:
                            replacement = self._craft_escape_pick(bb)
                            if replacement is not None:
                                return replacement
                            if open_or_soft_available and not sealed_underground_no_pick:
                                blocked = True
                                break
                            if sealed_underground_no_pick:
                                if (
                                    self._sealed_barehand_level_digs >= self.SEALED_BAREHAND_DIGS_PER_LEVEL
                                    or self._sealed_barehand_total_digs >= self.SEALED_BAREHAND_MAX_TOTAL_DIGS
                                ):
                                    bb.set("surface_no_pick_origin", bb.pos, writer="surface")
                                    bb.last_failure_reason = "surface_escape:no_pickaxe"
                                    return "NEEDS_AI"
                            elif hard_digs >= 2:
                                bb.set("surface_no_pick_origin", bb.pos, writer="surface")
                                bb.last_failure_reason = "surface_escape:no_pickaxe"
                                return "NEEDS_AI"
                        allow_escape = bool(
                            not is_soft_or_wood
                            and not has_pick
                            and (sealed_underground_no_pick or (not open_or_soft_available and hard_digs < 2))
                        )
                        d_out = self._dig.dig_block(
                            bb,
                            cell,
                            collect=False,
                            allow_barehand_escape=allow_escape,
                        )
                        if not is_soft_or_wood and not has_pick:
                            self._record_barehand_escape_dig(
                                bb,
                                fy,
                                cell,
                                d_out,
                                sealed_underground_no_pick=sealed_underground_no_pick,
                                hard_digs=hard_digs,
                            )
                        return "RUNNING" if d_out.status in {"OK", "PROGRESSED"} else d_out.status
                if blocked:
                    self._dir_idx += 1
                    continue

                floor_ent = fetched.get(floor_cell)
                if floor_ent is not None and floor_ent.name in HAZARD_BLOCKS:
                    self._dir_idx += 1
                    continue
                if floor_ent is None or floor_ent.name in NON_SOLID_BLOCKS:
                    scaffold = self._has_solid_place_support(bb, floor_cell)
                    if scaffold is None:
                        self._dir_idx += 1
                        continue
                    p_out = self._place.place_at(bb, scaffold, floor_cell)
                    return "RUNNING" if p_out.status in {"OK", "PROGRESSED"} else p_out.status

                n_out = self._nav.step_to(
                    bb,
                    (fx + dx + 0.5, float(fy + 1), fz + dz + 0.5),
                    tolerance=0.6,
                    avoid_hard_rock_without_pick=True,
                )
                if n_out.status == "FAILED_LOCAL":
                    self._dir_idx += 1
                    if bb.writes_this_tick:
                        return "RUNNING"
                    continue
                return "RUNNING" if n_out.status in {"OK", "PROGRESSED"} else n_out.status

        if has_pick:
            pillar_res, _ = self._try_pillar_open_chimney(bb, fx, fy, fz)
            if pillar_res is not None:
                return pillar_res

        retreat = self._step_out_from_under_gravel(bb, (fx, fy, fz))
        if retreat is not None:
            return retreat

        sidestep_res, no_pick_cap_hit = self._try_safe_sidestep(
            bb,
            (fx, fy, fz),
            has_pick=has_pick,
            sealed_underground_no_pick=sealed_underground_no_pick,
            open_or_soft_available=open_or_soft_available,
        )
        if sidestep_res is not None:
            return sidestep_res
        if not has_pick and no_pick_cap_hit:
            bb.set("surface_no_pick_origin", bb.pos, writer="surface")
            bb.last_failure_reason = "surface_escape:no_pickaxe"
            return "NEEDS_AI"
        bb.last_failure_reason = "surface_escape:all_directions_blocked"
        return "NEEDS_AI"
