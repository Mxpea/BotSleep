"""L3b RecoverDeathDropTask: chunk-load-aware persistent corpse recovery."""

from __future__ import annotations

from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from v2.bt.blackboard import Blackboard
from v2.bt.kernel import Node, Status
from v2.domain import Coord3, block_coord, dist2_xz, dist3, surface_waypoint
from v2.primitives.base import PrimitiveContext
from v2.primitives.navigate import NavigatePrimitive
from v2.tasks.acquire import AcquireItemTask
from v2.tasks.base import Task
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.surface import load_anchor_landmark

_DECENT_PICKAXES = ("netherite_pickaxe", "diamond_pickaxe", "iron_pickaxe", "stone_pickaxe")


def _has_melee_weapon(counts: Dict[str, int]) -> bool:
    return any(cnt > 0 and name.endswith(("_sword", "_axe")) for name, cnt in counts.items())


def _has_decent_pickaxe(counts: Dict[str, int]) -> bool:
    return any(counts.get(p, 0) > 0 for p in _DECENT_PICKAXES)


def _nearby_drop_items(entities: List[Dict[str, Any]], drop_pos: List[float], radius: float = 8.0) -> List[Tuple[float, List[float]]]:
    items: List[Tuple[float, List[float]]] = []
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        if str(ent.get("type") or "") != "item" and str(ent.get("name") or "") != "item":
            continue
        epos = ent.get("pos")
        if not isinstance(epos, (list, tuple)) or len(epos) != 3:
            continue
        coords = [float(epos[0]), float(epos[1]), float(epos[2])]
        if dist3(coords, drop_pos) <= radius:
            items.append((dist3((0.0, 0.0, 0.0), coords), coords))
    return items


