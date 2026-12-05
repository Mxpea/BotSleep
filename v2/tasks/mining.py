"""L3b MineResourceTask: cave-first ore harvesting + safe 3-high staircase descent to Y=16 / Y=-54 + 2-high tunneling."""

from __future__ import annotations

from collections import deque
import time
from typing import Sequence, Any, Dict, List, Optional, Set, Tuple

from v2.bt.blackboard import Blackboard
from v2.bt.portable_stations import get_owned_station_pos
from v2.domain import (
    AIR_BLOCKS,
    Coord3,
    FOOD_ITEMS,
    GRAVITY_BLOCKS,
    GREEDY_ORE_ITEMS,
    needs_food_to_regenerate,
    HAZARD_BLOCKS,
    HOSTILE_MOBS,
    LEAF_BLOCKS,
    LIQUID_BLOCKS,
    NON_SOLID_BLOCKS,
    PASS_THROUGH_BLOCKS,
    PICKAXE_TIERS,
    PLANK_ITEMS,
    SCAFFOLD_BLOCKS,
    STABLE_ROCK_BLOCKS,
    WATER_BLOCKS,
    block_coord,
    dist2_xz,
    dist3,
    has_in_place_wood_for_pickaxe,
    is_corpse_recovery_exempt,
    pick_best_item,
)
from v2.gateway.world_proxy import ray_cells
from v2.primitives.base import PrimitiveContext
from v2.primitives.craft import CraftPrimitive
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.fluid import FluidPrimitive
from v2.primitives.navigate import NavigatePrimitive
from v2.primitives.place_build import PlaceBuildPrimitive
from v2.tasks.acquire import AcquireItemTask, _has_pickaxe_tier, convertible_planks, nearest_overworld_log, wood_equivalents
from v2.tasks import tunnel_heading
from v2.tasks.base import Task
from v2.tasks.catalogue import OVERWORLD_LOG_TYPES, TaskCatalogue
from v2.tasks.food import HuntFoodTask, nearby_food_animals
from v2.tasks.surface import (
    ReturnToSurfaceTask,
    check_underground_tool_and_wood_guard,
    handle_active_tool_or_surface_child,
    has_explicit_pickaxe_durability,
    is_non_underground_overhead,
    is_underground,
    load_anchor_landmark,
    nearby_surface_height,
    pickaxe_effective_durability,
    save_anchor_landmark,
    underground_return_durability_margin,
)


_DEEP_OPPORTUNISTIC_ITEMS = frozenset({
    "raw_iron", "raw_gold", "diamond", "redstone", "lapis_lazuli", "raw_copper",
})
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

MIN_DESCENT_LOGS = 16
MIN_DESCENT_WOOD_EQ = MIN_DESCENT_LOGS * 4
RECOMMENDED_DEEP_LOGS = 32
RECOMMENDED_DEEP_WOOD_EQ = RECOMMENDED_DEEP_LOGS * 4


def _qualifying_pickaxes(min_tier: Optional[str]) -> Tuple[str, ...]:
    if min_tier and min_tier in PICKAXE_TIERS:
        return PICKAXE_TIERS[: PICKAXE_TIERS.index(min_tier) + 1]
    return PICKAXE_TIERS


def _pickaxe_effective_durability(bb: Blackboard, min_tier: Optional[str] = None) -> int:
    """Sum remaining durability across qualifying pickaxes from bb.inventory['items'] & 'held'."""
    return pickaxe_effective_durability(bb, min_tier)


def _has_explicit_pickaxe_durability(bb: Blackboard, min_tier: Optional[str] = None) -> bool:
    """Return True when inventory/held includes explicit durability metadata for a qualifying pickaxe."""
    return has_explicit_pickaxe_durability(bb, min_tier)


def _underground_return_durability_margin(
    bb: Blackboard,
    gateway: Any,
    fy: int,
    min_tier: str,
    *,
    target_y: Optional[int] = None,
) -> int:
    """Compute depth-scaled pickaxe durability margin needed to climb safely back to the surface."""
    return underground_return_durability_margin(bb, gateway, fy, min_tier, target_y=target_y)


def deep_mining_ready(bb: Blackboard) -> bool:
    """Return True when the player holds a safe deep-Y (-53) mining and survival kit."""
    inv = bb.inventory_counts
    if not _has_pickaxe_tier(inv, "iron_pickaxe"):
        return False
    if inv.get("water_bucket", 0) < 1:
        return False
    if (inv.get("cobblestone", 0) + inv.get("cobbled_deepslate", 0)) < 16:
        return False
    edible_food = sum(int(inv.get(name, 0)) for name in FOOD_ITEMS if name != "rotten_flesh")
    if edible_food < 4:
        return False
    return bb.health >= 14.0


