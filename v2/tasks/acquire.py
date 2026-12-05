"""L3b Stateless recursive AcquireItemTask and real-time SmeltItemTask ('20 Questions' DAG solver)."""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from v2.bt.blackboard import Blackboard
from v2.bt.portable_stations import (
    clear_owned_station as _clear_owned_station,
    get_owned_station_pos as _get_owned_station_pos,
    save_owned_station as _save_owned_station,
)
from v2.domain import (
    AIR_BLOCKS,
    Coord3,
    FOOD_ITEMS,
    needs_food_to_regenerate,
    FUEL_ITEMS,
    GREEDY_ORE_ITEMS,
    HAZARD_BLOCKS,
    HOSTILE_MOBS,
    LEAF_BLOCKS,
    LIQUID_BLOCKS,
    NON_SOLID_BLOCKS,
    PICKAXE_TIERS,
    PLANK_ITEMS,
    block_coord,
    dist2_xz,
    dist3,
)
from v2.gateway.world_proxy import ray_cells
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.primitives.container import ContainerPrimitive
from v2.primitives.craft import CraftPrimitive
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.fluid import FluidPrimitive
from v2.primitives.navigate import NavigatePrimitive
from v2.primitives.place_build import PlaceBuildPrimitive
from v2.tasks.base import Task
from v2.tasks.catalogue import OVERWORLD_LOG_TYPES, TaskCatalogue
from v2.tasks.explore import ExploreUntilTask
from v2.tasks.food import HuntFoodTask, nearby_food_animals
from v2.tasks.surface import (
    ReturnToSurfaceTask,
    check_underground_tool_and_wood_guard,
    convertible_planks,
    handle_active_tool_or_surface_child,
    is_underground,
    load_anchor_landmark,
    nearby_surface_height,
    save_anchor_landmark,
    wood_equivalents,
)


_RAW_FOOD_INPUTS = frozenset({"beef", "porkchop", "mutton", "chicken", "potato"})
_BATCH_SMELT_INPUTS = frozenset({"raw_iron", "raw_gold"}) | _RAW_FOOD_INPUTS

_PORTABLE_STATION_PICKUP_RANGE = 6.0
_GROUNDED_TRUNK_BASES = frozenset({
    "dirt",
    "grass_block",
    "podzol",
    "mycelium",
    "moss_block",
    "mud",
    "muddy_mangrove_roots",
    "mangrove_roots",
    "stone",
    "deepslate",
    "andesite",
    "diorite",
    "granite",
    "tuff",
    "sand",
    "red_sand",
    "coarse_dirt",
    "rooted_dirt",
    "gravel",
    "clay",
    "terracotta",
    "snow_block",
    "netherrack",
})


def nearest_overworld_log(ctx: PrimitiveContext, bb: Blackboard, *, max_dy: Optional[int] = None) -> Tuple[str, bool]:
    """Find the nearest observed log species within the current supply area."""
    rows = ctx.gateway.scan_blocks(bb.dimension, list(OVERWORLD_LOG_TYPES), radius=24, limit=16)
    best: Optional[Tuple[float, str]] = None
    for row in rows:
        pos, name = row.get("pos"), row.get("name")
        if not isinstance(pos, (list, tuple)) or len(pos) != 3 or not isinstance(name, str) or name not in OVERWORLD_LOG_TYPES:
            continue
        if max_dy is not None and abs(pos[1] - bb.pos[1]) > max_dy:
            continue
        distance = dist3(bb.pos, (pos[0] + 0.5, pos[1] + 0.5, pos[2] + 0.5))
        if best is None or distance < best[0]:
            best = (distance, name)
    return (best[1], True) if best is not None else ("oak_log", False)


def _ore_neighbors_safe(ctx: PrimitiveContext, bb: Blackboard, cell: Coord3) -> bool:
    x, y, z = cell
    neighbors = [
        (x + 1, y, z), (x - 1, y, z), (x, y + 1, z),
        (x, y - 1, z), (x, y, z + 1), (x, y, z - 1),
    ]
    blocks = ctx.gateway.prefetch_blocks(bb.dimension, neighbors, max_age=3.0)
    return not any(entry.name in LIQUID_BLOCKS | HAZARD_BLOCKS for entry in blocks.values() if entry is not None)


def _surface_ore_safe_from_cave(ctx: PrimitiveContext, bb: Blackboard, cell: Coord3, *, allow_hostile_radius: float = 16.0) -> bool:
    """Reject surface-scanned ores inside dark caves/ravines or guarded by nearby hostiles."""
    if not _ore_neighbors_safe(ctx, bb, cell):
        return False
    cx, cy, cz = cell
    center = (cx + 0.5, cy + 0.5, cz + 0.5)
    for ent in bb.entities:
        if not isinstance(ent, dict):
            continue
        if str(ent.get("name") or "") not in HOSTILE_MOBS and str(ent.get("type") or "") != "hostile":
            continue
        epos = ent.get("pos")
        if isinstance(epos, (list, tuple)) and len(epos) == 3 and dist3(center, epos) <= allow_hostile_radius:
            return False
    nbs = [(cx + 1, cy, cz), (cx - 1, cy, cz), (cx, cy + 1, cz), (cx, cy - 1, cz), (cx, cy, cz + 1), (cx, cy, cz - 1)]
    nb_map = ctx.gateway.prefetch_blocks(bb.dimension, nbs, max_age=3.0)
    air_nbs = [c for c in nbs if (e := nb_map.get(c)) is not None and e.name in AIR_BLOCKS]
    if not air_nbs:
        return True
    probe: List[Coord3] = []
    for ax, ay, az in air_nbs[:2]:
        for dy in range(1, 7):
            probe.append((ax, ay + dy, az))
        for ox, oz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            probe.append((ax + ox, ay, az + oz))
    fetched = ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
    for ax, ay, az in air_nbs[:2]:
        has_rock_roof = any(
            (e := fetched.get((ax, ay + dy, az))) is not None and e.name not in (AIR_BLOCKS | LEAF_BLOCKS | NON_SOLID_BLOCKS)
            for dy in range(1, 7)
        )
        air_surround = sum(
            1 for ox, oz in ((1, 0), (-1, 0), (0, 1), (0, -1))
            if (e := fetched.get((ax + ox, ay, az + oz))) is not None and e.name in AIR_BLOCKS
        )
        if has_rock_roof and air_surround >= 3:
            return False
    return True


def _underground_block_safe_from_cave(
    ctx: PrimitiveContext,
    bb: Blackboard,
    cell: Coord3,
    *,
    hostile_radius: float = 14.0,
) -> bool:
    """Reject underground ore/gravel scans exposed to natural cave_air, open caverns, or nearby hostiles."""
    if not _ore_neighbors_safe(ctx, bb, cell):
        return False
    cx, cy, cz = cell
    center = (cx + 0.5, cy + 0.5, cz + 0.5)
    for ent in bb.entities:
        if not isinstance(ent, dict):
            continue
        if str(ent.get("name") or "") not in HOSTILE_MOBS and str(ent.get("type") or "") != "hostile":
            continue
        epos = ent.get("pos")
        if isinstance(epos, (list, tuple)) and len(epos) == 3:
            if abs(float(epos[1]) - cy) <= 6.0 and dist3(center, epos) <= hostile_radius:
                return False
    nbs = [(cx + 1, cy, cz), (cx - 1, cy, cz), (cx, cy + 1, cz), (cx, cy - 1, cz), (cx, cy, cz + 1), (cx, cy, cz - 1)]
    nb_map = ctx.gateway.prefetch_blocks(bb.dimension, nbs, max_age=3.0)
    for c in nbs:
        ent = nb_map.get(c)
        if ent is not None and ent.name == "cave_air":
            return False
    air_nbs = [c for c in nbs if (e := nb_map.get(c)) is not None and e.name in AIR_BLOCKS]
    if not air_nbs:
        return True
    probe: List[Coord3] = []
    for ax, ay, az in air_nbs[:2]:
        for dy in range(1, 7):
            probe.append((ax, ay + dy, az))
        for ox, oz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            probe.append((ax + ox, ay, az + oz))
    fetched = ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
    for ax, ay, az in air_nbs[:2]:
        has_rock_roof = any(
            (e := fetched.get((ax, ay + dy, az))) is not None and e.name not in (AIR_BLOCKS | LEAF_BLOCKS | NON_SOLID_BLOCKS)
            for dy in range(1, 7)
        )
        air_surround = sum(
            1 for ox, oz in ((1, 0), (-1, 0), (0, 1), (0, -1))
            if (e := fetched.get((ax + ox, ay, az + oz))) is not None and e.name in AIR_BLOCKS
        )
        if has_rock_roof and air_surround >= 2:
            return False
    return True


def _is_valid_trunk_ground(name: Optional[str]) -> bool:
    if name is None or name in (AIR_BLOCKS | LEAF_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS | NON_SOLID_BLOCKS):
        return False
    return name in _GROUNDED_TRUNK_BASES or name in OVERWORLD_LOG_TYPES or name.endswith("_log")


def _has_pickaxe_tier(counts: Dict[str, int], required: str) -> bool:
    if required not in PICKAXE_TIERS:
        return True
    req_idx = PICKAXE_TIERS.index(required)
    return any(counts.get(tier, 0) > 0 for tier in PICKAXE_TIERS[: req_idx + 1])


def _section_count(window: Dict[str, Any], section: str, item_name: Optional[str] = None) -> int:
    sections = window.get("sections") if isinstance(window.get("sections"), dict) else {}
    rows = sections.get(section)
    if not isinstance(rows, list):
        return 0
    total = 0
    for row in rows:
        if isinstance(row, dict):
            if item_name is None or row.get("name") == item_name:
                total += int(row.get("count", 0) or 0)
    return total