class RecoverDeathDropTask(Task):
    """Recovers high-value death drops using chunk-load-aware urgency vs unloaded safe prep."""

    def __init__(
        self,
        ctx: PrimitiveContext,
        catalogue: TaskCatalogue,
        *,
        loaded_radius: float = 160.0,
        despawn_seconds: float = 300.0,
    ) -> None:
        super().__init__("recover_death_drop")
        self.ctx = ctx
        self.catalogue = catalogue
        self.loaded_radius = float(loaded_radius)
        self.despawn_seconds = float(despawn_seconds)
        self._nav = NavigatePrimitive(ctx)
        self._prep_done: bool = False
        self._via_anchor_done: bool = False
        self._nav_stalls: int = 0
        self._blocked_treads: set[Coord3] = set()
        self._pickup_stalls: int = 0
        self._last_pos: Optional[Tuple[float, float, float]] = None

    def stop(self, bb: Blackboard) -> None:
        self._prep_done = False
        self._via_anchor_done = False
        self._nav_stalls = 0
        self._pickup_stalls = 0
        self._blocked_treads.clear()
        self._last_pos = None
        super().stop(bb)

    def is_finished(self, bb: Blackboard) -> bool:
        return not isinstance(bb.get("active_corpse_drop"), dict)

    def _clear_drop(self, bb: Blackboard, outcome: str) -> str:
        bb.set("active_corpse_drop", None, writer="corpse")
        bb.last_action_outcome = outcome
        self._clear_child(bb)
        return "COMPLETED"

    def _trail_stands(self, bb: Blackboard) -> set[Coord3]:
        trail = bb.get("mine_trail_state")
        if not isinstance(trail, dict) and self.ctx.gateway.db is not None:
            trail = self.ctx.gateway.db.load_checkpoint("mine_trail")
        if not isinstance(trail, dict) or not isinstance(trail.get(bb.dimension), dict):
            return set()
        return {(c[0], c[1] + 1, c[2]) for c in trail[bb.dimension].get("protected_treads", ())
                if isinstance(c, (list, tuple)) and len(c) == 3}

    @staticmethod
    def _nearby_tread(point, stands: set[Coord3]) -> Optional[Coord3]:
        cell = block_coord(point)
        if cell in stands:
            return cell
        nearby = (c for c in stands if abs(c[1] - cell[1]) <= 1
                  and dist3(point, (c[0] + 0.5, c[1], c[2] + 0.5)) <= 2.5)
        return min(nearby, key=lambda c: (dist3(point, (c[0]+0.5, c[1], c[2]+0.5)), c), default=None)

    @staticmethod
    def _trail_route(start: Coord3, stands: set[Coord3], drop_pos: List[float]) -> List[Coord3]:
        """Shortest connected path to the recorded landing nearest the drop."""
        pending = deque([start])
        parent = {start: None}
        nearest = start
        while pending:
            cell = pending.popleft()
            if dist3(cell, drop_pos) < dist3(nearest, drop_pos):
                nearest = cell
            x, y, z = cell
            for dx, dz in ((0, 1), (0, -1), (1, 0), (-1, 0)):
                for dy in (0, -1, 1):
                    step = (x + dx, y + dy, z + dz)
                    if step in stands and step not in parent:
                        parent[step] = cell
                        pending.append(step)
        path = []
        while nearest != start:
            path.append(nearest)
            nearest = parent[nearest]
        path.reverse()
        return path

    def _lower_tread(self, bb: Blackboard, drop_pos: List[float]) -> Optional[Coord3]:
        stands = self._trail_stands(bb)
        start = self._nearby_tread(bb.pos, stands - self._blocked_treads)
        if start is None or start != block_coord(bb.pos):
            return start
        path = self._trail_route(start, stands, drop_pos)
        candidates = [step for step in path[:8] if step not in self._blocked_treads]
        if not candidates:
            candidates = [step for step in path if step not in self._blocked_treads]
        return candidates[-1] if candidates else None

    def on_tick(self, bb: Blackboard) -> str:
        drop = bb.get("active_corpse_drop")
        if not isinstance(drop, dict):
            return "COMPLETED"

        if float(drop.get("loaded_elapsed", 0.0)) >= self.despawn_seconds:
            return self._clear_drop(bb, "corpse_despawned")

        raw_pos = drop.get("pos")
        if not isinstance(raw_pos, (list, tuple)) or len(raw_pos) != 3:
            return self._clear_drop(bb, "corpse_invalid_pos")
        drop_pos = [float(raw_pos[0]), float(raw_pos[1]), float(raw_pos[2])]
        same_dim = bb.dimension == str(drop.get("dim") or "overworld")
        in_loaded = same_dim and dist2_xz(bb.pos, drop_pos) <= self.loaded_radius

        # Mode A: abort any unloaded prep immediately upon entering loaded radius!
        if in_loaded and self._active_child is not None:
            self._clear_child(bb)
            self._prep_done = True

        # Arrival & item pickup verification
        if same_dim and dist3(bb.pos, drop_pos) <= 6.0:
            items = _nearby_drop_items(bb.entities, drop_pos, radius=8.0)
            if not items:
                found = any(bb.inventory_counts.get(item, 0) for item in drop.get("key_items", ()))
                return self._clear_drop(bb, "corpse_recovered" if found else "corpse_no_drops_visible")
            items.sort(key=lambda pair: dist3(bb.pos, pair[1]))
            nearest_item_pos = items[0][1]
            out = self._nav.step_to(bb, nearest_item_pos, tolerance=1.0)
            if out.status == "UNKNOWN":
                return "UNKNOWN"
            if out.status in {"OK", "PROGRESSED"} and bb.writes_this_tick > 0:
                self._pickup_stalls = 0
                return "RUNNING"
            self._pickup_stalls += 1
            if self._pickup_stalls >= 6:
                bb.last_failure_reason = f"corpse_pickup_stalled:{out.reason}"
                return "NEEDS_AI"
            return "RUNNING"

        # Mode B: Unloaded / Cross-Dimension Safe-Prep Mode (run ONCE until kit ready or loaded_radius entered)
        if not in_loaded and not self._prep_done:
            if not _has_decent_pickaxe(bb.inventory_counts):
                res = self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "stone_pickaxe", 1))
                if res in {"FAILED_LOCAL", "NEEDS_AI"}:
                    self._clear_child(bb)
                    self._prep_done = True
                else:
                    return res
            elif not _has_melee_weapon(bb.inventory_counts):
                res = self.run_child(bb, AcquireItemTask(self.ctx, self.catalogue, "stone_sword", 1))
                if res in {"FAILED_LOCAL", "NEEDS_AI"}:
                    self._clear_child(bb)
                    self._prep_done = True
                else:
                    return res
            else:
                self._prep_done = True

        if not same_dim:
            portals = self.ctx.gateway.scan_blocks(bb.dimension, ["nether_portal"], radius=48, limit=4)
            if portals:
                portals.sort(key=lambda r: float(r.get("dist", 999.0)))
                ppos = portals[0]["pos"]
                out = self._nav.step_to(bb, (ppos[0] + 0.5, float(ppos[1]), ppos[2] + 0.5), tolerance=0.5)
                return "UNKNOWN" if out.status == "UNKNOWN" else "RUNNING"
            bb.last_failure_reason = f"corpse_wrong_dim:{bb.dimension}->{drop.get('dim')}"
            return "NEEDS_AI"

        # Mode A / Rush: route via surface_entry anchor when descending from surface to underground corpse
        nav_target: Tuple[float, float, float] = (drop_pos[0], drop_pos[1], drop_pos[2])
        approaching_anchor = False
        if not self._via_anchor_done and drop_pos[1] < 55.0 and bb.pos[1] >= 58.0:
            anchor: Optional[Coord3] = load_anchor_landmark(
                self.ctx.gateway.db, bb, "last_surface_anchor", "surface_entry", writer="corpse"
            )
            if anchor is not None:
                anchor_pt = (anchor[0] + 0.5, float(anchor[1]), anchor[2] + 0.5)
                nearby_drop = dist2_xz(anchor, drop_pos) <= 32
                connected = False
                if not nearby_drop:
                    stands = self._trail_stands(bb)
                    entrance = self._nearby_tread(anchor_pt, stands)
                    path = self._trail_route(entrance, stands, drop_pos) if entrance is not None else []
                    connected = bool(path and dist3(path[-1], drop_pos) <= 6)
                if (nearby_drop or connected) and dist3(bb.pos, anchor_pt) <= 2.5:
                    self._via_anchor_done = True
                elif (nearby_drop or connected) and dist3(bb.pos, anchor_pt) <= 48.0 and (
                    dist3(anchor_pt, drop_pos) < dist3(bb.pos, drop_pos)
                    or bb.pos[1] - drop_pos[1] >= 16 or connected
                ):
                    nav_target = anchor_pt
                    approaching_anchor = True

        tread = None
        if (self._via_anchor_done or bb.pos[1] < 58.0) and dist3(bb.pos, drop_pos) > 6:
            tread = self._lower_tread(bb, drop_pos)
            if tread is not None:
                nav_target = (tread[0] + 0.5, float(tread[1]), tread[2] + 0.5)
        prev_pos = self._last_pos
        self._last_pos = bb.pos
        horizontal = dist2_xz(bb.pos, nav_target)
        surface_hop = bb.dimension == "overworld" and bb.pos[1] >= 58 and horizontal > 32
        if surface_hop:
            nav_target = surface_waypoint(bb.pos, nav_target, 12)
        out = self._nav.step_to(bb, nav_target, tolerance=0.35 if tread or approaching_anchor else 2.0, xz_only=surface_hop)
        if out.status == "UNKNOWN":
            return "UNKNOWN"
        if out.status == "FAILED_LOCAL":
            self._nav_stalls += 1
        elif prev_pos is not None and dist3(prev_pos, bb.pos) < 0.35:
            self._nav_stalls += 1
        else:
            self._nav_stalls = 0

        if tread is not None and self._nav_stalls >= 2:
            self._blocked_treads.add(tread)
        if self._nav_stalls >= 6:
            bb.last_failure_reason = f"corpse_nav_stalled:{out.reason}"
            return "NEEDS_AI"
        return "RUNNING"


