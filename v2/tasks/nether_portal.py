"""L3b EnterNetherTask: stateless recursive speedrun portal pipeline (<= 1 write/tick).

Real Minecraft Java obsidian casting physics & uneven-terrain mold hardening:
- Pouring `water_bucket` directly ONTO a `lava` source block replaces lava with water (NO obsidian!).
- Instead, surround upper layers (`y = ay+1..ay+3`) and uneven-terrain drop-offs with bottom-up
  cobblestone side-mold containment walls (left, right, back) so lava/water never spill, build a
  3-step cobblestone work stair for upper-layer downward LOS (`y >= ay+2`), pour lava into the
  pocket, quench from the open front `quench_cell`, and scoop the water back cleanly.
"""

from __future__ import annotations

import math
import time
from typing import Dict, List, Optional, Set, Tuple

from v2.bt.blackboard import Blackboard
from v2.domain import (
    AIR_BLOCKS,
    Coord3,
    HAZARD_BLOCKS,
    HOSTILE_MOBS,
    LIQUID_BLOCKS,
    NON_SOLID_BLOCKS,
    PASS_THROUGH_BLOCKS,
    PICKAXE_TIERS,
    RANGED_MOBS,
    STABLE_ROCK_BLOCKS,
    WATER_BLOCKS,
    block_coord,
    dist2_xz,
    surface_waypoint,
    dist3,
)
from v2.primitives.base import PrimitiveContext
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.fluid import FluidPrimitive
from v2.primitives.navigate import NavigatePrimitive
from v2.primitives.place_build import PlaceBuildPrimitive
from v2.tasks.acquire import AcquireItemTask, _has_pickaxe_tier, convertible_planks
from v2.tasks import tunnel_heading
from v2.tasks.base import Task
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.mining import (
    ApproachPortalWorksiteTask,
    MIN_DESCENT_WOOD_EQ,
    _pickaxe_effective_durability,
    deep_mining_ready,
    ensure_surface_descent_wood,
    ensure_surface_portable_stations,
)
from v2.tasks.surface import (
    check_underground_tool_and_wood_guard,
    handle_active_tool_or_surface_child,
    is_underground,
    load_anchor_landmark,
    save_anchor_landmark,
)