class MineResourceTask(Task):
    """Conservative enclosed mining: safe staircase descent to Y=16 / Y=-54, 1x2 tunneling, cave avoidance, protected return treads."""

    CLOSE_ORE_RADIUS = 5
    CLOSE_ORE_MAX_DY = 2.0
    GRAVEL_SURVEY_RADIUS = 32
    OPPORTUNISTIC_ORE_RADIUS = 5
    TORCH_INTERVAL_STEPS = 6
    PROTECTED_TRAIL_MAX = 64
    VISITED_AIR_MAX = 128
    ASCENT_SPINE_MAX = 512
    MAX_SAVED_SHAFTS = 3
    TRAIL_CHECKPOINT_INTERVAL = 8
    LAVA_SCAN_INTERVAL = 16
    CAVE_BFS_MAX_CELLS = 24
    CAVE_SMALL_ALLOW_MAX = 15
    MAX_GRAVITY_CLEARS = 20

    DIRECTED_APPROACH = False

    def __init__(
        self,
        ctx: PrimitiveContext,
        catalogue: TaskCatalogue,
        item: str,
        count: int,
        *,
        target_y: Optional[int] = None,
    ) -> None:
        super().__init__(f"mine:{item}x{count}")
        self.ctx = ctx
        self.catalogue = catalogue
        self.item = item
        self.count = max(1, int(count))
        gather = catalogue.gathering.get(item)
        if target_y is not None:
            self.target_y = target_y
        elif gather and gather.preferred_y is not None:
            self.target_y = -53 if gather.preferred_y <= -54 else gather.preferred_y
        else:
            self.target_y = 16
        self._dig = DigCollectPrimitive(ctx, guard_mine_roof=True)
        self._fluid = FluidPrimitive(ctx)
        self._nav = NavigatePrimitive(ctx)
        self._place = PlaceBuildPrimitive(ctx)
        self._craft = CraftPrimitive(ctx)
        self._last_ore_survey: Optional[Tuple[str, Coord3]] = None
        self._survey_ore: Optional[Coord3] = None
        self._detour: deque[Coord3] = deque()
        self._blocked_approaches: Set[Coord3] = set()
        self._next_food_check = 0.0
        self._dir_idx: int = 0
        self._dirs = ((1, 0), (0, 1), (-1, 0), (0, -1))
        self._tried_mine_shaft: bool = False
        self._entry_reached: bool = False
        self._mine_shaft_stalls: int = 0
        self._mine_shaft_last_pos: Optional[Tuple[float, float, float]] = None
        self._shaft_candidate_idx: int = 0
        self._avoided_primary_shaft: bool = False
        self._surface_anchor_saved: bool = False
        self._protected_treads: Set[Coord3] = set()
        self._protected_tread_order: deque[Coord3] = deque()
        self._visited_air: Set[Coord3] = set()
        self._visited_air_order: deque[Coord3] = deque()
        self._ascent_spine: List[Coord3] = []
        self._ascent_spine_set: Set[Coord3] = set()
        self._cached_surface_entry: Optional[Coord3] = None
        self._last_pos_cell: Optional[Coord3] = None
        self._last_step_cell: Optional[Coord3] = None
        self._steps_since_torch: int = 0
        self._steps_since_lava_scan: int = 0
        self._trail_loaded_dim: Optional[str] = None
        self._trail_dirty_steps: int = 0
        self._sealed_breaches: Set[Coord3] = set()
        self._gravity_clear_cell: Optional[Coord3] = None
        self._gravity_clear_next_cell: Optional[Coord3] = None
        self._gravity_clear_top_y: Optional[int] = None
        self._gravity_clear_count: int = 0
        self._gravity_wait_ticks: int = 0
        self._pending_roof_check: Optional[Coord3] = None
        self._last_low_wood_warn_tick: int = -100
        self._descent_site_verified: bool = False
        self._descent_site_target: Optional[Coord3] = None
        self._descent_site_attempts: int = 0
        self._bypass_climb_steps: int = 0
        self._steps_since_water_bucket_scan: int = 6
        self._primary_dir_idx: Optional[int] = None
        self._ore_excursion_origin: Optional[Coord3] = None
        self._ore_return_steps: int = 0
        self._greedy_vein_active: bool = False
        self._greedy_vein_anchor: Optional[Coord3] = None
        self._greedy_vein_cells: Set[Coord3] = set()
        self._greedy_vein_dug: int = 0
        self._descended_visited_treads: Set[Coord3] = set()

    def is_finished(self, bb: Blackboard) -> bool:
        return bb.inventory_counts.get(self.item, 0) >= self.count and not self._greedy_vein_active

    def stop(self, bb: Blackboard) -> None:
        self._dig.clear_cache()
        self._last_ore_survey = None
        self._survey_ore = None
        self._detour.clear()
        self._blocked_approaches.clear()
        self._tried_mine_shaft = False
        self._entry_reached = False
        self._mine_shaft_stalls = 0
        self._mine_shaft_last_pos = None
        self._shaft_candidate_idx = 0
        self._avoided_primary_shaft = False
        self._surface_anchor_saved = False
        self._last_pos_cell = None
        self._last_step_cell = None
        self._steps_since_torch = 0
        self._steps_since_lava_scan = 0
        self._trail_dirty_steps = 0
        self._sealed_breaches.clear()
        self._reset_gravity_state()
        self._pending_roof_check = None
        self._last_low_wood_warn_tick = -100
        self._descent_site_verified = False
        self._descent_site_target = None
        self._descent_site_attempts = 0
        self._bypass_climb_steps = 0
        self._steps_since_water_bucket_scan = 6
        self._primary_dir_idx = None
        self._ore_excursion_origin = None
        self._ore_return_steps = 0
        self._greedy_vein_active = False
        self._greedy_vein_anchor = None
        self._greedy_vein_cells.clear()
        self._greedy_vein_dug = 0
        self._descended_visited_treads.clear()
        super().stop(bb)

    PROTECTED_STATIONS = frozenset({
        "crafting_table", "furnace", "chest", "blast_furnace", "smoker",
        "obsidian", "nether_portal",
    })

    @staticmethod
    def _track_bounded(seen: Set[Coord3], order: deque[Coord3], cell: Coord3, limit: int) -> None:
        if cell in seen:
            return
        seen.add(cell)
        order.append(cell)
        while len(order) > limit:
            seen.discard(order.popleft())

    def _track_ascent_spine_cell(self, cell: Coord3) -> None:
        """Keep a persistent bounded return staircase spine (<=512), evicting deep low-Y branches first."""
        if cell in self._ascent_spine_set:
            return
        self._ascent_spine_set.add(cell)
        self._ascent_spine.append(cell)
        if len(self._ascent_spine) <= self.ASCENT_SPINE_MAX:
            return
        y_counts: Dict[int, int] = {}
        for c in self._ascent_spine:
            y_counts[c[1]] = y_counts.get(c[1], 0) + 1
        has_surplus_y = any(cnt > 2 for cnt in y_counts.values())
        anchor = self._cached_surface_entry
        best_idx = 0
        best_key: Optional[Tuple[int, float, int]] = None
        for idx, c in enumerate(self._ascent_spine):
            if has_surplus_y and y_counts[c[1]] <= 2:
                continue
            a_dist = dist3(c, anchor) if anchor is not None else float(idx)
            key = (c[1], -a_dist, -idx)
            if best_key is None or key < best_key:
                best_key = key
                best_idx = idx
        evicted = self._ascent_spine.pop(best_idx)
        self._ascent_spine_set.discard(evicted)

    def _hydrate_trail_dict(self, dim_data: Any) -> None:
        if not isinstance(dim_data, dict):
            return
        for raw in (dim_data.get("protected_treads") or [])[-self.PROTECTED_TRAIL_MAX:]:
            if isinstance(raw, (list, tuple)) and len(raw) == 3:
                self._track_bounded(
                    self._protected_treads,
                    self._protected_tread_order,
                    (int(raw[0]), int(raw[1]), int(raw[2])),
                    self.PROTECTED_TRAIL_MAX,
                )
        for raw in (dim_data.get("visited_air") or [])[-self.VISITED_AIR_MAX:]:
            if isinstance(raw, (list, tuple)) and len(raw) == 3:
                self._track_bounded(
                    self._visited_air,
                    self._visited_air_order,
                    (int(raw[0]), int(raw[1]), int(raw[2])),
                    self.VISITED_AIR_MAX,
                )
        for raw in (dim_data.get("ascent_spine") or [])[-self.ASCENT_SPINE_MAX:]:
            if isinstance(raw, (list, tuple)) and len(raw) == 3:
                self._track_ascent_spine_cell((int(raw[0]), int(raw[1]), int(raw[2])))

    def _ensure_trail_loaded(self, bb: Blackboard) -> None:
        if self._trail_loaded_dim == bb.dimension:
            return
        if self._trail_loaded_dim is not None and self._trail_loaded_dim != bb.dimension:
            self._primary_dir_idx = None
            self._protected_treads.clear()
            self._protected_tread_order.clear()
            self._visited_air.clear()
            self._visited_air_order.clear()
            self._ascent_spine.clear()
            self._ascent_spine_set.clear()
        self._cached_surface_entry = load_anchor_landmark(
            self.ctx.gateway.db, bb, "last_surface_anchor", "surface_entry", writer=self.name
        )
        raw = bb.get("mine_trail_state")
        bb_state = raw if isinstance(raw, dict) else {}
        if bb.dimension not in bb_state and self.ctx.gateway.db is not None:
            saved = self.ctx.gateway.db.load_checkpoint("mine_trail")
            if isinstance(saved, dict):
                bb_state = {**saved, **bb_state}
                bb.set("mine_trail_state", bb_state, writer=self.name)
        dim_data = bb_state.get(bb.dimension)
        if isinstance(dim_data, dict):
            self._hydrate_trail_dict(dim_data)
        raw_spine = bb.get("mine_ascent_spine")
        if isinstance(raw_spine, list) and not self._ascent_spine:
            self._hydrate_trail_dict({"ascent_spine": raw_spine})
        self._trail_loaded_dim = bb.dimension

    def _sync_trail_to_bb_and_db(self, bb: Blackboard) -> None:
        raw_state = bb.get("mine_trail_state")
        bb_state: Dict[str, Any] = dict(raw_state) if isinstance(raw_state, dict) else {}
        spine_payload = [list(c) for c in self._ascent_spine]
        bb_state[bb.dimension] = {
            **bb_state.get(bb.dimension, {}),
            "protected_treads": [list(c) for c in self._protected_tread_order],
            "visited_air": [list(c) for c in self._visited_air_order],
            "ascent_spine": spine_payload,
        }
        bb.set("mine_trail_state", bb_state, writer="mining")
        bb.set("mine_ascent_spine", spine_payload, writer="mining")
        if self._trail_dirty_steps >= self.TRAIL_CHECKPOINT_INTERVAL:
            db = self.ctx.gateway.db
            if db is not None and hasattr(db, "save_checkpoint"):
                db.save_checkpoint("mine_trail", bb_state)
            self._trail_dirty_steps = 0

    def _reset_gravity_state(self) -> None:
        self._gravity_clear_cell = None
        self._gravity_clear_next_cell = None
        self._gravity_clear_top_y = None
        self._gravity_clear_count = 0
        self._gravity_wait_ticks = 0

    def _detect_blocking_gravity(
        self,
        bb: Blackboard,
        fx: int,
        fy: int,
        fz: int,
        probe_cells: Optional[Sequence[Coord3]] = None,
    ) -> Optional[Coord3]:
        """Inspect overhead or blocked tunnel columns for falling sand/gravel/concrete powder."""
        seeds: List[Coord3] = [(fx, fy + 1, fz), (fx, fy + 2, fz)]
        if probe_cells:
            for c in probe_cells:
                seeds.append(c)
                seeds.append((c[0], c[1] + 1, c[2]))
                seeds.append((c[0], c[1] + 2, c[2]))
        seen: Set[Coord3] = set()
        unique: List[Coord3] = []
        for c in seeds:
            if c not in seen:
                seen.add(c)
                unique.append(c)
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, unique, max_age=-1.0)
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        hits: List[Coord3] = []
        for c in unique:
            ent = fetched.get(c)
            if (
                ent is not None
                and ent.name in GRAVITY_BLOCKS
                and dist3(eye, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)) <= 4.4
                and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "dig")
            ):
                hits.append(c)
        if not hits:
            return None
        hits.sort(key=lambda c: (c[1], dist3(eye, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5))))
        return hits[0]

    def _is_mining_underground(self, bb: Blackboard, fx: int, fy: int, fz: int) -> bool:
        """Unified underground test that also covers shallow hillside mining above y=58."""
        if fy < 58:
            return True
        if bb.dimension != "overworld":
            return False
        surface_y = nearby_surface_height(bb, self.ctx.gateway)
        return fy <= surface_y - 2 or is_underground(
            bb, self.ctx.gateway, min_surface_y=max(surface_y, fy) + 1
        )

    def _record_step_and_protect(self, fx: int, fy: int, fz: int, underground: Optional[bool] = None) -> None:
        """Protect underfoot return staircase treads and remember our own carved tunnel."""
        cur = (fx, fy, fz)
        changed = self._last_pos_cell != cur
        self._track_bounded(self._visited_air, self._visited_air_order, cur, self.VISITED_AIR_MAX)
        self._track_bounded(self._visited_air, self._visited_air_order, (fx, fy + 1, fz), self.VISITED_AIR_MAX)
        self._track_bounded(self._protected_treads, self._protected_tread_order, (fx, fy - 1, fz), self.PROTECTED_TRAIL_MAX)
        self._track_ascent_spine_cell(cur)
        if self._last_pos_cell is not None and self._last_pos_cell != cur:
            px, py, pz = self._last_pos_cell
            self._track_bounded(self._protected_treads, self._protected_tread_order, (px, py - 1, pz), self.PROTECTED_TRAIL_MAX)
            self._track_ascent_spine_cell(self._last_pos_cell)
            if (px, pz) != (fx, fz):
                self._last_step_cell = self._last_pos_cell
                if underground if underground is not None else fy < 58:
                    self._steps_since_torch += 1
                if fy <= 36:
                    self._steps_since_lava_scan += 1
                if fy < py:
                    self._bypass_climb_steps = 0
                self._steps_since_water_bucket_scan += 1
        if changed:
            self._trail_dirty_steps += 1
        self._last_pos_cell = cur

    def _breaches_cave_wall(self, bb: Blackboard, cell: Coord3) -> bool:
        """True when digging `cell` would punch through (or thin below 2 blocks) a wall against an unvisited cave."""
        cx, cy, cz = cell
        feet = block_coord(bb.pos)
        if not is_underground(bb, self.ctx.gateway, min_surface_y=feet[1] + 1):
            return False
        ignored = set(self._visited_air) | {feet, (feet[0], feet[1] + 1, feet[2])}
        dirs = ((1, 0, 0), (-1, 0, 0), (0, 0, 1), (0, 0, -1), (0, 1, 0))
        probe: List[Coord3] = [(cx, cy - 1, cz), (cx, cy - 2, cz)]
        for d in dirs:
            n1 = (cx + d[0], cy + d[1], cz + d[2])
            n2 = (cx + 2 * d[0], cy + 2 * d[1], cz + 2 * d[2])
            n3 = (cx + 3 * d[0], cy + 3 * d[1], cz + 3 * d[2])
            probe.extend([
                n1, (n1[0], n1[1] + 1, n1[2]), (n1[0], n1[1] - 1, n1[2]),
                n2, (n2[0], n2[1] + 1, n2[2]), (n2[0], n2[1] - 1, n2[2]), n3,
            ])
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)

        def _open(c: Coord3) -> bool:
            ent = fetched.get(c)
            return c not in ignored and ent is not None and ent.name in AIR_BLOCKS

        if cy <= feet[1]:
            below1 = fetched.get((cx, cy - 1, cz))
            below2 = fetched.get((cx, cy - 2, cz))
            if (cx, cy - 1, cz) not in ignored and below1 is not None and (
                below1.name in AIR_BLOCKS or below1.name in LIQUID_BLOCKS
            ):
                return True
            if (cx, cy - 2, cz) not in ignored and below2 is not None and (
                below2.name in AIR_BLOCKS or below2.name in HAZARD_BLOCKS or below2.name in LIQUID_BLOCKS
            ):
                return True
        for d in dirs:
            n1 = (cx + d[0], cy + d[1], cz + d[2])
            if n1 in ignored:
                continue
            n2 = (cx + 2 * d[0], cy + 2 * d[1], cz + 2 * d[2])
            e1 = fetched.get(n1)
            if e1 is None:
                continue
            if e1.name in AIR_BLOCKS:
                if sum(1 for c in (n2, (n1[0], n1[1] + 1, n1[2]), (n1[0], n1[1] - 1, n1[2])) if _open(c)) >= 2:
                    return True
        return False

    def _is_safe_to_dig(self, bb: Blackboard, cell: Coord3, *, allow_shallow_floor_water: bool = False,
                        require_dry_faces: bool = False, avoid_cave_breach: bool = False) -> bool:
        self._ensure_trail_loaded(bb)
        if cell in self._protected_treads or (
            self._dig.guard_mine_roof
            and self.ctx.gateway.mining_roof_hazard(bb.dimension, cell, standing=block_coord(bb.pos), entities=bb.entities)
        ):
            return False
        if avoid_cave_breach and self._breaches_cave_wall(bb, cell):
            return False
        cx, cy, cz = cell
        lateral = [(cx + 1, cy, cz), (cx - 1, cy, cz), (cx, cy, cz + 1), (cx, cy, cz - 1)]
        check = [(cx, cy, cz), (cx, cy + 1, cz), (cx, cy - 1, cz)] + lateral
        extra = [(nx, cy + 1, nz) for nx, _, nz in lateral] + [(nx, cy - 1, nz) for nx, _, nz in lateral]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, check + (extra if allow_shallow_floor_water else []), max_age=3.0)
        if require_dry_faces:
            if any((face := fetched.get(c)) is None or str(face.properties.get("waterlogged")).lower() == "true"
                   for c in check):
                return False
            if fetched[(cx, cy + 1, cz)].name in GRAVITY_BLOCKS:
                return False
        target_ent = fetched.get((cx, cy, cz))
        if target_ent is not None and (
            target_ent.name in self.PROTECTED_STATIONS
            or target_ent.name.endswith("_bed")
            or target_ent.name in HAZARD_BLOCKS
            or target_ent.name in LIQUID_BLOCKS
        ):
            return False
        overhead = fetched.get((cx, cy + 1, cz))
        if overhead is not None and (overhead.name in HAZARD_BLOCKS or overhead.name in LIQUID_BLOCKS):
            return False
        cell_below = fetched.get((cx, cy - 1, cz))
        if cell_below is not None and (cell_below.name in HAZARD_BLOCKS or cell_below.name in LIQUID_BLOCKS):
            return False
        for nx, ny, nz in lateral:
            ent = fetched.get((nx, ny, nz))
            if ent is None:
                continue
            if ent.name in HAZARD_BLOCKS:
                return False
            if ent.name in WATER_BLOCKS:
                if not allow_shallow_floor_water:
                    return False
                above_w = fetched.get((nx, cy + 1, nz))
                below_w = fetched.get((nx, cy - 1, nz))
                is_static_shallow = (
                    ent.name == "water"
                    and str(ent.properties.get("level", "0")) == "0"
                    and (above_w is None or above_w.name not in WATER_BLOCKS)
                    and (below_w is not None and below_w.name not in NON_SOLID_BLOCKS)
                    and (cell_below is not None and cell_below.name not in NON_SOLID_BLOCKS)
                )
                if not is_static_shallow:
                    return False
        return True

    def _estimate_cave_volume(self, bb: Blackboard, seeds: Sequence[Coord3], *, max_cells: int = 24) -> int:
        """Bounded wave BFS over unvisited air; returns the number of connected cave cells found (<= max_cells)."""
        found: Set[Coord3] = set(c for c in seeds if c not in self._visited_air)
        frontier: List[Coord3] = list(found)
        for _ in range(3):
            if len(found) >= max_cells or not frontier:
                break
            cand: List[Coord3] = []
            seen_c: Set[Coord3] = set()
            for cx, cy, cz in frontier:
                for ox, oy, oz in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)):
                    n = (cx + ox, cy + oy, cz + oz)
                    if n not in found and n not in seen_c and n not in self._visited_air:
                        seen_c.add(n)
                        cand.append(n)
            if not cand:
                break
            fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, cand, max_age=3.0)
            frontier = []
            for n in cand:
                ent = fetched.get(n)
                if ent is not None and ent.name in AIR_BLOCKS:
                    found.add(n)
                    frontier.append(n)
                    if len(found) >= max_cells:
                        break
        return min(len(found), max_cells)

    def _assess_direction_cave_risk(
        self,
        bb: Blackboard,
        fx: int,
        fy: int,
        fz: int,
        dx: int,
        dz: int,
        *,
        descending: bool,
    ) -> Tuple[bool, bool, int]:
        """Return (hard_blocked, wall_breached, cave_volume) for advancing in (dx, dz) with a 2-block safety wall."""
        if not self._is_mining_underground(bb, fx, fy, fz):
            return False, False, 0
        nx, nz = fx + dx, fz + dz
        ny = fy - 1 if descending else fy
        lx, lz = -dz, dx
        top_h = 3 if descending else 2
        wall: List[Coord3] = []
        for s in (-2, -1, 1, 2):
            for h in (0, 1):
                wall.append((nx + s * lx, ny + h, nz + s * lz))
        for step in (1, 2):
            for h in ((0, 1, 2) if descending else (0, 1)):
                wall.append((nx + step * dx, ny + h, nz + step * dz))
        wall.append((nx, ny + top_h, nz))
        cur_upper_roof = (fx, fy + top_h + 1, fz)
        upper_roof_cell = (nx, ny + top_h + 1, nz)
        under = [(nx, ny - 1, nz), (nx, ny - 2, nz), (nx + dx, ny - 1, nz + dz), (nx + dx, ny - 2, nz + dz)]
        next_step = [(nx, ny, nz), (nx, ny + 1, nz)]
        own_column = {(fx, fy, fz), (fx, fy + 1, fz), (fx, fy + 2, fz)}
        wall = [c for c in wall if c not in own_column]
        probe = wall + [cur_upper_roof, upper_roof_cell] + under + next_step
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
        cur_roof_ent = fetched.get(cur_upper_roof)
        if upper_roof_cell not in own_column and (cur_roof_ent is None or cur_roof_ent.name not in AIR_BLOCKS):
            wall.append(upper_roof_cell)

        def _unvisited_air(c: Coord3) -> bool:
            ent = fetched.get(c)
            return c not in self._visited_air and ent is not None and ent.name in AIR_BLOCKS

        hard = any(
            (ent := fetched.get(c)) is not None
            and (ent.name in HAZARD_BLOCKS or (c not in self._visited_air and ent.name == "cave_air"))
            for c in probe
        )
        if not hard:
            for step in (1, 2, 3):
                for s in (-1, 0, 1):
                    for h in (0, 1):
                        sc = (nx + step * dx + s * lx, ny + h, nz + step * dz + s * lz)
                        if sc in own_column or sc in self._visited_air:
                            continue
                        sname = self.ctx.gateway.section_block_name(bb.dimension, sc, max_age=3.0)
                        if sname is not None and (sname == "cave_air" or sname in HAZARD_BLOCKS):
                            hard = True
                            break
                    if hard:
                        break
                if hard:
                    break
        if not hard:
            for ent in bb.entities:
                if not isinstance(ent, dict):
                    continue
                if str(ent.get("name") or "") not in HOSTILE_MOBS and str(ent.get("type") or "") != "hostile":
                    continue
                epos = ent.get("pos")
                if not isinstance(epos, (list, tuple)) or len(epos) != 3:
                    continue
                ex, ey, ez = float(epos[0]), float(epos[1]), float(epos[2])
                if abs(ey - fy) <= 5.0 and dist3(bb.pos, (ex, ey, ez)) <= 16.0 and dx * (ex - fx) + dz * (ez - fz) > 0:
                    hard = True
                    break
        if not hard:
            drop_cell = (nx + dx, ny - 1, nz + dz)
            drop_ent = fetched.get(drop_cell)
            open_next = all(_unvisited_air(c) for c in next_step)
            open_ahead = all(_unvisited_air((nx + dx, ny + h, nz + dz)) for h in (0, 1))
            if open_next and open_ahead and drop_ent is not None and drop_ent.name in (AIR_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS):
                hard = True
            else:
                u1, u2 = fetched.get(under[0]), fetched.get(under[1])
                if (
                    u1 is not None and u2 is not None
                    and under[0] not in self._visited_air and under[1] not in self._visited_air
                    and u1.name in (AIR_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS)
                    and u2.name in (AIR_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS)
                ):
                    hard = True
        surface_y = nearby_surface_height(bb, self.ctx.gateway)
        seeds = [c for c in wall if c[1] < surface_y and _unvisited_air(c)]
        if not seeds:
            return hard, False, 0
        roof_probe = [(sx, sy + dy, sz) for sx, sy, sz in seeds[:3] for dy in (1, 2, 3, 5, 8, 12)]
        roof_map = self.ctx.gateway.prefetch_blocks(bb.dimension, roof_probe, max_age=3.0)
        has_cave_roof = any(
            (e := roof_map.get(c)) is not None and e.name not in (AIR_BLOCKS | LEAF_BLOCKS | NON_SOLID_BLOCKS)
            for c in roof_probe
        )
        if not has_cave_roof:
            return hard, False, 0
        return hard, True, self._estimate_cave_volume(bb, seeds, max_cells=self.CAVE_BFS_MAX_CELLS)

    def _direction_opens_into_cave(
        self,
        bb: Blackboard,
        fx: int,
        fy: int,
        fz: int,
        dx: int,
        dz: int,
        *,
        descending: bool,
    ) -> bool:
        """Backwards-compatible wrapper: True when advancing in (dx, dz) hits a hazard, mob, or cave-wall breach."""
        hard, breached, _ = self._assess_direction_cave_risk(bb, fx, fy, fz, dx, dz, descending=descending)
        return hard or breached

    def _try_place_torch(self, bb: Blackboard, fx: int, fy: int, fz: int) -> Optional[str]:
        """Light the previous tread, keeping fuel for the furnace and handles for tools."""
        inv = bb.inventory_counts
        min_coal = 1 if fy < 48 else 2
        if (
            not self._is_mining_underground(bb, fx, fy, fz)
            or bb.writes_this_tick >= 1
            or (not inv.get("torch") and inv.get("coal", 0) + inv.get("charcoal", 0) < min_coal)
            or self._steps_since_torch < self.TORCH_INTERVAL_STEPS
            or self._last_step_cell is None
        ):
            return None
        target = self._last_step_cell
        if target in {(fx, fy, fz), (fx, fy + 1, fz)}:
            return None
        if dist3(bb.pos, (target[0] + 0.5, target[1] + 0.5, target[2] + 0.5)) > 4.0:
            self._steps_since_torch = 0
            return None
        if self.ctx.gateway.unreachable.is_blocked(bb.dimension, target, "place"):
            self._steps_since_torch = 0
            return None
        below = (target[0], target[1] - 1, target[2])
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, [target, below], max_age=3.0)
        t_ent = fetched.get(target)
        b_ent = fetched.get(below)
        if (
            t_ent is None
            or t_ent.name not in AIR_BLOCKS
            or b_ent is None
            or b_ent.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS)
        ):
            self._steps_since_torch = 0
            return None
        nearby_lights = self.ctx.gateway.scan_blocks(bb.dimension, ["torch", "wall_torch"], radius=6, limit=8)
        for light in nearby_lights:
            pos = light.get("pos")
            if not isinstance(pos, list) or len(pos) != 3 or sum(abs(a - b) for a, b in zip(pos, target)) > 5:
                continue
            ray = ray_cells(tuple(v + 0.5 for v in target), tuple(v + 0.5 for v in pos))[1:-1]
            corridor = self.ctx.gateway.prefetch_blocks(bb.dimension, ray, max_age=3.0)
            if all((cell := corridor.get(c)) is not None and cell.name in PASS_THROUGH_BLOCKS for c in ray):
                self._steps_since_torch = 0
                return None
        if not inv.get("torch"):
            sticks = inv.get("stick", 0)
            item = "torch"
            if sticks <= 2:
                if any(inv.get(plank, 0) >= 2 for plank in PLANK_ITEMS):
                    item = "stick"
                else:
                    log = next((name for name in OVERWORLD_LOG_TYPES if inv.get(name, 0)), None)
                    if log is None:
                        self._steps_since_torch = 0
                        return None
                    item = log.removesuffix("_log") + "_planks"
            out = self._craft.craft(bb, item, 1)
            if out.status == "FAILED_LOCAL":
                self._steps_since_torch = 0
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            return "RUNNING" if bb.writes_this_tick else None
        p_out = self._place.place_at(bb, "torch", target)
        if p_out.status in {"OK", "PROGRESSED"}:
            self._steps_since_torch = 0
            return "RUNNING"
        if p_out.status == "UNKNOWN":
            return "UNKNOWN"
        if p_out.status == "FAILED_LOCAL":
            self._steps_since_torch = 0
        if bb.writes_this_tick >= 1:
            return "RUNNING"
        return None

    def _try_seal_tunnel_breach(self, bb: Blackboard, fx: int, fy: int, fz: int) -> Optional[str]:
        """Wall off nearby hostile tunnel approaches or unvisited side-cave breaches before mining further."""
        inv = bb.inventory_counts
        if (
            not self._is_mining_underground(bb, fx, fy, fz)
            or (fy >= 58 and not is_underground(bb, self.ctx.gateway, min_surface_y=fy + 1))
            or bb.writes_this_tick >= 1
            or not any(inv.get(p, 0) > 0 for p in PICKAXE_TIERS)
        ):
            return None
        scaffold = pick_best_item(inv, ("cobblestone", "cobbled_deepslate", "dirt"))
        if scaffold is None:
            return None
        protected = self._protected_treads | set(bb.get("protected_cells") or ()) | {
            (fx, fy, fz), (fx, fy + 1, fz), (fx, fy - 1, fz),
        }
        if self._last_step_cell is not None:
            protected.add(self._last_step_cell)

        def _place_seal(cell: Coord3) -> Optional[str]:
            if (
                cell in protected
                or cell in self._sealed_breaches
                or self.ctx.gateway.unreachable.is_blocked(bb.dimension, cell, "place")
            ):
                return None
            out = self._place.place_at(bb, scaffold, cell)
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            if out.status in {"OK", "PROGRESSED"}:
                self._sealed_breaches.add(cell)
                return "RUNNING"
            if out.status == "FAILED_LOCAL":
                self._sealed_breaches.add(cell)
            if bb.writes_this_tick >= 1:
                return "RUNNING"
            return None

        # 1) Immediate bulkhead toward a hostile approaching at 4..18m in the tunnel
        hostiles: List[Tuple[float, Tuple[float, float, float]]] = []
        for ent in bb.entities:
            if not isinstance(ent, dict):
                continue
            ename = str(ent.get("name") or "")
            if ename not in HOSTILE_MOBS and str(ent.get("type") or "") != "hostile":
                continue
            epos = ent.get("pos")
            if not isinstance(epos, (list, tuple)) or len(epos) != 3:
                continue
            ex, ey, ez = float(epos[0]), float(epos[1]), float(epos[2])
            d = dist3(bb.pos, (ex, ey, ez))
            if 4.0 <= d <= 18.0 and abs(ey - fy) <= 4.0:
                hostiles.append((d, (ex, ey, ez)))
        if hostiles:
            hostiles.sort(key=lambda item: item[0])
            _, (ex, _, ez) = hostiles[0]
            ux, uz = max(self._dirs, key=lambda d: d[0] * (ex - fx) + d[1] * (ez - fz))
            bh_cells = [
                (fx + ux, fy + 1, fz + uz),
                (fx + ux, fy, fz + uz),
                (fx + ux, fy - 1, fz + uz),
            ]
            bh_map = self.ctx.gateway.prefetch_blocks(bb.dimension, bh_cells, max_age=2.0)
            b_head, b_feet, b_floor = (bh_map.get(c) for c in bh_cells)
            if b_floor is not None and b_floor.name not in (NON_SOLID_BLOCKS | HAZARD_BLOCKS):
                if b_head is not None and b_head.name in AIR_BLOCKS:
                    res = _place_seal(bh_cells[0])
                    if res is not None:
                        return res
                if b_feet is not None and b_feet.name in AIR_BLOCKS:
                    res = _place_seal(bh_cells[1])
                    if res is not None:
                        return res

        # 2) Seal unvisited 2-high side-cavern openings flanking the current tunnel cell
        side_probe: List[Coord3] = []
        side_tuples: List[Tuple[int, int, Coord3, Coord3, Coord3, Coord3, Coord3]] = []
        for sx, sz in self._dirs:
            if self._survey_ore is not None and sx * (self._survey_ore[0] - fx) + sz * (self._survey_ore[2] - fz) > 0:
                continue
            b0 = (fx + sx, fy, fz + sz)
            b1 = (fx + sx, fy + 1, fz + sz)
            far0 = (fx + 2 * sx, fy, fz + 2 * sz)
            far1 = (fx + 2 * sx, fy + 1, fz + 2 * sz)
            fl = (fx + sx, fy - 1, fz + sz)
            if b0 in self._visited_air or b1 in self._visited_air:
                continue
            side_probe.extend((b0, b1, far0, far1, fl))
            if fy >= 56:
                side_probe.extend((b0[0], b0[1] + dy, b0[2]) for dy in (2, 3, 4, 5))
            side_tuples.append((sx, sz, b0, b1, far0, far1, fl))
        if not side_tuples:
            return None
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, side_probe, max_age=2.0)
        for _sx, _sz, b0, b1, far0, far1, fl in side_tuples:
            fl_ent = fetched.get(fl)
            e0 = fetched.get(b0)
            e1 = fetched.get(b1)
            ef0 = fetched.get(far0)
            ef1 = fetched.get(far1)
            if fl_ent is None or fl_ent.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS):
                continue
            if fy >= 56 and not any(
                (ce := fetched.get((b0[0], b0[1] + dy, b0[2]))) is not None
                and not is_non_underground_overhead(ce.name)
                for dy in (2, 3, 4, 5)
            ):
                continue
            far_open = (
                (ef0 is not None and ef0.name in AIR_BLOCKS and far0 not in self._visited_air)
                or (ef1 is not None and ef1.name in AIR_BLOCKS and far1 not in self._visited_air)
            )
            if not far_open:
                continue
            if e0 is not None and e0.name in AIR_BLOCKS and e1 is not None and e1.name in AIR_BLOCKS:
                res = _place_seal(b0)
                if res is not None:
                    return res
            elif e0 is not None and e0.name not in NON_SOLID_BLOCKS and e1 is not None and e1.name in AIR_BLOCKS and b0 in self._sealed_breaches:
                res = _place_seal(b1)
                if res is not None:
                    return res
        return None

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

    def _seal_ore_water_face(self, bb: Blackboard, block_types: Sequence[str]) -> Optional[str]:
        """Close a single water inlet before mining an ore from a dry ledge."""
        if (self.item != "raw_iron" or not bb.status.get("on_ground") or bb.status.get("in_water")
                or not pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS)):
            return None
        feet = block_coord(bb.pos)
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        protected = self._protected_treads | set(bb.get("protected_cells") or ())
        for row in self.ctx.gateway.scan_blocks(bb.dimension, list(block_types), radius=self.CLOSE_ORE_RADIUS, limit=64):
            pos = row.get("pos")
            if not isinstance(pos, list) or len(pos) != 3:
                continue
            x, y, z = ore = tuple(int(v) for v in pos)
            if ore in protected or abs(y - feet[1]) > 1 or dist3(eye, (x + .5, y + .5, z + .5)) > 4.4:
                continue
            faces = [(x + dx, y, z + dz) for dx, dz in self._dirs] + [(x, y - 1, z), (x, y + 1, z)]
            blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, [ore, *faces], max_age=2.0)
            if not blocks.get(ore) or blocks[ore].name not in block_types:
                continue
            if any((b := blocks.get(c)) is None or b.name in HAZARD_BLOCKS
                   or str(b.properties.get("waterlogged")).lower() == "true" for c in faces):
                continue
            if blocks[(x, y + 1, z)].name in GRAVITY_BLOCKS:
                continue
            wet = [c for c in faces if blocks[c].name in WATER_BLOCKS]
            if len(wet) != 1 or wet[0] in protected or wet[0] == (x, y - 1, z):
                continue
            if dist3(eye, tuple(v + .5 for v in wet[0])) > 4.4:
                continue
            result = self._try_plug_water_cell(bb, wet[0])
            if result is not None:
                return "RUNNING" if result == "FAILED_WRITE" else result
        return None

    def _follow_open_descent_tread(
        self,
        bb: Blackboard,
        fx: int,
        fy: int,
        fz: int,
        shaft: Coord3,
    ) -> Optional[str]:
        """Step directly down open adjacent staircase treads toward a remembered mine shaft."""
        if bb.status.get("on_ground") is False or shaft[1] >= fy - 1:
            return None
        treads = [(fx + dx, fy - 1, fz + dz) for dx, dz in self._dirs]
        treads.sort(key=lambda c: dist2_xz(c, shaft))
        probe: List[Coord3] = []
        for tx, ty, tz in treads:
            probe.extend([(tx, ty - 1, tz), (tx, ty, tz), (tx, ty + 1, tz), (tx, ty + 2, tz)])
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=2.0)
        for tx, ty, tz in treads:
            floor = fetched.get((tx, ty - 1, tz))
            if floor is None or floor.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS):
                continue
            if all(
                (ent := fetched.get((tx, ty + dy, tz))) is not None and ent.name in AIR_BLOCKS
                for dy in (0, 1, 2)
            ):
                out = self._nav.step_to(
                    bb,
                    (tx + 0.5, float(ty), tz + 0.5),
                    tolerance=0.5,
                    avoid_block_breaking=lambda _: True,
                )
                if out.status == "UNKNOWN":
                    return "UNKNOWN"
                return "RUNNING" if (out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick) else None
        return None

    def _load_shaft_slots(self, db: Any, dimension: str) -> List[Tuple[Optional[Coord3], Optional[Coord3]]]:
        """Return up to MAX_SAVED_SHAFTS (surface_entry_i, mine_shaft_i) pairs from SQLite."""
        if db is None or not hasattr(db, "list_landmarks"):
            return []
        entries_by_name = {
            r.get("name"): (int(r["pos"][0]), int(r["pos"][1]), int(r["pos"][2]))
            for r in db.list_landmarks(dimension, kind="surface_entry")
            if isinstance(r.get("pos"), (list, tuple)) and len(r["pos"]) == 3
        }
        shafts_by_name = {
            r.get("name"): (int(r["pos"][0]), int(r["pos"][1]), int(r["pos"][2]))
            for r in db.list_landmarks(dimension, kind="mine_shaft")
            if isinstance(r.get("pos"), (list, tuple)) and len(r["pos"]) == 3
        }
        slots: List[Tuple[Optional[Coord3], Optional[Coord3]]] = []
        for idx in range(self.MAX_SAVED_SHAFTS):
            e = entries_by_name.get(f"surface_entry_{idx}")
            s = shafts_by_name.get(f"mine_shaft_{idx}")
            if e is not None or s is not None:
                slots.append((e, s))
        return slots

    def _push_shaft_slot(self, db: Any, bb: Blackboard, entry: Coord3, shaft: Optional[Coord3] = None) -> None:
        """Record a new (surface_entry, mine_shaft) pair in slot 0 (shifting older slots 0..2) and latest."""
        coord = (int(entry[0]), int(entry[1]), int(entry[2]))
        save_anchor_landmark(db, bb, "last_surface_anchor", "surface_entry", coord, writer="mining")
        self._cached_surface_entry = coord
        shaft_coord = (int(shaft[0]), int(shaft[1]), int(shaft[2])) if shaft is not None else coord
        save_anchor_landmark(db, bb, "last_mine_anchor", "mine_shaft", shaft_coord, writer="mining")
        if db is None or not hasattr(db, "save_landmark"):
            return
        existing = self._load_shaft_slots(db, bb.dimension)
        # Preserve legacy 'latest' pair into slot 1 if slot 0 wasn't populated yet
        if not existing:
            prev_e = next(
                (
                    (int(r["pos"][0]), int(r["pos"][1]), int(r["pos"][2]))
                    for r in db.list_landmarks(bb.dimension, kind="surface_entry")
                    if r.get("name") == "latest" and isinstance(r.get("pos"), (list, tuple)) and len(r["pos"]) == 3
                ),
                None,
            )
            prev_s = next(
                (
                    (int(r["pos"][0]), int(r["pos"][1]), int(r["pos"][2]))
                    for r in db.list_landmarks(bb.dimension, kind="mine_shaft")
                    if r.get("name") == "latest" and isinstance(r.get("pos"), (list, tuple)) and len(r["pos"]) == 3
                ),
                None,
            )
            if prev_e is not None and dist3(prev_e, coord) > 8.0:
                existing = [(prev_e, prev_s)]
        if existing and existing[0][0] is not None and dist3(existing[0][0], coord) <= 8.0:
            db.save_landmark(bb.dimension, "surface_entry", "surface_entry_0", coord)
            if shaft is not None:
                db.save_landmark(bb.dimension, "mine_shaft", "mine_shaft_0", shaft_coord)
            return
        new_slots = [(coord, shaft_coord)] + existing[: self.MAX_SAVED_SHAFTS - 1]
        for idx, (e, s) in enumerate(new_slots):
            if e is not None:
                db.save_landmark(bb.dimension, "surface_entry", f"surface_entry_{idx}", e)
            if s is not None:
                db.save_landmark(bb.dimension, "mine_shaft", f"mine_shaft_{idx}", s)

    def _update_active_shaft_slot(self, db: Any, bb: Blackboard, shaft: Coord3) -> None:
        """Update mine_shaft for the currently active shaft slot in SQLite alongside 'latest'."""
        coord = (int(shaft[0]), int(shaft[1]), int(shaft[2]))
        save_anchor_landmark(db, bb, "last_mine_anchor", "mine_shaft", coord, writer="mining")
        if db is None or not hasattr(db, "save_landmark"):
            return
        slots = self._load_shaft_slots(db, bb.dimension)
        cur_surf = load_anchor_landmark(db, bb, "last_surface_anchor", "surface_entry", writer="mining")
        target_idx = 0
        if cur_surf is not None:
            for idx, (e, _s) in enumerate(slots):
                if e is not None and dist3(e, cur_surf) <= 8.0:
                    target_idx = idx
                    break
        if cur_surf is not None and not slots:
            db.save_landmark(bb.dimension, "surface_entry", "surface_entry_0", cur_surf)
        db.save_landmark(bb.dimension, "mine_shaft", f"mine_shaft_{target_idx}", coord)

    def _update_mining_anchors(self, bb: Blackboard, fx: int, fy: int, fz: int) -> None:
        db = self.ctx.gateway.db
        if fy >= 58:
            if not self._surface_anchor_saved:
                prev_surf = load_anchor_landmark(db, bb, "last_surface_anchor", "surface_entry", writer="mining")
                prev_shaft = load_anchor_landmark(db, bb, "last_mine_anchor", "mine_shaft", writer="mining")
                far_from_surf = prev_surf is None or dist3(prev_surf, (fx, fy, fz)) > 160.0
                far_from_shaft = prev_shaft is None or dist3(prev_shaft, (fx, fy, fz)) > 160.0
                if far_from_surf and far_from_shaft:
                    self._push_shaft_slot(db, bb, (fx, fy, fz))
                self._surface_anchor_saved = True
        else:
            prev = load_anchor_landmark(db, bb, "last_mine_anchor", "mine_shaft", writer="mining")
            if prev is None or dist3(prev, (fx, fy, fz)) >= 4.0:
                self._update_active_shaft_slot(db, bb, (fx, fy, fz))

    def _mine_opportunistic_ores(self, bb: Blackboard, fy: int) -> Optional[str]:
        """Use nearby safe ores for equipment upgrades and fuel while mining underground."""
        if fy > 48 or self.item not in _DEEP_OPPORTUNISTIC_ITEMS:
            return None
        inv = bb.inventory_counts
        radius = self.OPPORTUNISTIC_ORE_RADIUS
        extra_types = ()
        if _has_pickaxe_tier(inv, "iron_pickaxe"):
            extra_list = ["diamond_ore", "deepslate_diamond_ore"]
            if inv.get("raw_gold", 0) + inv.get("gold_ingot", 0) < 16:
                extra_list.extend(("gold_ore", "deepslate_gold_ore"))
            if inv.get("lapis_lazuli", 0) < 18:
                extra_list.extend(("lapis_ore", "deepslate_lapis_ore"))
            extra_types = tuple(extra_list)
        elif _has_pickaxe_tier(inv, "stone_pickaxe") and inv.get("raw_iron", 0) + inv.get("iron_ingot", 0) < 3:
            extra_types = ("iron_ore", "deepslate_iron_ore")
            radius = 2
        primary_types = self.catalogue.gathering[self.item].block_types
        rich_types = tuple(t for t in extra_types if t not in primary_types)
        if rich_types:
            opp = self._dig.dig_nearest_of_types(
                bb,
                rich_types,
                radius=radius,
                collect=True,
                max_dy=self.CLOSE_ORE_MAX_DY,
                candidate_filter=lambda c: self._is_safe_to_dig(bb, c, allow_shallow_floor_water=False, avoid_cave_breach=True),
            )
            if opp.status == "UNKNOWN":
                return "UNKNOWN"
            if opp.status in {"OK", "PROGRESSED"} or bb.writes_this_tick >= 1:
                return "RUNNING"
        if inv.get("coal", 0) < 4 and self.item != "coal":
            opp_coal = self._dig.dig_nearest_of_types(
                bb,
                ("coal_ore", "deepslate_coal_ore"),
                radius=self.OPPORTUNISTIC_ORE_RADIUS,
                collect=True,
                max_dy=self.CLOSE_ORE_MAX_DY,
                candidate_filter=lambda c: self._is_safe_to_dig(bb, c, allow_shallow_floor_water=False, avoid_cave_breach=True),
            )
            if opp_coal.status == "UNKNOWN":
                return "UNKNOWN"
            if opp_coal.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                return "RUNNING"
        return None

    def has_local_gravel(self, bb: Blackboard) -> bool:
        origin = block_coord(bb.pos)
        self._orient_tunnel_to_ore(bb, origin, ("gravel",))
        return self._survey_ore is not None and self._gravel_within_tunneling_range(origin, self._survey_ore)

    def _gravel_within_tunneling_range(self, origin: Coord3, gravel: Coord3) -> bool:
        dy = gravel[1] - origin[1]
        radius = 12
        if dy < -1:
            radius = self.GRAVEL_SURVEY_RADIUS
        elif dy > self.CLOSE_ORE_MAX_DY and origin[1] < 0:
            radius = 24
        return dist3(origin, gravel) <= radius

    def vein_behind_wall(self, bb: Blackboard, cell: Optional[Coord3] = None) -> bool:
        """A surveyed near vein behind rock is best reached by the active tunnel."""
        ore = self._survey_ore
        if ore is None or (cell is not None and dist3(cell, ore) > 4):
            return False
        x, y, z = cell or ore
        center = (x + 0.5, y + 0.5, z + 0.5)
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        if not 2.6 < dist3(eye, center) <= 8:
            return False
        ray = ray_cells(eye, center)[1:-1]
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, ray, max_age=3.0)
        return any(block is not None and block.name not in PASS_THROUGH_BLOCKS for block in blocks.values())

    def _survey_nearby_ore(
        self,
        bb: Blackboard,
        origin: Coord3,
        block_types: Sequence[str],
        *,
        skip_vein: Optional[Coord3] = None,
        cluster_anchor: Optional[Coord3] = None,
        max_cluster_dist: Optional[float] = None,
    ) -> Optional[Coord3]:
        """Rank surveyed ore by travel distance and the extra work of a guarded descent."""
        now = time.monotonic()
        avoided = [pos for (dim, item, pos), expiry in (bb.get("blocked_mine_veins") or {}).items()
                   if dim == bb.dimension and item == self.item and expiry > now]
        if skip_vein is not None:
            avoided.append(skip_vein)
        candidates = []
        y = origin[1]
        radius = self.GRAVEL_SURVEY_RADIUS if self.item == "gravel" else 24
        use_heading_bias = (
            self._primary_dir_idx is not None
            and self._survey_ore is None
            and cluster_anchor is None
        )
        pdx, pdz = (
            self._dirs[self._primary_dir_idx % len(self._dirs)]
            if use_heading_bias and self._primary_dir_idx is not None
            else (0, 0)
        )
        for row in self.ctx.gateway.scan_blocks(bb.dimension, list(block_types), radius=radius, limit=32):
            raw = row.get("pos")
            if not isinstance(raw, list) or len(raw) != 3:
                continue
            ore = tuple(int(v) for v in raw)
            if cluster_anchor is not None and max_cluster_dist is not None and dist3(ore, cluster_anchor) > max_cluster_dist:
                continue
            if any(dist3(ore, other) <= 4 for other in avoided):
                continue
            if self.ctx.gateway.unreachable.is_blocked(bb.dimension, ore, "dig"):
                continue
            if self.item == "gravel" and not self._gravel_within_tunneling_range(origin, ore):
                continue
            proj = pdx * (ore[0] - origin[0]) + pdz * (ore[2] - origin[2]) if use_heading_bias else 0
            if use_heading_bias and proj < -4 and dist2_xz(origin, ore) > 14.0:
                continue
            level = -1 <= ore[1] - y <= self.CLOSE_ORE_MAX_DY
            # Follow a distant vein in the stone layers if a one-down,
            # one-forward staircase can cover the drop without overshooting it.
            horizontal_steps = abs(origin[0] - ore[0]) + abs(origin[2] - ore[2])
            on_descent = ore[1] >= 0 and horizontal_steps >= y - ore[1] - 1
            lower_iron = self.item == "raw_iron" and -53 <= ore[1] < y - 1 and (y - ore[1] <= 10 or on_descent)
            lower_diamond = self.item == "diamond" and max(self.target_y - 1, y - 12) <= ore[1] < y - 1
            upper_iron = self.item == "raw_iron" and y < 0 and 0 < ore[1] - y <= 10
            upper_gravel = (self.item == "gravel" and y < 0 and self.CLOSE_ORE_MAX_DY < ore[1] - y
                            and (ore[0], ore[2]) != (origin[0], origin[2]))
            lower_gravel = self.item == "gravel" and ore[1] < y - 1
            if not (level or lower_iron or lower_diamond or upper_iron or upper_gravel or lower_gravel):
                continue
            climb = ore[1] - y if upper_iron or upper_gravel else 0
            cost = dist3(origin, ore) + 0.5 * max(0, y - ore[1] - 1, climb - 1)
            if use_heading_bias and proj < -2:
                cost += 12.0
            if ore == self._survey_ore:
                cost -= 2.0
            candidates.append((cost, ore))
        for _, ore in sorted(candidates, key=lambda pair: pair[0]):
            if self._is_safe_to_dig(bb, ore) and not self._ore_in_large_cave(bb, ore):
                return ore
        return None

    def _ore_in_large_cave(self, bb: Blackboard, ore: Coord3) -> bool:
        """Return True when a scanned ore sits on a large unvisited cavern wall or near a hostile mob."""
        ox, oy, oz = ore
        center = (ox + 0.5, oy + 0.5, oz + 0.5)
        for ent in bb.entities:
            if not isinstance(ent, dict):
                continue
            if str(ent.get("name") or "") not in HOSTILE_MOBS and str(ent.get("type") or "") != "hostile":
                continue
            epos = ent.get("pos")
            if isinstance(epos, (list, tuple)) and len(epos) == 3:
                if abs(float(epos[1]) - oy) <= 6.0 and dist3(center, epos) <= 14.0:
                    return True
        nbs = [(ox + 1, oy, oz), (ox - 1, oy, oz), (ox, oy + 1, oz), (ox, oy - 1, oz), (ox, oy, oz + 1), (ox, oy, oz - 1)]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, nbs, max_age=3.0)
        cave_air_seeds: List[Coord3] = [
            c for c in nbs
            if c not in self._visited_air and (e := fetched.get(c)) is not None and e.name == "cave_air"
        ]
        for sox in (-1, 0, 1):
            for soy in (-1, 0, 1):
                for soz in (-1, 0, 1):
                    sc = (ox + sox, oy + soy, oz + soz)
                    if sc in self._visited_air or sc in cave_air_seeds:
                        continue
                    if self.ctx.gateway.section_block_name(bb.dimension, sc, max_age=3.0) == "cave_air":
                        cave_air_seeds.append(sc)
        if cave_air_seeds and self._estimate_cave_volume(bb, cave_air_seeds, max_cells=4) >= 2:
            return True
        has_solid_nb = any(
            (e := fetched.get(c)) is not None and e.name not in (AIR_BLOCKS | LIQUID_BLOCKS)
            for c in nbs
        )
        if not has_solid_nb:
            return False
        air_seeds = [
            c for c in nbs
            if c not in self._visited_air and (e := fetched.get(c)) is not None and e.name in AIR_BLOCKS
        ]
        if not air_seeds:
            return False
        roof_probe = [(sx, sy + dy, sz) for sx, sy, sz in air_seeds[:2] for dy in (2, 4, 6, 8, 10, 12)]
        roof_map = self.ctx.gateway.prefetch_blocks(bb.dimension, roof_probe, max_age=3.0)
        has_cave_roof = any(
            (e := roof_map.get(c)) is not None and e.name not in (AIR_BLOCKS | LEAF_BLOCKS | NON_SOLID_BLOCKS)
            for c in roof_probe
        )
        if not has_cave_roof:
            return False
        return self._estimate_cave_volume(bb, air_seeds, max_cells=12) >= 8

    def _orient_tunnel_to_ore(self, bb: Blackboard, origin: Coord3, block_types: Sequence[str]) -> None:
        last = self._last_ore_survey
        if self._survey_ore is not None:
            cached = self.ctx.gateway.peek_block(bb.dimension, self._survey_ore)
            if (cached is None or cached.must_reverify) and dist3(origin, self._survey_ore) <= 6:
                cached = self.ctx.gateway.get_block(bb.dimension, self._survey_ore, max_age=2.0, allow_fetch=True)
            depleted = cached is not None and not cached.must_reverify and cached.name not in block_types
            blocked_ore = self.ctx.gateway.unreachable.is_blocked(bb.dimension, self._survey_ore, "dig")
            unsafe_nearby = dist3(origin, self._survey_ore) <= 4 and not self._is_safe_to_dig(bb, self._survey_ore)
            too_far = dist3(origin, self._survey_ore) > 32
            if depleted or blocked_ore or unsafe_nearby or too_far:
                prev_ore = self._survey_ore
                self._last_ore_survey = (bb.dimension, origin)
                cluster_target = self._survey_nearby_ore(
                    bb, origin, block_types, cluster_anchor=prev_ore, max_cluster_dist=4.0
                )
                if cluster_target is not None:
                    if cluster_target != prev_ore:
                        self._blocked_approaches.clear()
                    self._survey_ore = cluster_target
                elif self._ore_excursion_origin is not None:
                    self._survey_ore = None
                    self._blocked_approaches.clear()
                    if self._primary_dir_idx is not None:
                        self._dir_idx = self._primary_dir_idx
                    return
                else:
                    target = self._survey_nearby_ore(bb, origin, block_types)
                    if target != prev_ore:
                        self._blocked_approaches.clear()
                    self._survey_ore = target
        else:
            if self._ore_excursion_origin is not None:
                return
            if last is None or last[0] != bb.dimension or dist3(origin, last[1]) >= 6:
                self._last_ore_survey = (bb.dimension, origin)
                target = self._survey_nearby_ore(bb, origin, block_types)
                if target is not None:
                    self._blocked_approaches.clear()
                self._survey_ore = target
        if self._survey_ore is None:
            return
        x, _, z = origin
        dx, dz = self._survey_ore[0] - x, self._survey_ore[2] - z
        if dx or dz:
            vein_dir_idx = max(range(len(self._dirs)), key=lambda i: self._dirs[i][0] * dx + self._dirs[i][1] * dz)
            if self._primary_dir_idx is None:
                self._primary_dir_idx = self._dir_idx % len(self._dirs)
            if (
                tunnel_heading.course(bb, self.ctx.gateway).get("heading") is not None
                and dist2_xz(origin, self._survey_ore) <= 4
                and vein_dir_idx != self._primary_dir_idx
                and self._ore_excursion_origin is None
                and self._is_mining_underground(bb, *origin)
            ):
                self._ore_excursion_origin = origin
                self._ore_return_steps = 0
            self._dir_idx = vein_dir_idx

    def _try_alternate_vein(self, bb: Blackboard, origin: Coord3, block_types: Sequence[str], *, exhausted: bool = False) -> bool:
        previous = self._survey_ore
        if previous is None or (not exhausted and (origin in self._blocked_approaches or len(self._blocked_approaches) not in (2, 6))):
            return False
        target = self._survey_nearby_ore(bb, origin, block_types, skip_vein=previous)
        if target is None:
            if exhausted and self._ore_excursion_origin is not None:
                self._survey_ore = None
                self._blocked_approaches.clear()
                if self._primary_dir_idx is not None:
                    self._dir_idx = self._primary_dir_idx
            return False
        now = time.monotonic()
        recent = {key: expiry for key, expiry in (bb.get("blocked_mine_veins") or {}).items() if expiry > now}
        recent[(bb.dimension, self.item, previous)] = now + 180.0
        bb.set("blocked_mine_veins", recent, writer=self.name)
        self._last_ore_survey = (bb.dimension, origin)
        self._survey_ore = target
        self._blocked_approaches.clear()
        return True

    def _find_detour(self, origin: Coord3) -> None:
        """Backtrack over confirmed treads to another face from which the vein can be approached."""
        ore = self._survey_ore
        if ore is None or len(self._blocked_approaches) >= 8:
            return
        self._blocked_approaches.add(origin)
        pending = deque([(origin, ())])
        seen = {origin}
        while pending:
            (x, y, z), path = pending.popleft()
            if path and (x, y, z) not in self._blocked_approaches and any(
                dx * (ore[0] - x) + dz * (ore[2] - z) > 0 and (x + dx, y, z + dz) not in self._visited_air
                for dx, dz in self._dirs
            ):
                self._detour.extend(path)
                return
            if len(path) >= 8:
                continue
            for dx, dz in self._dirs:
                for dy in (0, 1, -1):
                    step = (x + dx, y + dy, z + dz)
                    floor = (step[0], step[1] - 1, step[2])
                    if step not in seen and step in self._visited_air and floor in self._protected_treads:
                        seen.add(step)
                        pending.append((step, (*path, step)))

    def _follow_detour(self, bb: Blackboard, origin: Coord3) -> Optional[str]:
        if self._detour and self._detour[0] == origin:
            self._detour.popleft()
        if not self._detour:
            return None
        x, y, z = self._detour[0]
        if abs(origin[0] - x) + abs(origin[2] - z) != 1 or abs(origin[1] - y) > 1:
            self._detour.clear()
            return None
        out = self._nav.step_to(bb, (x + 0.5, float(y), z + 0.5), tolerance=0.35, avoid_block_breaking=lambda _: True)
        if out.status == "FAILED_LOCAL":
            if out.reason not in {"interrupted", "not_ready", "dead"}:
                self._blocked_approaches.add(self._detour[-1])
            self._detour.clear()
            return "RUNNING" if bb.writes_this_tick else None
        return "UNKNOWN" if out.status == "UNKNOWN" else "RUNNING"

    def _follow_ore_excursion_return(self, bb: Blackboard, origin: Coord3) -> Optional[str]:
        """After finishing an off-heading ore vein, walk back to the fork point and restore primary heading."""
        if self._survey_ore is not None or self._ore_excursion_origin is None:
            return None
        ox, oy, oz = self._ore_excursion_origin
        if dist3(origin, self._ore_excursion_origin) <= 2.0 or self._ore_return_steps >= 16:
            if self._primary_dir_idx is not None:
                self._dir_idx = self._primary_dir_idx
            self._ore_excursion_origin = None
            self._ore_return_steps = 0
            self._last_ore_survey = (bb.dimension, origin)
            return None
        self._ore_return_steps += 1
        out = self._nav.step_to(
            bb,
            (ox + 0.5, float(oy), oz + 0.5),
            tolerance=1.5,
            avoid_block_breaking=lambda _: True,
        )
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        if out.status in {"OK", "PROGRESSED"}:
            if out.status == "OK" and self.item in GREEDY_ORE_ITEMS and self._dig.last_dug_cell is not None:
                self._seed_greedy_vein(self._dig.last_dug_cell)
            return "RUNNING"
        if self._primary_dir_idx is not None:
            self._dir_idx = self._primary_dir_idx
        self._ore_excursion_origin = None
        self._ore_return_steps = 0
        self._last_ore_survey = (bb.dimension, origin)
        return "RUNNING" if bb.writes_this_tick else None

    def _fill_level_gap(self, bb: Blackboard, origin: Coord3, dx: int, dz: int, *, require_rock_face: bool) -> Optional[str]:
        ore = self._survey_ore
        x, y, z = origin
        if ore is None:
            # The first pass has already tried every dry direction. On an iron
            # descent, a tread under solid rock can lead back to a staircase.
            if require_rock_face or self.item != "raw_iron" or not self.target_y < y < 58:
                return None
        elif dx * (ore[0] - x) + dz * (ore[2] - z) <= 0:
            return None
        material = pick_best_item(bb.inventory_counts, ("cobblestone", "cobbled_deepslate", "dirt", "stone", "andesite", "diorite", "granite"))
        floor = (x + dx, y - 1, z + dz)
        if material is None or self.ctx.gateway.unreachable.is_blocked(bb.dimension, floor, "place"):
            return None
        anchor = (x, y - 1, z)
        landing = (x + 2 * dx, y - 1, z + 2 * dz)
        beneath = (floor[0], y - 2, floor[2])
        feet = (floor[0], y, floor[2])
        head = (floor[0], y + 1, floor[2])
        sides = [(floor[0] + dz, y - 1, floor[2] - dx), (floor[0] - dz, y - 1, floor[2] + dx)]
        cells = [anchor, landing, beneath, feet, head, *sides]
        entries = self.ctx.gateway.prefetch_blocks(bb.dimension, cells, max_age=2.0)
        if any((e := entries.get(c)) is None or e.name in HAZARD_BLOCKS | LIQUID_BLOCKS for c in cells):
            return None
        if entries[anchor].name in NON_SOLID_BLOCKS:
            return None
        # A two-block rock face can support the new tread from above. The
        # miner stays on the old floor until placement has been confirmed.
        rock_face = entries[feet].name in STABLE_ROCK_BLOCKS and entries[head].name in STABLE_ROCK_BLOCKS
        no_landing = entries[beneath].name in NON_SOLID_BLOCKS and entries[landing].name in NON_SOLID_BLOCKS
        if not rock_face and (ore is None or require_rock_face or no_landing):
            return None
        out = self._place.place_at(bb, material, floor)
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        return "RUNNING" if bb.writes_this_tick else None

    def _advance_tunnel_step(
        self,
        bb: Blackboard,
        fx: int,
        fy: int,
        fz: int,
        gather_types: set[str],
        clear_collect: bool,
        *,
        descending: bool,
        avoid_caves: bool,
        ascending: bool = False,
        allow_small_cave: bool = False,
        ignore_heading: bool = False,
    ) -> Optional[str]:
        """Try cardinal directions for a checked staircase step or a level mining tunnel."""
        origin = (fx, fy, fz)
        state = tunnel_heading.course(bb, self.ctx.gateway)
        if "heading" in state:
            self._primary_dir_idx = state["heading"]
        rise = int(ascending) - int(descending)
        # Only a nearby vein can justify a short excursion away from an established
        # gallery. Portal worksite/source tasks navigate to explicit destinations.
        heading = state.get("heading")
        steer_to = self._survey_ore
        if steer_to is not None and heading is not None and not self.DIRECTED_APPROACH:
            dx, dz = self._dirs[heading]
            ahead = dx * (steer_to[0] - fx) + dz * (steer_to[2] - fz)
            near = dist2_xz(origin, steer_to) <= 4
            if self._ore_excursion_origin is not None and dist2_xz(origin, self._ore_excursion_origin) >= 4:
                near = False
            if not near and ahead <= 0:
                steer_to = None

        is_ug_step = self._is_mining_underground(bb, fx, fy, fz)
        starting_faces = []
        if steer_to is None:
            forward = self._primary_dir_idx if self._primary_dir_idx is not None else self._dir_idx % 4
            if ignore_heading or (not is_ug_step and not self.DIRECTED_APPROACH):
                directions = [(forward + n) % 4 for n in range(4)]
                starting_faces = list(directions)
            else:
                directions = tunnel_heading.directions(bb, self.ctx.gateway, origin, forward, rise)
                if not state:
                    directions = list(directions)
                if not state and self._last_step_cell is None:
                    starting_faces = [i for i in range(4) if i not in directions]
                    directions.extend(starting_faces)
        else:
            forward = None
            ox, _, oz = steer_to
            directions = [(self._dir_idx + n) % 4 for n in range(4)]
            gain = {i: self._dirs[i][0] * (ox - fx) + self._dirs[i][1] * (oz - fz) for i in directions}
            if heading is not None and not self.DIRECTED_APPROACH:
                if not near:
                    # A mapped vein ahead may be offset diagonally. Allow a lateral
                    # cut between forward steps, never an unbounded sideways gallery.
                    forward = heading
                    plane = fx if heading % 2 == 0 else fz
                    lateral = fz if heading % 2 == 0 else fx
                    bypass = state.get("bypass")
                    if bypass and bypass[0] == plane and bypass[2] != lateral:
                        # Another lateral step is justified only to get around a
                        # verified obstruction with a route back onto the course.
                        laterals = (set(tunnel_heading.directions(bb, self.ctx.gateway, origin, heading, rise))
                                    if tunnel_heading.face_blocker(bb, self.ctx.gateway, origin, heading, rise) else set())
                    elif bypass and bypass[0] == plane:
                        laterals = {bypass[1]}
                    else:
                        laterals = {(heading + 1) % 4, (heading - 1) % 4}
                    directions = [i for i in directions if i == heading or (gain[i] > 0 and i in laterals)]
                else:
                    directions = [i for i in directions if i == heading or gain[i] > 0]
            directions.sort(key=gain.get, reverse=True)
        risk: Dict[int, Tuple[bool, bool, int]] = {}
        def cave_risk(index: int) -> Tuple[bool, bool, int]:
            dx, dz = self._dirs[index]
            return self._assess_direction_cave_risk(bb, fx, fy + int(ascending), fz, dx, dz, descending=descending)

        if (forward is None or not state) and (avoid_caves or self._is_mining_underground(bb, fx, fy, fz)):
            risk = {i: cave_risk(i) for i in directions}
            directions = sorted(directions, key=risk.get)
        for index in directions:
            record_heading = forward if forward is not None and index not in starting_faces else index
            record_step = forward is not None or (not state and not self.DIRECTED_APPROACH)
            self._dir_idx = index
            dx, dz = self._dirs[index]
            next_y = fy + int(ascending) - int(descending)
            next_cell = (fx + dx, next_y, fz + dz)
            if next_cell in self._blocked_approaches:
                self._dir_idx += 1
                continue
            if next_cell in self._visited_air and (
                self._survey_ore is None or dist3(next_cell, self._survey_ore) >= dist3((fx, fy, fz), self._survey_ore)
            ):
                self._dir_idx += 1
                continue
            check_cells = [(fx + dx, next_y + 1, fz + dz), next_cell]
            if descending:
                check_cells.insert(0, (fx + dx, fy + 1, fz + dz))
            elif ascending:
                check_cells.insert(0, (fx, fy + 2, fz))
            floor_cell = (fx + dx, next_y - 1, fz + dz)
            ceiling = [(fx, fy + 3, fz), (fx + dx, fy + 3, fz + dz)] if ascending else []
            fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, check_cells + [floor_cell] + ceiling, max_age=3.0)
            if ascending and any(not fetched.get(c) or fetched[c].name in GRAVITY_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS
                                 for c in ceiling):
                continue
            if any(not (ent := fetched.get(cell)) or ent.name == "bedrock" for cell in check_cells):
                continue
            crowns = [(fx + dx, max(fy, next_y) + 1, fz + dz)]
            if ascending:
                crowns.append((fx, fy + 2, fz))
            if self._dig.guard_mine_roof and any(
                self.ctx.gateway.mining_roof_hazard(bb.dimension, crown, standing=origin, entities=bb.entities)
                for crown in crowns
            ):
                continue
            floor_ent = fetched.get(floor_cell)
            if next_y == fy and floor_ent is not None and floor_ent.name in AIR_BLOCKS:
                fill = self._fill_level_gap(bb, (fx, fy, fz), dx, dz, require_rock_face=avoid_caves)
                if fill is not None:
                    return fill
                self._dir_idx += 1
                continue
            if avoid_caves:
                hard, breached, volume = risk.get(index) or cave_risk(index)
                if hard:
                    self._dir_idx += 1
                    continue
                if not allow_small_cave and breached:
                    self._dir_idx += 1
                    continue
                if allow_small_cave and breached and volume > self.CAVE_SMALL_ALLOW_MAX:
                    self._dir_idx += 1
                    continue
            if floor_ent is not None and floor_ent.name in WATER_BLOCKS:
                plug_res = self._try_plug_water_cell(bb, floor_cell)
                if plug_res in {"RUNNING", "UNKNOWN"}:
                    return plug_res
                self._dir_idx += 1
                if plug_res == "FAILED_WRITE":
                    return "RUNNING"
                continue
            if floor_ent is None or floor_ent.name in NON_SOLID_BLOCKS or floor_ent.name in HAZARD_BLOCKS:
                self._dir_idx += 1
                continue
            blocked_by_hazard = False
            for cell in check_cells:
                ent = fetched.get(cell)
                if ent is not None and ent.name not in (PASS_THROUGH_BLOCKS - HAZARD_BLOCKS):
                    if ent.name in WATER_BLOCKS:
                        plug_res = self._try_plug_water_cell(bb, cell)
                        if plug_res in {"RUNNING", "UNKNOWN"}:
                            return plug_res
                        blocked_by_hazard = True
                        if plug_res == "FAILED_WRITE":
                            self._dir_idx += 1
                            return "RUNNING"
                        break
                    is_target = ent.name in gather_types
                    if not self._is_safe_to_dig(bb, cell, allow_shallow_floor_water=False):
                        blocked_by_hazard = True
                        break
                    if self._gravity_clear_cell is None:
                        grav_probe = [cell, (cell[0], cell[1] + 1, cell[2]), (cell[0], cell[1] + 2, cell[2])]
                        grav_map = self.ctx.gateway.prefetch_blocks(bb.dimension, grav_probe, max_age=1.0)
                        if any((g := grav_map.get(c)) is not None and g.name in GRAVITY_BLOCKS for c in grav_probe):
                            self._gravity_clear_cell = cell
                            self._gravity_clear_next_cell = next_cell
                            self._gravity_clear_top_y = (fy + 2) if descending else (next_y + 2)
                            self._gravity_clear_count = 1
                            self._gravity_wait_ticks = 0
                    d_out = self._dig.dig_block(bb, cell, collect=is_target or clear_collect)
                    if d_out.status != "FAILED_LOCAL":
                        if d_out.status == "OK" and record_step:
                            if ignore_heading and state and index != state.get("heading"):
                                tunnel_heading.switch_heading(bb, self.ctx.gateway, index)
                                self._primary_dir_idx = index
                            else:
                                tunnel_heading.note_step(bb, self.ctx.gateway, record_heading, index, fx, fz)
                        return "RUNNING" if d_out.status in {"OK", "PROGRESSED"} else d_out.status
                    if d_out.reason not in {"interrupted", "not_ready", "dead"}:
                        grav_hit = self._detect_blocking_gravity(bb, fx, fy, fz, check_cells)
                        if grav_hit is not None:
                            self._gravity_clear_cell = grav_hit
                            self._gravity_clear_next_cell = next_cell
                            self._gravity_clear_top_y = (fy + 2) if descending else (next_y + 2)
                            self._gravity_clear_count = 0
                            self._gravity_wait_ticks = 0
                            bb.last_action_outcome = "mine:arm_gravity_clear"
                            return "RUNNING"
                        self._blocked_approaches.add(next_cell)
                    if bb.writes_this_tick:
                        return "RUNNING"
                    blocked_by_hazard = True
                    break
            if blocked_by_hazard:
                self._dir_idx += 1
                continue
            n_out = self._nav.step_to(bb, (fx + dx + 0.5, float(next_y), fz + dz + 0.5), tolerance=0.35,
                                      avoid_block_breaking=lambda _: True)
            if n_out.status != "FAILED_LOCAL":
                if n_out.status in {"OK", "PROGRESSED"} and record_step:
                    if ignore_heading and state and index != state.get("heading"):
                        tunnel_heading.switch_heading(bb, self.ctx.gateway, index)
                        self._primary_dir_idx = index
                    else:
                        tunnel_heading.note_step(bb, self.ctx.gateway, record_heading, index, fx, fz)
                        self._primary_dir_idx = tunnel_heading.course(bb, self.ctx.gateway)["heading"]
                return "RUNNING" if n_out.status in {"OK", "PROGRESSED"} else n_out.status
            if n_out.reason not in {"interrupted", "not_ready", "dead"}:
                grav_hit = self._detect_blocking_gravity(bb, fx, fy, fz, check_cells)
                if grav_hit is not None:
                    self._gravity_clear_cell = grav_hit
                    self._gravity_clear_next_cell = next_cell
                    self._gravity_clear_top_y = (fy + 2) if descending else (next_y + 2)
                    self._gravity_clear_count = 0
                    self._gravity_wait_ticks = 0
                    bb.last_action_outcome = "mine:arm_gravity_clear"
                    return "RUNNING"
                self._blocked_approaches.add(next_cell)
            if bb.writes_this_tick:
                return "RUNNING"
        return None

    def _handle_gravity_clear(
        self,
        bb: Blackboard,
        fx: int,
        fy: int,
        fz: int,
        gather_types: set[str],
        clear_collect: bool,
    ) -> Optional[str]:
        """Re-dig a gravel/sand column until it settles, never stepping under falling blocks."""
        if self._gravity_clear_cell is None:
            return None
        cx, cy, cz = self._gravity_clear_cell
        if dist3(bb.pos, (cx + 0.5, cy + 0.5, cz + 0.5)) > 4.5:
            self._reset_gravity_state()
            return None
        col = [(cx, cy, cz), (cx, cy + 1, cz), (cx, cy + 2, cz), (cx, cy + 3, cz)]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, col, max_age=-1.0)
        cell_ent = fetched.get(col[0])
        if cell_ent is None:
            self._reset_gravity_state()
            return None

        def _dig(target: Coord3, collect: bool) -> str:
            out = self._dig.dig_block(bb, target, collect=collect)
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            if out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                return "RUNNING"
            if out.status == "FAILED_LOCAL" and out.reason not in {"interrupted", "not_ready", "dead"}:
                self._blocked_approaches.add(self._gravity_clear_next_cell or target)
                self._reset_gravity_state()
            return "RUNNING" if bb.writes_this_tick else ""

        if cell_ent.name not in PASS_THROUGH_BLOCKS or cell_ent.name in GRAVITY_BLOCKS:
            if cell_ent.name in HAZARD_BLOCKS or cell_ent.name in LIQUID_BLOCKS:
                self._reset_gravity_state()
                return None
            if self._gravity_clear_count >= self.MAX_GRAVITY_CLEARS:
                if self._gravity_clear_next_cell is not None:
                    self._blocked_approaches.add(self._gravity_clear_next_cell)
                self._reset_gravity_state()
                return None
            self._gravity_clear_count += 1
            self._gravity_wait_ticks = 0
            res = _dig(col[0], cell_ent.name in gather_types or clear_collect)
            return res or None
        above1, above2 = fetched.get(col[1]), fetched.get(col[2])
        a1_grav = above1 is not None and above1.name in GRAVITY_BLOCKS
        a2_grav = (
            above1 is not None and above1.name in PASS_THROUGH_BLOCKS
            and above2 is not None and above2.name in GRAVITY_BLOCKS
        )
        if a1_grav or a2_grav:
            if self._gravity_wait_ticks < 2:
                self._gravity_wait_ticks += 1
                bb.last_action_outcome = "mine:waiting_gravity_settle"
                return "RUNNING"
            if a1_grav:
                if self._gravity_clear_count >= self.MAX_GRAVITY_CLEARS:
                    if self._gravity_clear_next_cell is not None:
                        self._blocked_approaches.add(self._gravity_clear_next_cell)
                    self._reset_gravity_state()
                    return None
                self._gravity_clear_count += 1
                self._gravity_wait_ticks = 0
                res = _dig(col[1], clear_collect)
                return res or None
            self._reset_gravity_state()
            return None
        top_y = self._gravity_clear_top_y if self._gravity_clear_top_y is not None else cy + 2
        self._pending_roof_check = (cx, top_y, cz)
        self._reset_gravity_state()
        return None

    def _try_cap_exposed_roof(self, bb: Blackboard, fx: int, fy: int, fz: int) -> Optional[str]:
        """Cap a cleared shaft whose ceiling opens straight to the sky so surface mobs cannot drop in."""
        if self._pending_roof_check is None or bb.writes_this_tick >= 1:
            return None
        cx, top_y, cz = self._pending_roof_check
        surface_y = nearby_surface_height(bb, self.ctx.gateway)
        span = min(12, max(4, surface_y + 2 - top_y))
        col = [(cx, top_y + dy, cz) for dy in range(0, span)]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, col, max_age=1.0)
        exposed = all((e := fetched.get(c)) is not None and e.name in (AIR_BLOCKS | LEAF_BLOCKS) for c in col)
        if not exposed:
            self._pending_roof_check = None
            return None
        cap_cell = (cx, top_y, cz)
        if (
            cap_cell in self._protected_treads
            or cap_cell in {(fx, fy, fz), (fx, fy + 1, fz)}
            or dist3(bb.pos, (cx + 0.5, top_y + 0.5, cz + 0.5)) > 4.5
            or self.ctx.gateway.unreachable.is_blocked(bb.dimension, cap_cell, "place")
        ):
            self._pending_roof_check = None
            return None
        scaffold = pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS)
        if scaffold is None:
            self._pending_roof_check = None
            return None
        out = self._place.place_at(bb, scaffold, cap_cell)
        if out.status in {"OK", "FAILED_LOCAL"}:
            self._pending_roof_check = None
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        return "RUNNING" if (out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick) else None

    def _select_in_place_replacement_pickaxe(self, bb: Blackboard, min_tier: str) -> Optional[str]:
        """Return pickaxe item name to craft in place underground if wood + material exist, else None."""
        inv = bb.inventory_counts
        has_table = inv.get("crafting_table", 0) >= 1 or self._craft.find_nearby_table(bb) is not None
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

    def _check_underground_tool_and_wood_guard(self, bb: Blackboard, fy: int, min_tier: str) -> Optional[str]:
        """Enforce underground low-wood warning/abort and depth-scaled pickaxe return margin."""
        return check_underground_tool_and_wood_guard(
            self,
            self.ctx,
            self.catalogue,
            bb,
            fy,
            min_tier,
            target_y=self.target_y,
            durability_fn=_pickaxe_effective_durability,
            craft_pick_fn=self._select_in_place_replacement_pickaxe,
        )

    def _handle_active_tool_or_surface_child(self, bb: Blackboard) -> Optional[str]:
        """Finish or advance active return_to_surface / pickaxe AcquireItemTask children."""
        return handle_active_tool_or_surface_child(
            self,
            bb,
            durability_fn=_pickaxe_effective_durability,
        )

    def _scan_opportunistic_lava_cave(self, bb: Blackboard, fy: int) -> None:
        if fy > 36 or self._steps_since_lava_scan < self.LAVA_SCAN_INTERVAL:
            return
        self._steps_since_lava_scan = 0
        rows = self.ctx.gateway.scan_blocks(
            bb.dimension, ["lava"], radius=48, limit=12, properties={"level": 0}
        )
        sources: List[Tuple[float, Coord3]] = []
        for row in rows:
            pos = row.get("pos")
            props = row.get("properties") or {}
            if not isinstance(pos, (list, tuple)) or len(pos) != 3:
                continue
            if str(props.get("level", "0")) != "0":
                continue
            lc = (int(pos[0]), int(pos[1]), int(pos[2]))
            sources.append((dist3(bb.pos, (lc[0] + 0.5, lc[1] + 0.5, lc[2] + 0.5)), lc))
        if not sources:
            return
        sources.sort(key=lambda pair: pair[0])
        db = self.ctx.gateway.db
        save_anchor_landmark(db, bb, "last_lava_cave_anchor", "lava_cave", sources[0][1], writer="mining")
        if db is None or not hasattr(db, "save_landmark"):
            return
        saved: List[Coord3] = []
        if hasattr(db, "list_landmarks"):
            for r in db.list_landmarks(bb.dimension, kind="lava_cave"):
                rname = str(r.get("name") or "")
                rpos = r.get("pos")
                if rname.startswith("lava_cave_") and isinstance(rpos, (list, tuple)) and len(rpos) == 3:
                    saved.append((int(rpos[0]), int(rpos[1]), int(rpos[2])))
        for _, lc in sources:
            if any(dist3(lc, prev) <= 16.0 for prev in saved):
                continue
            saved.insert(0, lc)
            saved = saved[:3]
        for idx, lc in enumerate(saved[:3]):
            db.save_landmark(bb.dimension, "lava_cave", f"lava_cave_{idx}", lc)

    def _evaluate_descent_site(self, bb: Blackboard, sx: int, sy: int, sz: int) -> Optional[int]:
        """Return a clean cardinal dir_idx at (sx, sy, sz) with dry surface ring and solid 6-step subsurface."""
        ring_coords: List[Coord3] = [
            (sx + ox, sy + oy, sz + oz)
            for ox in range(-3, 4)
            for oz in range(-3, 4)
            for oy in (-1, 0, 1)
        ]
        ring_map = self.ctx.gateway.prefetch_blocks(bb.dimension, ring_coords, max_age=3.0)
        floor = ring_map.get((sx, sy - 1, sz))
        feet = ring_map.get((sx, sy, sz))
        head = ring_map.get((sx, sy + 1, sz))
        walkable_air = PASS_THROUGH_BLOCKS - HAZARD_BLOCKS - LIQUID_BLOCKS
        if (
            floor is None or floor.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS | LEAF_BLOCKS)
            or feet is None or feet.name not in walkable_air
            or head is None or head.name not in walkable_air
        ):
            return None
        if any(
            (e := ring_map.get(c)) is not None and e.name in (WATER_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS)
            for c in ring_coords
        ):
            return None
        if self.ctx.gateway.has_cave_below_column(bb.dimension, sx, sy, sz, depth=16) is True:
            return None

        probe_coords: List[Coord3] = []
        dir_cells: List[Tuple[int, List[Coord3], List[Coord3]]] = []
        for idx, (dx, dz) in enumerate(self._dirs):
            lx, lz = -dz, dx
            all_cells: List[Coord3] = []
            subsurface_cells: List[Coord3] = []
            for step in range(1, 7):
                cx, cy, cz = sx + step * dx, sy - step, sz + step * dz
                step_cells = [
                    (cx, cy - 1, cz),
                    (cx, cy, cz),
                    (cx, cy + 1, cz),
                    (cx, cy + 2, cz),
                    (cx + lx, cy, cz + lz),
                    (cx - lx, cy, cz - lz),
                ]
                all_cells.extend(step_cells)
                if step >= 2:
                    subsurface_cells.extend(step_cells)
            probe_coords.extend(all_cells)
            dir_cells.append((idx, all_cells, subsurface_cells))

        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe_coords, max_age=3.0)
        for idx, all_cells, subsurface_cells in dir_cells:
            if any(
                (e := fetched.get(c)) is not None and e.name in (WATER_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS)
                for c in all_cells
            ):
                continue
            air_below = sum(
                1 for c in subsurface_cells
                if (e := fetched.get(c)) is not None and e.name in AIR_BLOCKS
            )
            if air_below >= 4:
                continue
            return idx
        return None

    def _select_clean_descent_site(self, bb: Blackboard, fx: int, fy: int, fz: int) -> Optional[str]:
        """Ensure a new surface shaft starts on low, dry flat ground without water or shallow caves below."""
        if self._descent_site_verified:
            return None
        if self._descent_site_target is None:
            cur_dir = self._evaluate_descent_site(bb, fx, fy, fz)

            offsets = (
                (4, 0), (-4, 0), (0, 4), (0, -4),
                (4, 4), (-4, 4), (4, -4), (-4, -4),
                (8, 0), (-8, 0), (0, 8), (0, -8),
                (12, 0), (-12, 0), (0, 12), (0, -12),
            )
            surf_probe: List[Coord3] = [
                (fx + ox, fy + dy, fz + oz)
                for ox, oz in offsets
                for dy in range(-5, 4)
            ]
            surf_map = self.ctx.gateway.prefetch_blocks(bb.dimension, surf_probe, max_age=3.0)
            walkable_air = PASS_THROUGH_BLOCKS - HAZARD_BLOCKS - LIQUID_BLOCKS
            best: Optional[Tuple[int, float, Coord3, int]] = None
            for ox, oz in offsets:
                sx, sz = fx + ox, fz + oz
                for dy in (-4, -3, -2, -5, -1, 0, 1, 2):
                    sy = fy + dy
                    fl = surf_map.get((sx, sy - 1, sz))
                    ft = surf_map.get((sx, sy, sz))
                    hd = surf_map.get((sx, sy + 1, sz))
                    if (
                        fl is not None and fl.name not in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS | LEAF_BLOCKS)
                        and ft is not None and ft.name in walkable_air
                        and hd is not None and hd.name in walkable_air
                    ):
                        d_idx = self._evaluate_descent_site(bb, sx, sy, sz)
                        if d_idx is not None:
                            dist = dist2_xz((fx, fy, fz), (sx, sy, sz))
                            key = (sy, dist)
                            if best is None or key < (best[0], best[1]):
                                best = (sy, dist, (sx, sy, sz), d_idx)
                        break
            if cur_dir is not None and (best is None or best[0] > fy - 2):
                self._dir_idx = cur_dir
                self._primary_dir_idx = cur_dir % len(self._dirs)
                self._descent_site_verified = True
                return None
            if best is None:
                self._descent_site_verified = True
                return None
            self._descent_site_target = best[2]
            self._dir_idx = best[3]
            self._primary_dir_idx = best[3] % len(self._dirs)

        tx, ty, tz = self._descent_site_target
        if dist3(bb.pos, (tx + 0.5, float(ty), tz + 0.5)) <= 1.5 or self._descent_site_attempts >= 6:
            self._descent_site_verified = True
            self._descent_site_target = None
            self._surface_anchor_saved = False
            if bb.writes_this_tick >= 1:
                return "RUNNING"
            return None

        self._descent_site_attempts += 1
        nav = self._nav.step_to(bb, (tx + 0.5, float(ty), tz + 0.5), tolerance=1.2)
        if nav.status == "UNKNOWN":
            return "UNKNOWN"
        if nav.status == "OK":
            self._descent_site_verified = True
            self._descent_site_target = None
            self._surface_anchor_saved = False
            return "RUNNING" if bb.writes_this_tick >= 1 else None
        if nav.status == "PROGRESSED":
            return "RUNNING"
        self._descent_site_target = None
        self._descent_site_verified = True
        return "RUNNING" if bb.writes_this_tick >= 1 else None

    def _seed_greedy_vein(self, cell: Coord3) -> None:
        """Record an exposed ore cell's 26-neighborhood for bounded safe vein completion."""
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

    def _step_greedy_vein(self, bb: Blackboard, gather: Any, is_ug: bool) -> str:
        """Finish safely reachable adjacent matching ore blocks in the active vein before exiting."""
        drop_out = self._dig.pickup_pending_drop(bb)
        if drop_out is not None:
            if drop_out.status == "UNKNOWN":
                return "UNKNOWN"
            if drop_out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick >= 1:
                return "RUNNING"

        max_vein_digs = 16 if self.item == "coal" else 12
        min_tier = gather.min_pickaxe or "wooden_pickaxe"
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
            self.item not in GREEDY_ORE_ITEMS
            or self._greedy_vein_anchor is None
            or self._greedy_vein_dug >= max_vein_digs
            or bb.health < 12.0
            or hostile_near
            or (gather.min_pickaxe and not _has_pickaxe_tier(inv, gather.min_pickaxe))
            or _pickaxe_effective_durability(bb, min_tier) <= 8
            or bag_blocked
            or dist3(bb.pos, self._greedy_vein_anchor) > 7.0
        ):
            self._clear_greedy_vein()
            return "COMPLETED"

        under_feet = (fx, fy - 1, fz)
        protected = self._protected_treads | set(bb.get("protected_cells") or ()) | {under_feet}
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
        for c in ores:
            if self.vein_behind_wall(bb, c) or not self._is_safe_to_dig(
                bb, c, allow_shallow_floor_water=False, avoid_cave_breach=is_ug
            ):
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
        gather = self.catalogue.gathering.get(self.item)
        if gather is None:
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, self.item, self.count))

        fx, fy, fz = block_coord(bb.pos)
        self._ensure_trail_loaded(bb)

        child_res = self._handle_active_tool_or_surface_child(bb)
        if child_res is not None:
            return child_res

        if bb.inventory_counts.get(self.item, 0) >= self.count:
            if self._greedy_vein_active:
                return self._step_greedy_vein(bb, gather, self._is_mining_underground(bb, fx, fy, fz))
            return "COMPLETED"

        inv = bb.inventory_counts
        min_tier = gather.min_pickaxe or "wooden_pickaxe"

        # 0) Underground real-time tool-break stop-loss (fy < 54): craft replacement in place or return to surface
        guard_res = self._check_underground_tool_and_wood_guard(bb, fy, min_tier)
        if guard_res is not None:
            return guard_res

        # 1) Ensure pickaxe tier (>= min_pickaxe, never downgrade iron_pickaxe -> stone_pickaxe!)
        if gather.min_pickaxe and not _has_pickaxe_tier(inv, gather.min_pickaxe):
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, gather.min_pickaxe, 1))

        food_stock = sum(inv.get(name, 0) for name in FOOD_ITEMS if name != "rotten_flesh")
        tod = int(bb.status.get("time_of_day", 1000)) % 24000
        daylight = bb.dimension == "overworld" and tod < 12000
        needs_surface_food = (self.item in _DEEP_OPPORTUNISTIC_ITEMS and daylight and fy >= 32
                              and not bb.get("forbid_surface_return")
                              and bb.health <= 6 and bb.food < 18 and food_stock == 0)
        if needs_surface_food:
            exit_y = max(nearby_surface_height(bb, self.ctx.gateway), fy + 2)
            if is_underground(bb, self.ctx.gateway, min_surface_y=exit_y):
                return self.run_child(bb, ReturnToSurfaceTask(self.ctx, target_y=exit_y))

        # Stock two meals before a deep descent when animals are already near the entrance (skip optional hunt near dusk).
        if (
            self.item in _DEEP_OPPORTUNISTIC_ITEMS and (fy >= 58 or needs_surface_food) and daylight
            and (tod < 11500 or needs_surface_food)
            and time.monotonic() >= self._next_food_check and food_stock < 2
        ):
            recent = bb.get("last_pasture_search")
            searched_nearby = recent and recent[0] == bb.dimension and dist3(bb.pos, recent[1]) <= 32 and time.monotonic() < recent[2]
            hunting = isinstance(self._active_child, HuntFoodTask)
            search = ((bb.food <= 12 or needs_surface_food) and not hunting and not searched_nearby
                      and not is_underground(bb, self.ctx.gateway, min_surface_y=fy + 1))
            animals = nearby_food_animals(bb)
            needs_food = bb.health <= 16 or bb.food <= 14 or needs_food_to_regenerate(bb.health, bb.food)
            hunt_nearby = animals and (needs_food or (
                self.target_y <= 32 and not is_underground(bb, self.ctx.gateway, min_surface_y=fy + 1)
            ))
            if hunting or search or hunt_nearby:
                if search:
                    bb.set("last_pasture_search", (bb.dimension, bb.pos, time.monotonic() + 180.0), writer="mining")
                outcome = self.run_child(bb, HuntFoodTask(self.ctx, min_food_items=2, search_pasture=bool(search)))
                if outcome in {"UNKNOWN", "RUNNING"}:
                    return outcome
                self._clear_child(bb)
                self._next_food_check = time.monotonic() + 60
                if bb.writes_this_tick:
                    return "RUNNING"

        if needs_surface_food:
            bb.last_failure_reason = "mine:critical_food_unavailable"
            return "NEEDS_AI"

        # 1b) Surface descent prep (fy >= 58, target_y <= 32): >= 64 plank-eq / 16 logs (128 / 32 logs when target_y < 0)
        if fy >= 58 and self.target_y <= 32 and self.item in _DEEP_OPPORTUNISTIC_ITEMS:
            prep_res = ensure_surface_descent_wood(
                self,
                self.ctx,
                self.catalogue,
                bb,
                fy,
                RECOMMENDED_DEEP_WOOD_EQ if self.target_y < 0 else MIN_DESCENT_WOOD_EQ,
            )
            if prep_res is not None:
                return prep_res

        diamond_descent = self.item == "diamond" and self.target_y < fy <= 16
        iron_descent = self.item == "raw_iron" and self.target_y < fy < 58
        if diamond_descent or iron_descent:
            self._orient_tunnel_to_ore(bb, (fx, fy, fz), gather.block_types)

        # 1c) Deep deepslate gate (target_y < 0 and fy >= 0)
        if self.target_y < 0 and fy >= 0:
            wood_eq = wood_equivalents(inv)
            plank_potential = convertible_planks(inv)
            # Four loose planks can supply the bench while sixteen remain for the descent.
            bench_available = inv.get("crafting_table", 0) > 0 or plank_potential >= 20
            has_stone_plus_pick = any(inv.get(p, 0) > 0 for p in _qualifying_pickaxes("stone_pickaxe"))
            equipped_at_depth = (
                bench_available and has_stone_plus_pick
                and (inv.get("coal", 0) + inv.get("charcoal", 0) > 0 or inv.get("torch", 0) >= 4)
                and (fy <= 16 or (fy < 54 and inv.get("stick", 0) >= 2
                                  and is_underground(bb, self.ctx.gateway)))
            )
            required_wood = 16 if equipped_at_depth else 32
            # Six logs cover a replacement bench, handles and fuel while the second pick works.
            if (not equipped_at_depth and 24 <= plank_potential < 32 and inv.get("stone_pickaxe", 0)
                    and is_underground(bb, self.ctx.gateway)):
                required_wood = 24
            if wood_eq < required_wood:
                if (
                    self._active_child is not None
                    and self._active_child.name.startswith("acquire:")
                    and self._active_child.name.split("x", 1)[0][8:] in OVERWORLD_LOG_TYPES
                ):
                    return self.run_child(bb, self._active_child)
                log_name, _ = nearest_overworld_log(self.ctx, bb)
                need_logs = max(1, (required_wood - wood_eq + 3) // 4)
                return self.run_child(
                    bb,
                    AcquireItemTask(self.ctx, self.catalogue, log_name, inv.get(log_name, 0) + need_logs),
                )
            iron_picks = sum(inv.get(p, 0) for p in _qualifying_pickaxes("iron_pickaxe"))
            iron_dur = _pickaxe_effective_durability(bb, "iron_pickaxe")
            # A miner carrying a replacement kit can reassess after entering deepslate.
            first_landing = max(self.target_y, -8)
            descent_durability = min(220, 3 * (fy - first_landing) + 24) if equipped_at_depth else 220
            if equipped_at_depth and diamond_descent and self._survey_ore is not None:
                ox, oy, oz = self._survey_ore
                steps_to_vein = abs(ox - fx) + abs(oy - fy) + abs(oz - fz)
                descent_durability = min(descent_durability, 3 * steps_to_vein + 12)
            iron_ready = (iron_picks >= 2) or (iron_dur >= descent_durability) or (iron_picks >= 1 and inv.get("iron_ingot", 0) >= 3)
            if not iron_ready:
                return self.run_child(
                    bb,
                    AcquireItemTask(self.ctx, self.catalogue, "iron_pickaxe", inv.get("iron_pickaxe", 0) + 1),
                )
            if inv.get("crafting_table", 0) < 1 and plank_potential < 8:
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "crafting_table", 1))

        if fy >= 58 and self.target_y <= 32 and self.item in _DEEP_OPPORTUNISTIC_ITEMS:
            station_res = ensure_surface_portable_stations(
                self, self.ctx, self.catalogue, bb, fy, need_furnace=True
            )
            if station_res is not None:
                return station_res

        # Clear stale acquire child (e.g. wood-gather satisfied by another species) once all prep gates pass
        if self._active_child is not None and self._active_child.name.startswith("acquire:"):
            child_item = self._active_child.name.split("x", 1)[0][8:]
            if child_item in OVERWORLD_LOG_TYPES:
                self._clear_child(bb)

        self._update_mining_anchors(bb, fx, fy, fz)
        is_ug = self._is_mining_underground(bb, fx, fy, fz)
        self._dig.guard_mine_roof = is_ug
        self._record_step_and_protect(fx, fy, fz, underground=is_ug)
        progress_y = self.target_y
        if self.item == "gravel" and self._survey_ore is not None:
            progress_y = min(progress_y, self._survey_ore[1])
        bb.set("active_mining_level", (bb.tick_index, bb.dimension, self.item, fy, progress_y), writer=self.name)
        self._sync_trail_to_bb_and_db(bb)
        self._scan_opportunistic_lava_cave(bb, fy)

        grav_clear_collect = (
            bb.inventory_counts.get("cobblestone", 0) + bb.inventory_counts.get("cobbled_deepslate", 0)
        ) < 8
        if self._gravity_clear_cell is None and is_ug:
            overhead_grav = self._detect_blocking_gravity(bb, fx, fy, fz)
            if overhead_grav is not None:
                self._gravity_clear_cell = overhead_grav
                self._gravity_clear_next_cell = None
                self._gravity_clear_top_y = fy + 2
                self._gravity_clear_count = 0
                self._gravity_wait_ticks = 0
        grav_res = self._handle_gravity_clear(bb, fx, fy, fz, set(gather.block_types), grav_clear_collect)
        if grav_res is not None:
            return grav_res
        if (
            is_ug
            and inv.get("bucket", 0) >= 1
            and inv.get("water_bucket", 0) < 1
            and bb.writes_this_tick == 0
            and self._steps_since_water_bucket_scan >= 6
        ):
            self._steps_since_water_bucket_scan = 0
            wrows = self.ctx.gateway.scan_blocks(
                bb.dimension, ["water"], radius=4, limit=4, properties={"level": 0}
            )
            for row in wrows:
                wpos = row.get("pos")
                wprops = row.get("properties") or {}
                if not isinstance(wpos, (list, tuple)) or len(wpos) != 3:
                    continue
                if str(wprops.get("level", "0")) != "0":
                    continue
                wcell = (int(wpos[0]), int(wpos[1]), int(wpos[2]))
                if self.ctx.gateway.unreachable.is_blocked(bb.dimension, wcell, "fluid_pickup"):
                    continue
                w_out = self._fluid.pickup_liquid(bb, wcell, from_current_stance=True)
                if w_out.status == "UNKNOWN":
                    return "UNKNOWN"
                if w_out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                    return "RUNNING"
        roof_res = self._try_cap_exposed_roof(bb, fx, fy, fz)
        if roof_res is not None:
            return roof_res

        torch_res = self._try_place_torch(bb, fx, fy, fz)
        if torch_res is not None:
            return torch_res

        breach_res = self._try_seal_tunnel_breach(bb, fx, fy, fz)
        if breach_res is not None:
            return breach_res

        # 2) Close dry-only ore veins near active tunnel (avoid pulling bot into open wet caves)
        out = self._dig.dig_nearest_of_types(
            bb,
            gather.block_types,
            radius=self.CLOSE_ORE_RADIUS,
            collect=True,
            max_dy=self.CLOSE_ORE_MAX_DY,
            candidate_filter=lambda c: not self.vein_behind_wall(bb, c)
            and self._is_safe_to_dig(bb, c, allow_shallow_floor_water=False, avoid_cave_breach=is_ug),
        )
        if out.status in {"OK", "PROGRESSED"}:
            if out.status == "OK" and self.item in GREEDY_ORE_ITEMS and self._dig.last_dug_cell is not None:
                self._seed_greedy_vein(self._dig.last_dug_cell)
            return "RUNNING"
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        if bb.writes_this_tick >= 1:
            return "RUNNING"

        seal = self._seal_ore_water_face(bb, gather.block_types)
        if seal is not None:
            return seal

        opp = self._mine_opportunistic_ores(bb, fy)
        if opp is not None:
            return opp

        # 2.5) Above y >= 58: try primary + up to 3 saved (surface_entry, mine_shaft) pairs before digging a new shaft
        if fy >= 58 and not self._tried_mine_shaft:
            db = self.ctx.gateway.db
            primary_entry = load_anchor_landmark(db, bb, "last_surface_anchor", "surface_entry", writer="mining")
            primary_shaft = load_anchor_landmark(db, bb, "last_mine_anchor", "mine_shaft", writer="mining")
            candidates: List[Tuple[Optional[Coord3], Optional[Coord3]]] = []
            if primary_entry is not None or primary_shaft is not None:
                candidates.append((primary_entry, primary_shaft))
            for slot_e, slot_s in self._load_shaft_slots(db, bb.dimension):
                if (slot_e, slot_s) not in candidates:
                    candidates.append((slot_e, slot_s))

            def _shaft_safe_from_deaths(c_entry: Optional[Coord3], c_shaft: Optional[Coord3]) -> bool:
                if bb.shield_equipped or inv.get("shield") or db is None:
                    return True
                ref = c_entry or c_shaft
                if ref is None or dist2_xz(bb.pos, ref) > 64 or fy < ref[1] - 8:
                    return True
                cutoff = time.time() - 180.0
                for row in db.list_landmarks(bb.dimension, "death_drop"):
                    if row["updated_at"] < cutoff:
                        continue
                    dpos = row["pos"]
                    near_mouth = c_entry is not None and dist3(dpos, c_entry) <= 6.0
                    near_shaft = c_shaft is not None and dist3(dpos, c_shaft) <= 6.0
                    underground_in_shaft = dpos[1] < 54 and (
                        (c_entry is not None and dist2_xz(dpos, c_entry) <= 32.0)
                        or (c_shaft is not None and dist2_xz(dpos, c_shaft) <= 32.0)
                    )
                    if near_mouth or near_shaft or underground_in_shaft:
                        return False
                return True

            def _advance_shaft_candidate() -> None:
                self._shaft_candidate_idx += 1
                self._entry_reached = False
                self._mine_shaft_stalls = 0
                self._mine_shaft_last_pos = None

            reuse_target: Optional[Coord3] = None
            entering_mouth = False
            selected_pair: Optional[Tuple[Optional[Coord3], Optional[Coord3]]] = None

            while self._shaft_candidate_idx < len(candidates):
                c_entry, c_shaft = candidates[self._shaft_candidate_idx]
                if not _shaft_safe_from_deaths(c_entry, c_shaft):
                    bb.log_event(self.name, "avoided_recent_death_at_shaft", str(c_entry or c_shaft))
                    if self._shaft_candidate_idx == 0:
                        self._avoided_primary_shaft = True
                    _advance_shaft_candidate()
                    continue
                entry_in_range = c_entry is not None and dist3(bb.pos, c_entry) <= 160.0
                shaft_in_range = c_shaft is not None and dist3(bb.pos, c_shaft) <= 160.0
                if not entry_in_range and not shaft_in_range:
                    _advance_shaft_candidate()
                    continue
                entry_blocked = c_entry is not None and (
                    self.ctx.gateway.unreachable.is_blocked(bb.dimension, c_entry, "navigate")
                    or self.ctx.gateway.unreachable.is_blocked(bb.dimension, c_entry, "move_to")
                )
                shaft_blocked = c_shaft is not None and (
                    self.ctx.gateway.unreachable.is_blocked(bb.dimension, c_shaft, "navigate")
                    or self.ctx.gateway.unreachable.is_blocked(bb.dimension, c_shaft, "move_to")
                )
                if (entry_blocked or not entry_in_range) and (shaft_blocked or not shaft_in_range):
                    _advance_shaft_candidate()
                    continue

                rt_cand: Optional[Coord3] = None
                ent_mouth = False
                already_underground = (
                    c_entry is not None
                    and fy <= c_entry[1] - 2
                    and is_underground(bb, self.ctx.gateway, min_surface_y=c_entry[1])
                )
                if c_entry is not None and not self._entry_reached and entry_in_range and not entry_blocked:
                    below_mouth = (c_shaft is not None and c_shaft[1] < fy <= c_entry[1] - 4
                                   and dist2_xz(bb.pos, c_entry) <= c_entry[1] - fy + 8
                                   and is_underground(bb, self.ctx.gateway, min_surface_y=c_entry[1]))
                    if dist3(bb.pos, c_entry) <= 3.0 or below_mouth or already_underground:
                        self._entry_reached = True
                        self._mine_shaft_stalls = 0
                        self._mine_shaft_last_pos = None
                    else:
                        rt_cand = c_entry
                        ent_mouth = True
                if rt_cand is None and c_shaft is not None and c_shaft[1] < fy - 1 and shaft_in_range and not shaft_blocked:
                    if self._entry_reached and self._mine_shaft_stalls >= 1:
                        open_down = self._follow_open_descent_tread(bb, fx, fy, fz, c_shaft)
                        if open_down is not None:
                            return open_down
                    rt_cand = c_shaft
                if rt_cand is None:
                    _advance_shaft_candidate()
                    continue
                reuse_target = rt_cand
                entering_mouth = ent_mouth
                selected_pair = (c_entry, c_shaft)
                break

            if reuse_target is not None:
                if self._shaft_candidate_idx > 0 and selected_pair is not None:
                    if selected_pair[0] is not None:
                        save_anchor_landmark(db, bb, "last_surface_anchor", "surface_entry", selected_pair[0], writer="mining")
                        self._cached_surface_entry = selected_pair[0]
                    if selected_pair[1] is not None:
                        save_anchor_landmark(db, bb, "last_mine_anchor", "mine_shaft", selected_pair[1], writer="mining")
                if (entering_mouth and bb.status.get("in_water") and reuse_target[1] - fy >= 4
                        and time.monotonic() >= float(bb.get("mining_shore_cooldown_until") or 0.0)):
                    # A high waypoint on the far hillside cannot serve as a swim landing.
                    bb.set("mining_shore_goal", (bb.dimension, bb.active_goal_name), writer=self.name)
                    bb.last_action_outcome = "mining:seeking_shore_before_shaft"
                    return "RUNNING"
                if self._mine_shaft_last_pos is not None and dist3(self._mine_shaft_last_pos, bb.pos) < 0.35:
                    self._mine_shaft_stalls += 1
                elif self._mine_shaft_last_pos is not None:
                    self._mine_shaft_stalls = 0
                self._mine_shaft_last_pos = bb.pos
                if self._mine_shaft_stalls >= 10:
                    _advance_shaft_candidate()
                    if self._shaft_candidate_idx >= len(candidates):
                        self._tried_mine_shaft = True
                else:
                    n_out = self._nav.step_to(bb, (reuse_target[0] + 0.5, float(reuse_target[1]), reuse_target[2] + 0.5), tolerance=2.0)
                    if n_out.status == "UNKNOWN":
                        return "UNKNOWN"
                    if n_out.status == "OK":
                        if entering_mouth:
                            self._entry_reached = True
                            self._mine_shaft_stalls = 0
                            self._mine_shaft_last_pos = None
                        else:
                            self._tried_mine_shaft = True
                        if bb.writes_this_tick >= 1:
                            return "RUNNING"
                    elif n_out.status == "PROGRESSED":
                        return "RUNNING"
                    elif n_out.status == "FAILED_LOCAL":
                        self._mine_shaft_stalls += 1
                        if self._mine_shaft_stalls >= 10:
                            _advance_shaft_candidate()
                            if self._shaft_candidate_idx >= len(candidates):
                                self._tried_mine_shaft = True
                        if bb.writes_this_tick >= 1:
                            return "RUNNING"
            else:
                self._tried_mine_shaft = True
                if self._avoided_primary_shaft or self._shaft_candidate_idx > 0:
                    self._push_shaft_slot(db, bb, (fx, fy, fz))

        # 2.6) Clean new descent site selection when opening a fresh shaft on surface
        if fy >= 58 and not is_ug and not self._descent_site_verified and self.target_y <= 48:
            site_res = self._select_clean_descent_site(bb, fx, fy, fz)
            if site_res is not None:
                return site_res

        gather_types = set(gather.block_types)
        clear_collect = (
            bb.inventory_counts.get("cobblestone", 0)
            + bb.inventory_counts.get("cobbled_deepslate", 0)
        ) < 8

        shallow = fy >= 56
        cave_modes = (
            ((True, False), (True, True), (False, False))
            if (is_ug and shallow)
            else (((True, False), (True, True)) if is_ug else ((False, False),))
        )

        detour_step = self._follow_detour(bb, (fx, fy, fz))
        if detour_step is not None:
            return detour_step

        # Also survey from the normal mining band when there was no descent survey.
        if fy <= self.target_y and (self.item in _DEEP_OPPORTUNISTIC_ITEMS or self.item == "coal"):
            self._orient_tunnel_to_ore(bb, (fx, fy, fz), gather.block_types)

        return_step = self._follow_ore_excursion_return(bb, (fx, fy, fz))
        if return_step is not None:
            return return_step
        depth = self.target_y
        if self._survey_ore is not None:
            vein_landing = self._survey_ore[1] + 1
            if self.item == "gravel":
                depth = self._survey_ore[1]
            else:
                depth = max(self.target_y, vein_landing) if diamond_descent or iron_descent else min(self.target_y, vein_landing)
        climb_to_vein = (self.item in {"raw_iron", "gravel"} and self._survey_ore is not None
                         and self._survey_ore[1] - fy > self.CLOSE_ORE_MAX_DY)
        if climb_to_vein and is_ug and self._survey_ore is not None:
            ox, _, oz = self._survey_ore
            cdx = (ox > fx) - (ox < fx)
            cdz = (oz > fz) - (oz < fz)
            if abs(ox - fx) >= abs(oz - fz):
                cdz = 0
            else:
                cdx = 0
            if cdx or cdz:
                c_hard, c_breach, _vol = self._assess_direction_cave_risk(
                    bb, fx, fy + 1, fz, cdx, cdz, descending=False
                )
                if c_hard or c_breach:
                    climb_to_vein = False
        if fy > depth or climb_to_vein:
            for avoid_caves, allow_small in cave_modes:
                step_res = self._advance_tunnel_step(
                    bb,
                    fx,
                    fy,
                    fz,
                    gather_types,
                    clear_collect,
                    descending=not climb_to_vein,
                    ascending=climb_to_vein,
                    avoid_caves=avoid_caves,
                    allow_small_cave=allow_small,
                )
                if step_res is not None:
                    return step_res
            # All 4 staircase directions blocked by drops/hazards -> try horizontal 2-high tunnel instead of spinning!

        # 4) Horizontal 1x2 tunnel (head then feet, prefer enclosed solid rock first)
        for avoid_caves, allow_small in cave_modes:
            step_res = self._advance_tunnel_step(
                bb,
                fx,
                fy,
                fz,
                gather_types,
                clear_collect,
                descending=False,
                avoid_caves=avoid_caves,
                allow_small_cave=allow_small,
            )
            if step_res is not None:
                return step_res

        # 4.5) Short guarded upward staircase bypass when cave/water seals both descending & horizontal dirs
        if is_ug and not climb_to_vein and self._bypass_climb_steps < 4:
            surface_y = nearby_surface_height(bb, self.ctx.gateway)
            if fy < surface_y - 6:
                for avoid_caves, allow_small in cave_modes:
                    step_res = self._advance_tunnel_step(
                        bb,
                        fx,
                        fy,
                        fz,
                        gather_types,
                        clear_collect,
                        descending=False,
                        ascending=True,
                        avoid_caves=avoid_caves,
                        allow_small_cave=allow_small,
                    )
                    if step_res is not None:
                        self._bypass_climb_steps += 1
                        return step_res

        if self._try_alternate_vein(bb, (fx, fy, fz), gather.block_types):
            return "RUNNING"
        self._find_detour((fx, fy, fz))
        detour_step = self._follow_detour(bb, (fx, fy, fz))
        if detour_step is not None:
            return detour_step
        if self._try_alternate_vein(bb, (fx, fy, fz), gather.block_types, exhausted=True):
            return "RUNNING"
        if is_ug:
            # Never break through into large natural caverns or mob rooms as a fallback; allow small dry pockets only.
            if fy > depth or climb_to_vein:
                step_res = self._advance_tunnel_step(
                    bb,
                    fx,
                    fy,
                    fz,
                    gather_types,
                    clear_collect,
                    descending=not climb_to_vein,
                    ascending=climb_to_vein,
                    avoid_caves=True,
                    allow_small_cave=True,
                )
                if step_res is not None:
                    return step_res
            step_res = self._advance_tunnel_step(
                bb,
                fx,
                fy,
                fz,
                gather_types,
                clear_collect,
                descending=False,
                avoid_caves=True,
                allow_small_cave=True,
            )
            if step_res is not None:
                return step_res
        rises = [0]
        if fy > depth:
            rises.append(-1)
        if is_ug:
            rises.append(1)
        if not shallow and tunnel_heading.request_review(bb, self.ctx.gateway, rises):
            return "RUNNING"
        # Heading-locked galleries (or exhausted bypasses) can dead-end on shallow hillside air/old stairs;
        # pivot to any clean unvisited cardinal step before failing with mine:all_directions_blocked.
        fallback_cave_modes = ((True, True), (False, False)) if shallow else ((True, True),)
        for avoid_caves, allow_small in fallback_cave_modes:
            if fy > depth or climb_to_vein:
                step_res = self._advance_tunnel_step(
                    bb,
                    fx,
                    fy,
                    fz,
                    gather_types,
                    clear_collect,
                    descending=not climb_to_vein,
                    ascending=climb_to_vein,
                    avoid_caves=avoid_caves,
                    allow_small_cave=allow_small,
                    ignore_heading=True,
                )
                if step_res is not None:
                    return step_res
            step_res = self._advance_tunnel_step(
                bb,
                fx,
                fy,
                fz,
                gather_types,
                clear_collect,
                descending=False,
                avoid_caves=avoid_caves,
                allow_small_cave=allow_small,
                ignore_heading=True,
            )
            if step_res is not None:
                return step_res
        if fy > depth and not climb_to_vein and len(self._descended_visited_treads) < 24 and self._visited_air:
            down_treads = [
                (fx + dx, fy - 1, fz + dz)
                for dx, dz in self._dirs
                if (fx + dx, fy - 1, fz + dz) in self._visited_air
                and (fx + dx, fy - 1, fz + dz) not in self._descended_visited_treads
                and (fx + dx, fy - 1, fz + dz) not in self._blocked_approaches
            ]
            if down_treads:
                probe_t: List[Coord3] = []
                for tx, ty, tz in down_treads:
                    probe_t.extend([(tx, ty - 1, tz), (tx, ty, tz), (tx, ty + 1, tz), (tx, ty + 2, tz)])
                fetched_t = self.ctx.gateway.prefetch_blocks(bb.dimension, probe_t, max_age=2.0)
                for tx, ty, tz in down_treads:
                    fl = fetched_t.get((tx, ty - 1, tz))
                    if fl is None or fl.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS):
                        continue
                    if all((ent := fetched_t.get((tx, ty + dy, tz))) is not None and ent.name in AIR_BLOCKS for dy in (0, 1, 2)):
                        self._descended_visited_treads.add((fx, fy, fz))
                        self._descended_visited_treads.add((tx, ty, tz))
                        out_t = self._nav.step_to(
                            bb,
                            (tx + 0.5, float(ty), tz + 0.5),
                            tolerance=0.5,
                            avoid_block_breaking=lambda _: True,
                        )
                        if out_t.status == "UNKNOWN":
                            return "UNKNOWN"
                        if out_t.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                            return "RUNNING"
        if shallow and tunnel_heading.request_review(bb, self.ctx.gateway, rises):
            return "RUNNING"
        bb.last_failure_reason = "mine:all_directions_blocked"
        return "NEEDS_AI"


