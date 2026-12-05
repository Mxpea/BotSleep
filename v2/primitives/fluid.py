"""L3a Primitive 6: FluidPrimitive (exact y+0.85 pickup, y-0.01 pour, occluder clearing, ignition)."""

from __future__ import annotations

from typing import Optional, Sequence

from v2.bt.blackboard import Blackboard
from v2.domain import (
    AIR_BLOCKS, GRAVITY_BLOCKS, HAZARD_BLOCKS, LAVA_BLOCKS, LIQUID_BLOCKS, NON_SOLID_BLOCKS,
    PASS_THROUGH_BLOCKS, PICKAXE_TIERS, STABLE_ROCK_BLOCKS, Coord3, block_coord, dist3,
)
from v2.gateway.world_proxy import VoxelEntry, ray_cells
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.navigate import NavigatePrimitive


def _inflow_faces(cell: Coord3) -> tuple[Coord3, ...]:
    x, y, z = cell
    return ((x + 1, y, z), (x - 1, y, z), (x, y, z + 1), (x, y, z - 1), (x, y + 1, z))


def _safe_roof_neighbor(block: Optional[VoxelEntry]) -> bool:
    return (block is not None and block.name not in LIQUID_BLOCKS | HAZARD_BLOCKS | GRAVITY_BLOCKS
            and str(block.properties.get("waterlogged")).lower() != "true")


