"""L3a Primitive 2: DigCollectPrimitive (logs, ores, gravel->flint, occluders, vein completion)."""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from v2.bt.blackboard import Blackboard
from v2.domain import (
    AIR_BLOCKS,
    Coord3,
    DIAMOND_TIER_BLOCKS,
    GRAVITY_BLOCKS,
    HAZARD_BLOCKS,
    IRON_TIER_BLOCKS,
    LIQUID_BLOCKS,
    NON_SOLID_BLOCKS,
    PICKAXE_TIERS,
    STABLE_ROCK_BLOCKS,
    STONE_TIER_BLOCKS,
    block_coord,
    dist3,
    pick_best_item,
    select_dig_tool_for_block,
)
from v2.gateway.world_proxy import ray_cells
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.primitives.navigate import NavigatePrimitive
from v2.primitives.place_build import PlaceBuildPrimitive

_SHELF_MATERIALS = ("cobblestone", "cobbled_deepslate", "dirt", "andesite", "diorite", "granite")

_PROTECTED_DROP_WALL_BLOCKS = frozenset({
    "bedrock", "obsidian", "crafting_table", "furnace", "chest",
    "blast_furnace", "smoker", "nether_portal",
})


class DigCollectPrimitive:
    CLOSE_APPROACH_MIN_DIST = 2.6
    CLOSE_APPROACH_MAX_DIST = 4.2
    MAX_CLOSE_APPROACH_ATTEMPTS = 2
    DROP_PICKUP_MIN_DIST = 1.5
    DROP_PICKUP_MAX_DIST = 6.0
    VEIN_CLUSTER_DIST = 2.5
    VEIN_ORIGIN_MAX_MOVE = 8.0
    UPSTREAM_COLLECT_OVERHEAD_MS = 4000.0
    UPSTREAM_COLLECT_WALL_MS = 5500.0
    UPSTREAM_COLLECT_SKIP_SECONDS = 45.0

    def __init__(self, ctx: PrimitiveContext, *, guard_mine_roof: bool = False) -> None:
        self.ctx = ctx
        self.guard_mine_roof = guard_mine_roof
        self._nav = NavigatePrimitive(ctx)
        self._close_approach_attempts: Dict[Tuple[str, Coord3], int] = {}
        self._vein_queue: List[Coord3] = []
        self._vein_types: Optional[Tuple[str, ...]] = None
        self._vein_origin: Optional[Tuple[str, Tuple[float, float, float]]] = None
        self._last_collect_dig: Optional[Tuple[str, Coord3, int]] = None
        self._ignored_drop_keys: Set[str] = set()
        self._requested_drop_attempts: Dict[str, Tuple[float, int, int]] = {}
        self._ore_support_attempted: Set[Tuple[str, Coord3]] = set()
        self._shelf_edge_attempts: Set[Tuple[str, Coord3]] = set()
        self._skip_upstream_collect_until: float = 0.0
        self.last_dug_cell: Optional[Coord3] = None

    def clear_cache(self) -> None:
        """Pure-memory reset of vein queue, close-approach attempts, and drop hints."""
        self._close_approach_attempts.clear()
        self._vein_queue.clear()
        self._vein_types = None
        self._vein_origin = None
        self._last_collect_dig = None
        self._ignored_drop_keys.clear()
        self._requested_drop_attempts.clear()
        self._ore_support_attempted.clear()
        self._shelf_edge_attempts.clear()
        self._skip_upstream_collect_until = 0.0
        self.last_dug_cell = None

    @staticmethod
    def _is_item_entity(ent: Dict[str, Any]) -> bool:
        return str(ent.get("name") or "") == "item" or str(ent.get("type") or "") == "item"

    def _extract_item_drops(self, bb: Blackboard, requested: Optional[str] = None) -> List[Tuple[float, Tuple[float, float, float], str]]:
        drops: List[Tuple[float, Tuple[float, float, float], str]] = []
        skip_drop_zones: List[Coord3] = []
        if requested is None:
            raw_zones = bb.get("declutter_drop_zones")
            if isinstance(raw_zones, list):
                now_m = time.monotonic()
                skip_drop_zones = [
                    (int(z[1][0]), int(z[1][1]), int(z[1][2]))
                    for z in raw_zones
                    if isinstance(z, (list, tuple)) and len(z) == 3 and z[0] == bb.dimension
                    and isinstance(z[1], (list, tuple)) and len(z[1]) == 3 and float(z[2]) > now_m
                ]
        for ent in bb.entities:
            if not isinstance(ent, dict) or not self._is_item_entity(ent):
                continue
            if requested is not None:
                stack = str(ent.get("item") or "").removeprefix("minecraft:")
                name, _, count = stack.rpartition("x")
                if stack != requested and not (name == requested and count.isdecimal()):
                    continue
            raw_pos = ent.get("pos")
            if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3:
                continue
            epos = (float(raw_pos[0]), float(raw_pos[1]), float(raw_pos[2]))
            d = dist3(bb.pos, epos)
            if requested is not None and d > 24:
                continue
            if requested is None:
                if not (self.DROP_PICKUP_MIN_DIST < d <= self.DROP_PICKUP_MAX_DIST):
                    continue
                if skip_drop_zones and any(
                    dist3(epos, (zp[0] + 0.5, zp[1] + 0.5, zp[2] + 0.5)) <= 2.2
                    for zp in skip_drop_zones
                ):
                    continue
                if self.ctx.gateway.unreachable.is_edge_blocked(bb.dimension, block_coord(bb.pos), block_coord(epos)):
                    continue
            eid = ent.get("id")
            dkey = f"{bb.dimension}:{eid if eid is not None else (round(epos[0], 1), round(epos[1], 1), round(epos[2], 1))}"
            if dkey in self._ignored_drop_keys:
                continue
            drops.append((d, epos, dkey))
        drops.sort(key=lambda row: row[0])
        return drops

    def approach_requested_drop(self, bb: Blackboard, name: str) -> Optional[ActionOutcome]:
        """Approach a visible matching stack before spending resources on its recipe."""
        for distance, pos, key in self._extract_item_drops(bb, name):
            if bb.pos[1] - pos[1] > 6 and self.ctx.gateway.unreachable.is_blocked(bb.dimension, block_coord(pos), "navigate"):
                continue
            best, stalled, total = self._requested_drop_attempts.get(key, (distance, 0, 0))
            if best - distance >= 0.6:
                best, stalled = distance, 0
            if stalled < 6 and total < 14:
                self._requested_drop_attempts[key] = (best, stalled + 1, total + 1)
                if stalled and distance <= 4.4 and abs(bb.pos[1] - pos[1]) <= 2:
                    opening = self._approach_drop_through_soil(bb, pos)
                    if opening is None:
                        opening = self._clear_thin_drop_wall(bb, pos)
                    if opening is not None:
                        return opening
                return self._nav.step_to(bb, pos, tolerance=0.8, allow_floor_opening=True,
                                         avoid_block_breaking=(lambda c: self._unsafe_mining_cut(bb, c)) if self.guard_mine_roof else None)
        return None

    def _record_post_dig_drop_hint(self, bb: Blackboard, target: Coord3) -> None:
        self._last_collect_dig = (bb.dimension, target, bb.tick_index)
        drops = self._extract_item_drops(bb)
        if drops:
            _, dpos, dkey = drops[0]
            bb.set(
                "pending_drop_pickup",
                {"pos": list(dpos), "key": dkey, "dim": bb.dimension, "attempts": 0, "set_tick": bb.tick_index},
                writer="dig_collect",
            )

    def _unsafe_mining_cut(self, bb: Blackboard, cell: Coord3) -> bool:
        return bool(self.ctx.gateway.mining_roof_hazard(bb.dimension, cell, standing=block_coord(bb.pos), entities=bb.entities))

    def _can_dig_thin_drop_wall(self, bb: Blackboard, cell: Coord3) -> bool:
        fx, fy, fz = block_coord(bb.pos)
        if cell == (fx, fy - 1, fz) or (self.guard_mine_roof and self._unsafe_mining_cut(bb, cell)):
            return False
        protected = set(bb.get("protected_cells") or ())
        if cell in protected or self.ctx.gateway.unreachable.is_blocked(bb.dimension, cell, "dig"):
            return False
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        if dist3(eye, (cell[0] + 0.5, cell[1] + 0.5, cell[2] + 0.5)) > 4.4:
            return False
        cx, cy, cz = cell
        probe = [cell, (cx, cy + 1, cz), (cx, cy - 1, cz), (cx + 1, cy, cz), (cx - 1, cy, cz), (cx, cy, cz + 1), (cx, cy, cz - 1)]
        fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, probe, max_age=3.0)
        ent = fetched.get(cell)
        if ent is None or ent.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS | _PROTECTED_DROP_WALL_BLOCKS):
            return False
        if ent.name.endswith(("_bed", "_ore")):
            return False
        return all(
            (nb := fetched.get(n)) is not None and nb.name not in (HAZARD_BLOCKS | LIQUID_BLOCKS)
            for n in probe[1:]
        )

    def _approach_drop_through_soil(self, bb: Blackboard, pos: Sequence[float]) -> Optional[ActionOutcome]:
        """Reach a nearby drop under a low overhang from the last standable cell beside it."""
        fx, fy, fz = block_coord(bb.pos)
        tx, ty, tz = block_coord(pos)
        dx, dz = tx - fx, tz - fz
        length = abs(dx) + abs(dz)
        if (bb.dimension != "overworld" or fy < 58 or not bb.status.get("on_ground")
                or bb.status.get("in_water") or dx * dz != 0 or not 2 <= length <= 4 or ty - fy not in (0, 1)):
            return None
        sx, sz = dx // length, dz // length
        cols = [(fx + sx * i, fz + sz * i) for i in range(1, length)]
        cells = [(x, ty + dy, z) for x, z in cols for dy in (-1, 0, 1)]
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, cells, max_age=2.0)
        obstacles = []
        for x, z in cols:
            floor = blocks.get((x, ty - 1, z))
            if floor is None or floor.name in NON_SOLID_BLOCKS | HAZARD_BLOCKS:
                return None
            for y in (ty + 1, ty):
                cell = (x, y, z)
                tile = blocks.get(cell)
                if tile is None:
                    return None
                if tile.name in {"dirt", "grass_block", "coarse_dirt", "rooted_dirt"}:
                    obstacles.append(cell)
                elif tile.name not in AIR_BLOCKS:
                    return None
        if obstacles:
            cell = obstacles[0]
            if self.guard_mine_roof and self._unsafe_mining_cut(bb, cell):
                return None
            above = self.ctx.gateway.get_block(bb.dimension, (cell[0], cell[1] + 1, cell[2]), max_age=2)
            if above is not None and above.name not in GRAVITY_BLOCKS and self._can_dig_thin_drop_wall(bb, cell):
                return self.dig_block(bb, cell, collect=False)
            return None
        x, z = cols[-1]
        stand = (x + .5 + .25 * sx, float(ty), z + .5 + .25 * sz)
        if dist3(bb.pos, stand) <= .4:
            return None
        return self._nav.step_to(bb, stand, tolerance=.35, prefer_3d=True, avoid_block_breaking=lambda _: True)

    def _clear_thin_drop_wall(self, bb: Blackboard, drop_pos: Sequence[float]) -> Optional[ActionOutcome]:
        fx, fy, fz = block_coord(bb.pos)
        drop_cell = block_coord(drop_pos)
        ignore_cells = {(fx, fy, fz), (fx, fy + 1, fz), (fx, fy - 1, fz), drop_cell}
        mid_cells = [
            c
            for c in ray_cells((bb.pos[0], bb.pos[1] + 0.6, bb.pos[2]), (drop_pos[0], drop_pos[1] + 0.25, drop_pos[2]))
            if c not in ignore_cells
        ]
        if mid_cells:
            fetched = self.ctx.gateway.prefetch_blocks(bb.dimension, mid_cells, max_age=3.0)
            solid_blockers = [
                c for c in mid_cells
                if (ent := fetched.get(c)) is not None and ent.name not in NON_SOLID_BLOCKS
            ]
            if 1 <= len(solid_blockers) <= 2 and len({(c[0], c[2]) for c in solid_blockers}) == 1:
                bcell = solid_blockers[0]
                if self._can_dig_thin_drop_wall(bb, bcell):
                    b_ent = fetched.get(bcell)
                    dig_tool = select_dig_tool_for_block(b_ent.name if b_ent is not None else None, bb.inventory_counts)
                    payload = {"pos": list(bcell), "collect": False}
                    if dig_tool is not None:
                        payload["tool"] = dig_tool
                    dig_out = self.ctx.execute_write(
                        bb,
                        "dig",
                        payload,
                        lambda _c=bcell, _t=dig_tool: self.ctx.client.dig(list(_c), collect=False, tool=_t),
                        unknown_center=bcell,
                        record_unreachable_action="dig",
                    )
                    if dig_out.status == "OK":
                        self.ctx.gateway.write_through_dig(bb.dimension, bcell)
                        return ActionOutcome(
                            "PROGRESSED",
                            "dig",
                            reason="drop_wall_cleared",
                            details={"pos": list(bcell), "drop": list(drop_pos)},
                        )
                    if dig_out.status == "FAILED_LOCAL" and bb.writes_this_tick >= 1:
                        return ActionOutcome("PROGRESSED", dig_out.action, reason=dig_out.reason, details=dig_out.details)
                    return dig_out

        return None

    def pickup_pending_drop(self, bb: Blackboard) -> Optional[ActionOutcome]:
        """Step toward a stranded post-dig item drop (or clear a single thin solid wall blocking reach)."""
        if bb.writes_this_tick >= 1:
            return None
        pending = bb.get("pending_drop_pickup")
        has_pending = isinstance(pending, dict) and pending.get("dim") == bb.dimension
        recent_dig = (
            self._last_collect_dig is not None
            and self._last_collect_dig[0] == bb.dimension
            and abs(bb.tick_index - self._last_collect_dig[2]) <= 3
        )
        if not has_pending and not recent_dig:
            return None

        drops = self._extract_item_drops(bb)
        if not drops:
            if has_pending:
                bb.set("pending_drop_pickup", None, writer="dig_collect")
            return None

        _, drop_pos, drop_key = drops[0]
        attempts = int(pending.get("attempts", 0)) if (has_pending and pending.get("key") == drop_key) else 0
        if attempts >= 4:
            bb.set("pending_drop_pickup", None, writer="dig_collect")
            if len(self._ignored_drop_keys) > 64:
                self._ignored_drop_keys.clear()
            self._ignored_drop_keys.add(drop_key)
            return None

        bb.set(
            "pending_drop_pickup",
            {"pos": list(drop_pos), "key": drop_key, "dim": bb.dimension, "attempts": attempts + 1, "set_tick": bb.tick_index},
            writer="dig_collect",
        )

        opening = self._clear_thin_drop_wall(bb, drop_pos)
        if opening is not None:
            if opening.status == "FAILED_LOCAL" and bb.writes_this_tick >= 1:
                return ActionOutcome("PROGRESSED", opening.action, reason=opening.reason, details=opening.details)
            return opening

        nav_out = self._nav.step_to(bb, drop_pos, tolerance=1.0, allow_floor_opening=True,
                                    avoid_block_breaking=(lambda c: self._unsafe_mining_cut(bb, c)) if self.guard_mine_roof else None)
        if nav_out.status == "OK":
            bb.set("pending_drop_pickup", None, writer="dig_collect")
            return nav_out
        if nav_out.status == "FAILED_LOCAL":
            bb.set("pending_drop_pickup", None, writer="dig_collect")
            if nav_out.reason in {"no_3d_path", "path_not_found"}:
                # Parent and child miners share this route. A new approach has a different origin.
                self.ctx.gateway.unreachable.record_blocked_edge(bb.dimension, block_coord(bb.pos), block_coord(drop_pos))
            elif nav_out.reason not in {"interrupted", "not_ready", "dead"}:
                if len(self._ignored_drop_keys) > 64:
                    self._ignored_drop_keys.clear()
                self._ignored_drop_keys.add(drop_key)
            if bb.writes_this_tick >= 1:
                return ActionOutcome("PROGRESSED", "navigate", reason="drop_pickup_abandoned")
            return None
        return nav_out

    def _extend_ore_shelf(self, bb: Blackboard, target: Coord3, material: str) -> Optional[ActionOutcome]:
        """Catch sideways item drops where a narrow support overlooks a dry cavity."""
        x, y, z = target
        px, py, pz = block_coord(bb.pos)
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        excluded = set(bb.get("protected_cells") or ()) | {(px, py, pz), (px, py + 1, pz)}
        edges = []
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            edge = (x + dx, y - 1, z + dz)
            center = (edge[0] + .5, edge[1] + .5, edge[2] + .5)
            if edge in excluded or (bb.dimension, edge) in self._shelf_edge_attempts:
                continue
            if dist3(eye, center) <= 4.4 and dist3(bb.pos, center) <= 4.5:
                edges.append(edge)
        if not edges:
            return None
        columns = [[(ex, ey + dy, ez) for dy in (-1, 0, 1)] for ex, ey, ez in edges]
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, [cell for column in columns for cell in column], max_age=3.0)
        for edge, column in zip(edges, columns):
            if all((block := blocks.get(cell)) is not None and block.name in AIR_BLOCKS for cell in column):
                support = PlaceBuildPrimitive(self.ctx).place_at(bb, material, edge)
                if support.status == "UNKNOWN":
                    return support
                self._shelf_edge_attempts.add((bb.dimension, edge))
                return ActionOutcome("PROGRESSED", support.action, reason="ore_shelf_edge_attempt", details=support.details)
        return None

    @staticmethod
    def _is_hard_rock_block(name: str) -> bool:
        return (
            name in STABLE_ROCK_BLOCKS
            or name.endswith("_ore")
            or name == "obsidian"
            or "deepslate" in name
        )

    @classmethod
    def _required_pickaxe_tier(cls, name: str) -> Optional[str]:
        if name in DIAMOND_TIER_BLOCKS:
            return "diamond_pickaxe"
        if name in IRON_TIER_BLOCKS:
            return "iron_pickaxe"
        if name in STONE_TIER_BLOCKS:
            return "stone_pickaxe"
        if cls._is_hard_rock_block(name):
            return "wooden_pickaxe"
        return None

    def dig_block(self, bb: Blackboard, pos: Coord3, *, collect: bool = True, allow_barehand_escape: bool = False) -> ActionOutcome:
        """Approach if out of dig reach (with two-tier close-approach for collect=True), otherwise dig ONE block."""
        target = (int(pos[0]), int(pos[1]), int(pos[2]))
        if self.ctx.gateway.unreachable.is_blocked(bb.dimension, target, "dig"):
            return ActionOutcome("FAILED_LOCAL", "dig", reason="blacklisted_unreachable", details={"pos": list(target)})

        center = (target[0] + 0.5, target[1] + 0.5, target[2] + 0.5)
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        eye_dist = dist3(eye, center)
        key = (bb.dimension, target)

        inv_known = bool(bb.inventory_counts) or (isinstance(bb.inventory, dict) and "items" in bb.inventory)
        has_any_pick = any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
        if eye_dist <= 4.4 and (has_any_pick or inv_known):
            # A dig, gravel fall or uncertain write may have changed the required tool.
            ore = self.ctx.gateway.get_block(bb.dimension, target, max_age=2.0)
        else:
            ore = self.ctx.gateway.peek_block(bb.dimension, target)
        if not allow_barehand_escape and inv_known:
            if ore is None and (not has_any_pick or eye_dist <= 4.4):
                ore = self.ctx.gateway.get_block(bb.dimension, target, allow_fetch=True)
            req_tier = self._required_pickaxe_tier(ore.name) if ore is not None else None
            if req_tier is not None:
                req_idx = PICKAXE_TIERS.index(req_tier)
                if not any(bb.inventory_counts.get(t, 0) > 0 for t in PICKAXE_TIERS[: req_idx + 1]):
                    bb.last_failure_reason = "dig:no_proper_tool"
                    return ActionOutcome(
                        "FAILED_LOCAL",
                        "dig",
                        reason="no_proper_tool",
                        details={"pos": list(target), "block": ore.name, "required": req_tier},
                    )
        if self.guard_mine_roof or (ore and ore.name.endswith("_ore")):
            hazard = self.ctx.gateway.mining_roof_hazard(bb.dimension, target, standing=block_coord(bb.pos), entities=bb.entities)
            if hazard:
                bb.last_failure_reason = f"dig:{hazard}"
                return ActionOutcome("FAILED_LOCAL", "dig", reason=hazard, details={"pos": list(target)})
        if (collect and ore is not None and ore.name.endswith("_ore") and
                (bb.status.get("submerged") or (bb.status.get("in_water") and bb.status.get("on_ground") is False))
                and time.monotonic() >= float(bb.get("mining_shore_cooldown_until") or 0.0)):
            bb.set("mining_shore_goal", (bb.dimension, bb.active_goal_name), writer="dig_collect")
            bb.last_action_outcome = "dig:seeking_dry_footing"
            return ActionOutcome("PROGRESSED", "dig", reason="seeking_dry_footing")
        if (
            collect and eye_dist <= 4.4 and key not in self._ore_support_attempted
            and ore is not None and ore.name.endswith(("iron_ore", "diamond_ore"))
        ):
            x, y, z = target
            under, below = (x, y - 1, z), (x, y - 2, z)
            px, py, pz = block_coord(bb.pos)
            material = pick_best_item(bb.inventory_counts, _SHELF_MATERIALS)
            if material and under not in {(px, py, pz), (px, py + 1, pz)}:
                floor = self.ctx.gateway.prefetch_blocks(bb.dimension, (under, below), max_age=3.0)
                if (floor.get(under) and floor[under].name in _SHELF_MATERIALS
                        and floor.get(below) and floor[below].name in AIR_BLOCKS):
                    edge = self._extend_ore_shelf(bb, target, material)
                    if edge is not None:
                        return edge
                if all((block := floor.get(cell)) is not None and block.name in AIR_BLOCKS for cell in (under, below)):
                    support = PlaceBuildPrimitive(self.ctx).place_at(bb, material, under)
                    if support.status == "UNKNOWN":
                        return support
                    if support.status in {"OK", "PROGRESSED"}:
                        return ActionOutcome("PROGRESSED", support.action, reason="ore_drop_support_attempt", details=support.details)
                    lower = self.ctx.gateway.prefetch_blocks(bb.dimension, ((x, y - 3, z), (x, y - 4, z)), max_age=3.0)
                    if all(block is not None and block.name in AIR_BLOCKS for block in lower.values()):
                        self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "dig", "unsupported_deep_ore")
                        return ActionOutcome("PROGRESSED", support.action, reason="ore_support_deferred", details=support.details)
                    self._ore_support_attempted.add(key)
                    if bb.writes_this_tick:
                        return ActionOutcome("PROGRESSED", support.action, reason="ore_drop_support_attempt", details=support.details)

        avoid_cut = (lambda c: self._unsafe_mining_cut(bb, c)) if self.guard_mine_roof else None
        if eye_dist > 4.4:
            nav_out = self._nav.step_to(bb, center, tolerance=2.0, avoid_block_breaking=avoid_cut)
            if nav_out.status == "FAILED_LOCAL":
                # Blacklist unreachable far target (e.g. sealed underground cave pocket) so next tick picks another!
                self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "dig", nav_out.reason)
                self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "dig", nav_out.reason)
                return nav_out
            if not (nav_out.status == "OK" and (nav_out.action == "none" or nav_out.reason == "reached")):
                return nav_out
        elif collect and self.CLOSE_APPROACH_MIN_DIST < eye_dist <= self.CLOSE_APPROACH_MAX_DIST:
            attempts = self._close_approach_attempts.get(key, 0)
            if attempts < self.MAX_CLOSE_APPROACH_ATTEMPTS:
                nav_out = self._nav.step_to(bb, center, tolerance=1.5, avoid_block_breaking=avoid_cut)
                if nav_out.status == "OK" and (nav_out.action == "none" or nav_out.reason == "reached"):
                    self._close_approach_attempts[key] = self.MAX_CLOSE_APPROACH_ATTEMPTS
                elif nav_out.status == "FAILED_LOCAL":
                    # Never blacklist "dig" on close-approach failure: preserve through-wall digging!
                    self._close_approach_attempts[key] = self.MAX_CLOSE_APPROACH_ATTEMPTS
                    if bb.writes_this_tick >= 1:
                        return ActionOutcome("PROGRESSED", "navigate", reason="close_approach_fallback_dig", details={"pos": list(target)})
                elif nav_out.status == "UNKNOWN":
                    return nav_out
                else:
                    self._close_approach_attempts[key] = attempts + 1
                    return nav_out

        api_collect = bool(collect) and (time.monotonic() >= self._skip_upstream_collect_until)
        if ore is None and eye_dist <= 4.4 and has_any_pick:
            ore = self.ctx.gateway.get_block(bb.dimension, target, allow_fetch=True)
        dig_tool = select_dig_tool_for_block(ore.name if ore is not None else None, bb.inventory_counts)
        options = {"tool": dig_tool} if dig_tool else {}
        dig_payload = {"pos": list(target), "collect": api_collect, **options}
        t0 = time.monotonic()
        out = self.ctx.execute_write(
            bb,
            "dig",
            dig_payload,
            lambda: self.ctx.client.dig(list(target), collect=api_collect, **options),
            unknown_center=target,
            record_unreachable_action="dig",
        )
        wall_ms = (time.monotonic() - t0) * 1000.0
        if out.status == "OK":
            self.last_dug_cell = target
            if api_collect:
                raw_dig_ms = out.details.get("dig_ms") if isinstance(out.details, dict) else None
                slow_overhead = (
                    isinstance(raw_dig_ms, (int, float))
                    and (wall_ms - float(raw_dig_ms)) >= self.UPSTREAM_COLLECT_OVERHEAD_MS
                )
                if slow_overhead or wall_ms >= self.UPSTREAM_COLLECT_WALL_MS:
                    self._skip_upstream_collect_until = time.monotonic() + self.UPSTREAM_COLLECT_SKIP_SECONDS
            if isinstance(out.details, dict) and "no proper tool" in str(out.details.get("warning") or "").lower():
                bb.last_failure_reason = "dig:no_proper_tool"
            if len(self._close_approach_attempts) > 64:
                self._close_approach_attempts.clear()
            self._close_approach_attempts.pop(key, None)
            self.ctx.gateway.write_through_dig(bb.dimension, target)
            if collect:
                self._record_post_dig_drop_hint(bb, target)
            return out
        return out

    def dig_nearest_of_types(
        self,
        bb: Blackboard,
        block_types: Sequence[str],
        *,
        radius: int = 24,
        collect: bool = True,
        max_dy: Optional[float] = None,
        candidate_filter: Optional[Callable[[Coord3], bool]] = None,
    ) -> ActionOutcome:
        """Pick up stranded drops, consume local vein cache, or scan exposed blocks and dig nearest (<= 1 write)."""
        if collect:
            drop_out = self.pickup_pending_drop(bb)
            if drop_out is not None and drop_out.status in {"OK", "PROGRESSED", "UNKNOWN"}:
                return drop_out
            if bb.writes_this_tick >= 1 and drop_out is not None:
                return drop_out

        py = bb.pos[1]
        fx, fy, fz = int(bb.pos[0] // 1), int(bb.pos[1] // 1), int(bb.pos[2] // 1)
        under_feet = (fx, fy - 1, fz)
        protected = set(bb.get("protected_cells") or ())
        types_key = tuple(block_types)
        types_set = set(types_key)

        if (
            self._vein_types != types_key
            or self._vein_origin is None
            or self._vein_origin[0] != bb.dimension
            or dist3(bb.pos, self._vein_origin[1]) > self.VEIN_ORIGIN_MAX_MOVE
        ):
            self._vein_queue.clear()

        def _is_candidate_valid(c: Coord3) -> bool:
            if c == under_feet or c in protected:
                return False
            if max_dy is not None:
                dy = c[1] - py
                if dy < -1.0 or dy > max_dy:
                    return False
            if self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "dig"):
                return False
            cached = self.ctx.gateway.peek_block(bb.dimension, c)
            if cached is not None and not cached.must_reverify and cached.name not in types_set:
                return False
            return True

        self._vein_queue = [c for c in self._vein_queue if _is_candidate_valid(c)]
        if self._vein_queue:
            self._vein_queue.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)) + abs(c[1] - py) * 2.5)
            while self._vein_queue:
                target = self._vein_queue[0]
                if candidate_filter is not None and not candidate_filter(target):
                    self._vein_queue.pop(0)
                    continue
                out = self.dig_block(bb, target, collect=collect)
                if out.status in {"OK", "FAILED_LOCAL"} and target in self._vein_queue:
                    self._vein_queue.remove(target)
                if out.status in {"OK", "PROGRESSED", "UNKNOWN"} or bb.writes_this_tick >= 1:
                    return out

        rows = self.ctx.gateway.scan_blocks(bb.dimension, list(block_types), radius=radius, limit=64)
        candidates: List[Coord3] = []
        for row in rows:
            raw_p = row.get("pos")
            if isinstance(raw_p, list) and len(raw_p) == 3:
                c = (int(raw_p[0]), int(raw_p[1]), int(raw_p[2]))
                # Minecraft Rule #1: never dig directly under own feet into a 1x1 pit!
                if c == under_feet or c in protected:
                    continue
                if max_dy is not None:
                    # Never dig blocks >= 2 below feet through a solid floor (drops fall into sealed caves!)
                    dy = c[1] - py
                    if dy < -1.0 or dy > max_dy:
                        continue
                if not self.ctx.gateway.unreachable.is_blocked(bb.dimension, c, "dig"):
                    candidates.append(c)
        if not candidates:
            self._vein_queue.clear()
            return ActionOutcome("FAILED_LOCAL", "dig_collect", reason="no_exposed_block_found")
        # Strongly prefer same-elevation surface blocks over deep underground cave pockets!
        candidates.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)) + abs(c[1] - py) * 2.5)
        seed: Optional[Coord3] = None
        for idx, cand in enumerate(candidates):
            if candidate_filter is None or candidate_filter(cand):
                seed = cand
                candidates = candidates[idx:]
                break
        if seed is None:
            self._vein_queue.clear()
            return ActionOutcome("FAILED_LOCAL", "dig_collect", reason="no_exposed_block_found")
        cluster: List[Coord3] = [seed]
        remaining = set(candidates[1:])
        frontier: List[Coord3] = [seed]
        while frontier and len(cluster) < 16:
            cur = frontier.pop(0)
            neighbors = [cand for cand in remaining if dist3(cur, cand) <= self.VEIN_CLUSTER_DIST]
            neighbors.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)))
            for cand in neighbors:
                if len(cluster) >= 16:
                    break
                remaining.discard(cand)
                cluster.append(cand)
                frontier.append(cand)
        self._vein_queue = cluster
        self._vein_types = types_key
        self._vein_origin = (bb.dimension, bb.pos)
        out = self.dig_block(bb, seed, collect=collect)
        if out.status in {"OK", "FAILED_LOCAL"} and seed in self._vein_queue:
            self._vein_queue.remove(seed)
        return out