def ensure_surface_descent_wood(
    task: Task,
    ctx: PrimitiveContext,
    catalogue: TaskCatalogue,
    bb: Blackboard,
    fy: int,
    req_wood: int,
) -> Optional[str]:
    """Gather nearby overworld logs before descending from surface when carried plank-eq is low."""
    active_log_child = (
        isinstance(task._active_child, AcquireItemTask)
        and task._active_child.item in OVERWORLD_LOG_TYPES
    )
    in_water = bool(bb.status.get("in_water") or bb.status.get("submerged"))
    if fy < 58 or in_water or is_underground(bb, ctx.gateway, min_surface_y=fy + 1):
        if active_log_child:
            task._clear_child(bb)
        return None
    inv = bb.inventory_counts
    wood_eq = wood_equivalents(inv)
    tod = int(bb.status.get("time_of_day", 1000)) % 24000
    # At dusk/night on the surface, descend once holding >= 8 logs (32 plank-eq) instead of lingering for 16-32 logs.
    effective_req = min(req_wood, 32) if (bb.dimension == "overworld" and tod >= 11500) else req_wood
    if wood_eq >= effective_req:
        if active_log_child:
            task._clear_child(bb)
        return None
    rows = ctx.gateway.scan_blocks(bb.dimension, list(OVERWORLD_LOG_TYPES), radius=32, limit=64)
    if active_log_child:
        if not rows and wood_eq >= 24:
            task._clear_child(bb)
            return None
        return task.run_child(bb, task._active_child)
    if not rows:
        if wood_eq < 8 and not is_corpse_recovery_exempt(bb):
            bb.log_event(task.name, "surface_descent_low_wood_warning", f"y={fy} wood_eq={wood_eq}")
        return None
    log_name, has_nearby_logs = nearest_overworld_log(ctx, bb)
    if not has_nearby_logs:
        return None
    need_logs = min(max(1, (effective_req - wood_eq + 3) // 4), len(rows))
    return task.run_child(
        bb,
        AcquireItemTask(ctx, catalogue, log_name, inv.get(log_name, 0) + need_logs),
    )


def ensure_surface_portable_stations(
    task: Task,
    ctx: PrimitiveContext,
    catalogue: TaskCatalogue,
    bb: Blackboard,
    fy: int,
    *,
    need_furnace: bool = True,
) -> Optional[str]:
    """Ensure crafting_table (and optionally furnace) is carried in inventory before surface descent."""
    active_station = (
        task._active_child
        if isinstance(task._active_child, AcquireItemTask)
        and task._active_child.item in {"crafting_table", "furnace"}
        else None
    )
    in_water = bool(bb.status.get("in_water") or bb.status.get("submerged"))
    if fy < 58 or in_water or is_underground(bb, ctx.gateway, min_surface_y=fy + 1):
        if active_station is not None:
            task._clear_child(bb)
        return None

    inv = bb.inventory_counts
    if active_station is not None and inv.get(active_station.item, 0) >= 1:
        task._clear_child(bb)
        active_station = None

    def _single_species_planks_ready() -> bool:
        for plank in PLANK_ITEMS:
            species = plank.removesuffix("_planks")
            log_item = f"{species}_stem" if species in {"crimson", "warped"} else f"{species}_log"
            if int(inv.get(plank, 0)) + 4 * int(inv.get(log_item, 0)) >= 4:
                return True
        return False

    if inv.get("crafting_table", 0) < 1:
        if active_station is not None and active_station.item == "crafting_table":
            return task.run_child(bb, active_station)
        owned_table = get_owned_station_pos(bb, ctx.gateway.db, "crafting_table")
        near_table = (
            owned_table is not None
            and dist3(bb.pos, (owned_table[0] + 0.5, owned_table[1] + 0.5, owned_table[2] + 0.5)) <= 12.0
        )
        # Do not preempt active furnace crafting to pick up the crafting_table it just placed.
        crafting_furnace_with_table = (
            need_furnace
            and inv.get("furnace", 0) < 1
            and near_table
            and (
                (active_station is not None and active_station.item == "furnace")
                or int(inv.get("cobblestone", 0)) + int(inv.get("cobbled_deepslate", 0)) >= 8
            )
        )
        if not crafting_furnace_with_table and (near_table or _single_species_planks_ready()):
            return task.run_child(bb, AcquireItemTask(ctx, catalogue, "crafting_table", 1))

    if need_furnace and inv.get("furnace", 0) < 1:
        if active_station is not None and active_station.item == "furnace":
            return task.run_child(bb, active_station)
        owned_furnace = get_owned_station_pos(bb, ctx.gateway.db, "furnace")
        near_furnace = (
            owned_furnace is not None
            and dist3(bb.pos, (owned_furnace[0] + 0.5, owned_furnace[1] + 0.5, owned_furnace[2] + 0.5)) <= 12.0
        )
        stone_avail = int(inv.get("cobblestone", 0)) + int(inv.get("cobbled_deepslate", 0)) >= 8
        has_table_ready = inv.get("crafting_table", 0) >= 1 or _single_species_planks_ready()
        if near_furnace or (stone_avail and has_table_ready):
            return task.run_child(bb, AcquireItemTask(ctx, catalogue, "furnace", 1))

    return None


class ApproachPortalWorksiteTask(MineResourceTask):
    """Excavate a dry access gallery to a build site embedded in underground rock."""

    DIRECTED_APPROACH = True

    def __init__(self, ctx: PrimitiveContext, catalogue: TaskCatalogue, stand: Coord3, front: Coord3) -> None:
        super().__init__(ctx, catalogue, "obsidian", 1, target_y=stand[1])
        self.name = "approach_portal_worksite"
        self.stand = stand
        sx, _, sz = stand
        tx, ty, tz = front
        nx, nz = (sx - tx) // 2, (sz - tz) // 2
        dx, dz = (1, 0) if nz else (0, 1)
        # Clear from the working lip toward the frame. The stone floor stays
        # intact under the access gallery, one block higher than the water.
        self._inside_worksite = False
        self._water_slots = [(tx + nx + w * dx, ty, tz + nz + w * dz) for w in (0, 1)]
        work_bay = [
            (tx + n * nx + w * dx, ty + h, tz + n * nz + w * dz)
            for n in (2, 1) for w in (0, 1, -1, 2) for h in (1, 2, 3, 4)
        ]
        # Keep a walkable return lane behind the work stair even after its
        # upper tiers occupy the original access tunnel.
        return_lane = [(tx + 3 * nx + w * dx, ty + h, tz + 3 * nz + w * dz)
                       for w in (0, 1, -1, 2) for h in (1, 2, 3)]
        # Keep the inner stone beside the upper pillars as the casting mold.
        front_face = [(tx + w * dx, ty + h, tz + w * dz)
                      for w in (0, 1, -1, 2) for h in (1, 2, 3, 4)
                      if w in (-1, 2) or h in (1, 4)]
        self._bay_cells = deque(work_bay + return_lane + front_face + self._water_slots)

    def stop(self, bb: Blackboard) -> None:
        self._inside_worksite = False
        super().stop(bb)

    def is_finished(self, bb: Blackboard) -> bool:
        return not self._bay_cells

    def on_tick(self, bb: Blackboard) -> str:
        child_res = self._handle_active_tool_or_surface_child(bb)
        if child_res is not None:
            return child_res
        fx, fy, fz = block_coord(bb.pos)
        guard_res = self._check_underground_tool_and_wood_guard(bb, fy, "stone_pickaxe")
        if guard_res is not None:
            return guard_res
        if not _has_pickaxe_tier(bb.inventory_counts, "stone_pickaxe"):
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "stone_pickaxe", 1))
        self._ensure_trail_loaded(bb)
        if not self._inside_worksite:
            self._record_step_and_protect(fx, fy, fz)
            self._sync_trail_to_bb_and_db(bb)
            self._inside_worksite = (fx, fy, fz) == self.stand
        self._survey_ore = self.stand
        if self._inside_worksite:
            while self._bay_cells:
                c = self._bay_cells[0]
                if c in self._water_slots and (fx, fy, fz) != self.stand:
                    sx, sy, sz = self.stand
                    out = self._nav.step_to(bb, (sx + .5, float(sy), sz + .5), tolerance=.35,
                                            avoid_block_breaking=lambda _: True)
                    return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status
                block = self.ctx.gateway.get_block(bb.dimension, c, max_age=2.0, allow_fetch=True)
                if block is not None and block.name in AIR_BLOCKS:
                    self._bay_cells.popleft()
                    continue
                if block is None or block.name not in STABLE_ROCK_BLOCKS or not self._is_safe_to_dig(bb, c, require_dry_faces=True):
                    bb.last_failure_reason = "nether:unsafe_worksite_bank"
                    return "NEEDS_AI"
                outcome = self._dig.dig_block(bb, c, collect=False)
                return "RUNNING" if outcome.status in {"OK", "PROGRESSED"} else outcome.status
            return "COMPLETED"
        dy = self.stand[1] - fy
        levels = (1, 0) if dy > 0 else ((-1, 0) if dy < 0 else (0,))
        for step_y in levels:
            step = self._advance_tunnel_step(bb, fx, fy, fz, set(), False, descending=step_y < 0,
                                            ascending=step_y > 0, avoid_caves=False)
            if step is not None:
                return step
        bb.last_failure_reason = "nether:worksite_unreachable"
        return "NEEDS_AI"


