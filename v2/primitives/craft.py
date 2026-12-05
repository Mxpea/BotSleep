"""L3a Primitive 4: CraftPrimitive (2x2 hand-craft + 3x3 with 16m crafting_table reuse)."""

from __future__ import annotations

from typing import Optional

from v2.bt.blackboard import Blackboard
from v2.domain import Coord3, HOSTILE_MOBS, LOG_BLOCKS, NON_SOLID_BLOCKS, PLANK_ITEMS, block_coord, dist3
from v2.gateway.world_proxy import ray_cells
from v2.primitives.base import ActionOutcome, PrimitiveContext
from v2.primitives.navigate import NavigatePrimitive
from v2.primitives.place_build import PlaceBuildPrimitive


class CraftPrimitive:
    TABLE_REUSE_RADIUS = 16

    def __init__(self, ctx: PrimitiveContext) -> None:
        self.ctx = ctx
        self._nav = NavigatePrimitive(ctx)
        self._place = PlaceBuildPrimitive(ctx)

    @staticmethod
    def can_supply_table(bb: Blackboard) -> bool:
        inv = bb.inventory_counts
        return bool(inv.get("crafting_table") or any(inv.get(log) for log in LOG_BLOCKS)
                    or any(inv.get(plank, 0) >= 4 for plank in PLANK_ITEMS))

    def avoid_buried_table(self, bb: Blackboard, coord: Coord3) -> bool:
        """Let a wounded miner use local wood when a solid wall separates the old workbench."""
        if bb.dimension != "overworld" or bb.pos[1] >= 58:
            return False
        carried_on_another_level = bb.inventory_counts.get("crafting_table") and abs(bb.pos[1] - coord[1]) >= 5
        if not carried_on_another_level and not (bb.health <= 8 and self.can_supply_table(bb)):
            return False
        px, py, pz = bb.pos
        fx, fy, fz = block_coord(bb.pos)
        if abs(fx - coord[0]) + abs(fz - coord[2]) <= 1 and abs(fy - coord[1]) <= 1:
            return False
        center = (coord[0] + .5, coord[1] + .5, coord[2] + .5)
        # Use chest/waist height for same-level tables so alcove ceilings don't register as a separating wall.
        ray_y = py + (0.5 if abs(py - coord[1]) <= 1.5 else 1.62)
        cells = [c for c in ray_cells((px, ray_y, pz), center)[1:-1] if c != (fx, fy, fz)]
        if not cells:
            return False
        blocks = self.ctx.gateway.prefetch_blocks(bb.dimension, cells)
        return any(e is not None and e.name not in NON_SOLID_BLOCKS for e in blocks.values())

    def find_nearby_table(self, bb: Blackboard) -> Optional[Coord3]:
        rows = self.ctx.gateway.scan_blocks(bb.dimension, ["crafting_table"], radius=self.TABLE_REUSE_RADIUS, limit=8)
        if not rows:
            return None
        exposed = self.can_supply_table(bb) and bb.health < 20 and any(
            ent.get("name") in HOSTILE_MOBS and isinstance(pos := ent.get("pos"), (list, tuple))
            and len(pos) == 3 and abs(pos[1] - bb.pos[1]) <= 6 and dist3(bb.pos, pos) <= 16
            for ent in bb.entities
        )
        rows.sort(key=lambda r: float(r.get("dist", 999.0)))
        for row in rows:
            pos = row.get("pos")
            if isinstance(pos, list) and len(pos) == 3:
                coord = (int(pos[0]), int(pos[1]), int(pos[2]))
                if self.ctx.gateway.unreachable.is_blocked(bb.dimension, coord, "craft_table"):
                    continue
                center = (coord[0] + 0.5, coord[1] + 0.5, coord[2] + 0.5)
                if exposed and dist3(bb.pos, center) > 8:
                    continue
                if self.avoid_buried_table(bb, coord):
                    continue
                return coord
        return None

    def craft(self, bb: Blackboard, item: str, count: int = 1, *, needs_table: bool = False) -> ActionOutcome:
        """Execute ONE crafting step (or approach/place table if 3x3 required). Never duplicates tables within 16m."""
        table_pos: Optional[Coord3] = None
        if needs_table:
            table_pos = self.find_nearby_table(bb)
            if table_pos is not None:
                t_center = (table_pos[0] + 0.5, table_pos[1] + 0.5, table_pos[2] + 0.5)
                if dist3(bb.pos, t_center) > 4.2:
                    nav = self._nav.step_to(bb, t_center, tolerance=3.0)
                    if nav.status == "FAILED_LOCAL":
                        self.ctx.gateway.unreachable.record_failure(bb.dimension, table_pos, "craft_table", nav.reason)
                        self.ctx.gateway.unreachable.record_failure(bb.dimension, table_pos, "craft_table", nav.reason)
                        if bb.inventory_counts.get("crafting_table"):
                            return ActionOutcome("PROGRESSED", "craft", reason="use_carried_table")
                    return nav
            else:
                if bb.inventory_counts.get("crafting_table", 0) > 0:
                    return self._place.place_near_player(bb, "crafting_table")
                bb.last_failure_reason = "craft:no_crafting_table"
                return ActionOutcome("FAILED_LOCAL", "craft", reason="no_crafting_table")

        out = self.ctx.execute_write(
            bb,
            "craft",
            {"item": item, "count": int(count)},
            lambda: self.ctx.client.craft(item, int(count)),
        )
        if out.status == "FAILED_LOCAL" and table_pos is not None and out.reason in {"need_crafting_table", "path_not_found"}:
            self.ctx.gateway.unreachable.record_failure(bb.dimension, table_pos, "craft_table", out.reason)
            self.ctx.gateway.invalidate_unknown_radius(bb.dimension, table_pos, radius=0)
        return out