class FluidPrimitive:
    def __init__(self, ctx: PrimitiveContext) -> None:
        self.ctx = ctx
        self._nav = NavigatePrimitive(ctx)
        self._dig = DigCollectPrimitive(ctx)

    def approach_dry_bank(self, bb: Blackboard, source: Coord3) -> ActionOutcome:
        """Walk a verified level gallery to a dry stance with line of sight to the source."""
        plan = self.ctx.gateway.plan_liquid_interaction(bb.dimension, source, bb.pos, mode="pickup")
        y = block_coord(bb.pos)[1]
        if plan.status != "READY" or plan.stand_pos is None or plan.stand_pos[1] != y:
            opening = self._expose_water_from_bank(bb, source)
            if opening is not None:
                return opening
            return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="no_level_bank")
        sx, _, sz = plan.stand_pos
        target = (sx + 0.5, float(y), sz + 0.5)
        route = ray_cells((bb.pos[0], y + 0.5, bb.pos[2]), (target[0], y + 0.5, target[2]))
        cells = [(x, y + dy, z) for x, _, z in route for dy in (-1, 0, 1)]
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, cells, max_age=2.0)
        dry_space = PASS_THROUGH_BLOCKS - HAZARD_BLOCKS - LIQUID_BLOCKS - {"kelp", "kelp_plant", "seagrass", "tall_seagrass", "bubble_column", "nether_portal"}
        for x, _, z in route:
            floor = blocks.get((x, y - 1, z))
            if floor is None or floor.name in NON_SOLID_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS:
                return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="no_dry_bank_path")
            if any((e := blocks.get((x, y + dy, z))) is None or e.name not in dry_space for dy in (0, 1)):
                return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="no_dry_bank_path")
        return self._nav.step_to(bb, target, tolerance=0.45, avoid_block_breaking=lambda _: True)

    def _expose_water_from_bank(self, bb: Blackboard, source: Coord3) -> Optional[ActionOutcome]:
        """Clear a thin, dry rock lid above reachable water while keeping the current footing."""
        if (not bb.status.get("on_ground") or bb.status.get("in_water") or bb.status.get("in_lava")
                or not any(bb.inventory_counts.get(p) for p in PICKAXE_TIERS)):
            return None
        x, y, z = block_coord(bb.pos)
        sx, sy, sz = source
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        aim = (sx + .5, sy + .85, sz + .5)
        if sy != y - 1 or dist3(eye, aim) > 4.45:
            return None
        floor = (x, y - 1, z)
        ray = [c for c in ray_cells(eye, aim) if c not in ((x, y, z), (x, y + 1, z), source)]
        gw = self.ctx.gateway
        blocks = gw.prefetch_blocks(bb.dimension, [floor, source, *ray], max_age=2.0)
        water = blocks.get(source)
        support = blocks.get(floor)
        if (water is None or water.name != "water" or str(water.properties.get("level", 0)) != "0"
                or support is None or not (support.name in STABLE_ROCK_BLOCKS or support.name.endswith("_ore"))):
            return None
        if any(not blocks.get(c) or blocks[c].name not in AIR_BLOCKS | STABLE_ROCK_BLOCKS for c in ray):
            return None
        rock = [c for c in ray if blocks[c].name in STABLE_ROCK_BLOCKS]
        if not 1 <= len(rock) <= 2 or any(c[1] <= sy or c in (bb.get("protected_cells") or ()) for c in rock):
            return None
        faces = {c for obstacle in rock for c in _inflow_faces(obstacle)}
        around = gw.prefetch_blocks(bb.dimension, faces, max_age=2.0)
        if not all(_safe_roof_neighbor(around.get(c)) for c in faces):
            return None
        out = self._dig.dig_block(bb, rock[0], collect=False)
        if out.status == "OK":
            return ActionOutcome("PROGRESSED", "dig", reason="cleared_water_bank", details=out.details)
        return out

    def choose_lava_source(self, bb: Blackboard, sources: Sequence[Coord3]) -> Coord3:
        """Prefer an exposed surface or dry pool roof among nearby, distance-sorted sources."""
        nearby = [s for s in sources if dist3(bb.pos, (s[0] + .5, s[1] + .5, s[2] + .5)) <= 8][:16]
        if len(nearby) < 2:
            return sources[0]
        roofs = {s: (s[0], s[1] + 1, s[2]) for s in nearby}
        faces = {s: _inflow_faces(roof) for s, roof in roofs.items()}
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        direct_rays = {}
        cells = set(roofs.values())
        for s, neighbors in faces.items():
            cells.update(neighbors)
            x, y, z = s
            aim = (x + .5, y + .85, z + .5)
            if dist3(bb.pos, (x + .5, y + .5, z + .5)) <= 3.6 and dist3(eye, aim) <= 4.45:
                direct_rays[s] = ray_cells(eye, aim)[1:-1]
                cells.update(direct_rays[s])
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, cells)
        for source, ray in direct_rays.items():
            if all((b := blocks.get(c)) is not None and b.name in AIR_BLOCKS for c in ray):
                return source
        dry_roof = None
        for source in nearby:
            top = blocks.get(roofs[source])
            if top is not None and top.name in AIR_BLOCKS:
                return source
            if dry_roof is None and top is not None and top.name in STABLE_ROCK_BLOCKS and all(
                _safe_roof_neighbor(blocks.get(c)) for c in faces[source]
            ):
                dry_roof = source
        return dry_roof or sources[0]

    def _open_lava_bank(self, bb: Blackboard, source: Coord3) -> Optional[ActionOutcome]:
        """Approach from solid ground a block above the pool, then open its roof from the side."""
        gw = self.ctx.gateway
        dim = bb.dimension
        liquid = gw.peek_block(dim, source)
        if liquid is None or liquid.name not in LAVA_BLOCKS or str(liquid.properties.get("level", 0)) != "0":
            return None
        if bb.status.get("in_water") or bb.status.get("in_lava") or not any(bb.inventory_counts.get(p) for p in PICKAXE_TIERS):
            return None
        tx, ty, tz = source
        here = block_coord(bb.pos)
        floor = (here[0], here[1] - 1, here[2])
        aim = (tx + 0.5, ty + 0.85, tz + 0.5)
        stances = [(tx + dx, ty + 1, tz + dz) for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))]
        stances.sort(key=lambda c: dist3(bb.pos, (c[0] + .5, c[1], c[2] + .5)))
        for stand in stances:
            if gw.unreachable.is_edge_blocked(dim, here, stand):
                continue
            x, y, z = stand
            head = (x, y + 1, z)
            base = (x, y - 1, z)
            eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2]) if here == stand else (x + .5, y + 1.62, z + .5)
            sight = [c for c in ray_cells(eye, aim) if c not in (stand, head, source)]
            cells = [stand, head, *sight]
            blocks = gw.prefetch_blocks(dim, [base, *cells], max_age=2.0)
            if not blocks.get(base) or blocks[base].name not in STABLE_ROCK_BLOCKS:
                continue
            if any(not blocks.get(c) or blocks[c].name not in AIR_BLOCKS | STABLE_ROCK_BLOCKS for c in cells):
                continue
            rock = [c for c in cells if blocks[c].name in STABLE_ROCK_BLOCKS]
            if not rock or any(c[1] <= ty or c == floor or c in (bb.get("protected_cells") or ()) for c in rock):
                continue
            # Lava below the pool roof stays below. Fluids to the side or above
            # would enter the opening, as would an unsupported falling block.
            around = {c for obstacle in rock for c in _inflow_faces(obstacle)}
            adjacent = gw.prefetch_blocks(dim, around, max_age=2.0)
            if not all(_safe_roof_neighbor(adjacent.get(c)) for c in around):
                continue
            if here == stand:
                out = self._dig.dig_block(bb, rock[0], collect=False)
                if out.status == "OK":
                    return ActionOutcome("PROGRESSED", "dig", reason="cleared_lava_roof", details=out.details)
                return out
            out = self._nav.step_to(bb, (x + .5, float(y), z + .5), tolerance=.45, prefer_3d=True,
                                    avoid_block_breaking=lambda c: c[1] <= ty, allow_floor_opening=True)
            if out.status == "OK":
                return ActionOutcome("PROGRESSED", "navigate", reason="reached_lava_bank")
            if out.status == "FAILED_LOCAL":
                if out.reason in {"no_3d_path", "path_not_found", "timeout"}:
                    gw.unreachable.record_blocked_edge(dim, here, stand)
                if bb.writes_this_tick:
                    return ActionOutcome("PROGRESSED", out.action, reason=out.reason)
                continue
            return out
        return None

    def pickup_liquid(self, bb: Blackboard, source_pos: Coord3, *, from_current_stance: bool = False) -> ActionOutcome:
        """Pick up a water/lava source block using exact upstream y+0.85 LOS planning (<= 1 write)."""
        if bb.inventory_counts.get("bucket", 0) < 1:
            return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="missing_bucket")
        target = (int(source_pos[0]), int(source_pos[1]), int(source_pos[2]))
        if self.ctx.gateway.unreachable.is_blocked(bb.dimension, target, "fluid_pickup"):
            return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="blacklisted_unreachable")

        # Approach general neighborhood first if far (> 5m)
        if dist3(bb.pos, (target[0] + 0.5, target[1] + 0.5, target[2] + 0.5)) > 5.0:
            if from_current_stance:
                return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="out_of_reach")
            nav_out = self._nav.step_to(
                bb,
                (target[0] + 0.5, target[1] + 1.0, target[2] + 0.5),
                tolerance=3.0,
                avoid_hard_rock_without_pick=False,
            )
            if nav_out.status == "FAILED_LOCAL":
                self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "fluid_pickup", nav_out.reason)
                if nav_out.reason in {"no_3d_path", "path_not_found", "blacklisted_unreachable", "navigate:no_3d_path"}:
                    self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "fluid_pickup", nav_out.reason)
            return nav_out

        plan = self.ctx.gateway.plan_liquid_interaction(bb.dimension, target, bb.pos, mode="pickup")
        if from_current_stance and (plan.status != "READY" or plan.stand_pos != block_coord(bb.pos)):
            return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="no_current_stance")
        if plan.status == "CLEAR_OCCLUDER" and plan.occluder_pos is not None:
            out = self._dig.dig_block(bb, plan.occluder_pos, collect=False)
            return ActionOutcome("PROGRESSED" if out.status == "OK" else out.status, "fluid_clear_occluder", reason=plan.reason, details={"occluder": list(plan.occluder_pos)})

        if plan.status != "READY" or plan.stand_pos is None:
            if plan.reason == "no_clear_or_clearable_stance":
                opening = self._open_lava_bank(bb, target)
                if opening is not None:
                    return opening
            self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "fluid_pickup", plan.reason)
            return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason=plan.reason)

        cur_cell = block_coord(bb.pos)
        if cur_cell != plan.stand_pos:
            sig = ("pickup", tuple(round(v, 1) for v in bb.pos), plan.stand_pos)
            prev = getattr(self, "_fluid_nav_stall", None)
            if prev is not None and prev[0] == sig and prev[1] >= 4:
                self.ctx.gateway.unreachable.record_failure(bb.dimension, plan.stand_pos, "move_to", "fluid_stance_stall")
                self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "fluid_pickup", "fluid_stance_stall")
                self._fluid_nav_stall = None
                return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="fluid_stance_stall")
            self._fluid_nav_stall = (sig, (prev[1] + 1) if prev is not None and prev[0] == sig else 1)
            return self._nav.step_to(
                bb,
                (plan.stand_pos[0] + 0.5, float(plan.stand_pos[1]), plan.stand_pos[2] + 0.5),
                tolerance=0.35,
                avoid_hard_rock_without_pick=False,
            )
        self._fluid_nav_stall = None

        out = self.ctx.execute_write(
            bb,
            "interact",
            {"pos": list(target), "item": "bucket"},
            lambda: self.ctx.client.interact(pos=list(target), item="bucket"),
            unknown_center=target,
            record_unreachable_action="fluid_pickup",
        )
        if out.status == "OK":
            # Upstream useBucket returns ok=true even on silent miss (`changed: false`, empty `gained`)!
            gained = out.details.get("gained") if isinstance(out.details.get("gained"), dict) else {}
            filled = any(str(k).endswith("_bucket") and int(v) > 0 for k, v in gained.items()) or bool(out.details.get("filled"))
            if not filled and out.details.get("changed") is False:
                self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "fluid_pickup", "bucket_no_change")
                self.ctx.gateway.invalidate_unknown_radius(bb.dimension, target, radius=0)
                bb.last_failure_reason = "fluid_pickup:bucket_no_change"
                return ActionOutcome("FAILED_LOCAL", "fluid_pickup", reason="bucket_no_change", details=out.details)
            # Invalidate rather than hard-setting air because 2x2 infinite water sources immediately reform!
            self.ctx.gateway.invalidate_unknown_radius(bb.dimension, target, radius=0)
        return out

    def pour_liquid(self, bb: Blackboard, target_pos: Coord3, *, bucket_item: str) -> ActionOutcome:
        """Pour water_bucket or lava_bucket at target air cell using exact y-0.01 aim planning."""
        if bb.inventory_counts.get(bucket_item, 0) < 1:
            return ActionOutcome("FAILED_LOCAL", "fluid_pour", reason=f"missing_{bucket_item}")
        target = (int(target_pos[0]), int(target_pos[1]), int(target_pos[2]))
        eye = (bb.pos[0], bb.pos[1] + 1.62, bb.pos[2])
        aim = (target[0] + 0.5, target[1] - 0.01, target[2] + 0.5)
        if dist3(eye, aim) > 4.45:
            return self._nav.step_to(bb, (target[0] + 0.5, float(target[1]), target[2] + 1.5), tolerance=2.5)

        plan = self.ctx.gateway.plan_liquid_interaction(bb.dimension, target, bb.pos, mode="pour")
        if plan.status == "CLEAR_OCCLUDER" and plan.occluder_pos is not None:
            out = self._dig.dig_block(bb, plan.occluder_pos, collect=False)
            return ActionOutcome("PROGRESSED" if out.status == "OK" else out.status, "fluid_clear_occluder", reason=plan.reason)
        if plan.status != "READY" or plan.stand_pos is None:
            self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "fluid_pour", plan.reason)
            return ActionOutcome("FAILED_LOCAL", "fluid_pour", reason=plan.reason)
        if block_coord(bb.pos) != plan.stand_pos:
            sig = ("pour", tuple(round(v, 1) for v in bb.pos), plan.stand_pos)
            prev = getattr(self, "_fluid_nav_stall", None)
            if prev is not None and prev[0] == sig and prev[1] >= 4:
                self.ctx.gateway.unreachable.record_failure(bb.dimension, plan.stand_pos, "move_to", "fluid_stance_stall")
                self._fluid_nav_stall = None
                return ActionOutcome("FAILED_LOCAL", "fluid_pour", reason="fluid_stance_stall")
            self._fluid_nav_stall = (sig, (prev[1] + 1) if prev is not None and prev[0] == sig else 1)
            return self._nav.step_to(
                bb,
                (plan.stand_pos[0] + 0.5, float(plan.stand_pos[1]), plan.stand_pos[2] + 0.5),
                tolerance=0.35,
                avoid_hard_rock_without_pick=False,
            )
        self._fluid_nav_stall = None

        out = self.ctx.execute_write(
            bb,
            "interact",
            {"pos": list(target), "item": bucket_item},
            lambda: self.ctx.client.interact(pos=list(target), item=bucket_item),
            unknown_center=target,
            record_unreachable_action="fluid_pour",
        )
        if out.status == "OK":
            used = out.details.get("used") if isinstance(out.details.get("used"), dict) else {}
            consumed = int(used.get(bucket_item, 0)) > 0 or bool(out.details.get("poured"))
            if not consumed and out.details.get("changed") is False:
                self.ctx.gateway.unreachable.record_failure(bb.dimension, target, "fluid_pour", "pour_no_change")
                self.ctx.gateway.invalidate_unknown_radius(bb.dimension, target, radius=1)
                bb.last_failure_reason = "fluid_pour:pour_no_change"
                return ActionOutcome("FAILED_LOCAL", "fluid_pour", reason="pour_no_change", details=out.details)
            # Invalidate 3x3x3 neighborhood because poured fluid flows and may cast obsidian on neighbors
            self.ctx.gateway.invalidate_unknown_radius(bb.dimension, target, radius=1)
            # Lava can already be obsidian when the remote write returns. Liquid
            # reports omit the level, so leave those cells invalidated for a fresh read.
            if out.details.get("after") == "obsidian" and out.details.get("target") == list(target):
                self.ctx.gateway.write_through_place(bb.dimension, target, "obsidian")
        return out

    def ignite(self, bb: Blackboard, target_pos: Coord3) -> ActionOutcome:
        """Ignite portal frame or block with flint_and_steel."""
        if bb.inventory_counts.get("flint_and_steel", 0) < 1:
            return ActionOutcome("FAILED_LOCAL", "ignite", reason="missing_flint_and_steel")
        target = (int(target_pos[0]), int(target_pos[1]), int(target_pos[2]))
        if dist3(bb.pos, (target[0] + 0.5, target[1] + 0.5, target[2] + 0.5)) > 4.2:
            return self._nav.step_to(bb, (target[0] + 0.5, float(target[1]) + 1.0, target[2] + 0.5), tolerance=2.5)
        return self.ctx.execute_write(
            bb,
            "interact",
            {"pos": list(target), "item": "flint_and_steel"},
            lambda: self.ctx.client.interact(pos=list(target), item="flint_and_steel"),
            unknown_center=target,
        )