class ApproachLavaSourceTask(MineResourceTask):
    """Cut a protected staircase to bucket reach of a surveyed underground source."""

    DIRECTED_APPROACH = True

    def __init__(self, ctx: PrimitiveContext, catalogue: TaskCatalogue, source: Coord3) -> None:
        super().__init__(ctx, catalogue, "lava_bucket", 1, target_y=source[1] + 1)
        self.name = "approach_lava_source"
        self.source = source

    def is_finished(self, bb: Blackboard) -> bool:
        x, y, z = self.source
        return abs(bb.pos[1] - self.target_y) <= 1.5 and dist3(bb.pos, (x + 0.5, y + 0.85, z + 0.5)) <= 3.5

    def on_tick(self, bb: Blackboard) -> str:
        child_res = self._handle_active_tool_or_surface_child(bb)
        if child_res is not None:
            return child_res
        fx, fy, fz = block_coord(bb.pos)
        guard_res = self._check_underground_tool_and_wood_guard(bb, fy, "stone_pickaxe")
        if guard_res is not None:
            return guard_res
        prep_res = ensure_surface_descent_wood(self, self.ctx, self.catalogue, bb, fy, MIN_DESCENT_WOOD_EQ)
        if prep_res is not None:
            return prep_res
        station_res = ensure_surface_portable_stations(self, self.ctx, self.catalogue, bb, fy, need_furnace=True)
        if station_res is not None:
            return station_res
        if not _has_pickaxe_tier(bb.inventory_counts, "stone_pickaxe"):
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "stone_pickaxe", 1))
        self._ensure_trail_loaded(bb)
        self._record_step_and_protect(fx, fy, fz)
        self._sync_trail_to_bb_and_db(bb)
        hostile_near = any(
            (str(ent.get("name") or "") in HOSTILE_MOBS or str(ent.get("type") or "") == "hostile")
            and isinstance(ent.get("pos"), (list, tuple))
            and len(ent["pos"]) == 3
            and abs(float(ent["pos"][1]) - fy) <= 6.0
            and dist3(bb.pos, ent["pos"]) <= 14.0
            for ent in bb.entities
            if isinstance(ent, dict)
        )
        if hostile_near and (bb.health < 14.0 or not bb.shield_equipped):
            self.ctx.gateway.unreachable.record_failure(bb.dimension, self.source, "fluid_pickup", "cave_hostiles")
            self.ctx.gateway.unreachable.record_failure(bb.dimension, self.source, "fluid_pickup", "cave_hostiles")
            bb.last_failure_reason = "lava_bucket:cave_hostiles"
            return "NEEDS_AI"
        self._survey_ore = self.source
        if fy >= self.target_y + 3:
            # Reach the edge of the pool before aiming at the source beneath its roof.
            sx, sy, sz = self.source
            if abs(fx - sx) > abs(fz - sz):
                sx += 6 if fx >= sx else -6
            else:
                sz += 6 if fz >= sz else -6
            self._survey_ore = (sx, sy, sz)
        progress_y = self.target_y
        if self.item == "gravel" and self._survey_ore is not None:
            progress_y = min(progress_y, self._survey_ore[1])
        bb.set("active_mining_level", (bb.tick_index, bb.dimension, self.item, fy, progress_y), writer=self.name)
        steps = (
            ((True, False), (False, False))
            if fy > self.target_y
            else (((False, True), (False, False)) if fy < self.target_y else ((False, False),))
        )
        for avoid_caves in (True, False):
            for descending, ascending in steps:
                step = self._advance_tunnel_step(
                    bb, fx, fy, fz, set(), False,
                    descending=descending, ascending=ascending,
                    avoid_caves=avoid_caves,
                )
                if step is not None:
                    return step
        bb.last_failure_reason = "lava_bucket:no_safe_approach"
        return "NEEDS_AI"
