"""L1 VirtualWorldGateway: 3-source write-through 3D voxel cache + exact upstream bucket LOS solver.

Three-source voxel fusion:
1. EXACT: direct `get_block` reads and confirmed `dig`/`place` write-through updates.
2. SCAN: typed `find_blocks` exposed-block results.
3. INFERRED_PASSABLE: player feet & head cells whenever `status.alive` and not suffocating.

Safety freshness redline:
- Unknown writes invalidate a 3x3x3 neighborhood (`must_reverify=True`).
- Safety-critical queries near gravity blocks (sand/gravel) or fluids force fresh `get_block`
  if cache age exceeds `SAFETY_TTL_SECONDS` (3.0s).
"""

from __future__ import annotations

from dataclasses import dataclass
import itertools
import math
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from v2.domain import (
    AIR_BLOCKS,
    Coord3,
    GRAVITY_BLOCKS,
    HAZARD_BLOCKS,
    HOSTILE_MOBS,
    LIQUID_BLOCKS,
    NON_SOLID_BLOCKS,
    SOFT_OCCLUDERS,
    block_coord,
    dist3,
)
from v2.gateway.unreachable import BlockUnreachableTracker
from v2.kernel.client import APIError, MinecraftAgentClient
from v2.kernel.storage import UnifiedWorldDB


def ray_cells(start: Sequence[float], end: Sequence[float]) -> List[Coord3]:
    """Supercover DDA matching upstream mc-agent-api / block_geometry ray traversal."""
    cell = [math.floor(float(v)) for v in start]
    final = (math.floor(float(end[0])), math.floor(float(end[1])), math.floor(float(end[2])))
    out: List[Coord3] = [(cell[0], cell[1], cell[2])]
    delta = [float(end[i]) - float(start[i]) for i in range(3)]
    step = [1 if v > 0 else -1 if v < 0 else 0 for v in delta]
    interval = [abs(1.0 / v) if v else math.inf for v in delta]
    crossing = [
        ((cell[i] + (1 if step[i] > 0 else 0) - float(start[i])) / delta[i]) if step[i] else math.inf
        for i in range(3)
    ]
    for _ in range(256):
        if (cell[0], cell[1], cell[2]) == final:
            break
        nearest = min(crossing)
        if nearest > 1.0 + 1e-10:
            break
        axes = [i for i in range(3) if abs(crossing[i] - nearest) <= 1e-10]
        for length in range(1, len(axes) + 1):
            for subset in itertools.combinations(axes, length):
                touched = cell.copy()
                for axis in subset:
                    touched[axis] += step[axis]
                out.append((touched[0], touched[1], touched[2]))
        for axis in axes:
            cell[axis] += step[axis]
            crossing[axis] += interval[axis]
    return out


@dataclass
class VoxelEntry:
    name: str
    properties: Dict[str, Any]
    source: str  # "EXACT" | "SCAN" | "INFERRED_PASSABLE"
    observed_at: float
    must_reverify: bool = False


@dataclass(frozen=True)
class BucketSightPlan:
    status: str  # "READY" | "CLEAR_OCCLUDER" | "UNREACHABLE"
    target_pos: Coord3
    stand_pos: Optional[Coord3] = None
    aim_point: Optional[Tuple[float, float, float]] = None
    occluder_pos: Optional[Coord3] = None
    occluder_name: Optional[str] = None
    reason: str = ""