class SmeltItemTask(Task):
    """Stateless real-time smelting task compatible with 10s/item live Minecraft furnaces.

    Lifecycle per tick (<= 1 write):
    1. Ensure a placed furnace exists within 16m (or place/craft one).
    2. Inspect furnace window via `window/view` (or reuse fresh window snapshot from last `window/act`).
    3. Harvest finished output, waiting briefly for extra iron deliberately loaded into the same burning furnace.
    4. If `input` already holds enough raw ore and furnace is burning/fueled -> wait cleanly without re-mining.
    5. Otherwise gather any remaining missing raw ore / fuel, then load with `{op: put, to: input|fuel}`.
    """

    def __init__(
        self,
        ctx: PrimitiveContext,
        catalogue: TaskCatalogue,
        output_item: str,
        count: int,
        *,
        max_furnaces: int = 2,
        poll_interval_seconds: float = 3.5,
    ) -> None:
        super().__init__(f"smelt:{output_item}x{count}")
        self.ctx = ctx
        self.catalogue = catalogue
        self.output_item = output_item
        self.count = max(1, int(count))
        self.max_furnaces = max(1, int(max_furnaces))
        self.poll_interval_seconds = max(0.0, float(poll_interval_seconds))
        self._container = ContainerPrimitive(ctx)
        self._place = PlaceBuildPrimitive(ctx)
        self._nav = NavigatePrimitive(ctx)
        self._dig = DigCollectPrimitive(ctx)
        self._last_window: Optional[Dict[str, Any]] = None
        self._last_window_pos: Optional[Coord3] = None
        self._last_window_at: float = 0.0
        self._next_inspect_at: float = 0.0
        self._placed_furnace_pos: Optional[Coord3] = None
        self._awaiting_placed_furnace: bool = False
        self._furnace_pickup_attempted: bool = False
        self._furnace_pickup_failures: int = 0
        self._vein_bonus_ticks = 0
        self._furnace_landmark_exhausted: bool = False
        self._furnace_nav_stalls: int = 0
        self._furnace_nav_steps: int = 0
        self._furnace_nav_last_pos: Optional[Tuple[float, float, float]] = None
        self._furnace_has_active_batch: bool = False
        self._initial_near_check_done: bool = False
        self._surplus_batch_pos: Optional[Coord3] = None
        self._surplus_batch_until = 0.0

    def _should_pickup_placed_furnace(self, bb: Blackboard) -> bool:
        if self._furnace_pickup_attempted:
            return False
        p = self._placed_furnace_pos or _get_owned_station_pos(bb, self.ctx.gateway.db, "furnace")
        if p is None:
            return False
        if bb.inventory_counts.get("furnace", 0) != 0:
            return False
        if not any(bb.inventory_counts.get(pk, 0) > 0 for pk in PICKAXE_TIERS):
            return False
        if dist3(bb.pos, (p[0] + 0.5, p[1] + 0.5, p[2] + 0.5)) > _PORTABLE_STATION_PICKUP_RANGE:
            return False
        ent = self.ctx.gateway.peek_block(bb.dimension, p)
        if ent is not None and not ent.must_reverify and ent.name != "furnace":
            return False
        win = self._last_window if self._last_window_pos == p else None
        if win is not None and (_section_count(win, "input") != 0 or _section_count(win, "output") != 0):
            return False
        return True

    def _clear_placed_furnace_record(self, bb: Blackboard, pos: Coord3) -> None:
        _clear_owned_station(bb, self.ctx.gateway.db, "furnace", writer="smelt")
        if bb.get("last_furnace_anchor") == pos:
            bb.set("last_furnace_anchor", None, writer="smelt")
        self._placed_furnace_pos = None
        self._furnace_pickup_attempted = True

    def _recover_placed_furnace_on_finish(self, bb: Blackboard) -> str:
        p = self._placed_furnace_pos or _get_owned_station_pos(bb, self.ctx.gateway.db, "furnace")
        if p is None:
            return "COMPLETED"
        self._placed_furnace_pos = p
        ent = self.ctx.gateway.get_block(bb.dimension, p, allow_fetch=True)
        if ent is None or ent.name != "furnace":
            self._clear_placed_furnace_record(bb, p)
            return "COMPLETED"
        win = self._last_window if self._last_window_pos == p else None
        if win is None:
            view = self._container.inspect_window(bb, p)
            if view.status == "OK":
                self._last_window = self._extract_window(view.details)
                self._last_window_pos = p
                self._last_window_at = time.monotonic()
                return "RUNNING"
            if view.status == "PROGRESSED":
                return "RUNNING"
            if view.status == "UNKNOWN":
                return "UNKNOWN"
            self._furnace_pickup_attempted = True
            return "COMPLETED"
        if _section_count(win, "input") != 0 or _section_count(win, "output") != 0:
            self._furnace_pickup_attempted = True
            return "COMPLETED"
        out = self._dig.dig_block(bb, p, collect=True)
        if out.status == "OK":
            self._clear_placed_furnace_record(bb, p)
            return "COMPLETED"
        if out.status == "PROGRESSED":
            return "RUNNING"
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        ent_after = self.ctx.gateway.get_block(bb.dimension, p, allow_fetch=True)
        if ent_after is None or ent_after.name != "furnace":
            self._clear_placed_furnace_record(bb, p)
            return "COMPLETED"
        self._furnace_pickup_failures += 1
        if self._furnace_pickup_failures >= 2 or out.reason == "blacklisted_unreachable":
            self._furnace_pickup_attempted = True
            return "COMPLETED"
        return "RUNNING"

    def is_finished(self, bb: Blackboard) -> bool:
        return bb.inventory_counts.get(self.output_item, 0) >= self.count and not self._should_pickup_placed_furnace(bb)

    def _pick_fuel(self, counts: Dict[str, int]) -> Optional[str]:
        for fuel in FUEL_ITEMS:
            if counts.get(fuel, 0) > 0:
                return fuel
        return None

    def _extract_window(self, details: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if isinstance(details.get("window"), dict):
            return details["window"]
        if isinstance(details.get("sections"), dict):
            return details
        return None

    @staticmethod
    def _is_actively_smelting(win: Optional[Dict[str, Any]], input_item: str) -> bool:
        if not isinstance(win, dict):
            return False
        if _section_count(win, "output") > 0:
            return False
        if _section_count(win, "input", input_item) <= 0:
            return False
        info = win.get("info") if isinstance(win.get("info"), dict) else {}
        return bool(info.get("burning", False)) or _section_count(win, "fuel") > 0

    @property
    def observed_output_count(self) -> int:
        """Number of finished items actually seen in the last inspected furnace."""
        return _section_count(self._last_window, "output", self.output_item) if self._last_window else 0

    def _can_use_furnace(self, bb: Blackboard, pos: Coord3) -> bool:
        cache = self.ctx.gateway.unreachable
        return not (cache.is_blocked(bb.dimension, pos, "window", min_failures=1)
                    or cache.is_blocked(bb.dimension, pos, "furnace", min_failures=1))

    def _nearby_furnaces(self, bb: Blackboard, radius: int) -> List[Dict[str, Any]]:
        rows = self.ctx.gateway.scan_blocks(bb.dimension, ["furnace"], radius=radius, limit=6)
        return [row for row in rows if isinstance(row.get("pos"), (list, tuple)) and len(row["pos"]) == 3
                and self._can_use_furnace(bb, tuple(row["pos"]))]

    def _inspect_furnace(self, bb: Blackboard, pos: Coord3) -> ActionOutcome:
        view = self._container.inspect_window(bb, pos)
        if view.status == "FAILED_LOCAL" and (view.action == "navigate" or view.reason == "blacklisted_unreachable"):
            # inspect_window already records failed approaches. Re-select a usable station on the next tick.
            bb.last_action_outcome = "smelt_unreachable_furnace"
            return ActionOutcome("PROGRESSED", "window/view", reason=view.reason)
        return view

    def on_tick(self, bb: Blackboard) -> str:
        smelt = self.catalogue.smelting.get(self.output_item)
        if smelt is None:
            bb.last_failure_reason = f"no_smelt_rule:{self.output_item}"
            return "FAILED_LOCAL"

        if self._placed_furnace_pos is None:
            self._placed_furnace_pos = _get_owned_station_pos(bb, self.ctx.gateway.db, "furnace")

        have = bb.inventory_counts.get(self.output_item, 0)
        missing = max(0, self.count - have)
        if missing == 0:
            if self._should_pickup_placed_furnace(bb):
                return self._recover_placed_furnace_on_finish(bb)
            return "COMPLETED"

        raw_have = bb.inventory_counts.get(smelt.input_item, 0)
        fuel_counts = bb.inventory_counts
        reserve_handles = self.output_item == "iron_ingot" and bb.dimension == "overworld" and bb.pos[1] < 54
        if reserve_handles:
            fuel_counts = dict(fuel_counts)
            fuel_counts["stick"] = max(0, fuel_counts.get("stick", 0) - 2)
        fuel_avail = self._pick_fuel(fuel_counts)

        # Inspect nearby furnaces and our own recently placed one for outstanding input.
        if not self._initial_near_check_done and not self._furnace_has_active_batch and (raw_have < missing or fuel_avail is None):
            owned = self._placed_furnace_pos
            empty = bb.get("last_empty_furnace")
            known_empty = empty is not None and empty[:2] == (bb.dimension, owned) and time.monotonic() < empty[2]
            scan_radius = 16 if owned is not None and not known_empty and dist3(bb.pos, owned) <= 16 else 5
            near_f = self._nearby_furnaces(bb, scan_radius)
            near_f.sort(key=lambda row: tuple(row.get("pos") or ()) != owned)
            near_coord: Optional[Coord3] = None
            for r in near_f:
                pos_r = r.get("pos")
                if isinstance(pos_r, list) and len(pos_r) == 3:
                    c = (int(pos_r[0]), int(pos_r[1]), int(pos_r[2]))
                    if c == owned or dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)) <= 5.0:
                        near_coord = c
                        break
            if near_coord is None:
                self._initial_near_check_done = True
            else:
                view = self._inspect_furnace(bb, near_coord)
                if view.status == "OK":
                    self._initial_near_check_done = True
                    snap = self._extract_window(view.details)
                    self._last_window = snap
                    self._last_window_pos = near_coord
                    self._last_window_at = time.monotonic()
                    if snap is not None:
                        s_out = _section_count(snap, "output")
                        s_in = _section_count(snap, "input", smelt.input_item)
                        if owned == near_coord:
                            sections = snap.get("sections") or {}
                            empty_slots = all(isinstance(sections.get(slot), list) and _section_count(snap, slot) == 0
                                              for slot in ("input", "output"))
                            empty = (bb.dimension, owned, self._last_window_at + 600.0) if empty_slots else None
                            bb.set("last_empty_furnace", empty, writer="smelt")
                        self._furnace_has_active_batch = s_out > 0 or s_in > 0
                        if self._is_actively_smelting(snap, smelt.input_item):
                            self._next_inspect_at = self._last_window_at + self.poll_interval_seconds
                            bb.last_action_outcome = "smelt_waiting_furnace"
                    return "RUNNING"
                if view.status == "PROGRESSED":
                    return "RUNNING"
                self._initial_near_check_done = True
                if view.status == "UNKNOWN":
                    return "UNKNOWN"
                if bb.writes_this_tick:
                    return "RUNNING"

        # 0.5) Ensure raw material & fuel BEFORE walking to or window/viewing any distant furnace!
        if not self._furnace_has_active_batch:
            if smelt.input_item in _RAW_FOOD_INPUTS:
                if raw_have == 0:
                    if have > 0:
                        return "COMPLETED"
                    bb.last_failure_reason = f"no_raw_food:{smelt.input_item}"
                    return "FAILED_LOCAL"
                if raw_have < missing:
                    self.count = have + raw_have
                    missing = raw_have
            if raw_have < missing:
                self._vein_bonus_ticks = 6 if missing >= 3 and smelt.input_item in {"raw_iron", "raw_gold"} else 0
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, smelt.input_item, missing))
            if isinstance(self._active_child, AcquireItemTask) and self._active_child.item == smelt.input_item:
                if not self._active_child.is_finished(bb):
                    return self.run_child(bb, self._active_child)
                self._clear_child(bb)
            # Spend spare ticks on an adjacent vein, never on a new tunnel once the order is funded.
            if self._vein_bonus_ticks and raw_have < min(10, max(6, missing + 3)) and bb.health >= 12:
                gather = self.catalogue.gathering[smelt.input_item]
                if _has_pickaxe_tier(bb.inventory_counts, gather.min_pickaxe):
                    self._vein_bonus_ticks -= 1
                    out = self._dig.dig_nearest_of_types(
                        bb, gather.block_types, radius=5, max_dy=2,
                        candidate_filter=lambda cell: _ore_neighbors_safe(self.ctx, bb, cell),
                    )
                    if out.status == "UNKNOWN":
                        return "UNKNOWN"
                    if out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                        return "RUNNING"
            self._vein_bonus_ticks = 0
            if fuel_avail is None:
                coal_need = max(1, math.ceil(max(missing, min(raw_have, 16)) / 8))
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "coal", coal_need))

        if self._furnace_has_active_batch and isinstance(self._active_child, AcquireItemTask):
            child = self._active_child
            if child.item == "coal" and fuel_avail is None:
                return self.run_child(bb, child)
            if child.item == smelt.input_item and raw_have < child.count:
                return self.run_child(bb, child)
            self._clear_child(bb)

        # 1) Check placed furnaces within 16m (reuse 24m landmark or place/craft) ONLY once ready or active batch exists
        furnaces = self._nearby_furnaces(bb, 16)
        if not furnaces:
            if (
                self._placed_furnace_pos is not None
                and dist3(
                    bb.pos,
                    (self._placed_furnace_pos[0] + 0.5, self._placed_furnace_pos[1] + 0.5, self._placed_furnace_pos[2] + 0.5),
                ) <= 14.0
            ):
                ent_f = self.ctx.gateway.get_block(bb.dimension, self._placed_furnace_pos, allow_fetch=True)
                if ent_f is None or ent_f.name != "furnace":
                    _clear_owned_station(bb, self.ctx.gateway.db, "furnace", writer="smelt")
                    if bb.get("last_furnace_anchor") == self._placed_furnace_pos:
                        bb.set("last_furnace_anchor", None, writer="smelt")
                    self._placed_furnace_pos = None
            if not self._furnace_landmark_exhausted:
                anchor = load_anchor_landmark(self.ctx.gateway.db, bb, "last_furnace_anchor", "furnace", writer="smelt")
                if (
                    anchor is not None
                    and dist3(bb.pos, (anchor[0] + 0.5, anchor[1] + 0.5, anchor[2] + 0.5)) <= 24.0
                    and self._can_use_furnace(bb, anchor)
                ):
                    center = (anchor[0] + 0.5, anchor[1] + 0.5, anchor[2] + 0.5)
                    if dist3(bb.pos, center) <= 12.0:
                        self._furnace_landmark_exhausted = True
                    else:
                        if self._furnace_nav_last_pos is not None and dist3(self._furnace_nav_last_pos, bb.pos) < 0.35:
                            self._furnace_nav_stalls += 1
                        elif self._furnace_nav_last_pos is not None:
                            self._furnace_nav_stalls = 0
                        self._furnace_nav_last_pos = bb.pos
                        self._furnace_nav_steps += 1
                        if self._furnace_nav_stalls >= 4 or self._furnace_nav_steps > 12:
                            self._furnace_landmark_exhausted = True
                        else:
                            n_out = self._nav.step_to(bb, center, tolerance=3.5)
                            if n_out.status == "UNKNOWN":
                                return "UNKNOWN"
                            if n_out.status in {"OK", "PROGRESSED"}:
                                return "RUNNING"
                            if n_out.status == "FAILED_LOCAL":
                                self.ctx.gateway.unreachable.record_failure(bb.dimension, anchor, "furnace", n_out.reason)
                                self._furnace_landmark_exhausted = True
                            if bb.writes_this_tick >= 1:
                                return "RUNNING"
                else:
                    self._furnace_landmark_exhausted = True

            if bb.inventory_counts.get("furnace", 0) > 0:
                out = self._place.place_near_player(bb, "furnace")
                if out.status == "OK":
                    raw_pos = out.details.get("pos") if isinstance(out.details, dict) else None
                    if isinstance(raw_pos, (list, tuple)) and len(raw_pos) == 3:
                        placed: Coord3 = (int(raw_pos[0]), int(raw_pos[1]), int(raw_pos[2]))
                        self._placed_furnace_pos = placed
                        save_anchor_landmark(self.ctx.gateway.db, bb, "last_furnace_anchor", "furnace", placed, writer="smelt")
                        _save_owned_station(bb, self.ctx.gateway.db, "furnace", bb.dimension, placed, writer="smelt")
                    else:
                        self._awaiting_placed_furnace = True
                return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "furnace", 1))

        furnaces.sort(key=lambda r: float(r.get("dist", 999.0)))
        fpos: Coord3 = tuple(int(v) for v in furnaces[0]["pos"])  # type: ignore[assignment]
        if self._awaiting_placed_furnace and self._placed_furnace_pos is None:
            self._placed_furnace_pos = fpos
            self._awaiting_placed_furnace = False
            _save_owned_station(bb, self.ctx.gateway.db, "furnace", bb.dimension, fpos, writer="smelt")
        save_anchor_landmark(self.ctx.gateway.db, bb, "last_furnace_anchor", "furnace", fpos, writer="smelt")
        now = time.monotonic()

        # 2) Check cached furnace snapshot; if stale or unknown, inspect via window/view (1 action)
        win = self._last_window if self._last_window_pos == fpos else None
        if win is not None:
            out_cnt = _section_count(win, "output")
            in_cnt = _section_count(win, "input", smelt.input_item)
            fuel_cnt = _section_count(win, "fuel")
            info = win.get("info") if isinstance(win.get("info"), dict) else {}
            burning = bool(info.get("burning", False))

            # Keep an intentionally loaded ore batch together while the same furnace is burning.
            wait_for_surplus = (self._surplus_batch_pos == fpos and now < self._surplus_batch_until
                                and in_cnt > 0 and burning)
            if out_cnt > 0 and not wait_for_surplus:
                res = self._container.harvest_furnace(bb, fpos)
                if res.status == "OK":
                    self._last_window = self._extract_window(res.details)
                    self._last_window_pos = fpos
                    self._last_window_at = time.monotonic()
                    return "RUNNING"
                if res.status == "PROGRESSED":
                    return "RUNNING"
                # If harvest reported no_output, force re-inspect next tick
                self._last_window = None
                return "RUNNING" if res.reason == "no_output" else res.status

            # 2b) Furnace is actively smelting our raw input -> wait until next poll, then re-inspect!
            if in_cnt > 0 and (burning or fuel_cnt > 0):
                if now < self._next_inspect_at:
                    bb.last_action_outcome = "smelt_waiting_furnace"
                    return "RUNNING"
                view = self._inspect_furnace(bb, fpos)
                if view.status == "OK":
                    self._last_window = self._extract_window(view.details)
                    self._last_window_pos = fpos
                    self._last_window_at = time.monotonic()
                    self._next_inspect_at = self._last_window_at + self.poll_interval_seconds
                    if self._is_actively_smelting(self._last_window, smelt.input_item):
                        bb.last_action_outcome = "smelt_waiting_furnace"
                    return "RUNNING"
                return "RUNNING" if view.status == "PROGRESSED" else view.status
        else:
            # First time seeing this furnace -> inspect before assuming it's empty!
            view = self._inspect_furnace(bb, fpos)
            if view.status == "OK":
                self._last_window = self._extract_window(view.details)
                self._last_window_pos = fpos
                self._last_window_at = time.monotonic()
                if self._is_actively_smelting(self._last_window, smelt.input_item):
                    self._next_inspect_at = self._last_window_at + self.poll_interval_seconds
                    bb.last_action_outcome = "smelt_waiting_furnace"
                return "RUNNING"
            return "RUNNING" if view.status == "PROGRESSED" else view.status

        # 3) Furnace needs input and/or fuel
        in_cnt = _section_count(win, "input", smelt.input_item) if win else 0
        fuel_cnt = _section_count(win, "fuel") if win else 0
        info = (win.get("info") if isinstance(win.get("info"), dict) else {}) if win else {}
        burning = bool(info.get("burning", False))
        if win is not None:
            self._furnace_has_active_batch = in_cnt > 0 or _section_count(win, "output") > 0

        need_raw_more = max(0, missing - in_cnt)
        raw_have = bb.inventory_counts.get(smelt.input_item, 0)
        if need_raw_more > 0 and raw_have < need_raw_more:
            if smelt.input_item in _RAW_FOOD_INPUTS:
                if raw_have == 0:
                    if in_cnt > 0:
                        need_raw_more = 0
                    elif have > 0:
                        return "COMPLETED"
                    else:
                        bb.last_failure_reason = f"no_raw_food:{smelt.input_item}"
                        return "FAILED_LOCAL"
                else:
                    need_raw_more = raw_have
            else:
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, smelt.input_item, need_raw_more))

        need_fuel = not burning and fuel_cnt <= 0
        fuel = fuel_avail if need_fuel else None
        if need_fuel and fuel is None:
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "coal", max(1, math.ceil(missing / 8))))
        if reserve_handles and fuel:
            if fuel.endswith("_log"):
                planks = fuel.removesuffix("_log") + "_planks"
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, planks, bb.inventory_counts.get(planks, 0) + 4))
            if fuel.endswith("_planks") and fuel_counts[fuel] >= 2 and bb.inventory_counts.get("stick", 0) < 2:
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "stick", 2))

        if smelt.input_item in _BATCH_SMELT_INPUTS and raw_have > need_raw_more:
            if fuel in {"coal", "charcoal"}:
                max_by_fuel = max(1, bb.inventory_counts.get(fuel, 0)) * 8
                load_input_count = max(need_raw_more, min(raw_have, 16, max_by_fuel))
            else:
                load_input_count = min(raw_have, 8)
        else:
            load_input_count = need_raw_more

        fuel_load_count = 0
        if fuel is not None:
            # Furnace burn time in ticks. One standard furnace recipe takes 200 ticks.
            burn_ticks = {"coal": 1600, "charcoal": 1600, "coal_block": 16000, "blaze_rod": 2400, "stick": 100}
            fuel_load_count = min(fuel_counts[fuel], math.ceil((in_cnt + load_input_count) * 200 / burn_ticks.get(fuel, 300)))

        load_out = self._container.load_furnace(
            bb,
            fpos,
            input_item=smelt.input_item if load_input_count > 0 else None,
            input_count=load_input_count,
            fuel_item=fuel,
            fuel_count=fuel_load_count,
        )
        if load_out.status == "OK":
            self._last_window = self._extract_window(load_out.details)
            self._last_window_pos = fpos
            self._last_window_at = time.monotonic()
            self._next_inspect_at = self._last_window_at + self.poll_interval_seconds
            self._furnace_has_active_batch = True
            if self.output_item == "iron_ingot" and load_input_count > missing:
                self._surplus_batch_pos = fpos
                self._surplus_batch_until = self._last_window_at + 15.0 * min(load_input_count, 8)
            return "RUNNING"
        return "RUNNING" if load_out.status == "PROGRESSED" else load_out.status

    def stop(self, bb: Blackboard) -> None:
        self._dig.clear_cache()
        self._last_window = None
        self._last_window_pos = None
        self._placed_furnace_pos = None
        self._awaiting_placed_furnace = False
        self._furnace_pickup_attempted = False
        self._furnace_pickup_failures = 0
        self._vein_bonus_ticks = 0
        self._furnace_landmark_exhausted = False
        self._furnace_nav_stalls = 0
        self._furnace_nav_steps = 0
        self._furnace_nav_last_pos = None
        self._furnace_has_active_batch = False
        self._initial_near_check_done = False
        self._surplus_batch_pos = None
        self._surplus_batch_until = 0.0
        super().stop(bb)