class EnterNetherTask(Task):
    """Stateless self-healing Nether Portal cast (with cobblestone side-mold walls), ignite, and entry task."""

    _WIDE_SECTOR_DIRS: Tuple[Tuple[float, float], ...] = (
        (1.0, 0.0), (0.0, 1.0), (-1.0, 0.0), (0.0, -1.0),
        (0.707, 0.707), (-0.707, 0.707), (-0.707, -0.707), (0.707, -0.707),
    )
    _WIDE_SECTOR_STEP: float = 52.0
    _MAX_TICKS_PER_SECTOR: int = 8
    _MAX_SURFACE_SECTORS_BEFORE_DESCENT: int = 4
    _MAX_SURFACE_SECTORS_TOTAL: int = 8
    _MAX_UNDERGROUND_TICKS: int = 720
    _LAVA_SEARCH_TARGET_Y: int = 11
    _DEEP_LAVA_TARGET_Y: int = -53

    def __init__(
        self,
        ctx: PrimitiveContext,
        catalogue: TaskCatalogue,
        lava_target_y: Optional[int] = None,
    ) -> None:
        super().__init__("enter_nether")
        self.ctx = ctx
        self.catalogue = catalogue
        self.lava_target_y: Optional[int] = lava_target_y
        self._nav = NavigatePrimitive(ctx)
        self._dig = DigCollectPrimitive(ctx)
        self._fluid = FluidPrimitive(ctx)
        self._place = PlaceBuildPrimitive(ctx)
        self._portal_anchor: Optional[Coord3] = None
        self._excavated_worksite: Optional[Coord3] = None
        self._gallery_memory_loaded = False
        self._portal_axis: str = "x"
        self._portal_complete_unlit: bool = False
        self._weapon_prep_steps = 0
        self._shield_prep_failed = False
        self._parked_water_pos: Optional[Coord3] = None
        self._quench_water_pos: Optional[Coord3] = None
        self._quench_reclaimed_at = float("-inf")
        self._water_pit_pos: Optional[Coord3] = None
        self._search_origin: Optional[Tuple[float, float, float]] = None
        self._surface_sector_idx: int = 0
        self._surface_sectors_visited: int = 0
        self._surface_sector_ticks: int = 0
        self._current_sector_target: Optional[Tuple[float, float, float]] = None
        self._underground_search_active: bool = False
        self._underground_blocked: bool = False
        self._underground_ticks: int = 0
        self._lava_cave_exhausted: bool = False
        self._lava_cave_stalls: int = 0
        self._lava_cave_last_pos: Optional[Tuple[float, float, float]] = None
        self._lava_cave_entry_reached: bool = False
        self._place_occupied_retries: int = 0

    def is_finished(self, bb: Blackboard) -> bool:
        return bb.dimension == "the_nether"

    @staticmethod
    def _frame_cells(anchor: Coord3, axis: str = "x") -> List[Coord3]:
        """10 required obsidian coordinates of a 4x5 portal frame (width along X or Z, bottom interior at anchor)."""
        ax, ay, az = anchor
        if axis == "z":
            return [
                # Bottom 2
                (ax, ay - 1, az), (ax, ay - 1, az + 1),
                # Left pillar 3 (bottom to top)
                (ax, ay, az - 1), (ax, ay + 1, az - 1), (ax, ay + 2, az - 1),
                # Right pillar 3 (bottom to top)
                (ax, ay, az + 2), (ax, ay + 1, az + 2), (ax, ay + 2, az + 2),
                # Top 2
                (ax, ay + 3, az), (ax, ay + 3, az + 1),
            ]
        return [
            # Bottom 2
            (ax, ay - 1, az), (ax + 1, ay - 1, az),
            # Left pillar 3 (bottom to top)
            (ax - 1, ay, az), (ax - 1, ay + 1, az), (ax - 1, ay + 2, az),
            # Right pillar 3 (bottom to top)
            (ax + 2, ay, az), (ax + 2, ay + 1, az), (ax + 2, ay + 2, az),
            # Top 2
            (ax, ay + 3, az), (ax + 1, ay + 3, az),
        ]

    @staticmethod
    def _interior_cells(anchor: Coord3, axis: str = "x") -> List[Coord3]:
        ax, ay, az = anchor
        if axis == "z":
            return [(ax, ay + h, az + w) for h in (0, 1, 2) for w in (0, 1)]
        return [(ax + w, ay + h, az) for h in (0, 1, 2) for w in (0, 1)]

    @staticmethod
    def _work_stair_cells(anchor: Coord3, target_y: Optional[int] = None) -> List[Coord3]:
        """Compact 3-step work platform at z=az+2 giving clear downward LOS for upper layers (y=ay+1..ay+3)."""
        ax, ay, az = anchor
        # Tier 1 (feet at ay, eye at ay+1.62 > ay+1): reaches both left (ax-1) and right (ax+2) pillars
        tier1 = [
            (ax - 1, ay - 1, az + 2),
            (ax, ay - 1, az + 2),
            (ax + 1, ay - 1, az + 2),
        ]
        if target_y is not None and target_y <= ay + 1:
            return tier1
        # Tier 2 (feet at ay+1, eye at ay+2.62 > ay+2)
        tier2 = [
            (ax, ay, az + 2),
            (ax + 1, ay, az + 2),
        ]
        if target_y is not None and target_y <= ay + 2:
            return tier1 + tier2
        # Tier 3 (feet at ay+2, eye at ay+3.62 > top bar ay+3)
        tier3 = [
            (ax + 1, ay + 1, az + 2),
        ]
        return tier1 + tier2 + tier3

    def _select_portal_anchor(self, bb: Blackboard, lava_sources: List[Coord3]) -> Coord3:
        """Pick a solid, dry surface anchor near the lava pool, preferring >=8m distance so water never floods lava."""
        lx, ly, lz = lava_sources[0]
        lava_set: Set[Coord3] = set(lava_sources)
        candidates: List[Tuple[int, int, int]] = [
            # Prefer >= 8 blocks away so 7-block horizontal water spread cannot reach & turn lava pool to obsidian
            (lx - 9, ly, lz),
            (lx + 9, ly, lz),
            (lx, ly, lz - 9),
            (lx, ly, lz + 9),
            (lx - 8, ly, lz - 3),
            (lx - 8, ly, lz + 3),
            (lx + 8, ly, lz - 3),
            (lx + 8, ly, lz + 3),
            (lx - 6, ly, lz - 6),
            (lx - 6, ly, lz + 6),
            (lx + 6, ly, lz - 6),
            (lx + 6, ly, lz + 6),
            # Compact fallbacks for smaller flat synthetic arenas
            (lx - 4, ly, lz),
            (lx + 4, ly, lz),
            (lx, ly, lz - 4),
            (lx, ly, lz + 4),
            (lx - 3, ly, lz),
            (lx + 3, ly, lz),
        ]
        probe: List[Coord3] = []
        for cx, cy, cz in candidates:
            for dx in (0, 1):
                for dz in (0, 1, 2):
                    for dy in (-1, 0, 1, 2):
                        probe.append((cx + dx, cy + dy, cz + dz))
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=5.0)

        best: Optional[Tuple[float, Coord3]] = None
        for cx, cy, cz in candidates:
            # Find ground surface y around cy
            ground_y = cy
            for test_y in (cy + 1, cy, cy - 1):
                g0 = fetched.get((cx, test_y, cz))
                a0 = fetched.get((cx, test_y + 1, cz))
                if g0 is not None and g0.name not in NON_SOLID_BLOCKS and (a0 is None or a0.name in AIR_BLOCKS):
                    ground_y = test_y
                    break
            # Reject if bottom bar or quench floor sits on liquid
            bad = False
            solid_score = 0
            for dx in (0, 1):
                for dz in (0, 1, 2):
                    g = fetched.get((cx + dx, ground_y, cz + dz))
                    above = fetched.get((cx + dx, ground_y + 1, cz + dz))
                    if (cx + dx, ground_y, cz + dz) in lava_set or (g is not None and g.name in LIQUID_BLOCKS):
                        bad = True
                        break
                    if above is not None and above.name in LIQUID_BLOCKS:
                        bad = True
                        break
                    if g is not None and g.name not in NON_SOLID_BLOCKS:
                        solid_score += 1
                if bad:
                    break
            if bad:
                continue
            min_lava_manhattan = min(
                abs(cx + dx - sv[0]) + abs(cz + dz - sv[2])
                for dx in (0, 1)
                for dz in (0, 1)
                for sv in lava_sources
            )
            if min_lava_manhattan < 2:
                continue
            anchor = (cx, ground_y + 2, cz)
            safe_bonus = 100.0 if min_lava_manhattan >= 8 else 0.0
            score = safe_bonus + solid_score * 10.0 - dist3(bb.pos, (cx + 0.5, float(ground_y + 1), cz + 2.5)) * 0.5
            if best is None or score > best[0]:
                best = (score, anchor)

        return best[1] if best is not None else (lx - 3, ly + 2, lz)

    def _find_solid_floor_air_spot(self, bb: Blackboard, anchor: Coord3) -> Optional[Coord3]:
        ax, ay, az = anchor
        reserved = set(self._frame_cells(anchor)) | set(self._interior_cells(anchor)) | set(self._work_stair_cells(anchor))
        candidates = [
            (ax + dx, gy, az + dz)
            for gy in (ay - 1, ay - 2, ay)
            for dx in (-4, -3, -2, -1, 0, 1, 2, 3, 4)
            for dz in (3, 2, -2, -3, 4, -4)
            if (ax + dx, gy, az + dz) not in reserved
        ]
        probe: List[Coord3] = []
        for c in candidates:
            probe.append(c)
            probe.append((c[0], c[1] - 1, c[2]))
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe)
        for c in candidates:
            ent = fetched.get(c)
            below = fetched.get((c[0], c[1] - 1, c[2]))
            if ent is not None and ent.name in AIR_BLOCKS and below is not None and below.name not in NON_SOLID_BLOCKS:
                return c
        return None

    def _find_or_prepare_water_pit(self, bb: Blackboard, anchor: Coord3) -> Tuple[Optional[str], Optional[Coord3]]:
        """Prefer a 1x1 sunken contained pit so parked water never floods open portal mold terrain."""
        cached_pit: Optional[Coord3] = getattr(self, "_water_pit_pos", None)
        ax, ay, az = anchor
        pit_y = ay - 2
        reserved = set(self._frame_cells(anchor)) | set(self._interior_cells(anchor)) | set(self._work_stair_cells(anchor))
        mold_zone = {(ax + dx, pit_y, az + dz) for dx in range(-2, 4) for dz in range(-2, 4)}
        candidates: List[Coord3] = []
        if cached_pit is not None:
            candidates.append(cached_pit)
        for dx, dz in ((0, 4), (1, 4), (2, 4), (-1, 4), (3, 2), (-2, 2), (4, 0), (-3, 0), (4, -2), (-3, -2), (0, -3), (1, -3)):
            c = (ax + dx, pit_y, az + dz)
            if c not in reserved and c not in mold_zone and c not in candidates:
                candidates.append(c)

        probe: List[Coord3] = []
        for px, py, pz in candidates:
            probe.extend([
                (px, py, pz),
                (px, py + 1, pz),
                (px, py - 1, pz),
                (px + 1, py, pz),
                (px - 1, py, pz),
                (px, py, pz + 1),
                (px, py, pz - 1),
            ])
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
        for c in candidates:
            px, py, pz = c
            ent = fetched.get(c)
            top = fetched.get((px, py + 1, pz))
            bottom = fetched.get((px, py - 1, pz))
            if ent is None or top is None or bottom is None:
                continue
            if bottom.name in NON_SOLID_BLOCKS or bottom.name in HAZARD_BLOCKS:
                continue
            sides = [fetched.get((px + 1, py, pz)), fetched.get((px - 1, py, pz)), fetched.get((px, py, pz + 1)), fetched.get((px, py, pz - 1))]
            if any(s is None or s.name in NON_SOLID_BLOCKS or s.name in HAZARD_BLOCKS for s in sides):
                continue
            if top.name not in AIR_BLOCKS:
                if top.name not in HAZARD_BLOCKS | {"obsidian", "bedrock"} and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, (px, py + 1, pz), "dig"):
                    return ("DIG", (px, py + 1, pz))
                continue
            if ent.name in AIR_BLOCKS or (ent.name == "water" and str(ent.properties.get("level", "0")) == "0"):
                return ("READY", c)
            if ent.name not in HAZARD_BLOCKS | {"obsidian", "bedrock"} and not self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "dig"):
                return ("DIG", c)

        fallback = self._find_solid_floor_air_spot(bb, anchor)
        if fallback is not None:
            return ("READY", fallback)
        return (None, None)

    def _lowest_unfilled_in_column(self, bb: Blackboard, target: Coord3, base_y: int) -> Coord3:
        """Walk downward from target to base_y until a cell with an orthogonal solid neighbor is found (no floating blocks)."""
        mx, my, mz = target
        ys = list(range(my, base_y - 1, -1))
        probe: List[Coord3] = []
        for y in ys:
            probe.extend([
                (mx, y, mz),
                (mx, y - 1, mz), (mx + 1, y, mz), (mx - 1, y, mz),
                (mx, y, mz + 1), (mx, y, mz - 1), (mx, y + 1, mz),
            ])
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
        for y in ys:
            ent = fetched.get((mx, y, mz))
            if ent is not None and ent.name not in NON_SOLID_BLOCKS:
                continue
            adj = (
                (mx, y - 1, mz), (mx + 1, y, mz), (mx - 1, y, mz),
                (mx, y, mz + 1), (mx, y, mz - 1), (mx, y + 1, mz),
            )
            if any((fetched.get(a) is not None and fetched[a].name not in NON_SOLID_BLOCKS) for a in adj):
                return (mx, y, mz)
        return (mx, base_y, mz)

    def _next_mold_cell(self, bb: Blackboard, anchor: Coord3, target_cell: Coord3, quench_cell: Coord3) -> Optional[Coord3]:
        """Find a missing mold block that protects the doorway or contains an exposed edge."""
        tx, ty, tz = target_cell
        _ax, ay, _az = anchor
        qx, qy, qz = quench_cell
        qdz = qz - tz
        # 3 non-quench horizontal containment sides around target_cell: back (opposite quench), left, right
        back_cell = (tx, ty, tz - qdz) if qdz != 0 else (tx - (qx - tx), ty, tz)
        if qdz != 0:
            side_cells: List[Coord3] = [back_cell, (tx - 1, ty, tz), (tx + 1, ty, tz)]
        else:
            side_cells = [back_cell, (tx, ty, tz - 1), (tx, ty, tz + 1)]

        # Also check quench_cell support below so water never pours into a pit
        quench_support = (quench_cell[0], quench_cell[1] - 1, quench_cell[2])

        probe: List[Coord3] = [quench_support]
        for s in side_cells:
            probe.append(s)
            probe.append((s[0], s[1] - 1, s[2]))
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)

        # 1) Ensure solid floor under quench_cell first
        qsup = fetched.get(quench_support)
        if qsup is None or qsup.name in NON_SOLID_BLOCKS:
            return self._lowest_unfilled_in_column(bb, quench_support, ay - 1)

        is_upper = ty >= ay + 1
        frame_set = set(self._frame_cells(anchor, self._portal_axis))
        doorway = set(self._interior_cells(anchor, self._portal_axis))
        for s in side_cells:
            if s == quench_cell or s == target_cell or s in frame_set:
                continue
            sent = fetched.get(s)
            if sent is not None and sent.name not in NON_SOLID_BLOCKS:
                continue  # already solid (obsidian, cobblestone, terrain)
            s_below = fetched.get((s[0], s[1] - 1, s[2]))
            has_dropoff = s_below is None or s_below.name in NON_SOLID_BLOCKS
            if is_upper or has_dropoff or s in doorway:
                return self._lowest_unfilled_in_column(bb, s, ay - 1)

        return None

    def _quench_exclusions(self) -> Set[Coord3]:
        if self._portal_anchor is None:
            return set()
        return set(self._frame_cells(self._portal_anchor, self._portal_axis)
                   + self._interior_cells(self._portal_anchor, self._portal_axis))

    def _pick_quench_cell(self, bb: Blackboard, target: Coord3) -> Tuple[Optional[Coord3], Optional[Coord3]]:
        """Choose an adjacent air/water/lava cell (preferring active quench or +Z outside frame) with clear pour LOS."""
        tx, ty, tz = target
        reserved = self._quench_exclusions()
        candidates: List[Coord3] = [
            c for c in (
                (tx, ty, tz + 1),
                (tx, ty, tz - 1),
                (tx - 1, ty, tz),
                (tx + 1, ty, tz),
            )
            if c not in reserved
        ]
        # Prefer active quench water cell, then +Z (player/stair side), then closest to player
        candidates.sort(
            key=lambda c: (
                0 if (self._quench_water_pos is not None and c == self._quench_water_pos) else 1,
                0 if c == (tx, ty, tz + 1) else 1,
                dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)),
            )
        )
        probe: List[Coord3] = []
        for c in candidates:
            probe.append(c)
            probe.append((c[0], c[1] - 1, c[2]))
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)

        # First pass: adjacent non-solid cell that ALREADY has solid support below AND clear pour LOS
        for c in candidates:
            ent = fetched.get(c)
            below = fetched.get((c[0], c[1] - 1, c[2]))
            if ent is not None and ent.name in (AIR_BLOCKS | {"water", "lava"}) and below is not None and below.name not in NON_SOLID_BLOCKS:
                plan = self.ctx.gateway.plan_liquid_interaction(bb.dimension, c, bb.pos, mode="pour")
                if plan.status in {"READY", "CLEAR_OCCLUDER"}:
                    return c, None
        # Second pass: adjacent non-solid cell with solid support even if player is currently out of local reach (e.g. returning from lava pool)
        for c in candidates:
            ent = fetched.get(c)
            below = fetched.get((c[0], c[1] - 1, c[2]))
            if ent is not None and ent.name in (AIR_BLOCKS | {"water", "lava"}) and below is not None and below.name not in NON_SOLID_BLOCKS:
                return c, None
        # Third pass: adjacent cell where we can place cobblestone support below it
        for c in candidates:
            ent = fetched.get(c)
            below = fetched.get((c[0], c[1] - 1, c[2]))
            if ent is not None and ent.name in (AIR_BLOCKS | {"water", "lava"}) and (below is None or below.name in NON_SOLID_BLOCKS):
                return c, (c[0], c[1] - 1, c[2])
        return None, None

    def _find_removable_quench_blocker(self, bb: Blackboard, target: Coord3) -> Optional[Coord3]:
        """If all non-frame sides around target are solid (e.g. old mold cobblestone), pick one safe block to dig open."""
        tx, ty, tz = target
        reserved = self._quench_exclusions()
        candidates: List[Coord3] = [
            c for c in ((tx, ty, tz + 1), (tx - 1, ty, tz), (tx + 1, ty, tz), (tx, ty, tz - 1))
            if c not in reserved
        ]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, candidates, max_age=2.0)
        for c in candidates:
            ent = fetched.get(c)
            if ent is not None and ent.name not in (AIR_BLOCKS | {"obsidian", "bedrock", "nether_portal"} | HAZARD_BLOCKS):
                return c
        return None

    def _mark_sector_excluded(self, bb: Blackboard, x: float, z: float, *, ttl: float = 300.0) -> None:
        now = time.time()
        excluded: Dict[Tuple[int, int], float] = {
            k: v for k, v in (bb.get("excluded_sectors") or {}).items() if v > now
        }
        sec = (math.floor(float(x) / 16.0), math.floor(float(z) / 16.0))
        excluded[sec] = now + ttl
        bb.set("excluded_sectors", excluded, writer=self.name)

    def _scan_existing_obsidian_portal(self, bb: Blackboard, radius: int = 48) -> Tuple[Optional[Coord3], str, int]:
        """Detect a complete unlit 4x5 portal (either axis) or reusable >=4-obsidian ruined portal (X-axis)."""
        rows = self.ctx.gateway.scan_blocks(bb.dimension, ["obsidian"], radius=radius, limit=48)
        obs_set: Set[Coord3] = set()
        for r in rows:
            pos = r.get("pos")
            if isinstance(pos, list) and len(pos) == 3:
                obs_set.add((int(pos[0]), int(pos[1]), int(pos[2])))
        if len(obs_set) < 4:
            return None, "x", 0

        scored: List[Tuple[int, float, Coord3, str]] = []
        seen: Set[Tuple[Coord3, str]] = set()
        for ox, oy, oz in obs_set:
            for cand_anchor, axis in (
                ((ox, oy + 1, oz), "x"),
                ((ox - 1, oy + 1, oz), "x"),
                ((ox, oy + 1, oz), "z"),
                ((ox, oy + 1, oz - 1), "z"),
            ):
                key = (cand_anchor, axis)
                if key in seen:
                    continue
                seen.add(key)
                frame = self._frame_cells(cand_anchor, axis=axis)
                hits = sum(1 for c in frame if c in obs_set)
                if hits < 4:
                    continue
                if axis == "z" and hits < 10:
                    continue
                d = dist3(bb.pos, (cand_anchor[0] + 0.5, float(cand_anchor[1]), cand_anchor[2] + 0.5))
                scored.append((-hits, d, cand_anchor, axis))

        scored.sort(key=lambda item: (item[0], item[1]))
        best_partial: Optional[Tuple[Coord3, str, int]] = None
        for _, _, cand_anchor, axis in scored[:4]:
            frame = self._frame_cells(cand_anchor, axis=axis)
            interior = self._interior_cells(cand_anchor, axis=axis)
            fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, frame + interior, max_age=3.0)
            if any(
                (ent := fetched.get(c)) is not None and ent.name in {"crying_obsidian", "bedrock"}
                for c in frame
            ):
                continue
            obs_count = sum(
                1 for c in frame if (ent := fetched.get(c)) is not None and ent.name == "obsidian"
            )
            if obs_count == 10:
                return cand_anchor, axis, 10
            if axis == "x" and obs_count >= 4 and best_partial is None:
                best_partial = (cand_anchor, "x", obs_count)
        return best_partial if best_partial is not None else (None, "x", 0)

    def _pick_next_surface_sector(self, bb: Blackboard) -> Optional[Tuple[float, float, float]]:
        if self._search_origin is None:
            self._search_origin = bb.pos
        now = time.time()
        excluded: Dict[Tuple[int, int], float] = bb.get("excluded_sectors") or {}
        total_slots = len(self._WIDE_SECTOR_DIRS) * 2
        candidates: List[Tuple[int, float, float, Tuple[float, float, float]]] = []
        for offset in range(total_slots):
            idx = self._surface_sector_idx + offset
            dx, dz = self._WIDE_SECTOR_DIRS[idx % len(self._WIDE_SECTOR_DIRS)]
            ring = 1 + (idx // len(self._WIDE_SECTOR_DIRS))
            cand = (
                round(self._search_origin[0] + dx * self._WIDE_SECTOR_STEP * ring, 1),
                self._search_origin[1],
                round(self._search_origin[2] + dz * self._WIDE_SECTOR_STEP * ring, 1),
            )
            sec = (math.floor(cand[0] / 16.0), math.floor(cand[2] / 16.0))
            if excluded.get(sec, 0.0) > now:
                continue
            candidates.append((idx, dx, dz, cand))
            if len(candidates) >= len(self._WIDE_SECTOR_DIRS):
                break
        if not candidates:
            return None

        fx, fy, fz = block_coord(bb.pos)
        probe_coords: List[Coord3] = []
        for _, dx, dz, _ in candidates:
            for dist in (10.0, 20.0):
                px = math.floor(bb.pos[0] + dx * dist)
                pz = math.floor(bb.pos[2] + dz * dist)
                for dy in (-1, 0, 1):
                    probe_coords.append((px, fy + dy, pz))
        fetched = (
            self.ctx.gateway.prefetch_blocks(bb.dimension, probe_coords, max_age=5.0)
            if hasattr(self.ctx.gateway, "prefetch_blocks")
            else {}
        )
        if not isinstance(fetched, dict):
            fetched = {}

        best_full_dry: Optional[Tuple[int, Tuple[float, float, float]]] = None
        best_partial_dry: Optional[Tuple[int, Tuple[float, float, float]]] = None
        best_neutral: Optional[Tuple[int, Tuple[float, float, float]]] = None

        for idx, dx, dz, cand in candidates:
            water_hits = 0
            dry_hits = 0
            for dist in (10.0, 20.0):
                px = math.floor(bb.pos[0] + dx * dist)
                pz = math.floor(bb.pos[2] + dz * dist)
                b_below = fetched.get((px, fy - 1, pz))
                b_feet = fetched.get((px, fy, pz))
                b_head = fetched.get((px, fy + 1, pz))
                has_water = any(
                    ent is not None and getattr(ent, "name", None) in WATER_BLOCKS
                    for ent in (b_below, b_feet, b_head)
                )
                if has_water:
                    water_hits += 1
                    continue
                standable_low = (
                    b_below is not None
                    and getattr(b_below, "name", None) not in NON_SOLID_BLOCKS
                    and getattr(b_below, "name", None) not in HAZARD_BLOCKS
                    and (b_feet is None or getattr(b_feet, "name", None) in PASS_THROUGH_BLOCKS)
                )
                standable_high = (
                    b_feet is not None
                    and getattr(b_feet, "name", None) not in NON_SOLID_BLOCKS
                    and getattr(b_feet, "name", None) not in HAZARD_BLOCKS
                    and (b_head is None or getattr(b_head, "name", None) in PASS_THROUGH_BLOCKS)
                )
                if standable_low or standable_high:
                    dry_hits += 1

            if water_hits > 0 and dry_hits == 0:
                self._mark_sector_excluded(bb, cand[0], cand[2], ttl=300.0)
                continue
            if dry_hits == 2 and water_hits == 0 and best_full_dry is None:
                best_full_dry = (idx, cand)
            elif dry_hits >= 1 and water_hits == 0 and best_partial_dry is None:
                best_partial_dry = (idx, cand)
            elif water_hits == 0 and best_neutral is None:
                best_neutral = (idx, cand)

        chosen = best_full_dry or best_partial_dry or best_neutral
        if chosen is None:
            return None
        self._surface_sector_idx = chosen[0] + 1
        return chosen[1]

    def _is_safe_lava_dig(self, bb: Blackboard, cell: Coord3) -> bool:
        cx, cy, cz = cell
        probe = [
            (cx, cy, cz),
            (cx, cy + 1, cz),
            (cx + 1, cy, cz),
            (cx - 1, cy, cz),
            (cx, cy, cz + 1),
            (cx, cy, cz - 1),
        ]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
        target_ent = fetched.get((cx, cy, cz))
        protected = set(bb.get("protected_cells") or ()) | {
            "bedrock", "obsidian", "crafting_table", "furnace", "chest", "nether_portal",
        }
        if target_ent is not None and (target_ent.name in protected or target_ent.name.endswith("_bed")):
            return False
        if (cx, cy, cz) in (bb.get("protected_cells") or ()):
            return False
        return not any(
            (ent := fetched.get(c)) is not None and (ent.name in HAZARD_BLOCKS or ent.name in LIQUID_BLOCKS)
            for c in probe
        )

    def _effective_lava_target_y(self, bb: Blackboard) -> int:
        if self.lava_target_y is not None:
            return int(self.lava_target_y)
        if deep_mining_ready(bb):
            return self._DEEP_LAVA_TARGET_Y
        return self._LAVA_SEARCH_TARGET_Y

    def _step_underground_lava_descent(self, bb: Blackboard) -> Optional[str]:
        """Deterministically staircase down to target_y (11 or -53) and tunnel safely until lava enters scan radius."""
        fx, fy, fz = block_coord(bb.pos)
        dirs = ((1, 0), (0, 1), (-1, 0), (0, -1))
        if fy <= 48 and _has_pickaxe_tier(bb.inventory_counts, "iron_pickaxe"):
            opp = self._dig.dig_nearest_of_types(
                bb,
                ("diamond_ore", "deepslate_diamond_ore", "gold_ore", "deepslate_gold_ore"),
                radius=4,
                collect=True,
                max_dy=3.0,
                candidate_filter=lambda c: self._is_safe_lava_dig(bb, c),
            )
            if opp.status in {"OK", "PROGRESSED"}:
                return "RUNNING"
            if opp.status == "UNKNOWN":
                return "UNKNOWN"
            if bb.writes_this_tick >= 1:
                return "RUNNING"

        target_y = self._effective_lava_target_y(bb)
        origin = (fx, fy, fz)
        heading = tunnel_heading.course(bb, self.ctx.gateway).get("heading")

        def routes(rise: int):
            if heading is None:
                return range(4)
            return tunnel_heading.directions(bb, self.ctx.gateway, origin, heading, rise)

        if fy > target_y:
            for index in routes(-1):
                dx, dz = dirs[index]
                stair_cells = [(fx + dx, fy + 1, fz + dz), (fx + dx, fy, fz + dz), (fx + dx, fy - 1, fz + dz)]
                if self.ctx.gateway.mining_roof_hazard(bb.dimension, stair_cells[0], standing=origin, entities=bb.entities):
                    continue
                floor_after = (fx + dx, fy - 2, fz + dz)
                fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, stair_cells + [floor_after], max_age=3.0)
                floor_ent = fetched.get(floor_after)
                if floor_ent is None or floor_ent.name in NON_SOLID_BLOCKS or floor_ent.name in HAZARD_BLOCKS:
                    continue
                if any(not fetched.get(c) or fetched[c].name in {"bedrock", "unknown", "occluded", "void_air"} for c in stair_cells):
                    continue
                blocked = False
                for cell in stair_cells:
                    ent = fetched.get(cell)
                    if ent is not None and ent.name not in AIR_BLOCKS:
                        if self.ctx.gateway.unreachable.is_blocked(bb.dimension, cell, "dig") or not self._is_safe_lava_dig(bb, cell):
                            blocked = True
                            break
                        d_out = self._dig.dig_block(bb, cell, collect=True)
                        if d_out.status == "OK":
                            tunnel_heading.note_step(bb, self.ctx.gateway, index if heading is None else heading, index, fx, fz)
                        return "RUNNING" if d_out.status in {"OK", "PROGRESSED"} else d_out.status
                if blocked:
                    continue
                n_out = self._nav.step_to(bb, (fx + dx + 0.5, float(fy - 1), fz + dz + 0.5), tolerance=0.6,
                                          avoid_block_breaking=lambda _: True)
                if n_out.status == "FAILED_LOCAL":
                    if bb.writes_this_tick >= 1:
                        return "RUNNING"
                    continue
                if n_out.status in {"OK", "PROGRESSED"}:
                    tunnel_heading.note_step(bb, self.ctx.gateway, index if heading is None else heading, index, fx, fz)
                return "RUNNING" if n_out.status in {"OK", "PROGRESSED"} else n_out.status
            if fy >= 58:
                return None

        # At y <= target_y (or underground staircase blocked by bedrock/void): dig safe 2-high horizontal tunnel
        cobble_total = bb.inventory_counts.get("cobblestone", 0) + bb.inventory_counts.get("cobbled_deepslate", 0)
        for index in routes(0):
            dx, dz = dirs[index]
            head_cell = (fx + dx, fy + 1, fz + dz)
            feet_cell = (fx + dx, fy, fz + dz)
            floor_cell = (fx + dx, fy - 1, fz + dz)
            if self.ctx.gateway.mining_roof_hazard(bb.dimension, head_cell, standing=origin, entities=bb.entities):
                continue
            fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, [head_cell, feet_cell, floor_cell], max_age=3.0)
            floor_ent = fetched.get(floor_cell)
            if floor_ent is None or floor_ent.name in NON_SOLID_BLOCKS or floor_ent.name in HAZARD_BLOCKS:
                continue
            if any(not fetched.get(c) or fetched[c].name in {"bedrock", "unknown", "occluded", "void_air"} for c in (head_cell, feet_cell)):
                continue
            blocked = False
            for cell in (head_cell, feet_cell):
                ent = fetched.get(cell)
                if ent is not None and ent.name not in AIR_BLOCKS:
                    if self.ctx.gateway.unreachable.is_blocked(bb.dimension, cell, "dig") or not self._is_safe_lava_dig(bb, cell):
                        blocked = True
                        break
                    d_out = self._dig.dig_block(bb, cell, collect=(cobble_total < 16))
                    if d_out.status == "OK":
                        tunnel_heading.note_step(bb, self.ctx.gateway, index if heading is None else heading, index, fx, fz)
                    return "RUNNING" if d_out.status in {"OK", "PROGRESSED"} else d_out.status
            if blocked:
                continue
            n_out = self._nav.step_to(bb, (fx + dx + 0.5, float(fy), fz + dz + 0.5), tolerance=0.6,
                                          avoid_block_breaking=lambda _: True)
            if n_out.status == "FAILED_LOCAL":
                if bb.writes_this_tick >= 1:
                    return "RUNNING"
                continue
            if n_out.status in {"OK", "PROGRESSED"}:
                tunnel_heading.note_step(bb, self.ctx.gateway, index if heading is None else heading, index, fx, fz)
            return "RUNNING" if n_out.status in {"OK", "PROGRESSED"} else n_out.status
        if tunnel_heading.request_review(bb, self.ctx.gateway, [0, -1] if fy > target_y else [0]):
            return "RUNNING"
        return None

    def _try_navigate_lava_cave_landmark(self, bb: Blackboard) -> Optional[str]:
        """Head toward a previously discovered underground lava_cave landmark before blind sweeps."""
        if self._lava_cave_exhausted:
            return None
        db = self.ctx.gateway.db
        lava_lm = load_anchor_landmark(db, bb, "last_lava_cave_anchor", "lava_cave", writer=self.name)
        if lava_lm is None or dist3(bb.pos, lava_lm) > 160.0 or dist3(bb.pos, lava_lm) <= 24.0:
            self._lava_cave_exhausted = True
            return None

        target = lava_lm
        entering_mouth = False
        _, fy, _ = block_coord(bb.pos)
        if fy >= 58 and lava_lm[1] < 54 and not self._lava_cave_entry_reached:
            entry = load_anchor_landmark(db, bb, "last_surface_anchor", "surface_entry", writer=self.name)
            if entry is not None and dist3(bb.pos, entry) <= 160.0:
                if dist3(bb.pos, entry) <= 3.0:
                    self._lava_cave_entry_reached = True
                    self._lava_cave_stalls = 0
                    self._lava_cave_last_pos = None
                else:
                    target = entry
                    entering_mouth = True

        if self._lava_cave_last_pos is not None and dist3(self._lava_cave_last_pos, bb.pos) < 0.35:
            self._lava_cave_stalls += 1
        elif self._lava_cave_last_pos is not None:
            self._lava_cave_stalls = 0
        self._lava_cave_last_pos = bb.pos
        if self._lava_cave_stalls >= 10:
            self._lava_cave_exhausted = True
            return None

        tol = 3.0 if entering_mouth else 16.0
        destination = (target[0] + 0.5, float(target[1]), target[2] + 0.5)
        surface_hop = fy >= 58 and bb.health <= 10 and dist2_xz(bb.pos, destination) > 16
        if surface_hop:
            destination = surface_waypoint(bb.pos, destination, 8)
            tol = 1.5
        n_out = self._nav.step_to(bb, destination, tolerance=tol, xz_only=surface_hop)
        if surface_hop and n_out.status == "OK":
            return "RUNNING"
        if n_out.status == "UNKNOWN":
            return "UNKNOWN"
        if n_out.status == "OK":
            if entering_mouth:
                self._lava_cave_entry_reached = True
                self._lava_cave_stalls = 0
                self._lava_cave_last_pos = None
            else:
                self._lava_cave_exhausted = True
            return "RUNNING" if bb.writes_this_tick >= 1 else None
        if n_out.status == "PROGRESSED":
            return "RUNNING"
        if n_out.status == "FAILED_LOCAL":
            self._lava_cave_stalls += 5 if (not entering_mouth and n_out.reason in {"no_3d_path", "path_not_found"}) else 1
            if self._lava_cave_stalls >= 10:
                self._lava_cave_exhausted = True
                return None
            return "RUNNING" if bb.writes_this_tick >= 1 else None
        return None

    def _search_lava_pool(self, bb: Blackboard) -> str:
        """Bounded surface sector sweep (excluding visited sectors) with deterministic y<=11 / wide-sector fallback."""
        lm_res = self._try_navigate_lava_cave_landmark(bb)
        if lm_res is not None:
            return lm_res
        if self._search_origin is None:
            self._search_origin = bb.pos
            self._mark_sector_excluded(bb, bb.pos[0], bb.pos[2])
            _, fy, _ = block_coord(bb.pos)
            if fy <= 40 and is_underground(bb, self.ctx.gateway):
                self._underground_search_active = True

        # Underground lava-level (y <= 11) descent / tunnel phase
        if self._underground_search_active:
            if self._underground_ticks < self._MAX_UNDERGROUND_TICKS:
                self._underground_ticks += 1
                res = self._step_underground_lava_descent(bb)
                if res is not None:
                    return res
            self._underground_search_active = False
            self._underground_blocked = True

        # Bounded surface wide-sector search (falling back to underground descent after first 4 sectors)
        if self._surface_sectors_visited >= self._MAX_SURFACE_SECTORS_TOTAL:
            bb.last_failure_reason = "no_lava_pool_found"
            return "NEEDS_AI"

        if (
            not self._underground_blocked
            and self._surface_sectors_visited >= self._MAX_SURFACE_SECTORS_BEFORE_DESCENT
            and self._underground_ticks < self._MAX_UNDERGROUND_TICKS
        ):
            fy_cur = block_coord(bb.pos)[1]
            prep_res = ensure_surface_descent_wood(self, self.ctx, self.catalogue, bb, fy_cur, MIN_DESCENT_WOOD_EQ)
            if prep_res is not None:
                return prep_res
            station_res = ensure_surface_portable_stations(self, self.ctx, self.catalogue, bb, fy_cur, need_furnace=True)
            if station_res is not None:
                return station_res
            self._underground_search_active = True
            self._underground_ticks += 1
            res = self._step_underground_lava_descent(bb)
            if res is not None:
                return res
            self._underground_search_active = False
            self._underground_blocked = True

        if self._current_sector_target is None:
            self._current_sector_target = self._pick_next_surface_sector(bb)
            self._surface_sector_ticks = 0
            if self._current_sector_target is None:
                if not self._underground_blocked and self._underground_ticks < self._MAX_UNDERGROUND_TICKS:
                    self._underground_search_active = True
                    return "RUNNING"
                bb.last_failure_reason = "no_lava_pool_found"
                return "NEEDS_AI"

        wp = self._current_sector_target
        if bool(bb.status.get("in_water") or bb.status.get("submerged")):
            self._mark_sector_excluded(bb, bb.pos[0], bb.pos[2])
            self._mark_sector_excluded(bb, wp[0], wp[2])
            self._current_sector_target = None
            self._surface_sector_ticks = 0
            self._surface_sectors_visited += 1
            return "RUNNING"
        if dist2_xz(bb.pos, wp) <= 6.0 or self._surface_sector_ticks >= self._MAX_TICKS_PER_SECTOR:
            self._mark_sector_excluded(bb, bb.pos[0], bb.pos[2])
            self._mark_sector_excluded(bb, wp[0], wp[2])
            self._current_sector_target = None
            self._surface_sector_ticks = 0
            self._surface_sectors_visited += 1
            return "RUNNING"

        self._surface_sector_ticks += 1
        out = self._nav.step_to(bb, wp, tolerance=6.0, xz_only=True)
        if out.status in {"OK", "FAILED_LOCAL"}:
            self._mark_sector_excluded(bb, bb.pos[0], bb.pos[2])
            self._mark_sector_excluded(bb, wp[0], wp[2])
            self._current_sector_target = None
            self._surface_sector_ticks = 0
            self._surface_sectors_visited += 1
            return "RUNNING"
        return "RUNNING" if out.status == "PROGRESSED" else out.status

    def _find_nearest_lava_sources(self, bb: Blackboard, radius: int = 64) -> List[Coord3]:
        rows = self.ctx.gateway.scan_blocks(
            bb.dimension,
            ["lava"],
            radius=radius,
            limit=32,
            properties={"level": 0},
        )
        out: List[Coord3] = []
        for r in rows:
            pos = r.get("pos")
            props = r.get("properties") or {}
            if isinstance(pos, list) and len(pos) == 3 and str(props.get("level", "0")) == "0":
                c = (int(pos[0]), int(pos[1]), int(pos[2]))
                if not self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "fluid_pickup"):
                    out.append(c)
        out.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)))
        return out

    def _approach_work_stair(self, bb: Blackboard, anchor: Coord3, target: Coord3, *, returning: bool = False) -> Optional[str]:
        """Return through the gallery to a dry, reachable work step before casting or placing a mold."""
        if self._excavated_worksite != anchor and (returning or dist3(bb.pos, target) <= 4.5):
            return None
        ax, ay, az = anchor
        fx, fy, fz = block_coord(bb.pos)
        width, depth = (fz - az, fx - ax) if self._portal_axis == "z" else (fx - ax, fz - az)
        if returning and -1 <= width <= 2 and 1 <= depth <= 3 and ay - 1 <= fy <= ay + 3:
            # The bucket primitive owns the last few steps to its sight line,
            # including swimming through water spilling off the upper mold.
            return None
        columns = [(ax + w, az + 2) if self._portal_axis == "x" else (ax + 2, az + w) for w in (-1, 0, 1, 2)]
        cells = [(x, y, z) for x, z in columns for y in range(ay - 1, ay + 4)]
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, cells, max_age=3.0)
        aim = (target[0] + .5, float(target[1]), target[2] + .5)
        stands = []
        for x, z in columns:
            for y in range(ay, ay + 3):
                foot, head = (x, y, z), (x, y + 1, z)
                floor = blocks.get((x, y - 1, z))
                if (target in (foot, head) or floor is None or floor.name in NON_SOLID_BLOCKS | HAZARD_BLOCKS
                        or any(not blocks.get(c) or blocks[c].name not in AIR_BLOCKS for c in (foot, head))):
                    continue
                dest = (x + .5, float(y), z + .5)
                reach = dist3((x + .5, y + 1.62, z + .5), aim)
                if reach > 4.35 or self.ctx.gateway.unreachable.is_edge_blocked(bb.dimension, block_coord(bb.pos), foot):
                    continue
                if block_coord(bb.pos) == foot:
                    return None
                stands.append((dist3(bb.pos, dest), reach, dest))
        if not stands:
            return None
        destination = min(stands)[2]
        out = self._nav.step_to(bb, destination, tolerance=.45, prefer_3d=dist3(bb.pos, destination) > 5,
                                avoid_block_breaking=lambda _: True)
        if out.status == "FAILED_LOCAL" and out.reason in {"timeout", "no_3d_path", "path_not_found", "stalled_no_displacement"}:
            self.ctx.gateway.unreachable.record_blocked_edge(bb.dimension, block_coord(bb.pos), block_coord(destination))
            return "RUNNING"
        return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status

    def _enter_excavated_portal(self, bb: Blackboard, portal_cells: Set[Coord3]) -> Optional[str]:
        """Cross the casting trench from the working side of a verified lit frame."""
        anchor = self._excavated_worksite
        if anchor is None or self._portal_anchor != anchor or anchor not in portal_cells:
            return None
        ax, ay, az = anchor
        nx, nz = (1, 0) if self._portal_axis == "z" else (0, 1)
        bottom = [c for c in self._interior_cells(anchor, self._portal_axis) if c[1] == ay and c in portal_cells]
        px, _, pz = min(bottom, key=lambda c: dist3(bb.pos, (c[0] + nx + .5, ay, c[2] + nz + .5)))
        x, z = px + nx, pz + nz
        floor = (x, ay - 1, z)
        doorway = [(x, ay + dy, z) for dy in (0, 1, 2)]
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, [floor, *doorway], max_age=1.0)
        if any(blocks.get(c) is None for c in [floor, *doorway]):
            return None
        if blocks[floor].name in AIR_BLOCKS | WATER_BLOCKS:
            return self._place_block_safe(bb, anchor, floor, allow_dirt=True)
        if blocks[floor].name in NON_SOLID_BLOCKS | HAZARD_BLOCKS:
            return None
        for c in doorway:
            if blocks[c].name in STABLE_ROCK_BLOCKS | {"cobblestone", "cobbled_deepslate", "dirt"}:
                out = self._dig.dig_block(bb, c, collect=False)
                return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status
            if blocks[c].name not in AIR_BLOCKS:
                return None
        if block_coord(bb.pos) != (x, ay, z):
            out = self._nav.step_to(bb, (x + .5, float(ay), z + .5), tolerance=.4, prefer_3d=True,
                                    avoid_block_breaking=lambda _: True)
        else:
            yaw = math.atan2(bb.pos[0] - px - .5, bb.pos[2] - pz - .5)
            action = {"forward": True, "yaw": yaw, "ms": 320, "wait": True}
            out = self.ctx.execute_write(bb, "control", action, lambda: self.ctx.client.control(**action))
        if out.status == "FAILED_LOCAL":
            return "RUNNING" if bb.writes_this_tick >= 1 else None
        return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status

    def _place_block_safe(self, bb: Blackboard, anchor: Coord3, cell: Coord3, *, allow_dirt: bool = False) -> str:
        """Place cobblestone/cobbled_deepslate (or dirt for non-lava work stair if requested), acquiring cobblestone batch if empty."""
        inv = bb.inventory_counts
        if inv.get("cobblestone", 0) + inv.get("cobbled_deepslate", 0) < 1:
            if allow_dirt and inv.get("dirt", 0) >= 1:
                item = "dirt"
            else:
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "cobblestone", 16))
        elif inv.get("cobblestone", 0) >= 1:
            item = "cobblestone"
        else:
            item = "cobbled_deepslate"
        fx, fy, fz = block_coord(bb.pos)
        occupying = cell in {(fx, fy, fz), (fx, fy + 1, fz)}
        if cell[1] >= anchor[1] + 1 or occupying:
            approach = self._approach_work_stair(bb, anchor, cell)
            if approach is not None:
                return approach
        if occupying:
            out = self._nav.step_to(bb, (cell[0] + 0.5, float(fy), cell[2] + 2.5), tolerance=0.5, xz_only=True)
            return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status
        nbs = [
            (cell[0] + ox, cell[1] + oy, cell[2] + oz)
            for ox, oy, oz in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))
        ]
        nb_map = self.ctx.gateway.prefetch_blocks(bb.dimension, nbs, max_age=3.0)
        if not any((nb_e := nb_map.get(nb)) is not None and nb_e.name not in NON_SOLID_BLOCKS for nb in nbs):
            bb.last_failure_reason = "place:no_support_precheck"
            return "FAILED_LOCAL"
        out = self._place.place_at(bb, item, cell)
        if out.status in {"OK", "PROGRESSED"}:
            self._place_occupied_retries = 0
            return "RUNNING"
        if out.status == "FAILED_LOCAL" and out.reason in {"occupied", "timeout"}:
            cur = self.ctx.gateway.get_block(bb.dimension, cell, max_age=0.5)
            if cur is not None and cur.name not in NON_SOLID_BLOCKS:
                self._place_occupied_retries = 0
                return "RUNNING"
            retries = int(getattr(self, "_place_occupied_retries", 0)) + 1
            self._place_occupied_retries = retries
            if retries <= 3:
                step_out = self._nav.step_to(bb, (anchor[0] + 0.5, float(anchor[1] - 1), anchor[2] + 2.5), tolerance=0.5)
                if step_out.status in {"OK", "PROGRESSED"} or bb.writes_this_tick:
                    return "RUNNING"
        return out.status

    def _place_cobble_safe(self, bb: Blackboard, anchor: Coord3, cell: Coord3) -> str:
        return self._place_block_safe(bb, anchor, cell, allow_dirt=False)

    def on_tick(self, bb: Blackboard) -> str:
        if bb.dimension == "the_nether":
            return "COMPLETED"

        if (
            self._active_child is not None
            and (
                self._active_child.name == "return_to_surface"
                or (
                    not self._portal_complete_unlit
                    and isinstance(self._active_child, AcquireItemTask)
                    and self._active_child.item in PICKAXE_TIERS
                )
            )
        ):
            child_res = handle_active_tool_or_surface_child(self, bb)
            if child_res is not None:
                return child_res

        # A material trip may travel well beyond the portal's work radius.
        if isinstance(self._active_child, AcquireItemTask) and (
            self._active_child.item == "cobblestone" or
            (self._portal_complete_unlit and self._active_child.item == "diamond_pickaxe")
        ):
            if self._active_child.is_finished(bb):
                self._clear_child(bb)
            else:
                return self.run_child(bb, self._active_child)

        if not self._gallery_memory_loaded:
            load_anchor_landmark(self.ctx.gateway.db, bb, "last_portal_gallery", "portal_gallery", writer=self.name)
            self._gallery_memory_loaded = True
        old_gallery = bb.get("last_portal_gallery")
        if self._portal_anchor is None and old_gallery and dist3(bb.pos, old_gallery) <= 20:
            # Only a locally excavated X-axis site has this landmark. Confirm its
            # bottom beam before choosing it over another portal after a restart.
            foot = self._frame_cells(old_gallery)
            blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, foot, max_age=3)
            if blocks.get(foot[0]) and blocks[foot[0]].name == "obsidian":
                self._portal_anchor = self._excavated_worksite = old_gallery
                self._portal_complete_unlit = all(blocks.get(c) and blocks[c].name == "obsidian" for c in foot)

        # 1) If a lit nether_portal already exists nearby -> clear any cobblestone mold blocking its doorway and step in!
        portals = self.ctx.gateway.scan_blocks(bb.dimension, ["nether_portal"], radius=48, limit=12)
        if portals:
            portal_cells = {(int(r["pos"][0]), int(r["pos"][1]), int(r["pos"][2])) for r in portals}
            cur_cell = block_coord(bb.pos)
            in_portal = cur_cell in portal_cells or (cur_cell[0], cur_cell[1] + 1, cur_cell[2]) in portal_cells
            if in_portal:
                wait_ticks = int(getattr(self, "_portal_wait_ticks", 0)) + 1
                self._portal_wait_ticks = wait_ticks
                if wait_ticks > 20:
                    bb.last_failure_reason = "nether_portal_teleport_timeout"
                    return "NEEDS_AI"
                out = self.ctx.execute_write(
                    bb,
                    "control",
                    {"sneak": True, "ms": 650, "wait": True},
                    lambda: self.ctx.client.control(sneak=True, ms=650, wait=True),
                    unknown_center=cur_cell,
                )
                if out.status == "UNKNOWN":
                    return "UNKNOWN"
                bb.last_action_outcome = "nether_portal_waiting"
                return "RUNNING"
            self._portal_wait_ticks = 0
            entrance = self._enter_excavated_portal(bb, portal_cells)
            if entrance is not None:
                return entrance

            portals.sort(key=lambda r: (r["pos"][1], dist3(bb.pos, (r["pos"][0] + 0.5, r["pos"][1] + 0.5, r["pos"][2] + 0.5))))
            ppos = portals[0]["pos"]
            px, py, pz = int(ppos[0]), int(ppos[1]), int(ppos[2])
            door_pairs = [
                [(px, py, pz + 1), (px, py + 1, pz + 1)],
                [(px, py, pz - 1), (px, py + 1, pz - 1)],
                [(px + 1, py, pz), (px + 1, py + 1, pz)],
                [(px - 1, py, pz), (px - 1, py + 1, pz)],
            ]
            door_cells = [c for pair in door_pairs for c in pair]
            door_fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, door_cells, max_age=2.0)
            any_open = any(
                all((e := door_fetched.get(c)) is not None and e.name in AIR_BLOCKS for c in pair)
                for pair in door_pairs
            )
            if not any_open:
                for c in door_cells:
                    ent = door_fetched.get(c)
                    if ent is not None and ent.name not in (AIR_BLOCKS | {"obsidian", "nether_portal", "bedrock"}):
                        dig_out = self._dig.dig_block(bb, c, collect=False)
                        return "RUNNING" if dig_out.status in {"OK", "PROGRESSED"} else dig_out.status
            out = self._nav.step_to(bb, (px + 0.5, float(py), pz + 0.5), tolerance=0.3)
            if out.status == "FAILED_LOCAL":
                if bb.writes_this_tick:
                    return "RUNNING"
                # Dig any remaining doorway block if 3D pathfinding failed after obsidian completion
                for c in door_cells:
                    ent = self.ctx.gateway.get_block(bb.dimension, c, max_age=1.0)
                    if ent is not None and ent.name not in (AIR_BLOCKS | {"obsidian", "nether_portal", "bedrock"}):
                        dig_out = self._dig.dig_block(bb, c, collect=False)
                        return "RUNNING" if dig_out.status in {"OK", "PROGRESSED"} else dig_out.status
            return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status

        # 1.5) Detect an existing unlit 4x5 obsidian portal (either axis) or reusable ruined portal before lava sweep
        partial_ruined: Optional[Tuple[Coord3, int]] = None
        if self._portal_anchor is None:
            obs_anchor, obs_axis, obs_count = self._scan_existing_obsidian_portal(bb, radius=48)
            if obs_anchor is not None and obs_count == 10:
                self._portal_anchor = obs_anchor
                self._portal_axis = obs_axis
                self._portal_complete_unlit = True
            elif obs_anchor is not None and obs_count >= 4:
                partial_ruined = (obs_anchor, obs_count)

        # 1.75) Underground overworld tool/wood stop-loss before approaching/excavating without a portal frame
        if not self._portal_complete_unlit and bb.dimension == "overworld":
            _, fy, _ = block_coord(bb.pos)
            if fy < 54:
                frame_has_obsidian = False
                if self._portal_anchor is not None:
                    f_cells = self._frame_cells(self._portal_anchor, axis=self._portal_axis)
                    f_blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, f_cells, max_age=3.0)
                    frame_has_obsidian = any(
                        (ent := f_blocks.get(c)) is not None and ent.name == "obsidian"
                        for c in f_cells
                    )
                has_capable_kit = (
                    _has_pickaxe_tier(bb.inventory_counts, "diamond_pickaxe")
                    or (
                        _has_pickaxe_tier(bb.inventory_counts, "iron_pickaxe")
                        and bb.inventory_counts.get("flint_and_steel", 0) >= 1
                    )
                )
                if (
                    not has_capable_kit
                    and (
                        self._portal_anchor is None
                        or not frame_has_obsidian
                        or isinstance(self._active_child, ApproachPortalWorksiteTask)
                        or bb.last_failure_reason == "dig:no_proper_tool"
                    )
                ):
                    guard_res = check_underground_tool_and_wood_guard(
                        self, self.ctx, self.catalogue, bb, fy, "stone_pickaxe",
                    )
                    if guard_res is not None:
                        return guard_res

        # 2) Ensure speedrun portal kit: flint_and_steel always; pickaxe/bucket only if casting needed
        inv = bb.inventory_counts
        preparing_shield = isinstance(self._active_child, AcquireItemTask) and self._active_child.item == "shield"
        spare_iron = inv.get("iron_ingot", 0) or (
            inv.get("raw_iron", 0) and (inv.get("coal", 0) or inv.get("charcoal", 0))
            and (inv.get("furnace", 0) or inv.get("cobblestone", 0) >= 8)
        )
        archer_on_route = (inv.get("lava_bucket") and (inv.get("water_bucket") or inv.get("bucket"))
                           and inv.get("iron_ingot", 0) >= 2 and any(
                               e.get("name") in RANGED_MOBS and isinstance(e.get("pos"), (list, tuple))
                               and len(e["pos"]) == 3 and abs(e["pos"][1] - bb.pos[1]) <= 6
                               and dist3(bb.pos, e["pos"]) <= 24 for e in bb.entities))
        needs_shield = archer_on_route or (bb.health <= 8 and inv.get("water_bucket") and inv.get("flint_and_steel"))
        if (not self._portal_complete_unlit and not self._shield_prep_failed and not bb.shield_equipped
                and (preparing_shield or (needs_shield and not inv.get("shield") and inv.get("crafting_table")
                     and spare_iron and convertible_planks(inv) >= 6))):
            result = self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "shield", 1))
            if result in {"RUNNING", "UNKNOWN"}:
                return result
            self._shield_prep_failed = True
            self._clear_child(bb)
            if bb.writes_this_tick:
                return "RUNNING"
        preparing_sword = isinstance(self._active_child, AcquireItemTask) and self._active_child.item == "stone_sword"
        if (
            not self._portal_complete_unlit and bb.pos[1] < 54 and self._weapon_prep_steps < 6
            and (preparing_sword or (
                inv.get("crafting_table", 0) and inv.get("cobblestone", 0) >= 2 and inv.get("stick", 0)
                and not any(qty > 0 and item.endswith(("_sword", "_axe")) for item, qty in inv.items())
                and any(
                    mob.get("name") in HOSTILE_MOBS and isinstance(mob.get("pos"), list) and len(mob["pos"]) == 3
                    and abs(mob["pos"][1] - bb.pos[1]) <= 5 and dist3(bb.pos, mob["pos"]) <= 24
                    for mob in bb.entities
                )
            ))
        ):
            self._weapon_prep_steps += 1
            res = self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "stone_sword", 1))
            if res in {"UNKNOWN", "RUNNING"}:
                return res
            self._weapon_prep_steps = 6
            if bb.writes_this_tick:
                return "RUNNING"
        if not self._portal_complete_unlit and bb.pos[1] < 54:
            making_pick = isinstance(self._active_child, AcquireItemTask) and self._active_child.item == "diamond_pickaxe"
            if making_pick and inv.get("diamond_pickaxe", 0):
                return self.run_child(bb, self._active_child)
            if (inv.get("diamond", 0) >= 3 and not _has_pickaxe_tier(inv, "diamond_pickaxe")
                    and _pickaxe_effective_durability(bb, "iron_pickaxe") < 35):
                planks_needed = (0 if inv.get("crafting_table") or making_pick else 4) + (0 if inv.get("stick", 0) >= 2 else 2)
                if convertible_planks(inv) >= planks_needed:
                    return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "diamond_pickaxe", 1))
        has_any_bucket = any(inv.get(item, 0) for item in ("bucket", "water_bucket", "lava_bucket"))
        if (not self._portal_complete_unlit and self._portal_anchor is None
                and inv.get("lava_bucket") and inv.get("bucket") and not inv.get("water_bucket")):
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "water_bucket", 1))
        if inv.get("flint_and_steel", 0) < 1:
            # Mine and smelt the three bucket ingots and one ignition ingot in the same trip.
            if not self._portal_complete_unlit and not has_any_bucket and _has_pickaxe_tier(inv, "stone_pickaxe"):
                finishing_iron = isinstance(self._active_child, AcquireItemTask) and self._active_child.item == "iron_ingot"
                if inv.get("iron_ingot", 0) < 4 or finishing_iron:
                    return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "iron_ingot", 4))
            return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "flint_and_steel", 1))
        if not self._portal_complete_unlit:
            # Stone mines the iron for the bucket and clears the casting mold.
            if not _has_pickaxe_tier(inv, "stone_pickaxe"):
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "stone_pickaxe", 1))
            if not has_any_bucket:
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "water_bucket", 1))
            if inv.get("water_bucket", 0) < 1 and inv.get("lava_bucket", 0) < 1 and self._portal_anchor is None:
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "water_bucket", 1))

        # 3 & 4) Locate lava pool / anchor portal site (reusing complete unlit or near-lava ruined portal if found)
        lava_sources: List[Coord3] = []
        if not self._portal_complete_unlit:
            lava_sources = self._find_nearest_lava_sources(bb, radius=64)
            if partial_ruined is not None and self._portal_anchor is None:
                p_anchor, p_obs = partial_ruined
                can_finish_with_obs = inv.get("obsidian", 0) >= (10 - p_obs)
                near_lava = bool(
                    lava_sources
                    and dist3(
                        (p_anchor[0] + 0.5, float(p_anchor[1]), p_anchor[2] + 0.5),
                        (lava_sources[0][0] + 0.5, float(lava_sources[0][1]), lava_sources[0][2] + 0.5),
                    ) <= 32.0
                )
                if can_finish_with_obs or near_lava:
                    self._portal_anchor = p_anchor
                    self._portal_axis = "x"
            if not lava_sources and self._portal_anchor is None:
                return self._search_lava_pool(bb)
            if self._portal_anchor is None and lava_sources:
                self._portal_anchor = self._select_portal_anchor(bb, lava_sources)
                self._portal_axis = "x"
                if self.ctx.gateway.db is not None:
                    self.ctx.gateway.db.save_landmark(bb.dimension, "lava_pool", "portal_site", self._portal_anchor)

        assert self._portal_anchor is not None
        anchor = self._portal_anchor
        # Protect portal frame, mold walls, work stair, and underlying doorway footing from cobblestone mining/micro-dig!
        ax, ay, az = anchor
        protected: Set[Coord3] = set(self._frame_cells(anchor, axis=self._portal_axis)) | set(self._work_stair_cells(anchor))
        for dx in range(-3, 5):
            for dy in range(-2, 5):
                for dz in range(-2, 4):
                    protected.add((ax + dx, ay + dy, az + dz))
        if isinstance(self._active_child, ApproachPortalWorksiteTask):
            # Never block the worksite excavator from carving out its own gallery and water slots.
            protected -= set(self._active_child._bay_cells) | set(self._active_child._water_slots)
        bb.set("protected_cells", protected, writer=self.name)
        site_stand = (anchor[0] + 0.5, float(anchor[1] - 1), anchor[2] + 2.5)
        # Only re-center to portal site if we wandered far away (never yank back while walking 8-18m to lava/water pools!)
        if dist3(bb.pos, site_stand) > 24.0:
            out = self._nav.step_to(bb, site_stand, tolerance=3.0)
            return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status

        # 5) Inspect all 10 portal obsidian cells + 6 interior cells in one batch (freshness <= 3s!)
        frame = self._frame_cells(anchor, axis=self._portal_axis)
        interior = self._interior_cells(anchor, axis=self._portal_axis)
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, frame + interior, max_age=3.0)
        missing_frame = [c for c in frame if (fetched.get(c) is None or fetched[c].name != "obsidian")]

        if not missing_frame:
            # Pick up any active quench water source before clearing/igniting portal so water never extinguishes fire
            if self._quench_water_pos is not None and inv.get("water_bucket", 0) < 1 and inv.get("bucket", 0) > 0:
                pw = self.ctx.gateway.get_block(bb.dimension, self._quench_water_pos, max_age=1.5)
                if pw is not None and pw.name == "water" and str(pw.properties.get("level", "0")) == "0":
                    out = self._fluid.pickup_liquid(bb, self._quench_water_pos)
                    if out.status in {"OK", "PROGRESSED"}:
                        if out.status == "OK":
                            self._quench_water_pos = None
                        return "RUNNING"
                    if out.status == "UNKNOWN":
                        return "UNKNOWN"
                self._quench_water_pos = None
            # Clear any temporary mold/scaffold blocks left inside the 2x3 portal interior before lighting!
            has_any_pick = any(inv.get(p, 0) > 0 for p in PICKAXE_TIERS)
            for ic in interior:
                ient = fetched.get(ic)
                if ient is not None and ient.name not in (AIR_BLOCKS | {"fire", "nether_portal"}):
                    if ient.name == "obsidian" and not _has_pickaxe_tier(inv, "diamond_pickaxe"):
                        self._portal_complete_unlit = True
                        return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "diamond_pickaxe", 1))
                    out = self._dig.dig_block(
                        bb,
                        ic,
                        collect=self._excavated_worksite != anchor,
                        allow_barehand_escape=(ient.name != "obsidian" and not has_any_pick),
                    )
                    return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status
            # Frame complete & interior clear! Ignite bottom obsidian with flint_and_steel!
            out = self._fluid.ignite(bb, (anchor[0], anchor[1] - 1, anchor[2]))
            return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status

        # 6) Cast next missing obsidian frame cell:
        def _outcome_status(out) -> str:
            if out.status in {"OK", "PROGRESSED"}:
                self._nav_timeouts = 0
                return "RUNNING"
            if out.status == "FAILED_LOCAL" and out.reason in {"timeout", "fluid_stance_stall"}:
                streak = int(getattr(self, "_nav_timeouts", 0)) + 1
                self._nav_timeouts = streak
                if streak <= 3:
                    return "RUNNING"
            return out.status

        target_cell = missing_frame[0]
        if inv.get("lava_bucket"):
            approach = self._approach_work_stair(bb, anchor, target_cell, returning=True)
            if approach is not None:
                return approach
        if inv.get("obsidian", 0) > 0:
            out = self._place.place_at(bb, "obsidian", target_cell)
            return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status

        cur_ent = fetched.get(target_cell)
        # 6a) If target_cell holds uneven terrain or a temporary cobblestone mold block from an adjacent cell, dig it!
        if cur_ent is not None and cur_ent.name not in (AIR_BLOCKS | {"lava", "water", "obsidian"}):
            if isinstance(self._active_child, ApproachPortalWorksiteTask):
                access = self._active_child
                result = self.run_child(bb, access)
                if access.is_finished(bb):
                    self._excavated_worksite = anchor
                    if self._portal_axis == "x":
                        save_anchor_landmark(self.ctx.gateway.db, bb, "last_portal_gallery", "portal_gallery", anchor,
                                             writer=self.name)
                return result
            if (cur_ent.name in STABLE_ROCK_BLOCKS and len(missing_frame) == len(frame)
                    and bb.pos[1] < 54 and abs(bb.pos[1] - target_cell[1]) <= 5
                    and 4.5 < dist3(bb.pos, target_cell) <= 18 and is_underground(bb, self.ctx.gateway)):
                ax, ay, az = anchor
                stand = (ax, ay, az + 2) if self._portal_axis == "x" else (ax + 2, ay, az)
                return self.run_child(bb, ApproachPortalWorksiteTask(self.ctx, self.catalogue, stand, target_cell))
            # Leave excavated rock where it drops instead of walking into the
            # casting trench immediately before water is released there.
            out = self._dig.dig_block(bb, target_cell, collect=self._excavated_worksite != anchor)
            return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status

        # 6a.5) Reclaim leftover quench water ONLY if it is NOT orthogonally adjacent to the current target_cell!
        is_adj_quench = (
            self._quench_water_pos is not None
            and (
                abs(self._quench_water_pos[0] - target_cell[0])
                + abs(self._quench_water_pos[1] - target_cell[1])
                + abs(self._quench_water_pos[2] - target_cell[2])
            ) == 1
        )
        if (
            (cur_ent is None or cur_ent.name != "lava")
            and self._quench_water_pos is not None
            and not is_adj_quench
            and inv.get("water_bucket", 0) < 1
            and inv.get("bucket", 0) > 0
        ):
            pw = self.ctx.gateway.get_block(bb.dimension, self._quench_water_pos, max_age=1.0)
            if pw is not None and pw.name == "water" and str(pw.properties.get("level", "0")) == "0":
                out = self._fluid.pickup_liquid(bb, self._quench_water_pos)
                if out.status in {"OK", "PROGRESSED"}:
                    if out.status == "OK":
                        self._quench_water_pos = None
                        self._quench_reclaimed_at = time.monotonic()
                    return "RUNNING"
                if out.status == "UNKNOWN":
                    return "UNKNOWN"
                self._quench_water_pos = None
                return "RUNNING"
            else:
                self._quench_water_pos = None

        # 6b) If target_cell already has stationary lava -> quench via adjacent quench_cell!
        if cur_ent is not None and cur_ent.name == "lava":
            if inv.get("water_bucket", 0) < 1:
                reclaim_pos = self._quench_water_pos or self._parked_water_pos
                if reclaim_pos is not None and inv.get("bucket", 0) > 0:
                    pw = self.ctx.gateway.get_block(bb.dimension, reclaim_pos, max_age=3.0)
                    if pw is not None and pw.name == "water" and str(pw.properties.get("level", "0")) == "0":
                        out = self._fluid.pickup_liquid(bb, reclaim_pos)
                        if out.status in {"OK", "PROGRESSED"}:
                            if out.status == "OK":
                                if reclaim_pos == self._quench_water_pos:
                                    self._quench_water_pos = None
                                else:
                                    self._parked_water_pos = None
                            return "RUNNING"
                        if out.status == "UNKNOWN":
                            return "UNKNOWN"
                        if reclaim_pos == self._quench_water_pos:
                            self._quench_water_pos = None
                        else:
                            self._parked_water_pos = None
                        return "RUNNING"
                    else:
                        if reclaim_pos == self._quench_water_pos:
                            self._quench_water_pos = None
                        else:
                            self._parked_water_pos = None
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "water_bucket", 1))

            quench_cell, need_support = self._pick_quench_cell(bb, target_cell)
            if quench_cell is None:
                blocker = self._find_removable_quench_blocker(bb, target_cell)
                if blocker is not None:
                    dig_out = self._dig.dig_block(bb, blocker, collect=False)
                    return "RUNNING" if dig_out.status in {"OK", "PROGRESSED"} else dig_out.status
                bb.last_failure_reason = "no_adjacent_quench_cell"
                return "NEEDS_AI"
            if need_support is not None:
                sup_to_place = self._lowest_unfilled_in_column(bb, need_support, anchor[1] - 1)
                return self._place_cobble_safe(bb, anchor, sup_to_place)

            out = self._fluid.pour_liquid(bb, quench_cell, bucket_item="water_bucket")
            if out.status == "OK":
                self._quench_water_pos = quench_cell
            return _outcome_status(out)

        # 6c) Ensure stepped cobblestone work platform exists before casting upper layers (y >= ay+1)
        if target_cell[1] >= anchor[1] + 1:
            stair_cells = self._work_stair_cells(anchor, target_y=target_cell[1])
            stair_fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, stair_cells, max_age=5.0)
            for sc in stair_cells:
                se = stair_fetched.get(sc)
                if se is None or se.name in NON_SOLID_BLOCKS:
                    return self._place_block_safe(bb, anchor, self._lowest_unfilled_in_column(bb, sc, anchor[1] - 1), allow_dirt=True)

        # 6d) Ensure solid support directly below target_cell (for bottom frame or upper layers)
        support_cell = (target_cell[0], target_cell[1] - 1, target_cell[2])
        sup = self.ctx.gateway.get_block(bb.dimension, support_cell, allow_fetch=True)
        if sup is None or sup.name in NON_SOLID_BLOCKS:
            return self._place_cobble_safe(bb, anchor, self._lowest_unfilled_in_column(bb, support_cell, anchor[1] - 1))

        # Protect the doorway and contain the lava before emptying the bucket.
        preferred_quench = self._quench_water_pos if is_adj_quench and self._quench_water_pos is not None else (target_cell[0], target_cell[1], target_cell[2] + 1)
        mold_cell = self._next_mold_cell(bb, anchor, target_cell, preferred_quench)
        if mold_cell is not None:
            return self._place_cobble_safe(bb, anchor, mold_cell)

        # A second bucket lets the excavated gallery stay dry for the return
        # trip. Release its cooling water only once the lava is on site.
        has_lava = bool(inv.get("lava_bucket"))
        carrying_water = self._excavated_worksite == anchor and bool(inv.get("water_bucket"))
        # On the top beam, a pre-poured water column submerges both the feet
        # and head of the only high step. Pour lava into the prepared mold
        # from the dry step first, then quench through the adjacent cell.
        pre_quench = has_lava and carrying_water and target_cell[1] < anchor[1] + 3
        if pre_quench or (not has_lava and not (carrying_water and inv.get("bucket"))):
            quench_cell, need_support = self._pick_quench_cell(bb, target_cell)
            if quench_cell is not None:
                if need_support is not None:
                    sup_to_place = self._lowest_unfilled_in_column(bb, need_support, anchor[1] - 1)
                    return self._place_cobble_safe(bb, anchor, sup_to_place)
                q_ent = self.ctx.gateway.get_block(bb.dimension, quench_cell, max_age=1.5)
                quench_has_water = q_ent is not None and q_ent.name == "water" and str(q_ent.properties.get("level", "0")) == "0"
                if not quench_has_water:
                    if inv.get("water_bucket", 0) < 1:
                        reclaim_pos = self._quench_water_pos or self._parked_water_pos
                        if reclaim_pos is not None and inv.get("bucket", 0) > 0:
                            pw = self.ctx.gateway.get_block(bb.dimension, reclaim_pos, max_age=1.5)
                            if pw is not None and pw.name == "water" and str(pw.properties.get("level", "0")) == "0":
                                out = self._fluid.pickup_liquid(bb, reclaim_pos)
                                if out.status in {"OK", "PROGRESSED"}:
                                    if out.status == "OK":
                                        if reclaim_pos == self._quench_water_pos:
                                            self._quench_water_pos = None
                                        else:
                                            self._parked_water_pos = None
                                    return "RUNNING"
                                if out.status == "UNKNOWN":
                                    return "UNKNOWN"
                                if reclaim_pos == self._quench_water_pos:
                                    self._quench_water_pos = None
                                else:
                                    self._parked_water_pos = None
                                return "RUNNING"
                            else:
                                if reclaim_pos == self._quench_water_pos:
                                    self._quench_water_pos = None
                                else:
                                    self._parked_water_pos = None
                        return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "water_bucket", 1))
                    out = self._fluid.pour_liquid(bb, quench_cell, bucket_item="water_bucket")
                    if out.status == "OK":
                        self._quench_water_pos = quench_cell
                    return _outcome_status(out)

        if not has_lava:
            if inv.get("bucket", 0) < 1:
                if inv.get("water_bucket", 0) > 0:
                    pit_mode, water_spot = self._find_or_prepare_water_pit(bb, anchor)
                    if pit_mode is None or water_spot is None:
                        bb.last_failure_reason = "no_solid_spot_to_park_water"
                        return "NEEDS_AI"
                    if pit_mode == "DIG":
                        out = self._dig.dig_block(bb, water_spot, collect=False)
                        if out.status == "OK":
                            self._water_pit_pos = water_spot
                        return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status
                    out = self._fluid.pour_liquid(bb, water_spot, bucket_item="water_bucket")
                    if out.status == "OK":
                        self._parked_water_pos = water_spot
                        if water_spot[1] <= anchor[1] - 2:
                            self._water_pit_pos = water_spot
                    return "RUNNING" if out.status in {"OK", "PROGRESSED"} else out.status
                return self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "bucket", 1))
            # Water spreading off an upper mold can briefly follow the miner down
            # the tunnel even after the source is safely back in its bucket.
            if (carrying_water and bb.status.get("in_water") and not bb.status.get("submerged")
                    and time.monotonic() - self._quench_reclaimed_at < 12.0
                    and time.monotonic() >= float(bb.get("mining_shore_cooldown_until") or 0.0)):
                bb.set("mining_shore_goal", (bb.dimension, bb.active_goal_name), writer=self.name)
                bb.last_action_outcome = "portal:seeking_dry_lava_bank"
                return "RUNNING"
            if not lava_sources:
                bb.last_failure_reason = "lava_pool_exhausted"
                return "NEEDS_AI"
            source = self._fluid.choose_lava_source(bb, lava_sources)
            out = self._fluid.pickup_liquid(bb, source)
            if out.status == "FAILED_LOCAL":
                bb.last_action_outcome = f"portal:lava_source_blocked@{source}:{out.reason}"
                # Another surveyed source may have a different accessible bank.
                if len(lava_sources) > 1:
                    return "RUNNING"
            return _outcome_status(out)

        out = self._fluid.pour_liquid(bb, target_cell, bucket_item="lava_bucket")
        return _outcome_status(out)

    def stop(self, bb: Blackboard) -> None:
        self._dig.clear_cache()
        self._quench_reclaimed_at = float("-inf")
        self._weapon_prep_steps = 0
        self._portal_axis = "x"
        self._portal_complete_unlit = False
        self._lava_cave_exhausted = False
        self._lava_cave_stalls = 0
        self._lava_cave_last_pos = None
        self._lava_cave_entry_reached = False
        self._place_occupied_retries = 0
        bb.set("protected_cells", None, writer=self.name)
        super().stop(bb)