class NearbyDeathDropBranch(Node):
    """Recover a fresh loaded drop before spending time rebuilding the competition toolchain."""

    def __init__(self, ctx: PrimitiveContext, catalogue: TaskCatalogue) -> None:
        super().__init__("NearbyDeathDrop")
        self.task = RecoverDeathDropTask(ctx, catalogue)
        self.drop_id: Optional[str] = None

    def update(self, bb: Blackboard) -> Status:
        drop = bb.get("active_corpse_drop")
        if bb.paused or not isinstance(drop, dict) or bb.dimension != drop.get("dim"):
            return Status.FAILURE
        pos = drop.get("pos")
        if not isinstance(pos, (list, tuple)) or len(pos) != 3 or dist2_xz(bb.pos, pos) > self.task.loaded_radius:
            return Status.FAILURE
        if drop.get("id") != self.drop_id:
            self.task.stop(bb)
            self.drop_id = drop.get("id")
        deferred_distance = drop.get("deferred_distance")
        if deferred_distance is not None:
            distance = dist3(bb.pos, pos)
            needed = max(2.0, float(deferred_distance) - 5.0) if float(deferred_distance) > 6.0 else max(1.5, float(deferred_distance) - 1.5)
            if distance > 24 or (distance > 4.0 and distance > needed) or not _nearby_drop_items(bb.entities, pos):
                return Status.FAILURE
            drop.pop("deferred_distance")
            self.task.stop(bb)
        outcome = self.task.tick(bb)
        if outcome == "UNKNOWN":
            bb.set("pending_frozen", True, writer=self.name)
            return Status.RUNNING
        if outcome in {"FAILED_LOCAL", "NEEDS_AI"}:
            if bb.last_failure_reason.startswith("corpse_nav_stalled:"):
                drop["deferred_distance"] = dist3(bb.pos, pos)
                bb.log_event(self.name, "drop_deferred", bb.last_failure_reason)
                bb.last_action_outcome = "corpse_deferred"
                return Status.SUCCESS
            bb.log_event(self.name, "drop_abandoned", bb.last_failure_reason or outcome)
            bb.set("active_corpse_drop", None, writer=self.name)
            bb.last_action_outcome = "corpse_abandoned"
        return Status.RUNNING if outcome == "RUNNING" else Status.SUCCESS

    def stop(self, bb: Blackboard) -> None:
        self.task.stop(bb)
        super().stop(bb)