class VirtualWorldGateway:
    """Write-through 3D voxel proxy over MinecraftAgentClient + UnifiedWorldDB."""

    DEFAULT_TTL_SECONDS = 25.0
    SAFETY_TTL_SECONDS = 3.0

    def __init__(
        self,
        client: MinecraftAgentClient,
        *,
        db: Optional[UnifiedWorldDB] = None,
        unreachable: Optional[BlockUnreachableTracker] = None,
    ) -> None:
        self.client = client
        self.db = db
        self.unreachable = unreachable or BlockUnreachableTracker(db=db)
        self._voxels: Dict[Tuple[str, Coord3], VoxelEntry] = {}
        self._sections: Dict[Tuple[str, Coord3], Tuple[float, List[str], List[int]]] = {}
        self._section_supported: bool = True
        self.cache_hits = 0
        self.cache_misses = 0

    @property
    def cache_hit_ratio(self) -> float:
        total = self.cache_hits + self.cache_misses
        return (self.cache_hits / total) if total > 0 else 0.0

    # ---- Three-Source Ingestion & Write-Through Updates ----

    def put_voxel(
        self,
        dimension: str,
        coord: Coord3,
        name: str,
        *,
        properties: Optional[Dict[str, Any]] = None,
        source: str = "EXACT",
        now: Optional[float] = None,
    ) -> None:
        ts = time.monotonic() if now is None else now
        c = (int(coord[0]), int(coord[1]), int(coord[2]))
        self._voxels[(dimension, c)] = VoxelEntry(
            name=name,
            properties=dict(properties or {}),
            source=source,
            observed_at=ts,
            must_reverify=False,
        )

    def ingest_status_stance(self, status: Dict[str, Any]) -> None:
        """Source 3 (INFERRED_PASSABLE): mark feet & head cells passable when alive and not in lava."""
        if not status.get("alive", False) or status.get("in_lava", False):
            return
        raw_pos = status.get("pos")
        if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3:
            return
        dim = str(status.get("dimension") or "overworld")
        fx, fy, fz = block_coord(raw_pos)
        feet_name = "water" if status.get("in_water") else "air"
        head_name = "water" if status.get("submerged") else "air"
        now = time.monotonic()
        for coord, nm in (((fx, fy, fz), feet_name), ((fx, fy + 1, fz), head_name)):
            existing = self._voxels.get((dim, coord))
            if existing is None or existing.source != "EXACT" or existing.must_reverify:
                self.put_voxel(dim, coord, nm, source="INFERRED_PASSABLE", now=now)

    def ingest_find_blocks(self, dimension: str, rows: Sequence[Dict[str, Any]]) -> None:
        """Source 2 (SCAN): ingest exposed blocks returned by typed find_blocks."""
        now = time.monotonic()
        for row in rows:
            raw_pos = row.get("pos")
            name = row.get("name")
            if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3 or not isinstance(name, str):
                continue
            coord = (int(math.floor(raw_pos[0])), int(math.floor(raw_pos[1])), int(math.floor(raw_pos[2])))
            props = row.get("properties") if isinstance(row.get("properties"), dict) else {}
            self.put_voxel(dimension, coord, name, properties=props, source="SCAN", now=now)

    def write_through_dig(self, dimension: str, coord: Coord3) -> None:
        """Confirmed dig sets the target voxel to air and flags blocks directly above for gravity re-check."""
        c = (int(coord[0]), int(coord[1]), int(coord[2]))
        self.put_voxel(dimension, c, "air", source="EXACT")
        self._sections.pop((dimension, (c[0] >> 4, c[1] >> 4, c[2] >> 4)), None)
        above = (c[0], c[1] + 1, c[2])
        entry = self._voxels.get((dimension, above))
        if entry is not None and entry.name in GRAVITY_BLOCKS:
            entry.must_reverify = True

    def write_through_place(self, dimension: str, coord: Coord3, block_name: str) -> None:
        c = (int(coord[0]), int(coord[1]), int(coord[2]))
        self.put_voxel(dimension, c, block_name, source="EXACT")
        self._sections.pop((dimension, (c[0] >> 4, c[1] >> 4, c[2] >> 4)), None)

    def invalidate_unknown_radius(self, dimension: str, center: Coord3, radius: int = 1) -> None:
        """Invalidate 3x3x3 neighborhood when a write returns action_state=unknown."""
        cx, cy, cz = int(center[0]), int(center[1]), int(center[2])
        for dx in range(-radius, radius + 1):
            for dy in range(-radius, radius + 1):
                for dz in range(-radius, radius + 1):
                    entry = self._voxels.get((dimension, (cx + dx, cy + dy, cz + dz)))
                    if entry is not None:
                        entry.must_reverify = True

    # ---- Cached & Safety-Critical Block Queries ----

    def _has_hazard_or_gravity_neighbor(self, dimension: str, coord: Coord3) -> bool:
        cx, cy, cz = coord
        for dx, dy, dz in ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1)):
            e = self._voxels.get((dimension, (cx + dx, cy + dy, cz + dz)))
            if e is not None and (e.name in GRAVITY_BLOCKS or e.name in LIQUID_BLOCKS):
                return True
        return False

    def mining_roof_hazard(
        self, dimension: str, face: Coord3, *, standing: Optional[Coord3] = None,
        entities: Sequence[Dict[str, Any]] = (),
    ) -> Optional[str]:
        """Check the roof that would remain after removing this face, including falling material."""
        x, y, z = face
        # A supported solid directly over the cut closes the path from above.
        for dy in range(1, 10):
            roof = self.get_block(dimension, (x, y + dy, z), max_age=1.0)
            if roof is None or roof.name in {"occluded", "unknown", "void_air"}:
                return "unknown_roof"
            if roof.name in LIQUID_BLOCKS | HAZARD_BLOCKS or str(roof.properties.get("waterlogged")).lower() == "true":
                return "wet_or_hazardous_roof"
            if roof.name not in GRAVITY_BLOCKS and roof.name != "pointed_dripstone":
                break
        else:
            return "unverified_falling_column"
        if roof.name not in NON_SOLID_BLOCKS:
            return None
        if roof.name == "cave_air":
            return "overhead_cave"
        base = y + dy
        cells = [(x, base + h, z) for h in range(1, 5)]
        blocks = self.prefetch_blocks(dimension, cells, max_age=1.0)
        if any(not blocks.get(c) or blocks[c].name in {"unknown", "occluded"} for c in cells):
            return "unknown_roof"
        # Count only the connected air below the first stable cap. Two cleared
        # head cells in our own narrow stair do not imply a monster chamber.
        height = 1
        for c in cells:
            name = blocks[c].name
            if name in {"cave_air", "void_air"} | LIQUID_BLOCKS | HAZARD_BLOCKS:
                return "overhead_cave"
            if name not in NON_SOLID_BLOCKS:
                break
            height += 1
        for entity in entities:
            pos = entity.get("pos")
            if (entity.get("name") in HOSTILE_MOBS or entity.get("type") == "hostile") and isinstance(pos, (list, tuple)) and len(pos) == 3:
                if base <= pos[1] < base + height and math.hypot(pos[0] - x - .5, pos[2] - z - .5) <= 1:
                    return "overhead_hostile"
        if standing is not None and dy == 1 and height >= 2:
            sx, sy, sz = standing
            if y + 1 == sy and math.hypot(sx - x, sz - z) <= 4:
                # Lowering the floor of an existing work bay cannot open a new
                # overhead entrance if the bot can already walk under this roof.
                path = ray_cells((sx + .5, sy, sz + .5), (x + .5, sy, z + .5))
                passage = [(cx, cy + dh, cz) for cx, cy, cz in path for dh in (0, 1)]
                entries = self.prefetch_blocks(dimension, passage, max_age=1.0)
                if all(entries.get(c) and entries[c].name == "air" for c in passage):
                    return None
        if height == 1 and standing is not None and y <= standing[1]:
            return None  # The cleared head cell still has an intact ceiling.
        if height < 4:
            cardinal = ((1, 0), (-1, 0), (0, 1), (0, -1))
            for h in range(max(1, height - 1)):
                levels = range(min(2, height))
                sides = [[(x + dx, base + h + dh, z + dz) for dh in levels] for dx, dz in cardinal]
                cells_to_read = [c for column in sides for c in column]
                side_map = self.prefetch_blocks(dimension, cells_to_read, max_age=1.0)
                if any(not side_map.get(c) or side_map[c].name in {"unknown", "occluded"} for c in cells_to_read):
                    return "unknown_roof"
                open_sides = [all(side_map[c].name in AIR_BLOCKS for c in column) for column in sides]
                if any(open_sides[:2]) and any(open_sides[2:]):
                    return "overhead_opening"
                # A narrow mouth can open sideways into a chamber one block away.
                for (dx, dz), opened in zip(cardinal, open_sides):
                    if not opened:
                        continue
                    wings = [[(x + dx + sign*dz, base + h + dh, z + dz + sign*dx) for dh in levels]
                             for sign in (-1, 1)]
                    entries = self.prefetch_blocks(dimension, [c for wing in wings for c in wing], max_age=1.0)
                    if any(not entries.get(c) or entries[c].name in {"unknown", "occluded"} for wing in wings for c in wing):
                        return "unknown_roof"
                    if all(entries[c].name in AIR_BLOCKS for wing in wings for c in wing):
                        return "overhead_opening"
            return None
        if dimension.removeprefix("minecraft:") == "the_nether":
            return "overhead_opening"
        if standing is not None:
            sx, sy, sz = standing
            cap = self.get_block(dimension, (sx, sy + 2, sz), max_age=1.0)
            if cap and cap.name not in NON_SOLID_BLOCKS:
                return "overhead_opening"
        # In a mountain cavern the ceiling can be well above the opening.
        for h in range(5, 25):
            name = self.section_block_name(dimension, (x, base + h, z))
            if name is None:
                ent = self.get_block(dimension, (x, base + h, z), max_age=1.0)
                if ent is None:
                    return "unknown_roof"
                name = ent.name
            if name in {"cave_air", "void_air"} or name not in AIR_BLOCKS:
                return "overhead_opening"
        return None

    def peek_block(self, dimension: str, coord: Coord3) -> Optional[VoxelEntry]:
        return self._voxels.get((dimension, (int(coord[0]), int(coord[1]), int(coord[2]))))

    def get_block(
        self,
        dimension: str,
        coord: Coord3,
        *,
        max_age: Optional[float] = None,
        safety_critical: bool = False,
        allow_fetch: bool = True,
    ) -> Optional[VoxelEntry]:
        """Return cached voxel if fresh and safe, otherwise fetch from API and cache."""
        c = (int(coord[0]), int(coord[1]), int(coord[2]))
        now = time.monotonic()
        ttl = self.DEFAULT_TTL_SECONDS if max_age is None else float(max_age)
        entry = self._voxels.get((dimension, c))

        needs_refresh = entry is None or entry.must_reverify or (now - entry.observed_at) > ttl
        if not needs_refresh and safety_critical:
            if (now - entry.observed_at) > self.SAFETY_TTL_SECONDS:
                if entry.name in GRAVITY_BLOCKS or entry.name in LIQUID_BLOCKS or self._has_hazard_or_gravity_neighbor(dimension, c):
                    needs_refresh = True

        if not needs_refresh:
            self.cache_hits += 1
            return entry

        if not allow_fetch:
            return entry

        self.cache_misses += 1
        try:
            env = self.client.get_block(c)
            blk = env.get("result")
        except APIError as err:
            if err.code == "not_loaded":
                return None
            raise
        if not isinstance(blk, dict) or not isinstance(blk.get("name"), str):
            return None
        self.put_voxel(
            dimension,
            c,
            blk["name"],
            properties=blk.get("properties") if isinstance(blk.get("properties"), dict) else {},
            source="EXACT",
            now=time.monotonic(),
        )
        return self._voxels.get((dimension, c))

    def get_section_blocks(
        self,
        dimension: str,
        section_coord: Coord3,
        *,
        max_age: float = 3.0,
    ) -> Optional[Tuple[List[str], List[int]]]:
        """Fetch & decode one 16x16x16 anti-X-ray section via /get_section without polluting _voxels."""
        if not self._section_supported or not hasattr(self.client, "get_section"):
            return None
        sc = (int(section_coord[0]), int(section_coord[1]), int(section_coord[2]))
        key = (dimension, sc)
        now = time.monotonic()
        cached = self._sections.get(key)
        if cached is not None and (now - cached[0]) <= float(max_age):
            return cached[1], cached[2]
        try:
            env = self.client.get_section(cx=sc[0], cy=sc[1], cz=sc[2], encoding="rle")
        except APIError as err:
            if err.code in {"not_found", "unknown_endpoint", "unsupported", "method_not_allowed"} or getattr(err, "status_code", None) == 404:
                self._section_supported = False
                return None
            if err.code in {"not_loaded", "out_of_range", "rate_limited", "bad_args"}:
                return None
            raise
        res = env.get("result") if isinstance(env, dict) else None
        if not isinstance(res, dict):
            return None
        palette = res.get("palette")
        data = res.get("data")
        if not isinstance(palette, list) or not isinstance(data, list):
            return None
        enc = str(res.get("encoding") or "rle")
        if enc == "flat" and len(data) == 4096:
            flat = [int(v) for v in data]
        else:
            flat = []
            for run in data:
                if not isinstance(run, (list, tuple)) or len(run) != 2:
                    return None
                pidx, rlen = int(run[0]), int(run[1])
                if rlen > 0:
                    flat.extend([pidx] * rlen)
            if len(flat) != 4096:
                return None
        pal = [str(p) for p in palette]
        if len(self._sections) >= 48:
            self._sections.clear()
        self._sections[key] = (time.monotonic(), pal, flat)
        return pal, flat

    def section_block_name(self, dimension: str, coord: Coord3, *, max_age: float = 3.0) -> Optional[str]:
        """Return block name (or 'occluded') from /get_section for coord, or None if unavailable."""
        bx, by, bz = int(coord[0]), int(coord[1]), int(coord[2])
        sec = self.get_section_blocks(dimension, (bx >> 4, by >> 4, bz >> 4), max_age=max_age)
        if sec is None:
            return None
        palette, flat = sec
        idx = ((by & 15) << 8) | ((bz & 15) << 4) | (bx & 15)
        pidx = flat[idx]
        if 0 <= pidx < len(palette):
            return palette[pidx]
        return None

    def has_cave_below_column(self, dimension: str, sx: int, sy: int, sz: int, *, depth: int = 16) -> Optional[bool]:
        """Use /get_section to detect cave_air, liquids, or shallow enclosed voids below (sx, sy, sz)."""
        if not self._section_supported or not hasattr(self.client, "get_section"):
            return None
        air_below_count = 0
        any_fetched = False
        shallow_min_y = int(sy) - min(int(depth), 10)
        for y in range(int(sy) - int(depth), int(sy) - 1):
            for ox in (-1, 0, 1):
                for oz in (-1, 0, 1):
                    name = self.section_block_name(dimension, (sx + ox, y, sz + oz), max_age=5.0)
                    if name is None:
                        continue
                    any_fetched = True
                    if name == "cave_air" or name in (LIQUID_BLOCKS | HAZARD_BLOCKS):
                        return True
                    if shallow_min_y <= y <= sy - 3 and name in AIR_BLOCKS:
                        air_below_count += 1
        if not any_fetched:
            return None
        return air_below_count >= 6

    def prefetch_blocks(
        self,
        dimension: str,
        coords: Iterable[Coord3],
        *,
        max_age: Optional[float] = None,
    ) -> Dict[Coord3, Optional[VoxelEntry]]:
        """Batch-fetch only cache-missed or stale coordinates via AsyncReadPool."""
        now = time.monotonic()
        ttl = self.DEFAULT_TTL_SECONDS if max_age is None else float(max_age)
        result: Dict[Coord3, Optional[VoxelEntry]] = {}
        missing: List[Coord3] = []
        for raw in coords:
            c = (int(raw[0]), int(raw[1]), int(raw[2]))
            e = self._voxels.get((dimension, c))
            if e is not None and not e.must_reverify and (now - e.observed_at) <= ttl:
                self.cache_hits += 1
                result[c] = e
            else:
                missing.append(c)

        if missing:
            unique_missing = list(dict.fromkeys(missing))
            self.cache_misses += len(unique_missing)
            fetched = self.client.batch_get_blocks(unique_missing)
            ts = time.monotonic()
            for c, blk in fetched.items():
                if isinstance(blk, dict) and isinstance(blk.get("name"), str):
                    self.put_voxel(
                        dimension,
                        c,
                        blk["name"],
                        properties=blk.get("properties") if isinstance(blk.get("properties"), dict) else {},
                        source="EXACT",
                        now=ts,
                    )
                    result[c] = self._voxels[(dimension, c)]
                else:
                    result[c] = None
        return result

    def scan_blocks(
        self,
        dimension: str,
        types: List[str],
        *,
        radius: int = 24,
        limit: int = 64,
        properties: Optional[Dict[str, Any]] = None,
        mature: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """Run typed find_blocks (optionally filtered by properties/mature) and populate the voxel cache."""
        rows = self.client.find_blocks(types, radius=radius, limit=limit, properties=properties, mature=mature)
        self.ingest_find_blocks(dimension, rows)
        return rows

    def entity_sight_blocked(
        self, dimension: str, position: Sequence[float], entity_position: Sequence[float],
        *, prefetch: bool = True, max_cells: int = 24,
    ) -> bool:
        """Check the line between player and mob eyes for observed solid blocks."""
        px, py, pz = position
        ex, ey, ez = entity_position
        eye, target = (px, py + 1.62, pz), (ex, ey + 1.5, ez)
        fx, fy, fz = block_coord(position)
        skip = {(fx, fy, fz), (fx, fy + 1, fz), block_coord(target)}
        cells = [c for c in ray_cells(eye, target)[:max_cells] if c not in skip]
        if not cells:
            return False
        if prefetch:
            entries = self.prefetch_blocks(dimension, cells).values()
        else:
            entries = (self.get_block(dimension, c, allow_fetch=False) for c in cells)
        return any(entry is not None and entry.name not in NON_SOLID_BLOCKS for entry in entries)

    def is_solid(self, dimension: str, coord: Coord3, *, allow_fetch: bool = False) -> bool:
        e = self.get_block(dimension, coord, allow_fetch=allow_fetch)
        return e is not None and e.name not in NON_SOLID_BLOCKS

    def is_passable(self, dimension: str, coord: Coord3, *, allow_fetch: bool = False) -> bool:
        e = self.get_block(dimension, coord, allow_fetch=allow_fetch)
        return e is not None and e.name in NON_SOLID_BLOCKS and e.name != "lava"

    # ---- Exact Upstream useBucket LOS Solver ----

    def plan_liquid_interaction(
        self,
        dimension: str,
        target: Coord3,
        player_pos: Sequence[float],
        *,
        mode: str = "pickup",  # "pickup" (aim y+0.85) | "pour" (aim y-0.01)
    ) -> BucketSightPlan:
        """Find a safe solid stand_pos with clear ray to upstream bucket aim point, or 1 removable occluder."""
        tx, ty, tz = int(target[0]), int(target[1]), int(target[2])
        aim = (tx + 0.5, ty + (0.85 if mode == "pickup" else -0.01), tz + 0.5)

        # Verify target (or support below target for pour)
        verify_coords: List[Coord3] = [(tx, ty, tz)]
        if mode == "pour":
            verify_coords.append((tx, ty - 1, tz))

        # Enumerate candidate solid stand positions around target.
        # Pouring/picking up on upper portal blocks is reachable from below because eye_y = sy + 1.62.
        dy_options = (0, 1, 2, -1, -2, -3) if mode == "pickup" else (0, -1, -2, -3, -4, 1)
        candidates: List[Coord3] = []
        for dx in range(-3, 4):
            for dz in range(-3, 4):
                horiz = math.hypot(dx, dz)
                if horiz < 0.9 or horiz > 2.9:
                    continue
                for dy in dy_options:
                    sx, sy, sz = tx + dx, ty + dy, tz + dz
                    feet = (sx + 0.5, float(sy), sz + 0.5)
                    eye = (sx + 0.5, sy + 1.62, sz + 0.5)
                    if mode == "pickup":
                        if dist3(feet, (tx + 0.5, ty + 0.5, tz + 0.5)) <= 3.6 and dist3(eye, aim) <= 4.45:
                            candidates.append((sx, sy, sz))
                    else:
                        if dist3(eye, aim) <= 4.45:
                            candidates.append((sx, sy, sz))

        py_floor = math.floor(float(player_pos[1]))
        cur_cell = block_coord(player_pos)
        current_eye = (player_pos[0], player_pos[1] + 1.62, player_pos[2])
        current_reaches = dist3(current_eye, aim) <= 4.45 and cur_cell != (tx, ty, tz)
        if mode == "pickup":
            current_reaches = current_reaches and dist3(player_pos, (tx + 0.5, ty + 0.5, tz + 0.5)) <= 3.6
        if current_reaches and cur_cell not in candidates:
            candidates.append(cur_cell)
        if mode == "pour":
            # Prefer current cell if valid, then stances near player elevation and target +/- 1,
            # never burying reachable stances behind deep underground coordinates!
            candidates.sort(
                key=lambda c: (
                    0 if c == cur_cell else 1,
                    0 if (ty - 1) <= c[1] <= (ty + 1) else 1,
                    1 if (c[1] == ty and abs(c[0] - tx) + abs(c[2] - tz) <= 1) else 0,
                    abs(c[1] - py_floor),
                    abs(c[1] - (ty - 1)),
                    dist3((c[0] + 0.5, float(c[1]), c[2] + 0.5), player_pos),
                )
            )
        else:
            candidates.sort(
                key=lambda c: (
                    0 if c == cur_cell else 1,
                    abs(c[1] - py_floor),
                    dist3((c[0] + 0.5, float(c[1]), c[2] + 0.5), player_pos),
                )
            )
        # Prefetch stance cells + ray cells for top candidates in ONE batch call!
        top_candidates = candidates[:96]
        needed: List[Coord3] = list(verify_coords)
        ray_map: Dict[Coord3, List[Coord3]] = {}
        for c in top_candidates:
            sx, sy, sz = c
            needed.extend([(sx, sy - 1, sz), (sx, sy, sz), (sx, sy + 1, sz)])
            eye = (sx + 0.5, sy + 1.62, sz + 0.5)
            if c == cur_cell:
                eye = current_eye
            cells = ray_cells(eye, aim)
            ray_map[c] = cells
            needed.extend(cells)

        fetched = self.prefetch_blocks(dimension, needed, max_age=self.SAFETY_TTL_SECONDS)

        if mode == "pickup":
            t_blk = fetched.get((tx, ty, tz))
            if t_blk is None or t_blk.name not in LIQUID_BLOCKS or str(t_blk.properties.get("level", "0")) != "0":
                return BucketSightPlan("UNREACHABLE", (tx, ty, tz), reason="not_liquid_source")
        else:
            sup = fetched.get((tx, ty - 1, tz))
            if sup is None or sup.name in NON_SOLID_BLOCKS:
                return BucketSightPlan("UNREACHABLE", (tx, ty, tz), reason="no_solid_support")

        best_occluder_plan: Optional[BucketSightPlan] = None
        best_wet_plan: Optional[BucketSightPlan] = None
        for c in top_candidates:
            sx, sy, sz = c
            if c == cur_cell and not current_reaches:
                continue
            # A bucket aimed through the side of the support empties into its neighbour.
            if mode == "pour" and c == cur_cell and ray_map[c][-2:-1] != [(tx, ty, tz)]:
                continue
            if c != cur_cell and self.unreachable.is_blocked(dimension, c, "move_to"):
                continue
            floor_b = fetched.get((sx, sy - 1, sz))
            feet_b = fetched.get((sx, sy, sz))
            head_b = fetched.get((sx, sy + 1, sz))
            if floor_b is None or floor_b.name in NON_SOLID_BLOCKS:
                continue
            if feet_b is None or head_b is None:
                continue
            # Allow standing if feet is air/soft grass (or fallback shallow water), head is air
            if head_b.name not in AIR_BLOCKS:
                continue
            is_wet_feet = feet_b.name == "water"
            if feet_b.name not in (AIR_BLOCKS | SOFT_OCCLUDERS) and not is_wet_feet:
                continue

            blockers: List[Tuple[Coord3, str]] = []
            if not is_wet_feet and feet_b.name not in AIR_BLOCKS:
                blockers.append(((sx, sy, sz), feet_b.name))
            for rcell in ray_map[c]:
                if rcell == (tx, ty, tz) or (mode == "pour" and rcell == (tx, ty - 1, tz)):
                    break
                rb = fetched.get(rcell)
                if rb is None:
                    blockers.append((rcell, "unknown"))
                    break
                if rb.name not in AIR_BLOCKS:
                    if rb.name == "water" and (mode == "pour" or str(rb.properties.get("level", "0")) != "0"):
                        continue
                    if (rcell, rb.name) not in blockers:
                        blockers.append((rcell, rb.name))

            if not blockers:
                if not is_wet_feet or c == cur_cell:
                    return BucketSightPlan("READY", (tx, ty, tz), stand_pos=c, aim_point=aim)
                if best_wet_plan is None:
                    best_wet_plan = BucketSightPlan("READY", (tx, ty, tz), stand_pos=c, aim_point=aim)
                continue

            if not is_wet_feet and len(blockers) == 1 and best_occluder_plan is None:
                bpos, bname = blockers[0]
                if bname in SOFT_OCCLUDERS and not self.unreachable.is_blocked(dimension, bpos, "dig"):
                    best_occluder_plan = BucketSightPlan(
                        "CLEAR_OCCLUDER",
                        (tx, ty, tz),
                        stand_pos=c,
                        aim_point=aim,
                        occluder_pos=bpos,
                        occluder_name=bname,
                        reason=f"occluded_by_{bname}",
                    )

        if best_occluder_plan is not None:
            return best_occluder_plan
        if best_wet_plan is not None:
            return best_wet_plan
        return BucketSightPlan("UNREACHABLE", (tx, ty, tz), reason="no_clear_or_clearable_stance")

    # ---- Persistence Flush to UnifiedWorldDB ----

    def flush_chunk(self, dimension: str, cx: int, cy: int, cz: int) -> None:
        if self.db is None:
            return
        payload: Dict[str, Any] = {}
        x0, y0, z0 = cx * 16, cy * 16, cz * 16
        for (dim, (x, y, z)), entry in self._voxels.items():
            if dim == dimension and x0 <= x < x0 + 16 and y0 <= y < y0 + 16 and z0 <= z < z0 + 16:
                payload[f"{x - x0},{y - y0},{z - z0}"] = entry.name
        if payload:
            self.db.save_voxel_chunk(dimension, cx, cy, cz, payload)