class AcquireItemTask(Task):
    """AltoClef '20 Questions' recursive solver over 886 recipes, smelting, fluids, and block gathering."""

    def __init__(
        self,
        ctx: PrimitiveContext,
        catalogue: TaskCatalogue,
        item: str,
        count: int = 1,
        *,
        _depth: int = 0,
    ) -> None:
        super().__init__(f"acquire:{item}x{count}")
        self.ctx = ctx
        self.catalogue = catalogue
        self.item = item
        self.count = max(1, int(count))
        self._depth = _depth
        self._dig = DigCollectPrimitive(ctx)
        self._craft = CraftPrimitive(ctx)
        self._place = PlaceBuildPrimitive(ctx)
        self._fluid = FluidPrimitive(ctx)
        self._placed_table_pos: Optional[Coord3] = None
        self._table_pickup_attempted: bool = False
        self._table_pickup_failures: int = 0
        self._reentry_checked: bool = False
        self._gravel_replants = 0
        self._trunk_base: Optional[Coord3] = None
        self._trunk_step3_done: bool = False
        self._trunk_step3_attempts: int = 0
        self._trunk_failures: int = 0
        self._exhausted_trunks: Set[Tuple[int, int]] = set()
        self._surface_wood_steps = 0
        self._surface_wood_highwater = -1
        self._failed_water_bank: Optional[Tuple[Coord3, float]] = None
        self._water_exit_surface_y: Optional[int] = None
        self._fluid_pickup_misses: int = 0
        self._greedy_vein_active: bool = False
        self._greedy_vein_anchor: Optional[Coord3] = None
        self._greedy_vein_cells: Set[Coord3] = set()
        self._greedy_vein_dug: int = 0

    def _try_cast_obsidian_from_lava(self, bb: Blackboard) -> Optional[str]:
        """Cast obsidian by pouring water_bucket beside a nearby stationary lava source when holding diamond_pickaxe."""
        if self.item != "obsidian" or not _has_pickaxe_tier(bb.inventory_counts, "diamond_pickaxe"):
            return None
        inv = bb.inventory_counts
        if inv.get("water_bucket", 0) < 1:
            if inv.get("bucket", 0) >= 1 or inv.get("iron_ingot", 0) >= 3:
                return self.run_child(
                    bb,
                    AcquireItemTask(self.ctx, self.catalogue, "water_bucket", 1, _depth=self._depth + 1),
                )
            return None
        rows = self.ctx.gateway.scan_blocks(
            bb.dimension,
            ["lava"],
            radius=16,
            limit=12,
            properties={"level": 0},
        )
        lava_cells: List[Coord3] = []
        for r in rows:
            pos = r.get("pos")
            props = r.get("properties") or {}
            if isinstance(pos, (list, tuple)) and len(pos) == 3 and str(props.get("level", "0")) == "0":
                lava_cells.append((int(pos[0]), int(pos[1]), int(pos[2])))
        if lava_cells:
            lava_cells.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)))

            probe: List[Coord3] = []
            for lx, ly, lz in lava_cells[:12]:
                probe.append((lx, ly, lz))
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    probe.extend((
                        (lx + dx, ly - 1, lz + dz),
                        (lx + dx, ly, lz + dz),
                        (lx + dx, ly + 1, lz + dz),
                    ))
            fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=10.0)

            for lx, ly, lz in lava_cells[:12]:
                lava_ent = fetched.get((lx, ly, lz))
                if (
                    lava_ent is None
                    or lava_ent.name != "lava"
                    or str(lava_ent.properties.get("level", "0")) != "0"
                ):
                    continue
                pour_cell: Optional[Coord3] = None
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    side = (lx + dx, ly, lz + dz)
                    below = (lx + dx, ly - 1, lz + dz)
                    side_ent = fetched.get(side)
                    below_ent = fetched.get(below)
                    if (
                        side_ent is not None
                        and side_ent.name in AIR_BLOCKS
                        and below_ent is not None
                        and below_ent.name not in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS)
                        and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, side, "fluid_pour")
                    ):
                        pour_cell = side
                        break
                    above = (lx + dx, ly + 1, lz + dz)
                    above_ent = fetched.get(above)
                    if (
                        above_ent is not None
                        and above_ent.name in AIR_BLOCKS
                        and side_ent is not None
                        and side_ent.name not in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS)
                        and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, above, "fluid_pour")
                    ):
                        pour_cell = above
                        break
                if pour_cell is None:
                    continue
                p_out = self._fluid.pour_liquid(bb, pour_cell, bucket_item="water_bucket")
                if p_out.status == "UNKNOWN":
                    return "UNKNOWN"
                if p_out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                    return "RUNNING"

        # Widen search up to 48m / known lava_cave landmarks before descending blind
        far_rows = self.ctx.gateway.scan_blocks(
            bb.dimension,
            ["lava"],
            radius=48,
            limit=48,
            properties={"level": 0},
        )
        far_lava: List[Coord3] = []
        for r in far_rows:
            pos = r.get("pos")
            props = r.get("properties") or {}
            if isinstance(pos, (list, tuple)) and len(pos) == 3 and str(props.get("level", "0")) == "0":
                c = (int(pos[0]), int(pos[1]), int(pos[2]))
                if c not in lava_cells:
                    far_lava.append(c)
        if not far_lava and lava_cells:
            far_lava = list(lava_cells)
        db = self.ctx.gateway.db
        if not far_lava and bb.dimension == "overworld" and db is not None and hasattr(db, "list_landmarks"):
            for row in db.list_landmarks(bb.dimension, kind="lava_cave"):
                rpos = row.get("pos")
                if isinstance(rpos, (list, tuple)) and len(rpos) == 3:
                    lc = (int(rpos[0]), int(rpos[1]), int(rpos[2]))
                    if dist2_xz(bb.pos, lc) <= 96 and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, lc, "fluid_pickup"):
                        far_lava.append(lc)
        if far_lava:
            far_lava.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)))
            target_lava = far_lava[0]
            if dist3(bb.pos, (target_lava[0] + 0.5, target_lava[1] + 0.5, target_lava[2] + 0.5)) > 4.5:
                if (
                    bb.dimension == "overworld"
                    and target_lava[1] <= bb.pos[1] - 3
                    and (bb.pos[1] < 54 or target_lava[1] < 48)
                    and _has_pickaxe_tier(inv, "stone_pickaxe")
                ):
                    from v2.tasks.mining import ApproachLavaSourceTask

                    return self.run_child(bb, ApproachLavaSourceTask(self.ctx, self.catalogue, target_lava))
                step_out = self._fluid._nav.step_to(
                    bb,
                    (target_lava[0] + 0.5, target_lava[1] + 1.0, target_lava[2] + 0.5),
                    tolerance=3.5,
                    avoid_hard_rock_without_pick=False,
                )
                if step_out.status == "UNKNOWN":
                    return "UNKNOWN"
                if step_out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                    return "RUNNING"
        return None

    def _replant_gravel(self, bb: Blackboard) -> ActionOutcome:
        out = self._place.place_near_player(bb, "gravel")
        if out.status == "OK" and self._gravel_replants < 44:
            # 44 unsuccessful rolls occur less than 1% of the time with a normal tool.
            # Keep the ordinary stall recovery available after a long dry streak.
            self._gravel_replants += 1
            bb.set("planted_gravel_for_flint", (bb.tick_index, bb.active_goal_name,
                   bb.inventory_counts.get("gravel", 0)), writer=self.name)
        return out

    def _should_pickup_placed_table(self, bb: Blackboard) -> bool:
        if self._table_pickup_attempted:
            return False
        p = self._placed_table_pos or _get_owned_station_pos(bb, self.ctx.gateway.db, "crafting_table")
        if p is None:
            return False
        if bb.inventory_counts.get("crafting_table", 0) != 0:
            return False
        if dist3(bb.pos, (p[0] + 0.5, p[1] + 0.5, p[2] + 0.5)) > _PORTABLE_STATION_PICKUP_RANGE:
            return False
        ent = self.ctx.gateway.peek_block(bb.dimension, p)
        if ent is not None and not ent.must_reverify and ent.name != "crafting_table":
            return False
        return True

    def _clear_placed_table_record(self, bb: Blackboard) -> None:
        _clear_owned_station(bb, self.ctx.gateway.db, "crafting_table", writer="acquire")
        self._placed_table_pos = None
        self._table_pickup_attempted = True

    def _pickup_table_at(self, bb: Blackboard, pos: Coord3, *, return_on_ok: str) -> str:
        ent = self.ctx.gateway.get_block(bb.dimension, pos, allow_fetch=True)
        if ent is None or ent.name != "crafting_table":
            self._clear_placed_table_record(bb)
            return return_on_ok
        out = self._dig.dig_block(bb, pos, collect=True)
        if out.status == "OK":
            self._clear_placed_table_record(bb)
            return return_on_ok
        if out.status == "PROGRESSED":
            return "RUNNING"
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        ent_after = self.ctx.gateway.get_block(bb.dimension, pos, allow_fetch=True)
        if ent_after is None or ent_after.name != "crafting_table":
            self._clear_placed_table_record(bb)
            return return_on_ok
        self._table_pickup_failures += 1
        if self._table_pickup_failures >= 2 or out.reason == "blacklisted_unreachable":
            self._table_pickup_attempted = True
            return return_on_ok
        return "RUNNING"

    def is_finished(self, bb: Blackboard) -> bool:
        return (
            bb.inventory_counts.get(self.item, 0) >= self.count
            and not self._greedy_vein_active
            and not self._should_pickup_placed_table(bb)
            and (self._active_child is None or self._active_child.is_finished(bb))
        )

    def stop(self, bb: Blackboard) -> None:
        self._dig.clear_cache()
        self._placed_table_pos = None
        self._table_pickup_attempted = False
        self._table_pickup_failures = 0
        self._reentry_checked = False
        self._gravel_replants = 0
        self._trunk_base = None
        self._trunk_step3_done = False
        self._trunk_step3_attempts = 0
        self._trunk_failures = 0
        self._exhausted_trunks.clear()
        self._surface_wood_steps = 0
        self._surface_wood_highwater = -1
        self._water_exit_surface_y = None
        self._fluid_pickup_misses = 0
        self._greedy_vein_active = False
        self._greedy_vein_anchor = None
        self._greedy_vein_cells.clear()
        self._greedy_vein_dug = 0
        super().stop(bb)

    def _acquire_liquid_bucket(self, bb: Blackboard, liquid_name: str) -> str:
        from v2.tasks.mining import ApproachLavaSourceTask

        if bb.inventory_counts.get("bucket", 0) < 1:
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "bucket", 1, _depth=self._depth + 1))
        approach = self._active_child if isinstance(self._active_child, ApproachLavaSourceTask) else None
        if approach is not None and dist3(bb.pos, approach.source) > 12:
            return self.run_child(bb, approach)
        surface_y = nearby_surface_height(bb, self.ctx.gateway) if liquid_name == "water" else 62
        if liquid_name == "water" and self._water_exit_surface_y is not None:
            surface_y = max(surface_y, self._water_exit_surface_y)
        underground_water = liquid_name == "water" and is_underground(
            bb, self.ctx.gateway, min_surface_y=max(surface_y + 1, 64)
        )
        rows = self.ctx.gateway.scan_blocks(
            bb.dimension,
            [liquid_name],
            radius=5 if approach else (32 if underground_water else 48),
            limit=24,
            properties={"level": 0},
        )
        sources: List[Coord3] = []
        for r in rows:
            pos = r.get("pos")
            props = r.get("properties") or {}
            if isinstance(pos, list) and len(pos) == 3 and str(props.get("level", "0")) == "0":
                c = (int(pos[0]), int(pos[1]), int(pos[2]))
                if not self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "fluid_pickup"):
                    sources.append(c)
        if sources and liquid_name == "water" and not underground_water:
            closest = min(sources, key=lambda c: dist3(bb.pos, (c[0] + .5, c[1] + .5, c[2] + .5)))
            if closest[1] > bb.pos[1] and dist2_xz(bb.pos, closest) <= 16:
                # A hillside pond also gives us an exit elevation when the old shaft mouth is unknown.
                surface_y = max(surface_y, closest[1] + 1)
                self._water_exit_surface_y = surface_y
                underground_water = is_underground(bb, self.ctx.gateway, min_surface_y=surface_y)
        if approach is not None:
            # A staircase can reach another edge of the same pool first.
            nearby = sorted(
                (s for s in sources if abs(s[1] + 1 - bb.pos[1]) <= 2
                 and dist3(bb.pos, (s[0] + .5, s[1] + .5, s[2] + .5)) <= 5),
                key=lambda s: dist3(bb.pos, (s[0] + .5, s[1] + .5, s[2] + .5)),
            )
            if nearby:
                source = self._fluid.choose_lava_source(bb, nearby)
                outcome = self._fluid.pickup_liquid(bb, source)
                if outcome.status == "UNKNOWN":
                    return "UNKNOWN"
                if outcome.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                    return "RUNNING"
            return self.run_child(bb, approach)
        if underground_water:
            for source in sorted(sources, key=lambda pos: dist3(bb.pos, pos))[:3]:
                out = self._fluid.pickup_liquid(bb, source, from_current_stance=True)
                if out.status == "UNKNOWN":
                    return "UNKNOWN"
                if out.status == "OK" or bb.writes_this_tick:
                    return "RUNNING"
            current = block_coord(bb.pos)
            last = self._failed_water_bank
            if sources and (last is None or dist3(current, last[0]) >= 3 or time.monotonic() >= last[1]):
                for source in sorted(sources, key=lambda pos: dist3(bb.pos, pos))[:3]:
                    if abs(source[1] - current[1]) > 6:
                        continue
                    out = self._fluid.approach_dry_bank(bb, source)
                    if out.status == "UNKNOWN":
                        return "UNKNOWN"
                    if out.status == "PROGRESSED" or bb.writes_this_tick:
                        return "RUNNING"
                self._failed_water_bank = (current, time.monotonic() + 30)
            if bb.get("forbid_surface_return"):
                return self.run_child(
                    bb,
                    ExploreUntilTask(
                        self.ctx,
                        lambda _bb, gw: any(
                            isinstance(r.get("pos"), list)
                            and len(r["pos"]) == 3
                            and not gw.unreachable.is_blocked(
                                _bb.dimension,
                                (int(r["pos"][0]), int(r["pos"][1]), int(r["pos"][2])),
                                "fluid_pickup",
                            )
                            for r in gw.scan_blocks(_bb.dimension, ["water"], radius=32, limit=16, properties={"level": 0})
                        ),
                        name="find_water",
                    ),
                )
            return self.run_child(bb, ReturnToSurfaceTask(self.ctx, target_y=surface_y))
        if not sources and liquid_name == "lava" and bb.dimension == "overworld" and bb.pos[1] < 54:
            db = self.ctx.gateway.db
            cand_lava: List[Coord3] = []
            known = load_anchor_landmark(db, bb, "last_lava_cave_anchor", "lava_cave", writer=self.name)
            if known is not None:
                cand_lava.append(known)
            if db is not None and hasattr(db, "list_landmarks"):
                for row in db.list_landmarks(bb.dimension, kind="lava_cave"):
                    rpos = row.get("pos")
                    if isinstance(rpos, (list, tuple)) and len(rpos) == 3:
                        lc = (int(rpos[0]), int(rpos[1]), int(rpos[2]))
                        if lc not in cand_lava:
                            cand_lava.append(lc)
            # Loaded chunks span the full height. A deep source can be far in 3D while still nearby on the map.
            for lc in cand_lava:
                if dist2_xz(bb.pos, lc) <= 96 and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, lc, "fluid_pickup"):
                    block = self.ctx.gateway.get_block(bb.dimension, lc, max_age=2.0, allow_fetch=True)
                    if block and block.name == "lava" and str(block.properties.get("level", "0")) == "0":
                        sources.append(lc)
        if not sources:
            return self.run_child(
                bb,
                ExploreUntilTask(
                    self.ctx,
                    lambda _bb, gw: any(
                        isinstance(r.get("pos"), list)
                        and len(r["pos"]) == 3
                        and not gw.unreachable.is_blocked(
                            _bb.dimension,
                            (int(r["pos"][0]), int(r["pos"][1]), int(r["pos"][2])),
                            "fluid_pickup",
                        )
                        for r in gw.scan_blocks(_bb.dimension, [liquid_name], radius=32, limit=16, properties={"level": 0})
                    ),
                    name=f"find_{liquid_name}",
                ),
            )
        sources.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)))
        if (liquid_name == "lava" and bb.dimension == "overworld" and bb.pos[1] < 54
                and sources[0][1] <= bb.pos[1] - 3 and dist3(bb.pos, sources[0]) > 4.5
                and _has_pickaxe_tier(bb.inventory_counts, "stone_pickaxe")):
            save_anchor_landmark(self.ctx.gateway.db, bb, "last_lava_cave_anchor", "lava_cave", sources[0], writer=self.name)
            return self.run_child(bb, ApproachLavaSourceTask(self.ctx, self.catalogue, sources[0]))
        source = self._fluid.choose_lava_source(bb, sources) if liquid_name == "lava" else sources[0]
        out = self._fluid.pickup_liquid(bb, source)
        if out.status in {"OK", "PROGRESSED"}:
            self._fluid_pickup_misses = 0
            return "RUNNING"
        # Record unreachable source and retry remaining sources or explore before aborting parent task.
        if out.status == "FAILED_LOCAL":
            while not self.ctx.gateway.unreachable.is_blocked(bb.dimension, source, "fluid_pickup"):
                self.ctx.gateway.unreachable.record_failure(bb.dimension, source, "fluid_pickup", out.reason)
            self._fluid_pickup_misses += 1
            if self._fluid_pickup_misses < 6:
                return "RUNNING"
            self._fluid_pickup_misses = 0
        return out.status

    def _dig_reachable_log(self, bb: Blackboard, target: Coord3) -> ActionOutcome:
        """Dig an in-reach log without letting close-approach climb or pillar toward elevated Y."""
        fx, fy, fz = block_coord(bb.pos)
        center_xz = (target[0] + 0.5, bb.pos[1], target[2] + 0.5)
        if target[1] > fy + 1 or dist2_xz(bb.pos, center_xz) <= 1.8:
            self._dig._close_approach_attempts[(bb.dimension, target)] = self._dig.MAX_CLOSE_APPROACH_ATTEMPTS
        return self._dig.dig_block(bb, target, collect=True)

    def _try_clear_trunk_leaf_occluder(
        self,
        bb: Blackboard,
        trunk_base: Coord3,
        target: Coord3,
        *,
        ray_only: bool = False,
    ) -> Optional[ActionOutcome]:
        """Clear a single leaf blocking trunk approach or line-of-sight to upper trunk logs (never feet/pillar)."""
        if bb.writes_this_tick >= 1:
            return None
        fx, fy, fz = block_coord(bb.pos)
        tx, base_y, tz = trunk_base
        allowed_y = {fy, fy + 1, base_y, base_y + 1}
        min_ray_y = min(fy, base_y)
        max_ray_y = max(fy + 4, base_y + 5, target[1])
        under_feet = (fx, fy - 1, fz)
        protected = set(bb.get("protected_cells") or ())
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])

        cands: List[Coord3] = []
        seen: Set[Coord3] = set()

        def _push(c: Coord3, *, allow_upper: bool = False) -> None:
            if c in seen or c in {target, (fx, fy, fz), (fx, fy + 1, fz), under_feet} or c in protected:
                return
            if allow_upper:
                if not (min_ray_y <= c[1] <= max_ray_y):
                    return
            elif c[1] not in allowed_y:
                return
            if dist3(eye, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)) > 4.4:
                return
            seen.add(c)
            cands.append(c)

        for c in ray_cells(eye, (target[0] + 0.5, target[1] + 0.5, target[2] + 0.5)):
            _push(c, allow_upper=True)
        for c in ray_cells((bb.pos[0], bb.pos[1] + 0.6, bb.pos[2]), (tx + 0.5, float(base_y) + 0.6, tz + 0.5)):
            _push(c, allow_upper=True)
        if not ray_only:
            for cy in (fy + 1, fy, base_y + 1, base_y):
                for ox, oz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    _push((fx + ox, cy, fz + oz))
                    _push((tx + ox, cy, tz + oz))

        if not cands:
            return None
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, cands, max_age=5.0)
        for c in cands:
            if self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "dig"):
                continue
            ent = fetched.get(c)
            if ent is not None and ent.name in LEAF_BLOCKS:
                out = self.ctx.execute_write(
                    bb,
                    "dig",
                    {"pos": list(c), "collect": False},
                    lambda _c=c: self.ctx.client.dig(list(_c), collect=False),
                    unknown_center=c,
                    record_unreachable_action="dig",
                )
                if out.status == "OK":
                    self.ctx.gateway.write_through_dig(bb.dimension, c)
                return out
        return None

    def _select_grounded_trunk(self, bb: Blackboard) -> Tuple[Optional[Coord3], bool]:
        """Step 1: scan overworld logs, group by (x, z), filter near-ground solid-base trunks, pick nearest."""
        rows = self.ctx.gateway.scan_blocks(bb.dimension, list(OVERWORLD_LOG_TYPES), radius=32, limit=64)
        if not rows:
            return None, False

        protected = set(bb.get("protected_cells") or ())
        columns: Dict[Tuple[int, int], Tuple[int, bool]] = {}
        for row in rows:
            pos = row.get("pos")
            if not isinstance(pos, (list, tuple)) or len(pos) != 3:
                continue
            c = (int(pos[0]), int(pos[1]), int(pos[2]))
            if c in protected:
                continue
            col = (c[0], c[2])
            if col in self._exhausted_trunks:
                continue
            is_target_species = str(row.get("name") or "") == self.item
            prev = columns.get(col)
            if prev is None:
                columns[col] = (c[1], is_target_species)
            else:
                columns[col] = (min(prev[0], c[1]), prev[1] or is_target_species)

        _, fy, _ = block_coord(bb.pos)
        near_ground_cols: List[Tuple[int, int, int, bool]] = []
        for (tx, tz), (base_y, has_species) in columns.items():
            if abs(base_y - fy) > 4:
                continue
            if (
                self.ctx.gateway.unreachable.is_blocked(bb.dimension, (tx, base_y, tz), "dig")
                and self.ctx.gateway.unreachable.is_blocked(bb.dimension, (tx, base_y + 1, tz), "dig")
            ):
                continue
            near_ground_cols.append((tx, base_y, tz, has_species))

        if not near_ground_cols:
            return None, True

        ground_coords: List[Coord3] = []
        for tx, base_y, tz, _ in near_ground_cols:
            ground_coords.extend(((tx, base_y - 1, tz), (tx, base_y - 2, tz), (tx, base_y - 3, tz)))
        ground_map = self.ctx.gateway.prefetch_blocks(bb.dimension, ground_coords, max_age=10.0)
        grounded: List[Tuple[int, int, float, Coord3]] = []
        for tx, base_y, tz, has_species in near_ground_cols:
            g1 = ground_map.get((tx, base_y - 1, tz))
            g2 = ground_map.get((tx, base_y - 2, tz))
            g3 = ground_map.get((tx, base_y - 3, tz))
            trunk_y: Optional[int] = None
            is_partial = False
            if _is_valid_trunk_ground(g1.name if g1 is not None else None):
                trunk_y = base_y
            elif g1 is not None and g1.name in AIR_BLOCKS:
                if _is_valid_trunk_ground(g2.name if g2 is not None else None):
                    trunk_y = base_y - 1
                    is_partial = True
                elif g2 is not None and g2.name in AIR_BLOCKS and _is_valid_trunk_ground(g3.name if g3 is not None else None):
                    trunk_y = base_y - 2
                    is_partial = True
            if trunk_y is not None:
                hdist = math.hypot((tx + 0.5) - bb.pos[0], (tz + 0.5) - bb.pos[2])
                tier_pri = 0 if (is_partial and hdist <= 10.0) else (1 if has_species else 2)
                grounded.append((tier_pri, 0 if has_species else 1, hdist, (tx, trunk_y, tz)))

        if not grounded:
            return None, True
        grounded.sort(key=lambda item: (item[0], item[1], item[2]))
        return grounded[0][3], True

    def _collect_reachable_trunk_logs(self, bb: Blackboard, trunk_base: Coord3) -> List[Coord3]:
        """Step 4: gather bottom-up reachable logs in (tx, base_y+2..+6, tz) and attached 2x2/low-branch logs."""
        tx, base_y, tz = trunk_base
        box_coords = [
            (tx + dx, y, tz + dz)
            for y in range(base_y, base_y + 7)
            for dx in (-1, 0, 1)
            for dz in (-1, 0, 1)
        ]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, box_coords, max_age=15.0)
        all_logs = {
            c
            for c in box_coords
            if (ent := fetched.get(c)) is not None and ent.name in OVERWORLD_LOG_TYPES
        }
        if not all_logs:
            return []

        # Seed connectivity from trunk column (tx, base_y..base_y+6, tz) or any base_y..base_y+1 logs
        seeds = {c for c in all_logs if (c[0], c[2]) == (tx, tz) or c[1] <= base_y + 2}
        attached: Set[Coord3] = set(seeds)
        frontier: List[Coord3] = list(seeds)
        while frontier:
            cur = frontier.pop()
            for nb in all_logs:
                if nb in attached:
                    continue
                if abs(nb[0] - cur[0]) <= 1 and abs(nb[1] - cur[1]) <= 1 and abs(nb[2] - cur[2]) <= 1:
                    attached.add(nb)
                    frontier.append(nb)

        fx, fy, fz = block_coord(bb.pos)
        under_feet = (fx, fy - 1, fz)
        protected = set(bb.get("protected_cells") or ())
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        reachable = [
            c
            for c in attached
            if c != under_feet
            and c not in protected
            and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "dig")
            and dist3(eye, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)) <= 4.4
        ]
        reachable.sort(
            key=lambda c: (
                c[1],
                0 if (c[0], c[2]) == (tx, tz) else 1,
                dist3(eye, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)),
            )
        )
        return reachable

    def _prepare_logging_axe(self, bb: Blackboard) -> Optional[str]:
        inv = bb.inventory_counts
        child = self._active_child
        if isinstance(child, AcquireItemTask) and child.item in {"stone_axe", "wooden_axe"}:
            result = self.run_child(bb, child)
        else:
            if (self.count - inv.get(self.item, 0) < 3 or bb.pos[1] < 58 or bb.dimension != "overworld"
                    or not _has_pickaxe_tier(inv, "stone_pickaxe") or time.monotonic() < bb.get("logging_axe_retry", 0.0)
                    or any(n.endswith(("_sword", "_axe")) and cnt > 0 for n, cnt in inv.items())):
                return None
            nearby_mob = any(e.get("name") in HOSTILE_MOBS and isinstance(e.get("pos"), list) and len(e["pos"]) == 3
                             and abs(e["pos"][1] - bb.pos[1]) <= 8 and dist3(bb.pos, e["pos"]) <= 24 for e in bb.entities)
            stone = inv.get("cobblestone", 0) >= 3
            cost = (0 if inv.get("crafting_table") else 4) + (0 if inv.get("stick", 0) >= 2 else 2) + (0 if stone else 3)
            if not nearby_mob or convertible_planks(inv) < cost:
                return None
            result = self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "stone_axe" if stone else "wooden_axe", 1))
        if result in {"UNKNOWN", "RUNNING"}:
            return result
        self._clear_child(bb)
        bb.set("logging_axe_retry", time.monotonic() + 60.0, writer=self.name)
        return "RUNNING" if bb.writes_this_tick else None

    def _harvest_surface_logs(self, bb: Blackboard, gather: Any) -> Optional[str]:
        """4-step deterministic grounded tree-trunk harvesting; returns None to fall back on non-grounded fixtures."""
        drop_out = self._dig.pickup_pending_drop(bb)
        if drop_out is not None and drop_out.status in {"OK", "PROGRESSED", "UNKNOWN"}:
            return "UNKNOWN" if drop_out.status == "UNKNOWN" else "RUNNING"
        if bb.writes_this_tick >= 1 and drop_out is not None:
            return drop_out.status

        axe = self._prepare_logging_axe(bb)
        if axe is not None:
            return axe

        for _ in range(2):
            if bb.writes_this_tick >= 1:
                return "RUNNING"
            if self._trunk_base is None:
                base, any_rows = self._select_grounded_trunk(bb)
                if base is None:
                    if not any_rows:
                        return self.run_child(
                            bb,
                            ExploreUntilTask(
                                self.ctx,
                                lambda _bb, gw, _types=list(OVERWORLD_LOG_TYPES): bool(
                                    gw.scan_blocks(_bb.dimension, _types, radius=24, limit=4)
                                ),
                                name=f"find_{self.item}",
                            ),
                        )
                    return None
                self._trunk_base = base
                self._trunk_step3_done = False
                self._trunk_step3_attempts = 0
                self._trunk_failures = 0

            tx, base_y, tz = self._trunk_base
            if bb.pos[1] > base_y + 1.5:
                self._exhausted_trunks.add((tx, tz))
                self._trunk_base = None
                continue

            fx, fy, fz = block_coord(bb.pos)
            under_feet = (fx, fy - 1, fz)
            protected = set(bb.get("protected_cells") or ())
            eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])

            # Step 2: dig bottom 2 blocks (tx, base_y, tz) then (tx, base_y + 1, tz)
            bottom_cells = [(tx, base_y, tz), (tx, base_y + 1, tz)]
            bottom_map = self.ctx.gateway.prefetch_blocks(bb.dimension, bottom_cells, max_age=15.0)
            bottom_target: Optional[Coord3] = None
            for bc in bottom_cells:
                if bc == under_feet or bc in protected or self.ctx.gateway.unreachable.is_blocked(bb.dimension, bc, "dig"):
                    continue
                ent = bottom_map.get(bc)
                if ent is not None and ent.name in OVERWORLD_LOG_TYPES:
                    bottom_target = bc
                    break

            if bottom_target is not None:
                t_center = (bottom_target[0] + 0.5, bottom_target[1] + 0.5, bottom_target[2] + 0.5)
                if dist3(eye, t_center) > 4.4:
                    nav = self._dig._nav.step_to(bb, (tx + 0.5, float(base_y), tz + 0.5), tolerance=2.2, xz_only=True, allow_scaffold=False)
                    if nav.status == "UNKNOWN":
                        return "UNKNOWN"
                    if nav.status == "PROGRESSED":
                        if nav.reason == "pillar_jump_launch" or bb.pos[1] > base_y + 1.5:
                            self._exhausted_trunks.add((tx, tz))
                            self._trunk_base = None
                            return "RUNNING"
                        if nav.action == "move_to_fallback_3d" and bb.writes_this_tick == 0:
                            leaf_out = self._try_clear_trunk_leaf_occluder(bb, (tx, base_y, tz), bottom_target)
                            if leaf_out is not None:
                                return "UNKNOWN" if leaf_out.status == "UNKNOWN" else "RUNNING"
                        return "RUNNING"
                    if nav.status == "FAILED_LOCAL":
                        leaf_out = self._try_clear_trunk_leaf_occluder(bb, (tx, base_y, tz), bottom_target)
                        if leaf_out is not None:
                            return "UNKNOWN" if leaf_out.status == "UNKNOWN" else "RUNNING"
                        self._trunk_failures += 1
                        if self._trunk_failures >= 2:
                            self._exhausted_trunks.add((tx, tz))
                            self._trunk_base = None
                            if bb.writes_this_tick >= 1:
                                return "RUNNING"
                            continue
                        return "RUNNING"
                    if bb.writes_this_tick >= 1:
                        return "RUNNING"

                leaf_ray = self._try_clear_trunk_leaf_occluder(bb, (tx, base_y, tz), bottom_target, ray_only=True)
                if leaf_ray is not None:
                    return "UNKNOWN" if leaf_ray.status == "UNKNOWN" else "RUNNING"
                out = self._dig_reachable_log(bb, bottom_target)
                if out.status == "OK":
                    self._trunk_failures = 0
                    self.local_failures = 0
                    return "RUNNING"
                if out.status == "UNKNOWN":
                    return "UNKNOWN"
                if out.status == "PROGRESSED" or bb.writes_this_tick >= 1:
                    return "RUNNING"
                leaf_out = self._try_clear_trunk_leaf_occluder(bb, (tx, base_y, tz), bottom_target)
                if leaf_out is not None:
                    return "UNKNOWN" if leaf_out.status == "UNKNOWN" else "RUNNING"
                self._trunk_failures += 1
                if self._trunk_failures >= 2 or out.reason == "blacklisted_unreachable":
                    self._exhausted_trunks.add((tx, tz))
                    self._trunk_base = None
                    continue
                return "RUNNING"

            # Step 3: step to trunk base (tx + 0.5, float(base_y), tz + 0.5) tightly so Y+4 logs are in eye reach
            approach_pos = (tx + 0.5, float(base_y), tz + 0.5)
            close_enough = dist2_xz(bb.pos, approach_pos) <= 0.9 and abs(bb.pos[1] - base_y) <= 1.2
            if not self._trunk_step3_done and not close_enough and dist3(bb.pos, approach_pos) > 0.9:
                self._trunk_step3_attempts += 1
                nav = self._dig._nav.step_to(bb, approach_pos, tolerance=0.85, allow_scaffold=False)
                if nav.status == "UNKNOWN":
                    return "UNKNOWN"
                if nav.status == "PROGRESSED":
                    if nav.reason == "pillar_jump_launch" or bb.pos[1] > base_y + 1.5:
                        self._trunk_step3_done = True
                    return "RUNNING"
                if nav.status == "FAILED_LOCAL":
                    if bb.writes_this_tick >= 1:
                        if self._trunk_step3_attempts >= 2:
                            self._trunk_step3_done = True
                        return "RUNNING"
                    leaf_out = self._try_clear_trunk_leaf_occluder(bb, (tx, base_y, tz), (tx, base_y, tz))
                    if leaf_out is not None:
                        return "UNKNOWN" if leaf_out.status == "UNKNOWN" else "RUNNING"
                    if self._trunk_step3_attempts >= 2:
                        self._trunk_step3_done = True
                    else:
                        return "RUNNING"
                if nav.status == "OK":
                    self._trunk_step3_done = True
                    if bb.writes_this_tick >= 1:
                        return "RUNNING"
            else:
                self._trunk_step3_done = True

            # Step 4: look up & dig all reachable logs from bottom up within eye_dist <= 4.4
            reachable = self._collect_reachable_trunk_logs(bb, (tx, base_y, tz))
            if not reachable:
                self._exhausted_trunks.add((tx, tz))
                self._trunk_base = None
                continue

            target = reachable[0]
            leaf_ray = self._try_clear_trunk_leaf_occluder(bb, (tx, base_y, tz), target, ray_only=True)
            if leaf_ray is not None:
                return "UNKNOWN" if leaf_ray.status == "UNKNOWN" else "RUNNING"
            out = self._dig_reachable_log(bb, target)
            if out.status == "OK":
                self._trunk_failures = 0
                self.local_failures = 0
                return "RUNNING"
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            if out.status == "PROGRESSED" or bb.writes_this_tick >= 1:
                return "RUNNING"
            leaf_out = self._try_clear_trunk_leaf_occluder(bb, (tx, base_y, tz), target)
            if leaf_out is not None:
                return "UNKNOWN" if leaf_out.status == "UNKNOWN" else "RUNNING"
            self._trunk_failures += 1
            if self._trunk_failures >= 2 or out.reason == "blacklisted_unreachable":
                self._exhausted_trunks.add((tx, tz))
                self._trunk_base = None
                continue
            return "RUNNING"

        return None

    def _required_mining_tier(
        self,
        bb: Blackboard,
        item: str,
        qty: int,
        inv_pool: Dict[str, int],
        *,
        depth: int = 0,
        has_table_near: Optional[bool] = None,
    ) -> Optional[str]:
        """Return min pickaxe tier required transitively by `item`, or None if no mining is needed."""
        have = inv_pool.get(item, 0)
        if have >= qty:
            inv_pool[item] = have - qty
            return None
        if depth >= 6:
            return None
        need = qty - have
        if have > 0:
            inv_pool[item] = 0

        if item in PICKAXE_TIERS or item in OVERWORLD_LOG_TYPES:
            return None

        gather = self.catalogue.gathering.get(item)
        if gather is not None:
            if item in {"flint", "gravel"} and inv_pool.get("gravel", 0) >= 1:
                return None
            if gather.min_pickaxe:
                return gather.min_pickaxe
            if gather.preferred_y is not None and item not in {"flint", "gravel"}:
                return "wooden_pickaxe"
            return None

        if item in self.catalogue.smelting:
            if item == self.item and isinstance(self._active_child, SmeltItemTask) and self._active_child._furnace_has_active_batch:
                return None
            smelt = self.catalogue.smelting[item]
            tier = self._required_mining_tier(
                bb, smelt.input_item, need, inv_pool, depth=depth + 1, has_table_near=has_table_near,
            )
            if tier is not None:
                return tier
            if not any(inv_pool.get(f, 0) > 0 for f in FUEL_ITEMS):
                coal_tier = self._required_mining_tier(
                    bb, "coal", 1, inv_pool, depth=depth + 1, has_table_near=has_table_near,
                )
                if coal_tier is not None:
                    return coal_tier
            has_furnace = (
                inv_pool.get("furnace", 0) > 0
                or inv_pool.get("cobblestone", 0) + inv_pool.get("cobbled_deepslate", 0) >= 8
                or bool(self.ctx.gateway.scan_blocks(bb.dimension, ["furnace"], radius=16, limit=1))
            )
            if not has_furnace:
                return "wooden_pickaxe"
            return None

        if item in {"water_bucket", "lava_bucket"}:
            if inv_pool.get("bucket", 0) < 1:
                return self._required_mining_tier(
                    bb, "bucket", 1, inv_pool, depth=depth + 1, has_table_near=has_table_near,
                )
            return None

        rec = self.catalogue.get_best_recipe(item, inv_pool)
        if rec is None:
            return None
        batches = math.ceil(need / rec.output_count)
        tiers: List[str] = []
        for ing, per_b in rec.ingredients.items():
            sub_tier = self._required_mining_tier(
                bb, ing, per_b * batches, inv_pool, depth=depth + 1, has_table_near=has_table_near,
            )
            if sub_tier is not None:
                tiers.append(sub_tier)
        if rec.needs_table:
            if has_table_near is None:
                has_table_near = self._craft.find_nearby_table(bb) is not None
            if not has_table_near and inv_pool.get("crafting_table", 0) <= 0:
                tbl_tier = self._required_mining_tier(
                    bb, "crafting_table", 1, inv_pool, depth=depth + 1, has_table_near=has_table_near,
                )
                if tbl_tier is not None:
                    tiers.append(tbl_tier)
                else:
                    inv_pool["crafting_table"] = inv_pool.get("crafting_table", 0) + 1
        surplus = batches * rec.output_count - need
        if surplus > 0:
            inv_pool[item] = inv_pool.get(item, 0) + surplus
        if not tiers:
            return None
        return min(tiers, key=lambda t: PICKAXE_TIERS.index(t) if t in PICKAXE_TIERS else len(PICKAXE_TIERS))

    def _seed_greedy_vein(self, cell: Coord3) -> None:
        if self.item not in GREEDY_ORE_ITEMS:
            return
        self._greedy_vein_active = True
        self._greedy_vein_anchor = cell
        cx, cy, cz = cell
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    if dx == 0 and dy == 0 and dz == 0:
                        continue
                    self._greedy_vein_cells.add((cx + dx, cy + dy, cz + dz))
        self._greedy_vein_cells.discard(cell)

    def _clear_greedy_vein(self) -> None:
        self._greedy_vein_active = False
        self._greedy_vein_anchor = None
        self._greedy_vein_cells.clear()

    def _step_greedy_vein(self, bb: Blackboard) -> str:
        """Finish safely reachable adjacent ore blocks exposed around an already-dug ore block."""
        drop_out = self._dig.pickup_pending_drop(bb)
        if drop_out is not None:
            if drop_out.status == "UNKNOWN":
                return "UNKNOWN"
            if drop_out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick >= 1:
                return "RUNNING"

        gather = self.catalogue.gathering.get(self.item)
        max_vein_digs = 16 if self.item == "coal" else 12
        inv = bb.inventory_counts
        fx, fy, fz = block_coord(bb.pos)
        inv_dict = bb.inventory if isinstance(bb.inventory, dict) else {}
        bag_blocked = (
            "empty_slots" in inv_dict
            and int(inv_dict.get("empty_slots") or 0) == 0
            and int(inv.get(self.item, 0)) % 64 == 0
        )
        hostile_near = any(
            isinstance(ent, dict)
            and (str(ent.get("name") or "") in HOSTILE_MOBS or str(ent.get("type") or "") == "hostile")
            and isinstance(ent.get("pos"), (list, tuple))
            and len(ent["pos"]) == 3
            and abs(float(ent["pos"][1]) - fy) <= 5.0
            and dist3(bb.pos, ent["pos"]) <= 14.0
            for ent in bb.entities
        )
        if (
            gather is None
            or self.item not in GREEDY_ORE_ITEMS
            or self._greedy_vein_anchor is None
            or self._greedy_vein_dug >= max_vein_digs
            or bb.health < 12.0
            or hostile_near
            or (gather.min_pickaxe and not _has_pickaxe_tier(inv, gather.min_pickaxe))
            or bag_blocked
            or dist3(bb.pos, self._greedy_vein_anchor) > 7.0
        ):
            self._clear_greedy_vein()
            return "COMPLETED"

        under_feet = (fx, fy - 1, fz)
        protected = set(bb.get("protected_cells") or ()) | {under_feet}
        block_set = set(gather.block_types)
        cands = [
            c for c in self._greedy_vein_cells
            if c not in protected
            and (fy - 1) <= c[1] <= (fy + 3)
            and dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)) <= 5.5
            and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "dig")
        ]
        if not cands:
            self._clear_greedy_vein()
            return "COMPLETED"

        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, cands, max_age=0.5)
        ores: List[Coord3] = []
        for c in cands:
            ent = fetched.get(c)
            if ent is not None and ent.name in block_set:
                ores.append(c)
            else:
                self._greedy_vein_cells.discard(c)
        if not ores:
            self._clear_greedy_vein()
            return "COMPLETED"

        ores.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)))
        underground = bb.dimension == "overworld" and bb.pos[1] < 54.0
        for c in ores:
            safe = _underground_block_safe_from_cave(self.ctx, bb, c) if underground else _surface_ore_safe_from_cave(self.ctx, bb, c)
            if not safe:
                self._greedy_vein_cells.discard(c)
                continue
            out = self._dig.dig_block(bb, c, collect=True)
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            if out.status == "OK":
                self._greedy_vein_dug += 1
                self._greedy_vein_cells.discard(c)
                self._seed_greedy_vein(c)
                return "RUNNING"
            if out.status == "PROGRESSED":
                return "RUNNING"
            self._greedy_vein_cells.discard(c)
            if bb.writes_this_tick >= 1:
                return "RUNNING"

        self._clear_greedy_vein()
        return "COMPLETED"

    def on_tick(self, bb: Blackboard) -> str:
        if self._depth > 10:
            bb.last_failure_reason = f"recursion_depth_exceeded:{self.item}"
            return "NEEDS_AI"

        have = bb.inventory_counts.get(self.item, 0)
        if have >= self.count:
            if (
                self._active_child is not None
                and getattr(self._active_child, "_greedy_vein_active", False)
            ):
                if not self._active_child.is_finished(bb):
                    return self.run_child(bb, self._active_child)
                self._clear_child(bb)
            if self._greedy_vein_active:
                greedy_res = self._step_greedy_vein(bb)
                if greedy_res != "COMPLETED":
                    return greedy_res
            if self._should_pickup_placed_table(bb):
                p = self._placed_table_pos or _get_owned_station_pos(bb, self.ctx.gateway.db, "crafting_table")
                if p is not None:
                    self._placed_table_pos = p
                    return self._pickup_table_at(bb, p, return_on_ok="COMPLETED")
            return "COMPLETED"
        missing = self.count - have

        if self.item == "obsidian" and self._active_child is not None:
            from v2.tasks.mining import MineResourceTask

            if isinstance(self._active_child, MineResourceTask) and self._active_child.item == "diamond":
                obs_near = self.ctx.gateway.scan_blocks(bb.dimension, ["obsidian"], radius=12, limit=2)
                lava_near = self.ctx.gateway.scan_blocks(
                    bb.dimension, ["lava"], radius=20, limit=2, properties={"level": 0}
                )
                if obs_near or lava_near:
                    self._clear_child(bb)

        child_res = handle_active_tool_or_surface_child(self, bb)
        if child_res is not None:
            return child_res

        pickup = self._dig.approach_requested_drop(bb, self.item)
        if pickup is None and self.item == "flint" and not bb.inventory_counts.get("gravel"):
            pickup = self._dig.approach_requested_drop(bb, "gravel")
        if pickup is not None:
            if pickup.status == "UNKNOWN":
                return "UNKNOWN"
            if pickup.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                return "RUNNING"

        if (
            (self.item in PICKAXE_TIERS or (self.item in OVERWORLD_LOG_TYPES and self.count >= 4))
            and needs_food_to_regenerate(bb.health, bb.food)
            and (bb.health <= 8 or bb.pos[1] >= 58)
            and bb.dimension == "overworld" and int(bb.status.get("time_of_day", 1000)) % 24000 < 12000
            and not any(have > 0 and name in FOOD_ITEMS for name, have in bb.inventory_counts.items())
            and time.monotonic() >= bb.get("tool_rebuild_hunt_after", 0.0)
            and (isinstance(self._active_child, HuntFoodTask) or nearby_food_animals(bb))
        ):
            hunt = self.run_child(bb, HuntFoodTask(self.ctx, min_food_items=1, max_steps=8))
            if hunt in {"RUNNING", "UNKNOWN"}:
                return hunt
            self._clear_child(bb)
            bb.set("tool_rebuild_hunt_after", time.monotonic() + 60, writer="acquire")
            if bb.writes_this_tick:
                return "RUNNING"

        parent_acquire = any(t.startswith("acquire:") for t in getattr(bb, "_active_task_stack", ())[:-1])
        if (
            not self._reentry_checked
            and not parent_acquire
            and self._active_child is None
            and self._placed_table_pos is None
            and not self._table_pickup_attempted
            and bb.inventory_counts.get("crafting_table", 0) == 0
        ):
            owned_table = _get_owned_station_pos(bb, self.ctx.gateway.db, "crafting_table")
            if (
                owned_table is not None
                and dist3(bb.pos, (owned_table[0] + 0.5, owned_table[1] + 0.5, owned_table[2] + 0.5)) <= _PORTABLE_STATION_PICKUP_RANGE
                and not self._craft.avoid_buried_table(bb, owned_table)
            ):
                rec_reentry = self.catalogue.get_best_recipe(self.item, bb.inventory_counts)
                ready_for_table_craft = False
                if (
                    rec_reentry is not None
                    and rec_reentry.needs_table
                    and self.item not in self.catalogue.gathering
                    and self.item not in self.catalogue.smelting
                ):
                    batches_re = math.ceil(missing / rec_reentry.output_count)
                    ready_for_table_craft = all(
                        bb.inventory_counts.get(ing, 0) >= per_b * batches_re
                        for ing, per_b in rec_reentry.ingredients.items()
                    )
                if ready_for_table_craft:
                    self._placed_table_pos = owned_table
                    self._reentry_checked = True
                else:
                    return self._pickup_table_at(bb, owned_table, return_on_ok="RUNNING")
        self._reentry_checked = True

        # 0) Underground tool/wood safety guard (fy < 54 or still beneath a hillside ceiling):
        #    craft replacement pick in place or mount/keep ReturnToSurfaceTask without re-descending.
        fy = block_coord(bb.pos)[1]
        if (
            bb.dimension == "overworld"
            and self.item not in PICKAXE_TIERS
            and self.item not in OVERWORLD_LOG_TYPES
            and "return_to_surface" not in getattr(bb, "_active_task_stack", ())
        ):
            min_tier = self._required_mining_tier(bb, self.item, self.count, dict(bb.inventory_counts))
            if min_tier is not None:
                guard_res = check_underground_tool_and_wood_guard(self, self.ctx, self.catalogue, bb, fy, min_tier)
                if guard_res is not None:
                    return guard_res

        # 1) Special fluid buckets
        if self.item == "water_bucket":
            return self._acquire_liquid_bucket(bb, "water")
        if self.item == "lava_bucket":
            return self._acquire_liquid_bucket(bb, "lava")

        # 2) Smeltable items (iron_ingot, gold_ingot, glass, cooked food, ...)
        if self.item in self.catalogue.smelting:
            return self.run_child(bb, SmeltItemTask(self.ctx, self.catalogue, self.item, self.count))

        # 3) Direct world gathering (logs, stone->cobblestone, coal, raw_iron, gravel->flint, ...)
        gather = self.catalogue.gathering.get(self.item)
        if gather is not None:
            if gather.min_pickaxe and not _has_pickaxe_tier(bb.inventory_counts, gather.min_pickaxe):
                # Budget for the first iron pick and workbench while trees are still at hand.
                inv = bb.inventory_counts
                if (
                    self.item == "diamond" and (self._surface_wood_steps < 16 or wood_equivalents(inv) > self._surface_wood_highwater)
                    and bb.dimension == "overworld" and bb.pos[1] >= 58 and bb.health >= 10
                    and int(bb.status.get("time_of_day", 1000)) % 24000 < 12000
                    and inv.get("stone_pickaxe", 0) and inv.get("raw_iron", 0) + inv.get("iron_ingot", 0) < 3
                ):
                    shortfall = 40 - wood_equivalents(inv)
                    if shortfall > 0 and not is_underground(bb, self.ctx.gateway, min_surface_y=int(bb.pos[1]) + 1):
                        child = self._active_child
                        if not isinstance(child, AcquireItemTask) or child.item not in OVERWORLD_LOG_TYPES:
                            log, nearby = nearest_overworld_log(self.ctx, bb, max_dy=6)
                            child = AcquireItemTask(self.ctx, self.catalogue, log, inv.get(log, 0) + (shortfall + 3) // 4) if nearby else None
                        if child is not None:
                            wood = wood_equivalents(inv)
                            if wood > self._surface_wood_highwater:
                                self._surface_wood_highwater = wood
                                self._surface_wood_steps = 0
                            self._surface_wood_steps += 1
                            result = self.run_child(bb, child)
                            if result in {"UNKNOWN", "RUNNING"}:
                                return result
                            self._surface_wood_steps = 16
                            if bb.writes_this_tick:
                                return "RUNNING"
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, gather.min_pickaxe, 1, _depth=self._depth + 1))
            # Pure surface gathers (logs, sand, dirt) check local mineshaft wood first, else return via shaft mouth!
            if gather.preferred_y is None and self.item not in {"flint", "gravel"}:
                surface_y = 58
                if self.item in OVERWORLD_LOG_TYPES:
                    entry = load_anchor_landmark(self.ctx.gateway.db, bb, "last_surface_anchor", "surface_entry", writer="surface")
                    if entry is not None and dist2_xz(bb.pos, entry) <= 32:
                        surface_y = max(surface_y, entry[1])
                if is_underground(bb, self.ctx.gateway, min_surface_y=surface_y):
                    if self.item == "obsidian":
                        out = self._dig.dig_nearest_of_types(
                            bb, gather.block_types, radius=8, collect=True, max_dy=2,
                            candidate_filter=lambda cell: _ore_neighbors_safe(self.ctx, bb, cell),
                        )
                        if out.status == "UNKNOWN":
                            return "UNKNOWN"
                        if out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                            return "RUNNING"
                        cast_res = self._try_cast_obsidian_from_lava(bb)
                        if cast_res is not None:
                            return cast_res
                    if self.item in OVERWORLD_LOG_TYPES:
                        near_log = self._dig.dig_nearest_of_types(bb, OVERWORLD_LOG_TYPES, radius=12, collect=True, max_dy=3.0)
                        if near_log.status in {"OK", "PROGRESSED"}:
                            return "RUNNING"
                        if near_log.status == "UNKNOWN":
                            return "UNKNOWN"
                    if "return_to_surface" in getattr(bb, "_active_task_stack", ()) or bb.get("forbid_surface_return"):
                        bb.last_failure_reason = f"underground_surface_gather:{self.item}"
                        return "NEEDS_AI"
                    return self.run_child(
                        bb,
                        ReturnToSurfaceTask(self.ctx, target_y=max(62, surface_y), catalogue=self.catalogue),
                    )
            if self.item in OVERWORLD_LOG_TYPES:
                trunk_status = self._harvest_surface_logs(bb, gather)
                if trunk_status is not None:
                    return trunk_status
            # Prioritize carried gravel place->dig loop for flint before hunting distant natural gravel!
            if self.item == "flint" and bb.inventory_counts.get("gravel", 0) >= 1:
                near_out = self._dig.dig_nearest_of_types(bb, ("gravel",), radius=5, collect=True, max_dy=2.0)
                if near_out.status in {"OK", "PROGRESSED"}:
                    self.local_failures = 0
                    return "RUNNING"
                if near_out.reason == "no_exposed_block_found":
                    place_out = self._replant_gravel(bb)
                    if place_out.status in {"OK", "PROGRESSED"}:
                        return "RUNNING"
            mining_gravel = self.item in {"flint", "gravel"} and bb.dimension == "overworld" and bb.pos[1] < 54
            if mining_gravel and not bb.inventory_counts.get("gravel") and _has_pickaxe_tier(bb.inventory_counts, "stone_pickaxe"):
                from v2.tasks.mining import MineResourceTask

                miner = self._active_child
                if not isinstance(miner, MineResourceTask) or miner.item != "gravel":
                    miner = MineResourceTask(self.ctx, self.catalogue, "gravel", 1, target_y=block_coord(bb.pos)[1])
                if miner.has_local_gravel(bb):
                    return self.run_child(bb, miner)
            underground_ore = gather.preferred_y is not None and self.item != "obsidian" and bb.pos[1] < 54.0
            if underground_ore and self._active_child is not None:
                from v2.tasks.mining import MineResourceTask

                if isinstance(self._active_child, MineResourceTask) and self._active_child.vein_behind_wall(bb):
                    return self.run_child(bb, self._active_child)
            surface_ore = (
                gather.preferred_y is not None
                and self.item not in {"obsidian", "cobblestone", "cobbled_deepslate"}
                and bb.pos[1] >= 54.0
            )
            if underground_ore or mining_gravel:
                gather_radius = 6
                max_dy: Optional[float] = 2.0
            elif surface_ore:
                gather_radius = 8
                max_dy = 2.0
            elif self.item in {"cobblestone", "cobbled_deepslate"} and bb.pos[1] >= 54.0:
                gather_radius = 12
                max_dy = 2.0
            else:
                gather_radius = 32
                max_dy = 4.0 if (gather.preferred_y is not None or self.item in OVERWORLD_LOG_TYPES) else None
            ore_filter = None
            if surface_ore or (self.item in {"cobblestone", "cobbled_deepslate"} and bb.pos[1] >= 54.0):
                def ore_filter(c: Coord3) -> bool:
                    return _surface_ore_safe_from_cave(self.ctx, bb, c)
            elif mining_gravel or underground_ore:
                def ore_filter(c: Coord3) -> bool:
                    return _underground_block_safe_from_cave(self.ctx, bb, c)
            elif gather.preferred_y is not None and self.item != "obsidian":
                def ore_filter(c: Coord3) -> bool:
                    return _ore_neighbors_safe(self.ctx, bb, c)
            out = self._dig.dig_nearest_of_types(
                bb, gather.block_types, radius=gather_radius, collect=True, max_dy=max_dy, candidate_filter=ore_filter
            )
            if out.status in {"OK", "PROGRESSED"}:
                if out.status == "OK" and self.item in GREEDY_ORE_ITEMS and self._dig.last_dug_cell is not None:
                    self._seed_greedy_vein(self._dig.last_dug_cell)
                self.local_failures = 0
                return "RUNNING"
            # If the nearest exposed block was an unreachable pocket, it has now been blacklisted -> retry up to 2x,
            # then fall through to MineResourceTask for underground-minable items!
            if out.status == "FAILED_LOCAL" and out.reason in {
                "no_3d_path",
                "path_not_found",
                "out_of_reach",
                "blacklisted_unreachable",
                "stalled_no_displacement",
                "timeout",
            }:
                self.local_failures += 1
                if self.local_failures < 2:
                    return "RUNNING"
                if gather.preferred_y is not None:
                    from v2.tasks.mining import MineResourceTask
                    return self.run_child(bb, MineResourceTask(self.ctx, self.catalogue, self.item, self.count))
                return "RUNNING"
            # Non-oak biome rescue: if looking for oak_log (or any *_log) and none exposed nearby,
            # harvest ANY nearby overworld log species so parent recipe re-scores to that wood species on next tick!
            if out.reason == "no_exposed_block_found" and self.item in OVERWORLD_LOG_TYPES:
                any_wood = self._dig.dig_nearest_of_types(bb, OVERWORLD_LOG_TYPES, radius=32, collect=True)
                if any_wood.status in {"OK", "PROGRESSED"}:
                    return "RUNNING"
                explore_types = list(OVERWORLD_LOG_TYPES)
            else:
                explore_types = list(gather.block_types)

            if out.reason == "no_exposed_block_found":
                if self.item == "obsidian":
                    cast_res = self._try_cast_obsidian_from_lava(bb)
                    if cast_res is not None:
                        return cast_res
                    if bb.dimension == "overworld" and _has_pickaxe_tier(bb.inventory_counts, "diamond_pickaxe"):
                        from v2.tasks.mining import MineResourceTask

                        target_diamonds = bb.inventory_counts.get("diamond", 0) + 2
                        return self.run_child(
                            bb,
                            MineResourceTask(self.ctx, self.catalogue, "diamond", target_diamonds, target_y=-53),
                        )
                # Inventory gravel -> place and re-dig in place to farm flint before wandering surface
                if self.item == "flint" and bb.inventory_counts.get("gravel", 0) >= 1:
                    place_out = self._replant_gravel(bb)
                    if place_out.status in {"OK", "PROGRESSED"}:
                        return "RUNNING"
                # For underground stone/ores, dig a safe staircase down instead of wandering grassy plains!
                if gather.preferred_y is not None:
                    from v2.tasks.mining import MineResourceTask
                    return self.run_child(bb, MineResourceTask(self.ctx, self.catalogue, self.item, self.count))
                return self.run_child(
                    bb,
                    ExploreUntilTask(
                        self.ctx,
                        lambda _bb, gw, _types=explore_types: bool(gw.scan_blocks(_bb.dimension, _types, radius=24, limit=4)),
                        name=f"find_{self.item}",
                    ),
                )
            bb.last_failure_reason = f"gather_{self.item}:{out.reason}"
            return out.status

        if self.item == "white_wool" and bb.inventory_counts.get("string", 0) < 4 * missing:
            failed = bb.get("failed_combat_entities") or {}
            now = time.time()
            sheep_visible = any(ent.get("name") == "sheep" and isinstance(ent.get("pos"), list)
                               and len(ent["pos"]) == 3 and abs(ent["pos"][1] - bb.pos[1]) <= 8
                               and failed.get(ent.get("id"), 0) <= now for ent in bb.entities)
            surface = bb.dimension == "overworld" and bb.pos[1] >= 58
            daylight = int(bb.status.get("time_of_day", 1000)) % 24000 < 12000
            miss = bb.get("sheep_search_miss")
            recent_miss = (miss and miss[0] == bb.dimension and dist3(bb.pos, miss[1]) <= 32
                           and time.monotonic() - miss[2] < 180)
            armed = any(count and item.endswith(("_sword", "_axe")) for item, count in bb.inventory_counts.items())
            if surface and not daylight and not armed:
                bb.last_failure_reason = "wool:unarmed_at_night"
                return "NEEDS_AI"
            if sheep_visible or (surface and daylight and not recent_miss):
                from v2.tasks.mob_gather import GatherMobDropTask

                search = GatherMobDropTask(self.ctx, self.item, self.count, ("sheep",), max_steps=12)
                result = self.run_child(bb, search)
                if result == "NEEDS_AI" and not sheep_visible:
                    bb.set("sheep_search_miss", (bb.dimension, bb.pos, time.monotonic()), writer=self.name)
                    self._clear_child(bb)
                    return "RUNNING"
                return result

        # 4) Craftable items (886-item TaskCatalogue!)
        rec = self.catalogue.get_best_recipe(self.item, bb.inventory_counts)
        if rec is None:
            # 5) Mob-drop gather fallback (white_wool, string, bone, feather, leather, glow_ink_sac...)
            mobs = self.catalogue.mob_drops.get(self.item)
            if mobs:
                from v2.tasks.mob_gather import GatherMobDropTask

                return self.run_child(bb, GatherMobDropTask(self.ctx, self.item, self.count, mobs, catalogue=self.catalogue))
            bb.last_failure_reason = f"unknown_production_route:{self.item}"
            return "NEEDS_AI"

        batches = math.ceil(missing / rec.output_count)

        # Gather all missing recipe ingredients BEFORE placing/checking crafting_table within 16m,
        # otherwise walking >16m to mine ore flips table-proximity and causes A<->B ping-pong.
        for ing, per_batch in rec.ingredients.items():
            req = per_batch * batches
            if (ing == "crafting_table" and rec.needs_table and bb.inventory_counts.get(ing, 0) <= req
                    and self._craft.find_nearby_table(bb) is None):
                # Placing the only table for a subrecipe would consume an ingredient
                # reserved for the parent and force the parent to dismantle it.
                req += 1
            if bb.inventory_counts.get(ing, 0) < req:
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, ing, req, _depth=self._depth + 1))

        # Ensure 3x3 crafting table exists within 16m or in inventory (NEVER duplicates existing table!)
        if rec.needs_table:
            if self._craft.find_nearby_table(bb) is None:
                if bb.inventory_counts.get("crafting_table", 0) < 1:
                    return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "crafting_table", 1, _depth=self._depth + 1))
                out = self._place.place_near_player(bb, "crafting_table")
                if out.status == "OK":
                    raw_pos = out.details.get("pos") if isinstance(out.details, dict) else None
                    if isinstance(raw_pos, (list, tuple)) and len(raw_pos) == 3:
                        placed_tbl: Optional[Coord3] = (int(raw_pos[0]), int(raw_pos[1]), int(raw_pos[2]))
                    else:
                        placed_tbl = self._craft.find_nearby_table(bb)
                    self._placed_table_pos = placed_tbl
                    if placed_tbl is not None:
                        _save_owned_station(bb, self.ctx.gateway.db, "crafting_table", bb.dimension, placed_tbl, writer="acquire")
                return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status

        # All prerequisites met -> execute ONE craft action
        out = self._craft.craft(bb, self.item, missing, needs_table=rec.needs_table)
        if out.status in {"OK", "PROGRESSED"}:
            return "RUNNING"
        bb.last_failure_reason = f"craft_{self.item}:{out.reason}"
        return out.status
