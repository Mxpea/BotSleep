"""L2 PhysicalUnstuckBranch: 4-Level Universal Physical Unstuck Ladder.

Triggered by LoopWatchdogNode's Bounding-Sphere progress invariant (or explicit unstuck_needed):
- L1: Bounded /control jump+strafe pulse (escapes fence/stair/corner snags with zero terrain edits).
- L2: Local 3x3x3 soft-block clear (digs obstructing leaves/vines/grass/dirt/snow, never under feet).
- L3: Vertical / tall-canopy lateral-to-trunk descent OR pit staircase climb via Pathfinder3D.
- L4: Sector exclusion + 32-48m relocation relay away from trapped geometry.

Strict invariants:
- Executes AT MOST ONE write endpoint call per BT tick, wrapped in PendingTransactionJournal.
- Pure-memory stop(bb) (zero network I/O on preemption).
"""

from __future__ import annotations

from collections import deque
import math
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from v2.bt.blackboard import Blackboard
from v2.bt.kernel import Node, Status
from v2.domain import (
    AIR_BLOCKS,
    Coord3,
    HAZARD_BLOCKS,
    LEAF_BLOCKS,
    LIQUID_BLOCKS,
    LOG_BLOCKS,
    NON_SOLID_BLOCKS,
    PASS_THROUGH_BLOCKS,
    PICKAXE_TIERS,
    SOFT_OCCLUDERS,
    block_coord,
    dist2_xz,
    dist3,
    select_dig_tool_for_block,
)
from v2.gateway.multihop_navigator import MultiHopNavigator
from v2.gateway.pathfinder_3d import Pathfinder3D
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import APIError
from v2.kernel.journal import PendingTransactionJournal


UNSTUCK_SOFT_BLOCKS = SOFT_OCCLUDERS | LEAF_BLOCKS | frozenset({
    "cobweb", "sweet_berry_bush", "moss_block", "azalea", "flowering_azalea",
    "oak_sapling", "birch_sapling", "spruce_sapling", "jungle_sapling",
    "acacia_sapling", "dark_oak_sapling", "mangrove_roots", "muddy_mangrove_roots",
})

_RELOCATE_BEARINGS: Tuple[Tuple[float, float], ...] = (
    (1.0, 0.0),
    (0.707, 0.707),
    (0.0, 1.0),
    (-0.707, 0.707),
    (-1.0, 0.0),
    (-0.707, -0.707),
    (0.0, -1.0),
    (0.707, -0.707),
)


class PhysicalUnstuckBranch(Node):
    """Executes one escalated step from the 4-level physical unstuck ladder when watchdog flags a stall."""

    SECTOR_TTL_SECONDS = 300.0
    RELOCATE_DISTANCE = 40.0  # 32-48m relocation band
    L3_BAREHAND_DIGS_PER_LEVEL = 6
    L3_BAREHAND_MAX_TOTAL_DIGS = 120

    def __init__(
        self,
        gateway: VirtualWorldGateway,
        journal: PendingTransactionJournal,
        *,
        pathfinder: Optional[Pathfinder3D] = None,
        navigator: Optional[MultiHopNavigator] = None,
    ) -> None:
        super().__init__("PhysicalUnstuckBranch")
        self.gateway = gateway
        self.journal = journal
        self.pathfinder = pathfinder or Pathfinder3D(gateway)
        self.navigator = navigator or MultiHopNavigator(gateway, journal, pathfinder=self.pathfinder)
        self._l1_cycle: int = 0
        self._l4_bearing_idx: int = 0
        self._l4_consecutive_fails: int = 0
        self._l4_last_pos: Optional[Tuple[float, float, float]] = None
        self._l3_no_pick_digs: int = 0
        self._l3_no_pick_origin: Optional[Tuple[float, float, float]] = None
        self._l3_no_pick_highest_y: Optional[int] = None
        self._l3_no_pick_total_digs: int = 0
        self._canopy_cooldown_until: float = 0.0
        self._canopy_col: Optional[Coord3] = None
        self._canopy_col_attempts: int = 0
        self._canopy_leaf_cleared_col: Optional[Coord3] = None
        self._canopy_stall_count: int = 0
        self._last_canopy_req: Optional[Tuple[Coord3, Coord3]] = None

    def _write_action(
        self,
        bb: Blackboard,
        endpoint: str,
        payload: Dict[str, Any],
        fn: Callable[[], Dict[str, Any]],
        *,
        unknown_center: Optional[Coord3] = None,
        outcome_label: str,
    ) -> Tuple[Status, bool]:
        tx_id = self.journal.begin_write(endpoint, payload, dimension=bb.dimension, pos=bb.pos)
        bb.writes_this_tick += 1
        try:
            fn()
        except APIError as err:
            if err.details.get("action_state") == "unknown":
                self.journal.resolve_write(tx_id, "unknown", details={"code": err.code, "message": err.message})
                self.gateway.invalidate_unknown_radius(bb.dimension, unknown_center or block_coord(bb.pos))
                bb.set("pending_frozen", True, writer=self.name)
                bb.last_action_outcome = "unstuck_unknown"
                return Status.RUNNING, False
            self.journal.resolve_write(tx_id, "failed_known", details={"code": err.code})
            bb.last_action_outcome = f"{outcome_label}:failed:{err.code}"
            if unknown_center is not None:
                self.gateway.unreachable.record_failure(bb.dimension, unknown_center, endpoint, err.code)
            return Status.RUNNING, False
        self.journal.resolve_write(tx_id, "confirmed")
        bb.last_action_outcome = outcome_label
        return Status.RUNNING, True

    def _run_l1_control_pulse(self, bb: Blackboard) -> Status:
        """L1: bounded /control jump + rotating strafe pulse."""
        patterns = (
            {"forward": True, "right": True, "jump": True},
            {"forward": True, "left": True, "jump": True},
            {"back": True, "right": True, "jump": True},
            {"back": True, "left": True, "jump": True},
        )
        pat = patterns[self._l1_cycle % len(patterns)]
        self._l1_cycle += 1
        payload = {**pat, "ms": 500, "wait": True}
        status, _ = self._write_action(
            bb,
            "control",
            payload,
            lambda: self.gateway.client.control(
                forward=bool(pat.get("forward", False)),
                back=bool(pat.get("back", False)),
                left=bool(pat.get("left", False)),
                right=bool(pat.get("right", False)),
                jump=True,
                ms=500,
                wait=True,
            ),
            outcome_label="unstuck_l1_control_pulse",
        )
        return status

    def _try_l2_soft_clear(self, bb: Blackboard) -> Optional[Status]:
        """L2: clear ONE soft obstructing block in local 3x3x3 (excluding directly under feet)."""
        fx, fy, fz = block_coord(bb.pos)
        under_feet = (fx, fy - 1, fz)
        coords: List[Coord3] = []
        # Prioritize head/feet ring (dy=1, dy=0) before dy=2
        for dy in (1, 0, 2):
            for dx in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    c = (fx + dx, fy + dy, fz + dz)
                    if c == under_feet:
                        continue
                    coords.append(c)
        # Force fresh exact 3x3x3 fetch when physically stuck so stale/inferred air never hides an obstacle!
        fetched = self.gateway.prefetch_blocks(bb.dimension, coords, max_age=0.0)
        candidates: List[Coord3] = []
        for c in coords:
            ent = fetched.get(c)
            if ent is None or ent.name in AIR_BLOCKS or ent.name in HAZARD_BLOCKS:
                continue
            if ent.name in UNSTUCK_SOFT_BLOCKS and not self.gateway.unreachable.is_blocked(bb.dimension, c, "dig"):
                candidates.append(c)
        if not candidates:
            return None
        target = candidates[0]
        status, ok = self._write_action(
            bb,
            "dig",
            {"pos": list(target), "collect": False},
            lambda: self.gateway.client.dig(list(target), collect=False),
            unknown_center=target,
            outcome_label="unstuck_l2_soft_clear",
        )
        if ok:
            self.gateway.write_through_dig(bb.dimension, target)
        return status

    @staticmethod
    def canopy_drop_depth(
        bb: Blackboard, cell: Coord3, fetched: Dict[Coord3, Any], *, start_d: int = 1,
    ) -> Optional[int]:
        """Measure a landing beneath the canopy, avoiding dry fall damage while wounded."""
        cx, cy, cz = cell
        max_dry_drop = 3 if bb.health < 20 else 4
        for d in range(start_d, 7):
            ent = fetched.get((cx, cy - d, cz))
            if ent is None or ent.name in HAZARD_BLOCKS:
                return None
            if ent.name == "water":
                return d - 1
            if ent.name not in NON_SOLID_BLOCKS:
                return d - 1 if d - 1 <= max_dry_drop else None
        return None

    def _reset_canopy_tracking(self) -> None:
        self._canopy_col = None
        self._canopy_col_attempts = 0
        self._canopy_leaf_cleared_col = None
        self._canopy_stall_count = 0
        self._last_canopy_req = None

    def _clear_adjacent_canopy_blocker(self, bb: Blackboard, fx: int, fy: int, fz: int) -> Optional[Status]:
        coords = [
            (fx + dx, fy + oy, fz + dz)
            for oy in (1, 0)
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
        ]
        fetched = self.gateway.prefetch_blocks(bb.dimension, coords, max_age=2.0)
        for target_types in (LEAF_BLOCKS, LOG_BLOCKS):
            for c in coords:
                ent = fetched.get(c)
                if (
                    ent is not None
                    and ent.name in target_types
                    and not self.gateway.unreachable.is_blocked(bb.dimension, c, "dig")
                ):
                    self._canopy_leaf_cleared_col = (fx, fy, fz)
                    status, ok = self._write_action(
                        bb,
                        "dig",
                        {"pos": list(c), "collect": False},
                        lambda _c=c: self.gateway.client.dig(list(_c), collect=False),
                        unknown_center=c,
                        outcome_label="unstuck_l3_canopy_clear_lateral",
                    )
                    if ok:
                        self.gateway.write_through_dig(bb.dimension, c)
                    return status
        return None

    def try_canopy_lateral_to_trunk(self, bb: Blackboard) -> Optional[Status]:
        """L3a: When perched on tall leaves (>4m drop), move laterally toward a trunk or safe-drop neighbor."""
        now = time.monotonic()
        if now < self._canopy_cooldown_until:
            return None

        fx, fy, fz = block_coord(bb.pos)
        below = self.gateway.get_block(bb.dimension, (fx, fy - 1, fz), allow_fetch=True)
        if below is None or below.name not in (LEAF_BLOCKS | LOG_BLOCKS):
            self._reset_canopy_tracking()
            return None

        cur_col = (fx, fy, fz)
        if (
            self._canopy_col is None
            or fy < self._canopy_col[1]
            or math.hypot(fx - self._canopy_col[0], fz - self._canopy_col[2]) >= 2.0
        ):
            self._reset_canopy_tracking()
            self._canopy_col = cur_col

        # Check drop directly below feet (including 1-block step-down onto another leaf/log)
        col_probe = [(fx, fy - d, fz) for d in range(2, 7)]
        col_fetched = self.gateway.prefetch_blocks(bb.dimension, col_probe, max_age=5.0)
        sub_block = col_fetched.get((fx, fy - 2, fz))
        safe_tree_step = below.name in LEAF_BLOCKS and sub_block is not None and sub_block.name in (LEAF_BLOCKS | LOG_BLOCKS)
        if below.name in LEAF_BLOCKS and (safe_tree_step or self.canopy_drop_depth(bb, (fx, fy, fz), col_fetched, start_d=2) is not None):
            status, ok = self._write_action(
                bb,
                "dig",
                {"pos": [fx, fy - 1, fz], "collect": False},
                lambda: self.gateway.client.dig([fx, fy - 1, fz], collect=False),
                unknown_center=(fx, fy - 1, fz),
                outcome_label="unstuck_l3_canopy_drop",
            )
            if ok:
                self.gateway.write_through_dig(bb.dimension, (fx, fy - 1, fz))
            return status

        self._canopy_col_attempts += 1
        if self._canopy_col_attempts >= 12:
            self._canopy_cooldown_until = now + 30.0
            self._reset_canopy_tracking()
            bb.log_event(self.name, "canopy_escape_cooldown", f"pos=({fx},{fy},{fz}) attempts_cap")
            return None
        if self._canopy_col_attempts >= 8 and self._canopy_leaf_cleared_col != cur_col:
            cleared = self._clear_adjacent_canopy_blocker(bb, fx, fy, fz)
            if cleared is not None:
                return cleared

        # Unsafe drop directly below -> scan nearby trunks (`*_log`) and lateral leaf/solid bridges
        logs = self.gateway.scan_blocks(bb.dimension, list(LOG_BLOCKS), radius=8, limit=16)
        trunk_xz: Optional[Tuple[int, int]] = None
        if logs:
            # Prefer a log column at or below current Y (actual tree trunk, not higher branch)
            trunk_rows = [
                r for r in logs
                if isinstance(r.get("pos"), list) and len(r["pos"]) == 3 and int(r["pos"][1]) <= fy
            ]
            pool = trunk_rows or logs
            pool.sort(key=lambda r: dist2_xz(bb.pos, r["pos"]))
            tpos = pool[0]["pos"]
            trunk_xz = (int(tpos[0]), int(tpos[2]))

        # Probe 5x5 lateral cells at fy-1..fy+1 plus drop columns
        ring_offsets = [
            (dx, dz)
            for dx in range(-2, 3)
            for dz in range(-2, 3)
            if (dx, dz) != (0, 0)
        ]
        probe: List[Coord3] = []
        for dx, dz in ring_offsets:
            nx, nz = fx + dx, fz + dz
            for oy in (-5, -4, -3, -2, -1, 0, 1):
                probe.append((nx, fy + oy, nz))
        fetched = self.gateway.prefetch_blocks(bb.dimension, probe, max_age=5.0)

        # Look for an immediate safe-drop cell or trunk-adjacent lateral step
        best_step: Optional[Tuple[float, Coord3, Optional[Coord3]]] = None
        cur_trunk_dist = math.hypot(fx - trunk_xz[0], fz - trunk_xz[1]) if trunk_xz else 999.0

        for dx, dz in ring_offsets:
            if abs(dx) > 2 or abs(dz) > 2:
                continue
            nx, nz = fx + dx, fz + dz
            floor_ent = fetched.get((nx, fy - 1, nz))
            feet_ent = fetched.get((nx, fy, nz))
            head_ent = fetched.get((nx, fy + 1, nz))
            if floor_ent is None or feet_ent is None or head_ent is None:
                continue

            # Candidate 1: neighbor has solid/leaf floor to step onto toward trunk or toward a lower safe drop
            if floor_ent.name not in NON_SOLID_BLOCKS and floor_ent.name not in HAZARD_BLOCKS:
                if self.gateway.unreachable.is_blocked(bb.dimension, (nx, fy, nz), "move_to"):
                    continue
                blocker: Optional[Coord3] = None
                if head_ent.name not in AIR_BLOCKS:
                    if head_ent.name in UNSTUCK_SOFT_BLOCKS and not self.gateway.unreachable.is_blocked(bb.dimension, (nx, fy + 1, nz), "dig"):
                        blocker = (nx, fy + 1, nz)
                    else:
                        continue
                elif feet_ent.name not in AIR_BLOCKS:
                    if feet_ent.name in UNSTUCK_SOFT_BLOCKS and not self.gateway.unreachable.is_blocked(bb.dimension, (nx, fy, nz), "dig"):
                        blocker = (nx, fy, nz)
                    else:
                        continue

                # Score: strongly favor stepping closer to trunk, or stepping onto a cell with safe <=4m drop BELOW its floor
                step_score = 100.0
                if trunk_xz is not None:
                    nd = math.hypot(nx - trunk_xz[0], nz - trunk_xz[1])
                    if nd < cur_trunk_dist - 0.1 or (floor_ent.name in LOG_BLOCKS and nd <= 1.5):
                        step_score = nd
                drop_d = self.canopy_drop_depth(bb, (nx, fy, nz), fetched, start_d=2)
                if drop_d is not None and drop_d <= 4:
                    step_score = min(step_score, float(drop_d) * 0.5)
                if step_score < 50.0:
                    if best_step is None or step_score < best_step[0]:
                        best_step = (step_score, (nx, fy, nz), blocker)

            # Candidate 2: neighbor is air with a safe drop or water landing directly below!
            # When standing on a solid trunk (LOG_BLOCKS), only hop off for <=2m steps so we climb safely to the base.
            elif floor_ent.name in AIR_BLOCKS and feet_ent.name in AIR_BLOCKS and head_ent.name in AIR_BLOCKS:
                drop_d = self.canopy_drop_depth(bb, (nx, fy, nz), fetched)
                max_air_drop = 2 if below.name in LOG_BLOCKS else 4
                if drop_d is not None and drop_d <= max_air_drop and abs(dx) <= 1 and abs(dz) <= 1:
                    landing_y = fy - drop_d
                    if best_step is None or (-1.0) < best_step[0]:
                        best_step = (-1.0, (nx, landing_y, nz), None)

        if best_step is None:
            # If already standing ON a trunk log (`below.name in LOG_BLOCKS`) with solid trunk below, dig 1 spiral step
            if below.name in LOG_BLOCKS:
                sub_log = self.gateway.get_block(bb.dimension, (fx, fy - 2, fz), allow_fetch=True)
                if sub_log is not None and sub_log.name not in NON_SOLID_BLOCKS and sub_log.name not in HAZARD_BLOCKS:
                    status, ok = self._write_action(
                        bb,
                        "dig",
                        {"pos": [fx, fy - 1, fz], "collect": True},
                        lambda: self.gateway.client.dig([fx, fy - 1, fz], collect=True),
                        unknown_center=(fx, fy - 1, fz),
                        outcome_label="unstuck_l3_trunk_step_down",
                    )
                    if ok:
                        self.gateway.write_through_dig(bb.dimension, (fx, fy - 1, fz))
                    return status
            if below.name in LEAF_BLOCKS:
                if self._canopy_leaf_cleared_col != cur_col:
                    cleared = self._clear_adjacent_canopy_blocker(bb, fx, fy, fz)
                    if cleared is not None:
                        return cleared
                self._canopy_cooldown_until = now + 30.0
                self._reset_canopy_tracking()
                bb.log_event(self.name, "canopy_escape_cooldown", f"pos=({fx},{fy},{fz}) no_step")
            return None

        _, target_cell, blocker = best_step
        if blocker is not None:
            status, ok = self._write_action(
                bb,
                "dig",
                {"pos": list(blocker), "collect": False},
                lambda b=blocker: self.gateway.client.dig(list(b), collect=False),
                unknown_center=blocker,
                outcome_label="unstuck_l3_canopy_clear_lateral",
            )
            if ok:
                self.gateway.write_through_dig(bb.dimension, blocker)
            return status

        last_req = self._last_canopy_req
        stall_count = int(self._canopy_stall_count)
        if last_req == ((fx, fy, fz), target_cell):
            stall_count += 1
        else:
            stall_count = 0
        self._last_canopy_req = ((fx, fy, fz), target_cell)
        self._canopy_stall_count = stall_count

        if stall_count >= 2:
            self.gateway.unreachable.record_failure(bb.dimension, target_cell, "move_to", "canopy_stall")
            self._canopy_stall_count = 0
            self._last_canopy_req = None
            dx_t = (target_cell[0] + 0.5) - bb.pos[0]
            dz_t = (target_cell[2] + 0.5) - bb.pos[2]
            yaw = math.atan2(-dx_t, -dz_t)
            ms = max(100, min(350, round(180 * math.hypot(dx_t, dz_t))))
            status, ok = self._write_action(
                bb,
                "control",
                {"forward": True, "yaw": yaw, "ms": ms, "wait": True},
                lambda y=yaw: self.gateway.client.control(forward=True, yaw=y, ms=ms, wait=True),
                outcome_label="unstuck_l3_canopy_lateral_to_trunk",
            )
            if not ok and below.name in LEAF_BLOCKS:
                self._canopy_cooldown_until = now + 30.0
                self._reset_canopy_tracking()
                bb.log_event(self.name, "canopy_escape_cooldown", f"pos=({fx},{fy},{fz}) control_failed")
            return status

        status, _ = self._write_action(
            bb,
            "move_to",
            {"x": target_cell[0] + 0.5, "y": target_cell[1], "z": target_cell[2] + 0.5, "range": 0.35},
            lambda tc=target_cell: self.gateway.client.move_to(
                x=tc[0] + 0.5, y=float(tc[1]), z=tc[2] + 0.5, range=0.35, timeout_ms=5000
            ),
            unknown_center=target_cell,
            outcome_label="unstuck_l3_canopy_lateral_to_trunk",
        )
        return status

    def _is_enclosed_underground(self, bb: Blackboard, fx: int, fy: int, fz: int) -> bool:
        if bb.dimension != "overworld":
            return False
        if fy < 58:
            return True
        anchor = bb.get("last_surface_anchor")
        surface_y = 76
        if isinstance(anchor, (list, tuple)) and len(anchor) == 3 and dist2_xz(bb.pos, anchor) <= 64.0:
            surface_y = max(62, int(anchor[1]))
        if fy >= surface_y:
            return False
        column = [(fx, fy + dy, fz) for dy in range(2, 8)]
        fetched = self.gateway.prefetch_blocks(bb.dimension, column, max_age=4.0)
        return any(
            (ent := fetched.get(c)) is not None and ent.name not in (AIR_BLOCKS | LEAF_BLOCKS | NON_SOLID_BLOCKS)
            for c in column
        )

    def _is_in_enclosed_pit(self, bb: Blackboard, fx: int, fy: int, fz: int) -> bool:
        """True when a bounded walk-only BFS cannot escape >= 4m XZ or +3Y without digging (open-sky crater/pit)."""
        probe = [
            (fx + ox, fy + oy, fz + oz)
            for ox in range(-4, 5)
            for oz in range(-4, 5)
            for oy in range(-2, 4)
        ]
        fetched = self.gateway.prefetch_blocks(bb.dimension, probe, max_age=2.0)

        def _pass(c: Coord3) -> bool:
            ent = fetched.get(c)
            return ent is not None and ent.name in PASS_THROUGH_BLOCKS and ent.name not in HAZARD_BLOCKS

        def _solid(c: Coord3) -> bool:
            ent = fetched.get(c)
            return ent is not None and ent.name not in (NON_SOLID_BLOCKS | HAZARD_BLOCKS)

        origin = (fx, fy, fz)
        seen: set[Coord3] = {origin}
        queue: deque[Coord3] = deque([origin])
        cardinals = ((1, 0), (-1, 0), (0, 1), (0, -1))
        for _ in range(48):
            if not queue:
                return True
            cx, cy, cz = queue.popleft()
            can_step_up = _pass((cx, cy + 2, cz))
            for dx, dz in cardinals:
                nx, nz = cx + dx, cz + dz
                next_pos: Optional[Coord3] = None
                if _pass((nx, cy, nz)) and _pass((nx, cy + 1, nz)) and _solid((nx, cy - 1, nz)):
                    next_pos = (nx, cy, nz)
                elif can_step_up and _solid((nx, cy, nz)) and _pass((nx, cy + 1, nz)) and _pass((nx, cy + 2, nz)):
                    next_pos = (nx, cy + 1, nz)
                elif _pass((nx, cy + 1, nz)) and _pass((nx, cy, nz)) and _pass((nx, cy - 1, nz)) and _solid((nx, cy - 2, nz)):
                    next_pos = (nx, cy - 1, nz)
                if next_pos is None or next_pos in seen:
                    continue
                if abs(next_pos[0] - fx) >= 4 or abs(next_pos[2] - fz) >= 4 or next_pos[1] >= fy + 3:
                    return False
                if abs(next_pos[1] - fy) <= 1:
                    seen.add(next_pos)
                    queue.append(next_pos)
        return False

    def _try_direct_pit_escape_dig(
        self, bb: Blackboard, fx: int, fy: int, fz: int, has_pick: bool,
    ) -> Optional[Status]:
        """Direct 1-block staircase/overhead clear fallback when Pathfinder3D cannot exit a narrow pit."""
        if (
            not has_pick
            and (
                self._l3_no_pick_digs >= self.L3_BAREHAND_DIGS_PER_LEVEL
                or self._l3_no_pick_total_digs >= self.L3_BAREHAND_MAX_TOTAL_DIGS
            )
        ):
            return None

        def _diggable_non_hazard(cell: Coord3, ent: Any) -> bool:
            return (
                ent is not None
                and ent.name not in (AIR_BLOCKS | PASS_THROUGH_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS)
                and ent.name != "bedrock"
                and not self.gateway.unreachable.is_blocked(bb.dimension, cell, "dig")
            )

        def _exec_dig(cell: Coord3, ent_name: str, label: str) -> Status:
            tool = select_dig_tool_for_block(ent_name, bb.inventory_counts)
            payload: Dict[str, Any] = {"pos": list(cell), "collect": True}
            if tool is not None:
                payload["tool"] = tool
            status, ok = self._write_action(
                bb,
                "dig",
                payload,
                lambda _c=cell, _t=tool: self.gateway.client.dig(list(_c), collect=True, tool=_t),
                unknown_center=cell,
                outcome_label=label,
            )
            if ok:
                self.gateway.write_through_dig(bb.dimension, cell)
                if not has_pick:
                    self._l3_no_pick_digs += 1
                    self._l3_no_pick_total_digs += 1
                    self._l3_no_pick_highest_y = (
                        fy if self._l3_no_pick_highest_y is None else max(self._l3_no_pick_highest_y, fy)
                    )
                    if self._l3_no_pick_origin is None:
                        self._l3_no_pick_origin = bb.pos
            return status

        probe: List[Coord3] = [(fx, fy + 2, fz), (fx, fy + 3, fz)]
        cardinals = ((1, 0), (0, 1), (-1, 0), (0, -1))
        for dx, dz in cardinals:
            nx, nz = fx + dx, fz + dz
            for oy in (0, 1, 2, 3):
                probe.append((nx, fy + oy, nz))
            for sx, sz in cardinals:
                for oy in (1, 2):
                    probe.append((nx + sx, fy + oy, nz + sz))
        fetched = self.gateway.prefetch_blocks(bb.dimension, probe, max_age=1.0)

        head_cap = (fx, fy + 2, fz)
        head_ent = fetched.get(head_cap)
        head_above = fetched.get((fx, fy + 3, fz))
        # Prefer clearing an immediate 1-block roof/burrow cap straight overhead when non-hazardous.
        if (
            _diggable_non_hazard(head_cap, head_ent)
            and head_above is not None
            and head_above.name not in (LIQUID_BLOCKS | HAZARD_BLOCKS)
        ):
            return _exec_dig(head_cap, head_ent.name, "unstuck_l3_pit_overhead_dig")

        # Otherwise clear a 1-step upward staircase toward a rotating cardinal rim.
        rot = self._l1_cycle % 4
        ordered = [cardinals[(rot + i) % 4] for i in range(4)]
        for dx, dz in ordered:
            nx, nz = fx + dx, fz + dz
            step_floor = fetched.get((nx, fy, nz))
            if step_floor is None or step_floor.name in (NON_SOLID_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS):
                continue
            sides_safe = all(
                (se := fetched.get((nx + sx, fy + oy, nz + sz))) is not None
                and se.name not in (LIQUID_BLOCKS | HAZARD_BLOCKS)
                for oy in (1, 2)
                for sx, sz in ((1, 0), (-1, 0), (0, 1), (0, -1))
            )
            if not sides_safe:
                continue
            above_stair = fetched.get((nx, fy + 3, nz))
            if above_stair is not None and above_stair.name in (LIQUID_BLOCKS | HAZARD_BLOCKS):
                continue
            for cell in ((fx, fy + 2, fz), (nx, fy + 2, nz), (nx, fy + 1, nz)):
                ent = fetched.get(cell)
                if _diggable_non_hazard(cell, ent):
                    return _exec_dig(cell, ent.name, "unstuck_l3_pit_staircase_dig")
        return None

    def _try_l3_vertical_or_canopy(self, bb: Blackboard) -> Optional[Status]:
        """L3: tall-canopy lateral-to-trunk descent OR 3D staircase pit escape."""
        canopy_res = self.try_canopy_lateral_to_trunk(bb)
        if canopy_res is not None:
            return canopy_res

        # Otherwise attempt a 3D staircase climb upward (+3/+4 Y, +4 X/Z) to escape pits/holes
        fx, fy, fz = block_coord(bb.pos)
        has_pick = any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
        underground_here = self._is_enclosed_underground(bb, fx, fy, fz)
        pit_trapped = self._is_in_enclosed_pit(bb, fx, fy, fz)
        enclosed_here = underground_here or pit_trapped
        if not enclosed_here or has_pick or (
            self._l3_no_pick_origin is not None and dist3(bb.pos, self._l3_no_pick_origin) >= 12.0
        ):
            self._l3_no_pick_digs = 0
            self._l3_no_pick_total_digs = 0
            self._l3_no_pick_highest_y = None
            self._l3_no_pick_origin = None
        elif self._l3_no_pick_highest_y is not None and fy > self._l3_no_pick_highest_y:
            self._l3_no_pick_digs = 0
            self._l3_no_pick_highest_y = fy
        dx, dz = _RELOCATE_BEARINGS[self._l1_cycle % len(_RELOCATE_BEARINGS)]
        climb_goal = (fx + int(round(dx * 4)), fy + 3, fz + int(round(dz * 4)))
        out = self.navigator.step_toward(
            (climb_goal[0] + 0.5, float(climb_goal[1]), climb_goal[2] + 0.5),
            bb.status,
            tolerance=1.5,
            inventory_counts=bb.inventory_counts,
            prefer_3d=True,
            allow_floor_opening=has_pick or pit_trapped,
            threat_positions=bb.get("active_threat_positions"),
            avoid_hard_rock_without_pick=True,
        )
        if (
            out.status not in {"PROGRESSED", "REACHED", "UNKNOWN"}
            and out.action_taken in {"none", "pathfinder_3d"}
            and enclosed_here
            and not has_pick
            and self._l3_no_pick_digs < self.L3_BAREHAND_DIGS_PER_LEVEL
            and self._l3_no_pick_total_digs < self.L3_BAREHAND_MAX_TOTAL_DIGS
        ):
            anchor = bb.get("last_surface_anchor")
            escape_goal = climb_goal
            if isinstance(anchor, (list, tuple)) and len(anchor) == 3 and dist3(bb.pos, anchor) <= 160.0:
                escape_goal = (int(anchor[0]), int(anchor[1]), int(anchor[2]))
            out = self.navigator.step_toward(
                (escape_goal[0] + 0.5, float(escape_goal[1]), escape_goal[2] + 0.5),
                bb.status,
                tolerance=1.5,
                inventory_counts=bb.inventory_counts,
                prefer_3d=True,
                allow_floor_opening=True,
                threat_positions=bb.get("active_threat_positions"),
                avoid_hard_rock_without_pick=False,
            )
            if (
                escape_goal != climb_goal
                and out.status not in {"PROGRESSED", "REACHED", "UNKNOWN"}
                and out.action_taken == "none"
            ):
                out = self.navigator.step_toward(
                    (climb_goal[0] + 0.5, float(climb_goal[1]), climb_goal[2] + 0.5),
                    bb.status,
                    tolerance=1.5,
                    inventory_counts=bb.inventory_counts,
                    prefer_3d=True,
                    allow_floor_opening=True,
                    threat_positions=bb.get("active_threat_positions"),
                    avoid_hard_rock_without_pick=False,
                )
            if out.action_taken == "dig":
                self._l3_no_pick_digs += 1
                self._l3_no_pick_total_digs += 1
                self._l3_no_pick_highest_y = (
                    fy if self._l3_no_pick_highest_y is None else max(self._l3_no_pick_highest_y, fy)
                )
                if self._l3_no_pick_origin is None:
                    self._l3_no_pick_origin = bb.pos
                bb.log_event(
                    self.name,
                    "unstuck_l3_sealed_barehand_dig",
                    f"y={fy} level_digs={self._l3_no_pick_digs} total={self._l3_no_pick_total_digs}",
                )
        if out.action_taken not in {"none", "pathfinder_3d"}:
            bb.writes_this_tick += 1
        if out.status == "UNKNOWN":
            bb.set("pending_frozen", True, writer=self.name)
            bb.last_action_outcome = "unstuck_unknown"
            return Status.RUNNING
        if out.status in {"PROGRESSED", "REACHED"}:
            bb.last_action_outcome = f"unstuck_l3_vertical:{out.action_taken}"
            return Status.RUNNING
        if enclosed_here and not bb.writes_this_tick:
            direct = self._try_direct_pit_escape_dig(bb, fx, fy, fz, has_pick)
            if direct is not None:
                return direct
        return None

    def _run_l4_sector_relocate(self, bb: Blackboard) -> Status:
        """L4: exclude stuck 16x16 sector and relocate 32-48m in a fresh non-excluded direction."""
        px, py, pz = bb.pos
        now = time.time()
        excluded: Dict[Tuple[int, int], float] = dict(bb.get("excluded_sectors") or {})
        # Prune expired exclusions
        excluded = {k: v for k, v in excluded.items() if v > now}
        cur_sector = (math.floor(px / 16.0), math.floor(pz / 16.0))
        excluded[cur_sector] = now + self.SECTOR_TTL_SECONDS
        bb.set("excluded_sectors", excluded, writer=self.name)
        self.gateway.unreachable.record_failure(bb.dimension, block_coord(bb.pos), "unstuck_sector", "l4_relocate")

        threats = bb.get("active_threat_positions") or ()
        underground = block_coord(bb.pos)[1] < 54
        relocate_dist = 12.0 if underground else self.RELOCATE_DISTANCE
        chosen_target: Optional[Tuple[float, float, float]] = None
        if underground and self._l4_consecutive_fails == 0:
            anchor = bb.get("last_surface_anchor")
            if isinstance(anchor, (list, tuple)) and len(anchor) == 3 and dist3(bb.pos, anchor) > 3.0 and dist3(bb.pos, anchor) <= 160.0:
                chosen_target = (int(anchor[0]) + 0.5, float(anchor[1]), int(anchor[2]) + 0.5)

        if chosen_target is None:
            for offset in range(len(_RELOCATE_BEARINGS)):
                idx = (self._l4_bearing_idx + offset) % len(_RELOCATE_BEARINGS)
                bx, bz = _RELOCATE_BEARINGS[idx]
                tx = px + bx * relocate_dist
                tz = pz + bz * relocate_dist
                sec = (math.floor(tx / 16.0), math.floor(tz / 16.0))
                if sec in excluded:
                    continue
                if any(math.hypot(tx - tp[0], tz - tp[2]) < 12.0 for tp in threats):
                    continue
                self._l4_bearing_idx = (idx + 1) % len(_RELOCATE_BEARINGS)
                chosen_target = (round(tx, 1), py + (3.0 if underground else 0.0), round(tz, 1))
                break

        if chosen_target is None:
            bx, bz = _RELOCATE_BEARINGS[self._l4_bearing_idx % len(_RELOCATE_BEARINGS)]
            self._l4_bearing_idx = (self._l4_bearing_idx + 1) % len(_RELOCATE_BEARINGS)
            chosen_target = (round(px + bx * relocate_dist, 1), py + (3.0 if underground else 0.0), round(pz + bz * relocate_dist, 1))

        out = self.navigator.step_toward(
            chosen_target,
            bb.status,
            tolerance=3.0,
            inventory_counts=bb.inventory_counts,
            xz_only=not underground,
            threat_positions=threats,
            nearby_entities=bb.entities,
            avoid_hard_rock_without_pick=True,
        )
        if out.action_taken not in {"none", "pathfinder_3d"}:
            bb.writes_this_tick += 1
        if out.status == "UNKNOWN":
            bb.set("pending_frozen", True, writer=self.name)
            bb.last_action_outcome = "unstuck_unknown"
            return Status.RUNNING
        bb.last_action_outcome = f"unstuck_l4_relocate:{out.status.lower()}"
        bb.log_event(self.name, "l4_relocate", f"excluded={cur_sector} target=({chosen_target[0]},{chosen_target[2]})")
        no_progress = (
            out.status == "BLOCKED"
            or out.action_taken == "move_to_fallback_3d"
            or (self._l4_last_pos is not None and dist3(bb.pos, self._l4_last_pos) < 1.5)
        )
        self._l4_last_pos = bb.pos
        if no_progress:
            self._l4_consecutive_fails += 1
        else:
            self._l4_consecutive_fails = 0
        # Reset ladder level after L4 so future stalls escalate cleanly from L1
        bb.set("unstuck_level", 0, writer=self.name)
        bb.set("unstuck_origin", None, writer=self.name)
        if self._l4_consecutive_fails >= 2:
            self._l4_consecutive_fails = 0
            self._l4_last_pos = None
            has_pick = any(bb.inventory_counts.get(p, 0) > 0 for p in PICKAXE_TIERS)
            if bb.dimension == "overworld" and block_coord(bb.pos)[1] < 54:
                self._l4_bearing_idx = (self._l4_bearing_idx + 1) % len(_RELOCATE_BEARINGS)
                if not has_pick:
                    bb.set("underground_unstuck_escape_needed", True, writer=self.name)
            bb.set("force_replan_break_cooldown", True, writer=self.name)
            if bb.active_goal_name:
                bb.set("last_failed_goal_name", bb.active_goal_name, writer=self.name)
                bb.goal_status = "NEEDS_AI"
            bb.last_failure_reason = "unstuck_l4_exhausted"
            return Status.RUNNING if bb.writes_this_tick else Status.FAILURE
        return Status.RUNNING

    def update(self, bb: Blackboard) -> Status:
        if not bb.get("unstuck_needed"):
            return Status.FAILURE

        level = max(1, min(4, int(bb.get("unstuck_level", 1) or 1)))
        bb.set("unstuck_needed", False, writer=self.name)
        bb.log_event(self.name, "unstuck_trigger", f"level=L{level}")

        if level == 1:
            return self._run_l1_control_pulse(bb)

        if level == 2:
            res = self._try_l2_soft_clear(bb)
            if res is not None:
                return res
            # Nothing soft in 3x3x3 -> escalate directly to L3 on this tick!
            level = 3
            bb.set("unstuck_level", 3, writer=self.name)

        if level == 3:
            res = self._try_l3_vertical_or_canopy(bb)
            if res is not None:
                return res
            # No vertical/canopy escape -> escalate directly to L4 on this tick!
            level = 4
            bb.set("unstuck_level", 4, writer=self.name)

        return self._run_l4_sector_relocate(bb)
