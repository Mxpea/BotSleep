"""L2 HardSafety branches: PendingUnknownGuard + Lava/Fire/Drown/Combat/Threat preemption.

Includes v22/v31/v32 battlefield rules:
- Canopy & sealed burrow ground-mob exemption: when elevated `|dy| >= 3` above a ground melee
  mob (zombie/spider) and NOT recently hurt, do NOT infinitely preempt canopy descent or crafting.
- 3-condition walled-threat exemption: exempt a threat for 15s ONLY when (1) not recently hurt,
  (2) ray_cells LOS is occluded by solid blocks, and (3) retreat failed >= 2 times with
  path_not_found/stalled AND dist > 3.5. Any hurt event clears temporary exemptions.
- Dead-end / clear-LOS fallback: when retreat fails with clear LOS or recently_hurt, melee
  strike for knockback if dist <= 3.5 with a weapon, else dig/cap emergency sealed burrow.
"""

from __future__ import annotations

from collections import deque
import math
import time
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

from v2.bt.blackboard import Blackboard
from v2.bt.kernel import Node, Status
from v2.domain import (
    AIR_BLOCKS,
    FOOD_ITEMS,
    HAZARD_BLOCKS,
    HOSTILE_MOBS,
    LEAF_BLOCKS,
    LIQUID_BLOCKS,
    LOG_BLOCKS,
    NON_SOLID_BLOCKS,
    OVERWORLD_LOG_TYPES,
    PASS_THROUGH_BLOCKS,
    RANGED_MOBS,
    SCAFFOLD_BLOCKS,
    STABLE_ROCK_BLOCKS,
    WATER_BLOCKS,
    Coord3,
    block_coord,
    dist2_xz,
    dist3,
    pick_best_item,
    select_dig_tool_for_block,
)
from v2.gateway.surface_swim import SurfaceSwimExecutor
from v2.gateway.world_proxy import VirtualWorldGateway, ray_cells
from v2.kernel.client import APIError
from v2.kernel.journal import PendingTransactionJournal

_BOW_MOBS = frozenset({"skeleton", "stray", "bogged", "pillager"})
_FAST_DIG_SOILS = frozenset({"grass_block", "dirt", "coarse_dirt", "rooted_dirt", "podzol", "mud"})
_BURROW_CAP_BLOCKS: Tuple[str, ...] = SCAFFOLD_BLOCKS + ("coarse_dirt", "rooted_dirt", "podzol", "mud")

_WEAPON_BASE_DAMAGE: Dict[str, float] = {
    "netherite_axe": 10.0,
    "diamond_axe": 9.0,
    "iron_axe": 9.0,
    "stone_axe": 9.0,
    "netherite_sword": 8.0,
    "diamond_sword": 7.0,
    "golden_axe": 7.0,
    "wooden_axe": 7.0,
    "iron_sword": 6.0,
    "stone_sword": 5.0,
    "golden_sword": 4.0,
    "wooden_sword": 4.0,
}

_MATERIAL_RANK: Dict[str, int] = {
    "netherite": 6,
    "diamond": 5,
    "iron": 4,
    "stone": 3,
    "golden": 2,
    "wooden": 1,
}


class PendingUnknownGuard(Node):
    """Highest-priority BT branch: freezes ALL writes whenever a pending unknown transaction exists."""

    def __init__(self, journal: PendingTransactionJournal) -> None:
        super().__init__("PendingUnknownGuard")
        self.journal = journal

    def update(self, bb: Blackboard) -> Status:
        if self.journal.has_pending_unknown():
            tx = self.journal.get_pending()
            bb.set("pending_frozen", True, writer=self.name)
            bb.set("pending_tx", tx, writer=self.name)
            bb.last_action_outcome = "frozen_pending_unknown"
            return Status.RUNNING
        bb.set("pending_frozen", False, writer=self.name)
        return Status.FAILURE


class HardSafetyBranch(Node):
    """Reactive survival reflexes: lava/fire escape, drowning, emergency eating, combat/shield, and terrain-aware evasion."""

    def __init__(
        self,
        gateway: VirtualWorldGateway,
        journal: PendingTransactionJournal,
        *,
        threat_radius: float = 8.0,
        threat_exit_radius: Optional[float] = None,
        threat_dwell_seconds: float = 2.5,
        low_oxygen_threshold: int = 10,
        enable_mob_relog: bool = False,
        mob_relog_cooldown_seconds: float = 45.0,
        mob_relog_pause_seconds: float = 1.5,
    ) -> None:
        super().__init__("HardSafetyBranch")
        self.gateway = gateway
        self.journal = journal
        self.threat_radius = float(threat_radius)
        self.threat_exit_radius = (
            float(threat_exit_radius)
            if threat_exit_radius is not None
            else max(self.threat_radius + 4.0, 12.0)
        )
        self.threat_dwell_seconds = max(0.0, float(threat_dwell_seconds))
        self.low_oxygen_threshold = int(low_oxygen_threshold)
        self.enable_mob_relog = bool(enable_mob_relog)
        self.mob_relog_cooldown_seconds = max(0.0, float(mob_relog_cooldown_seconds))
        self.mob_relog_pause_seconds = max(0.0, float(mob_relog_pause_seconds))
        self._mob_relog_cooldown_until: float = 0.0
        self._swimmer = SurfaceSwimExecutor(gateway.client, journal)
        self._last_dry_footing: Optional[Tuple[str, Coord3, float]] = None
        self._douse_cooldown_until: float = 0.0
        self._eat_cooldown_until: float = 0.0
        self._equip_fail_until: float = 0.0
        self._evasion_active: bool = False
        self._evasion_dwell_until: float = 0.0
        self._shield_raised: bool = False
        self._drown_last_pos: Optional[Tuple[float, float, float]] = None
        self._drown_stalls: int = 0
        self._air_pocket_attempts: Dict[Tuple[Coord3, Coord3], int] = {}
        self._last_all_near: List[Tuple[float, Dict[str, Any]]] = []
        self._last_retreat_failed: bool = False
        self._last_write_error_code: str = ""
        self._burrow_origin: Optional[Coord3] = None
        self._burrow_deep: bool = False
        self._burrow_side_after: Optional[float] = None
        self._burrow_side_target: Optional[Tuple[str, Coord3]] = None
        self._burrow_settle_stalls: int = 0
        self._burrow_cap_failures: int = 0
        self._burrow_cooldown_until: float = 0.0
        self._knockback_after: float = 0.0
        self._arrow_cover_retry_after: float = 0.0
        self._next_tree_cover_scan: float = 0.0

        # Burst-damage & hurt tracking
        self._prev_health: Optional[float] = None
        self._hp_history: Deque[Tuple[float, float]] = deque(maxlen=32)
        self._burst_until: float = 0.0

        # Walled-threat & aquatic-retreat exemption / stall tracking
        self._retreat_path_fails: Dict[int, int] = {}
        self._exempt_threats: Dict[int, float] = {}
        self._walled_positions: Dict[int, Tuple[Coord3, Coord3]] = {}
        self._pending_retreat_check: Optional[Tuple[int, Tuple[float, float, float], float]] = None
        self._land_retreat_pos_stalls: int = 0
        self._retreat_blocked_eid: Optional[int] = None
        self._swim_retreat_stalls: Dict[int, int] = {}
        self._swim_retreat_pos_stalls: int = 0
        self._swim_retreat_check: Optional[Tuple[int, Tuple[float, float, float], float]] = None
        self._recent_death_records: Deque[Tuple[float, str, Tuple[float, float, float]]] = deque(maxlen=20)
        self._seen_death_count: int = 0

    def stop(self, bb: Blackboard) -> None:
        """Pure-memory reset on preemption (zero HTTP calls)."""
        self._burrow_origin = None
        self._burrow_deep = False
        self._burrow_settle_stalls = 0
        self._burrow_cap_failures = 0
        self._last_dry_footing = None
        self._shield_raised = False
        self._pending_retreat_check = None
        self._land_retreat_pos_stalls = 0
        self._swim_retreat_check = None
        self._swim_retreat_pos_stalls = 0
        self._air_pocket_attempts.clear()
        self._knockback_after = 0.0
        self._drown_last_pos = None
        self._drown_stalls = 0
        self._last_retreat_failed = False
        self._last_all_near.clear()
        self._retreat_blocked_eid = None
        self._evasion_active = False
        self._evasion_dwell_until = 0.0
        super().stop(bb)

    @staticmethod
    def _is_recently_hurt(bb: Blackboard, hp_dropped: bool = False) -> bool:
        if hp_dropped or any(e.get("type") == "hurt" for e in bb.recent_events):
            return True
        return bb.last_hurt_at > 0.0 and (time.time() - bb.last_hurt_at) <= 6.0

    def _sync_recent_deaths(self, bb: Blackboard, now_mono: float) -> None:
        deaths = bb.death_positions
        if len(deaths) < self._seen_death_count:
            self._recent_death_records.clear()
            self._seen_death_count = 0
        while self._seen_death_count < len(deaths):
            dim, pos = deaths[self._seen_death_count]
            self._seen_death_count += 1
            if isinstance(pos, (list, tuple)) and len(pos) == 3:
                self._recent_death_records.append((now_mono, str(dim), (float(pos[0]), float(pos[1]), float(pos[2]))))
        while self._recent_death_records and (now_mono - self._recent_death_records[0][0]) > 120.0:
            self._recent_death_records.popleft()

    def _recent_nearby_deaths(
        self,
        bb: Blackboard,
        now_mono: float,
        *,
        window_s: float = 120.0,
        max_dist: float = 48.0,
    ) -> int:
        count = sum(
            1
            for ts, dim, pos in self._recent_death_records
            if (now_mono - ts) <= window_s and dim == bb.dimension and dist3(bb.pos, pos) <= max_dist
        )
        extra = bb.get("recent_death_records")
        if isinstance(extra, (list, tuple)):
            now_wall = time.time()
            extra_count = 0
            for entry in extra:
                if isinstance(entry, (list, tuple)) and len(entry) == 3:
                    ts, dim, pos = entry
                    if (
                        (now_wall - float(ts)) <= window_s
                        and str(dim) == bb.dimension
                        and isinstance(pos, (list, tuple))
                        and len(pos) == 3
                        and dist3(bb.pos, pos) <= max_dist
                    ):
                        extra_count += 1
            count = max(count, extra_count)
        return count

    def _cave_spider_behind_rock(self, bb: Blackboard, pos: Sequence[float]) -> bool:
        """Check for a thick rock barrier across both body heights in a deep mineshaft."""
        px, py, pz = bb.pos
        dx, dy, dz = pos[0] - px, pos[1] - py, pos[2] - pz
        span = math.hypot(dx, dz)
        if span < 4:
            return False
        columns = []
        for distance in range(1, min(7, math.ceil(span))):
            t = distance / span
            x, z = math.floor(px + dx * t), math.floor(pz + dz * t)
            feet = math.floor(py + dy * t + 0.35)
            head = math.floor(py + dy * t + 1.62 * (1 - t) + 0.5 * t)
            columns.append(((x, feet, z), (x, head, z)))
        blocks = self.gateway.prefetch_blocks(bb.dimension, [c for pair in columns for c in pair], max_age=4.0)
        first = None
        for foot, head in columns:
            if not all(blocks.get(c) and blocks[c].name in STABLE_ROCK_BLOCKS for c in (foot, head)):
                first = None
                continue
            if first is None:
                first = foot
            elif math.hypot(first[0] - foot[0], first[2] - foot[2]) >= 2:
                return True
        return False

    def _archer_above_rock_ceiling(self, bb: Blackboard, pos: Sequence[float]) -> bool:
        """Check the roof above the player and the shot line at two distinct rock layers."""
        px, py, pz = bb.pos
        height = pos[1] - py
        if height < 4 or math.hypot(pos[0] - px, pos[2] - pz) > 6:
            return False
        x, y, z = block_coord(bb.pos)
        cells = set()
        for layer in (y + 2, y + 3):
            t = (layer + 0.5 - (py + 1.62)) / height
            cells.add((x, layer, z))
            cells.add((math.floor(px + (pos[0] - px) * t), layer, math.floor(pz + (pos[2] - pz) * t)))
        blocks = self.gateway.prefetch_blocks(bb.dimension, cells, max_age=1.0)
        return all(blocks.get(c) and blocks[c].name in STABLE_ROCK_BLOCKS for c in cells)

    def _burning_with_land_threat(self, bb: Blackboard, recently_hurt: bool) -> bool:
        """Let normal combat or retreat take over after leaving a fire source."""
        if bb.status.get("in_lava") or not self._collect_actionable_threats(bb, self.threat_radius, recently_hurt=recently_hurt):
            return False
        x, y, z = block_coord(bb.pos)
        feet, floor = (x, y, z), (x, y - 1, z)
        blocks = self.gateway.prefetch_blocks(bb.dimension, (feet, floor), max_age=1.0)
        return bool(blocks.get(feet) and blocks[feet].name in AIR_BLOCKS
                    and blocks.get(floor) and blocks[floor].name not in NON_SOLID_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS)

    def _collect_actionable_threats(
        self,
        bb: Blackboard,
        max_radius: float,
        *,
        recently_hurt: Optional[bool] = None,
    ) -> List[Tuple[float, Dict[str, Any]]]:
        """Collect actionable hostiles within max_radius, honoring canopy/burrow/walled exemptions."""
        px, py, pz = bb.pos
        hurt = self._is_recently_hurt(bb) if recently_hurt is None else recently_hurt
        in_burrow = bool(bb.get("in_sealed_burrow", False))
        now_mono = time.monotonic()

        if hurt:
            self._exempt_threats.clear()
            self._walled_positions.clear()
        else:
            expired = [eid for eid, exp in self._exempt_threats.items() if exp <= now_mono]
            for eid in expired:
                self._exempt_threats.pop(eid, None)
                self._walled_positions.pop(eid, None)

        candidates: List[Tuple[float, Dict[str, Any]]] = []
        for ent in bb.entities:
            name = str(ent.get("name") or "")
            etype = str(ent.get("type") or "")
            if name not in HOSTILE_MOBS and etype != "hostile":
                continue
            epos = ent.get("pos")
            if not isinstance(epos, list) or len(epos) != 3:
                continue
            eid = int(ent.get("id", -1))
            if not hurt and eid in self._exempt_threats:
                previous = self._walled_positions.get(eid)
                if previous is None or previous == (block_coord(bb.pos), block_coord(epos)):
                    continue
                # An opaque wall only covers the line between the two original
                # positions. Reconsider a pursuer that has rounded or climbed it.
                self._walled_positions.pop(eid, None)
                self._exempt_threats.pop(eid, None)
            d3 = dist3((px, py, pz), epos)
            if d3 > max_radius:
                continue
            dy = py - float(epos[1])
            is_ranged = name in RANGED_MOBS

            if in_burrow and not hurt:
                continue
            if not is_ranged and dy >= 3.0 and not hurt:
                continue
            if name in _BOW_MOBS and not hurt and self._archer_above_rock_ceiling(bb, epos):
                continue
            if name == "cave_spider" and py < 0 and bb.dimension == "overworld" and not hurt and self._cave_spider_behind_rock(bb, epos):
                continue
            candidates.append((d3, ent))

        candidates.sort(key=lambda pair: pair[0])
        return candidates

    def _find_actionable_threat(
        self,
        bb: Blackboard,
        *,
        recently_hurt: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """Apply enter/exit radius hysteresis + dwell timer and publish active threat coords."""
        now = time.monotonic()
        hurt = self._is_recently_hurt(bb) if recently_hurt is None else recently_hurt
        projectile_hit = hurt and bb.last_hurt_source.rsplit(":", 1)[-1] in {"arrow", "trident", "mob_projectile"}
        repulsion_scan_r = max(self.threat_exit_radius + 4.0, 32.0 if projectile_hit else 16.0)
        all_near = self._collect_actionable_threats(bb, repulsion_scan_r, recently_hurt=recently_hurt)
        self._last_all_near = all_near
        bb.set(
            "active_threat_positions",
            [tuple(float(v) for v in ent["pos"]) for _, ent in all_near],
            writer=self.name,
        )

        if not all_near:
            self._evasion_active = False
            bb.set("threat_hysteresis_active", False, writer=self.name)
            return None

        closest_dist, closest_ent = all_near[0]
        if closest_dist > self.threat_radius:
            vulnerable = bb.health <= 8 and not self._has_shield(bb) and not self._has_melee_weapon(bb.inventory_counts)
            urgent = next((
                ent for distance, ent in all_near
                if (projectile_hit and ent.get("name") in RANGED_MOBS)
                or (ent.get("name") == "creeper" and distance <= self.threat_exit_radius)
                or (vulnerable and ent.get("name") in {"zombie", "husk", "zombie_villager"}
                    and distance <= self.threat_exit_radius and abs(ent["pos"][1] - bb.pos[1]) <= 2
                    and not self._is_los_occluded(bb, ent["pos"]))
            ), None)
            if urgent is not None:
                self._evasion_active = True
                self._evasion_dwell_until = now + self.threat_dwell_seconds
                bb.set("threat_hysteresis_active", True, writer=self.name)
                return urgent
        if not self._evasion_active:
            if closest_dist <= self.threat_radius:
                self._evasion_active = True
                self._evasion_dwell_until = now + self.threat_dwell_seconds
                bb.set("threat_hysteresis_active", True, writer=self.name)
                return closest_ent
            bb.set("threat_hysteresis_active", False, writer=self.name)
            return None

        if closest_dist <= self.threat_exit_radius or now < self._evasion_dwell_until:
            if closest_dist <= self.threat_radius:
                self._evasion_dwell_until = now + self.threat_dwell_seconds
            bb.set("threat_hysteresis_active", True, writer=self.name)
            return closest_ent

        self._evasion_active = False
        bb.set("threat_hysteresis_active", False, writer=self.name)
        return None

    @staticmethod
    def _has_shield(bb: Blackboard) -> bool:
        if bb.inventory_counts.get("shield", 0) > 0:
            return True
        off = bb.inventory.get("offhand")
        return isinstance(off, dict) and off.get("name") == "shield"

    @classmethod
    def _is_unarmored_unshielded(cls, bb: Blackboard) -> bool:
        if cls._has_shield(bb):
            return False
        armor = bb.inventory.get("armor") if isinstance(bb.inventory, dict) else None
        if isinstance(armor, list) and any(isinstance(a, dict) and a.get("name") for a in armor):
            return False
        return True

    def _dig_terrain(self, bb: Blackboard, cell: Coord3, *, collect: bool) -> Tuple[Status, Optional[Dict[str, Any]], bool]:
        block = self.gateway.get_block(bb.dimension, cell, allow_fetch=True)
        tool = select_dig_tool_for_block(block.name if block else None, bb.inventory_counts)
        options = {"tool": tool} if tool else {}
        payload = {"pos": list(cell), "collect": collect, **options}
        return self._write_action(bb, "dig", payload,
                                  lambda: self.gateway.client.dig(list(cell), collect=collect, **options))

    def _write_action(
        self,
        bb: Blackboard,
        endpoint: str,
        payload: Dict[str, Any],
        fn: Any,
    ) -> Tuple[Status, Optional[Dict[str, Any]], bool]:
        self._last_write_error_code = ""
        tx_id = self.journal.begin_write(endpoint, payload, dimension=bb.dimension, pos=bb.pos)
        bb.writes_this_tick += 1
        try:
            env = fn()
        except APIError as err:
            self._last_write_error_code = err.code
            if err.details.get("action_state") == "unknown":
                self.journal.resolve_write(tx_id, "unknown", details={"code": err.code, "message": err.message})
                self.gateway.invalidate_unknown_radius(bb.dimension, block_coord(bb.pos))
                bb.set("pending_frozen", True, writer=self.name)
                bb.last_action_outcome = "safety_unknown"
                return Status.RUNNING, None, False
            self.journal.resolve_write(tx_id, "failed_known", details={"code": err.code})
            bb.last_action_outcome = f"safety_failed:{err.code}"
            return Status.RUNNING, None, False
        self.journal.resolve_write(tx_id, "confirmed")
        res = env.get("result") if isinstance(env, dict) else None
        return Status.RUNNING, (res if isinstance(res, dict) else {}), True

    @staticmethod
    def _best_melee_weapon(counts: Dict[str, int]) -> Optional[str]:
        """Rank inventory _sword/_axe by real MC damage, breaking ties by material tier."""
        best_score: Optional[Tuple[float, int, int]] = None
        best_name: Optional[str] = None
        for name, cnt in counts.items():
            if cnt <= 0 or not name.endswith(("_sword", "_axe")):
                continue
            mat = name.rsplit("_", 1)[0]
            mat_rank = _MATERIAL_RANK.get(mat, 0)
            dmg = _WEAPON_BASE_DAMAGE.get(name, 4.0 + mat_rank)
            score = (dmg, mat_rank, 1 if name.endswith("_sword") else 0)
            if best_score is None or score > best_score:
                best_score = score
                best_name = name
        return best_name

    @classmethod
    def _has_melee_weapon(cls, counts: Dict[str, int]) -> bool:
        return cls._best_melee_weapon(counts) is not None

    @staticmethod
    def _held_item_name(bb: Blackboard) -> Optional[str]:
        for source in (bb.status.get("held"), bb.inventory.get("held")):
            if isinstance(source, dict) and isinstance(source.get("name"), str):
                return source["name"]
        return None

    def _strike_with_best_weapon(
        self,
        bb: Blackboard,
        threat: Dict[str, Any],
        tname: str,
        *,
        max_hits: int = 2,
    ) -> Status:
        """Equip highest-damage sword/axe if not held, otherwise execute knockback attack."""
        best = self._best_melee_weapon(bb.inventory_counts)
        now = time.monotonic()
        if best is not None and self._held_item_name(bb) != best and now >= self._equip_fail_until:
            bb.last_action_outcome = f"safety_equip:{best}"
            status_ret, _, ok = self._write_action(
                bb,
                "equip",
                {"item": best, "slot": "hand"},
                lambda _b=best: self.gateway.client.equip(_b, slot="hand"),
            )
            if not ok:
                self._equip_fail_until = now + 4.0
            return status_ret

        eid = int(threat["id"])
        bb.last_action_outcome = f"safety_strike:{tname}"
        status_ret, _, _ = self._write_action(
            bb,
            "attack",
            {"entity_id": eid},
            lambda _id=eid, _mh=int(max_hits): self.gateway.client.attack(_id, timeout_ms=2500, max_hits=_mh),
        )
        return status_ret

    def _is_los_occluded(self, bb: Blackboard, epos: Sequence[float], *, prefetch: bool = True) -> bool:
        return self.gateway.entity_sight_blocked(bb.dimension, bb.pos, epos, prefetch=prefetch)

    @staticmethod
    def _pick_emergency_food(bb: Blackboard, recent_burst_damage: bool) -> Optional[str]:
        """Select safe emergency food: normal food only when food < 18, or golden apple anytime."""
        counts = bb.inventory_counts
        has_egap = counts.get("enchanted_golden_apple", 0) > 0
        has_gapple = counts.get("golden_apple", 0) > 0 or has_egap
        gapple_name = "enchanted_golden_apple" if has_egap else "golden_apple"

        normal_avail = [
            (0 if name == "rotten_flesh" else 1, val, name)
            for name, val in FOOD_ITEMS.items()
            if name != "golden_apple" and counts.get(name, 0) > 0
        ]
        normal_avail.sort(reverse=True)
        best_normal = normal_avail[0][2] if normal_avail else None

        if not (bb.food < 18 and best_normal is not None):
            return gapple_name if has_gapple else None
        if has_gapple and (bb.health <= 6.0 or recent_burst_damage):
            return gapple_name
        return best_normal

    def _is_safe_eating_window(self, bb: Blackboard, closest_dist: float) -> bool:
        if bool(bb.get("in_sealed_burrow", False)) or closest_dist >= 5.5:
            return True
        return all(
            self._is_los_occluded(bb, ent["pos"], prefetch=True)
            for d_ent, ent in self._last_all_near
            if d_ent < 5.5
        )

    def _try_mob_relog_escape(
        self,
        bb: Blackboard,
        threat: Dict[str, Any],
        tname: str,
        d: float,
        now_mono: float,
        occluded: bool,
        recently_hurt: bool,
    ) -> Optional[Status]:
        """Disconnect briefly and reconnect to despawn/reset dangerous hostile mobs."""
        if (
            not self.enable_mob_relog
            or now_mono < self._mob_relog_cooldown_until
            or bool(bb.get("in_sealed_burrow", False))
            or (occluded and not recently_hurt)
            or d > 8.0
        ):
            return None
        pack_near = sum(1 for td, _ in self._last_all_near if td <= 8.0) >= 2
        weaponless = not self._has_melee_weapon(bb.inventory_counts)
        in_danger = (
            bb.health <= 8.0
            or (tname == "creeper" and d <= 5.5 and bb.health <= 14.0)
            or (bb.health <= 12.0 and pack_near)
            or (weaponless and d <= 6.0 and bb.health <= 14.0)
        )
        if not in_danger:
            return None

        self._mob_relog_cooldown_until = now_mono + self.mob_relog_cooldown_seconds
        self._shield_raised = False
        self._evasion_active = False
        self._retreat_path_fails.clear()
        self._retreat_blocked_eid = None
        bb.set("threat_hysteresis_active", False, writer=self.name)

        try:
            self.gateway.client.disconnect()
        except APIError:
            pass
        if self.mob_relog_pause_seconds > 0:
            time.sleep(self.mob_relog_pause_seconds)
        try:
            self.gateway.client.connect()
        except APIError as err:
            if err.code in {"not_connected", "invalid_token", "no_session"}:
                self.gateway.client.login(max_wait_seconds=15.0)
            else:
                raise
        if self.mob_relog_pause_seconds > 0:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                try:
                    self.gateway.client.get_status()
                    break
                except APIError as err:
                    if err.code in {"not_ready", "not_connected"}:
                        time.sleep(0.5)
                        continue
                    break

        bb.last_action_outcome = f"safety_mob_relog:{tname}"
        bb.log_event(self.name, "mob_relog_escape", f"mob={tname} d={d:.1f} hp={bb.health:.1f}")
        return Status.RUNNING

    def _try_exempt_walled_threat(
        self,
        bb: Blackboard,
        threat: Dict[str, Any],
        d: float,
        recently_hurt: bool,
        occluded: bool,
    ) -> bool:
        """Exempt wall-occluded threat for 45s when unhurt + occluded + (>=1 fail at d>3.5 or >=3 fails close)."""
        if recently_hurt or not occluded:
            return False
        eid = int(threat.get("id", -1))
        fails = self._retreat_path_fails.get(eid, 0)
        if eid < 0 or fails < (1 if d > 3.5 else 3):
            return False
        self._exempt_threats[eid] = time.monotonic() + 45.0
        self._walled_positions[eid] = (block_coord(bb.pos), block_coord(threat["pos"]))
        self._retreat_path_fails.pop(eid, None)
        if self._retreat_blocked_eid == eid:
            self._retreat_blocked_eid = None
        self._land_retreat_pos_stalls = 0
        self._evasion_active = False
        self._last_retreat_failed = False
        bb.set("threat_hysteresis_active", False, writer=self.name)
        return True

    def _break_stuck_land_retreat(
        self,
        bb: Blackboard,
        threat: Dict[str, Any],
        tname: str,
        eid: int,
        d: float,
        *,
        is_night: bool,
        has_weapon: bool,
        occluded: bool,
        recently_hurt: bool,
        now_mono: float,
        st: Dict[str, Any],
        yield_outcome: str,
    ) -> Status:
        """Break a stuck land retreat via armed strike, night burrow, barehand knockback, or exemption yield."""
        self._land_retreat_pos_stalls = 0
        if eid >= 0:
            self._retreat_path_fails[eid] = 0
        if has_weapon and tname != "creeper" and (not occluded or recently_hurt) and d <= 3.5:
            return self._strike_with_best_weapon(bb, threat, tname, max_hits=2)
        if is_night and not has_weapon and block_coord(bb.pos)[1] >= 58:
            burrow_res = self._step_emergency_burrow(bb)
            if burrow_res is not None:
                return burrow_res
        if (
            not has_weapon
            and tname != "creeper"
            and (not occluded or recently_hurt)
            and d <= 2.5
            and (not is_night or block_coord(bb.pos)[1] < 58 or now_mono >= self._knockback_after)
        ):
            self._knockback_after = now_mono + 3.0
            return self._strike_with_best_weapon(bb, threat, tname, max_hits=1)
        if eid >= 0:
            self._exempt_threats[eid] = now_mono + (8.0 if recently_hurt else 25.0)
        self._evasion_active = False
        bb.set("threat_hysteresis_active", False, writer=self.name)
        if self._shield_raised or bool(st.get("blocking", False)):
            return self._lower_shield(bb)
        bb.last_action_outcome = yield_outcome
        return Status.FAILURE

    _BURROW_PROTECTED = frozenset({
        "bedrock", "obsidian", "crafting_table", "furnace", "chest", "blast_furnace", "smoker", "nether_portal",
    })

    def _raise_shield(self, bb: Blackboard, threat_name: str) -> Status:
        bb.last_action_outcome = f"safety_shield_raise:{threat_name}"
        status, _, ok = self._write_action(
            bb, "posture", {"sneak": False, "shield": True, "jump": False},
            lambda: self.gateway.client.posture(sneak=False, shield=True, jump=False),
        )
        if ok:
            self._shield_raised = True
        return status

    def _lower_shield(self, bb: Blackboard) -> Status:
        self._shield_raised = False
        bb.last_action_outcome = "safety_shield_lower"
        status_ret, _, _ = self._write_action(
            bb, "posture", {"sneak": False, "shield": False, "jump": False},
            lambda: self.gateway.client.posture(sneak=False, shield=False, jump=False),
        )
        return status_ret

    def _is_dry_ground_cell(self, dimension: str, cell: Coord3, *, allow_fetch: bool = True) -> bool:
        cx, cy, cz = cell
        floor = self.gateway.get_block(dimension, (cx, cy - 1, cz), allow_fetch=allow_fetch)
        feet = self.gateway.get_block(dimension, (cx, cy, cz), allow_fetch=allow_fetch)
        head = self.gateway.get_block(dimension, (cx, cy + 1, cz), allow_fetch=allow_fetch)
        if floor is None or floor.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS):
            return False
        dry_space = PASS_THROUGH_BLOCKS - HAZARD_BLOCKS - {"kelp", "kelp_plant", "seagrass", "tall_seagrass", "bubble_column", "nether_portal"}
        for ent in (feet, head):
            if ent is None or ent.name not in dry_space or str(ent.properties.get("waterlogged")).lower() == "true":
                return False
        return True

    def _find_dry_stand_cell(
        self,
        dimension: str,
        bx: int,
        fy: int,
        bz: int,
        *,
        allow_fetch: bool = True,
        dys: Sequence[int] = (0, 1, -1),
    ) -> Optional[Coord3]:
        for dy in dys:
            cand = (bx, fy + dy, bz)
            if self._is_dry_ground_cell(dimension, cand, allow_fetch=allow_fetch):
                return cand
        return None

    def _nearby_uphill_escape(self, bb: Blackboard) -> Optional[Tuple[float, float, float]]:
        """Find two walkable steps leading up and away from close pursuers."""
        x, y, z = block_coord(bb.pos)
        dangers = [ent["pos"] for _, ent in self._last_all_near]
        clearance = self._last_all_near[0][0]
        solid_exclusions = NON_SOLID_BLOCKS | HAZARD_BLOCKS
        routes = []
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            first = (x + dx, y, z + dz)
            floor = self.gateway.peek_block(bb.dimension, first)
            if floor is None or floor.name in solid_exclusions:
                continue
            second = (x + 2 * dx, y + 1, z + 2 * dz)
            center = (second[0] + 0.5, y + 2, second[2] + 0.5)
            gain = min(dist3(center, pos) for pos in dangers) - clearance
            if gain > 0.75:
                routes.append((gain, first, second))
        free_space = PASS_THROUGH_BLOCKS - HAZARD_BLOCKS
        for _, (ax, _, az), (bx, _, bz) in sorted(routes, reverse=True):
            cells = [(x, y + 2, z)] + [(ax, y + h, az) for h in range(4)] + [(bx, y + h, bz) for h in range(4)]
            blocks = self.gateway.prefetch_blocks(bb.dimension, cells, max_age=2.0)
            if any(blocks.get(c) is None for c in cells):
                continue
            if (blocks[(ax, y, az)].name in solid_exclusions or blocks[(x, y + 2, z)].name not in free_space
                    or any(blocks[(ax, y + h, az)].name not in free_space for h in (1, 2))):
                continue
            dest_y = y + 1 if blocks[(bx, y + 1, bz)].name in free_space else y + 2
            if (blocks[(bx, dest_y - 1, bz)].name in solid_exclusions
                    or any(blocks[(bx, dest_y + h, bz)].name not in free_space for h in (0, 1))
                    or (dest_y == y + 2 and blocks[(ax, y + 3, az)].name not in free_space)):
                continue
            if not self._retreat_blocked(bb, (bx, dest_y, bz)):
                return bx + 0.5, float(dest_y), bz + 0.5
        return None

    def _retreat_blocked(self, bb: Blackboard, destination: Coord3) -> bool:
        cache = self.gateway.unreachable
        return (cache.is_edge_blocked(bb.dimension, block_coord(bb.pos), destination)
                or cache.is_blocked(bb.dimension, destination, "move_to")
                or cache.is_blocked(bb.dimension, destination, "safety_retreat"))

    def _short_ledge_retreat(
        self, bb: Blackboard, dangers: Sequence[Tuple[float, float, float]], *, allow_descent: bool = False,
    ) -> Optional[Tuple[float, float, float]]:
        """Find two connected dry steps away from danger, with at most one block of descent."""
        x, y, z = block_coord(bb.pos)
        start_clearance = min(dist3(bb.pos, pos) for pos in dangers)
        lanes = []
        for dx, dz in ((0, -1), (0, 1), (1, 0), (-1, 0)):
            midpoint = (x + dx + .5, float(y), z + dz + .5)
            dest = (x + 2 * dx + .5, float(y), z + 2 * dz + .5)
            clearance = min(dist3(dest, pos) for pos in dangers)
            if clearance >= start_clearance + 1 and min(dist3(midpoint, pos) for pos in dangers) > start_clearance:
                lanes.append((clearance, dx, dz))
        heights = (-2, -1, 0, 1) if allow_descent else (-1, 0, 1)
        self.gateway.prefetch_blocks(bb.dimension, [
            (x + step * dx, y + dy, z + step * dz)
            for _, dx, dz in lanes for step in (1, 2) for dy in heights
        ])
        for _, dx, dz in sorted(lanes, reverse=True):
            previous_y = y
            clearance = start_clearance
            for step in (1, 2):
                sx, sz = x + step * dx, z + step * dz
                offsets = (0, -1) if allow_descent and previous_y == y else (previous_y - y,)
                stand = self._find_dry_stand_cell(bb.dimension, sx, y, sz, allow_fetch=False, dys=offsets)
                if stand is None or self._retreat_blocked(bb, stand):
                    break
                if stand[1] < previous_y:
                    upper = self.gateway.peek_block(bb.dimension, (sx, previous_y + 1, sz))
                    if upper is None or upper.name not in AIR_BLOCKS:
                        break
                dest = (sx + .5, float(stand[1]), sz + .5)
                next_clearance = min(dist3(dest, pos) for pos in dangers)
                if next_clearance <= clearance:
                    break
                previous_y, clearance = stand[1], next_clearance
            else:
                if clearance >= start_clearance + 1:
                    return dest
        return None

    def _mine_stair_escape(self, bb: Blackboard) -> Optional[Tuple[float, float, float]]:
        """Verify a short escape along connected treads previously walked by the miner."""
        fx, fy, fz = block_coord(bb.pos)
        trail = bb.get("mine_trail_state") or {}
        floors = {tuple(c) for c in trail.get(bb.dimension, {}).get("protected_treads", [])
                  if isinstance(c, (list, tuple)) and len(c) == 3}
        current = (fx, fy - 1, fz)
        if current not in floors:
            return None
        dangers = [mob["pos"] for _, mob in self._last_all_near]
        def clearance(tread):
            x, y, z = tread
            return min(dist3((x + 0.5, y + 1, z + 0.5), pos) for pos in dangers)

        path = [current]
        for _ in range(4):
            x, y, z = path[-1]
            options = [(x+dx, y+dy, z+dz) for dx, dz in ((0, 1), (0, -1), (1, 0), (-1, 0))
                       for dy in (0, 1) if (x+dx, y+dy, z+dz) in floors]
            nxt = max(options, key=clearance, default=None)
            if nxt is None or clearance(nxt) <= clearance(path[-1]):
                break
            path.append(nxt)
        while len(path) >= 3:
            x, y, z = path[-1]
            if not self._retreat_blocked(bb, (x, y + 1, z)):
                break
            path.pop()
        if len(path) < 3 or clearance(path[-1]) - clearance(current) < 1.5:
            return None
        free = {(x, y+h, z) for x, y, z in path for h in (1, 2)}
        free.update((x, y+3, z) for (x, y, z), nxt in zip(path, path[1:]) if nxt[1] > y)
        blocks = self.gateway.prefetch_blocks(bb.dimension, list(free.union(path)), max_age=1.0)
        if any(not blocks.get(c) or blocks[c].name not in PASS_THROUGH_BLOCKS or blocks[c].name in HAZARD_BLOCKS for c in free):
            return None
        if any(not blocks.get(c) or blocks[c].name in NON_SOLID_BLOCKS | HAZARD_BLOCKS for c in path):
            return None
        x, y, z = path[-1]
        return x + 0.5, float(y + 1), z + 0.5

    def _under_rock(self, bb: Blackboard) -> bool:
        if bb.dimension != "overworld" or bb.status.get("in_water") or bb.status.get("submerged"):
            return False
        x, y, z = block_coord(bb.pos)
        if y < 0:
            return True
        column = [(x, y + dy, z) for dy in range(8)]
        for cell in column:
            name = self.gateway.section_block_name(bb.dimension, cell)
            if name is None:
                blocks = self.gateway.prefetch_blocks(bb.dimension, column, max_age=2.0)
                return any(ent and (ent.name == "cave_air" or ent.name in STABLE_ROCK_BLOCKS)
                           for ent in blocks.values())
            if name == "cave_air" or name in STABLE_ROCK_BLOCKS:
                return True
        return False

    def _tunnel_retreat_target(self, bb: Blackboard, threat: Dict[str, Any]) -> Optional[Tuple[float, float, float, bool]]:
        """Follow at most two verified, collinear cells away from the nearest threat."""
        x, y, z = block_coord(bb.pos)
        threats = [mob["pos"] for _, mob in self._last_all_near] or [threat["pos"]]

        def clearance(pos: Sequence[float]) -> float:
            return min(dist3(pos, enemy) for enemy in threats)

        headings = ((1, 0), (-1, 0), (0, 1), (0, -1))
        # Evaluate the direction from cell centres. A bot pressed against a wall
        # may have to recenter slightly to take the first perpendicular step.
        current_distance = clearance(bb.pos)
        cell_distance = clearance((x + 0.5, y, z + 0.5))
        lanes = [(x, y, z, dx, dz, cell_distance) for dx, dz in headings]
        best = None
        for _ in range(2):
            candidates = []
            probe = set()
            for px, py, pz, dx, dz, previous_distance in lanes:
                nx, nz = px + dx, pz + dz
                probe.add((px, py + 2, pz))
                for ny in (py, py + 1, py - 1):
                    target = (nx + 0.5, float(ny), nz + 0.5)
                    distance = clearance(target)
                    if distance <= previous_distance or self._retreat_blocked(bb, (nx, ny, nz)):
                        continue
                    walls = [(nx + sign * dz, ny + h, nz - sign * dx) for sign in (-1, 1) for h in (0, 1)]
                    headroom = (px, py + 2, pz) if ny > py else (nx, py + 1, nz)
                    probe.update(walls)
                    probe.update((wx, ny + 2, wz) for wx, _, wz in walls)
                    probe.add(headroom)
                    probe.update((nx, ny + h, nz) for h in range(-1, 5))
                    candidates.append((nx, ny, nz, dx, dz, target, distance, walls, headroom, ny > py))
            if not candidates:
                break
            blocks = self.gateway.prefetch_blocks(bb.dimension, list(probe), max_age=1.0)

            def solid(cell: Coord3) -> bool:
                ent = blocks.get(cell)
                return bool(ent and ent.name not in NON_SOLID_BLOCKS | HAZARD_BLOCKS
                            and str(ent.properties.get("waterlogged")).lower() != "true")

            lanes = []
            for nx, ny, nz, dx, dz, target, distance, walls, headroom, climbing in candidates:
                free = ((nx, ny, nz), (nx, ny + 1, nz), headroom)
                if any(not (ent := blocks.get(c)) or ent.name not in AIR_BLOCKS | {"torch", "wall_torch", "glow_lichen"}
                       or str(ent.properties.get("waterlogged")).lower() == "true" for c in free):
                    continue
                if not solid((nx, ny - 1, nz)) or not all(solid(c) for c in walls):
                    continue
                for h in (2, 3, 4):
                    roof = (nx, ny + h, nz)
                    # A narrow uphill cut may open to the sky at the top of the stairs.
                    open_stair = (h == 4 and climbing and blocks.get(roof) and blocks[roof].name in AIR_BLOCKS
                                  and all(solid((wx, ny + 2, wz)) for wx, _, wz in walls))
                    if solid(roof) or open_stair:
                        lanes.append((nx, ny, nz, dx, dz, distance))
                        if distance > current_distance and (best is None or distance > best[0]):
                            best = (distance, target)
                        break
                    if not blocks.get(roof) or blocks[roof].name not in AIR_BLOCKS:
                        break
        return (*best[1], True) if best else None

    def _crosses_cave_mouth(self, bb: Blackboard, target: Tuple[float, float, float]) -> bool:
        """Reject a surface escape that enters a natural cave or a wide rock-roofed chamber."""
        if bb.dimension != "overworld" or bb.status.get("in_water") or bb.status.get("submerged"):
            return False
        dx, dz = target[0] - bb.pos[0], target[2] - bb.pos[2]
        side_x, side_z = (0, 1) if abs(dx) >= abs(dz) else (1, 0)
        for x, y, z in ray_cells(bb.pos, target)[1:]:
            def name(h: int, side: int = 0) -> Optional[str]:
                return self.gateway.section_block_name(bb.dimension, (x + side * side_x, y + h, z + side * side_z))

            body = name(1)
            if body is None:
                block = self.gateway.get_block(bb.dimension, (x, y + 1, z))
                if block is None or block.name == "cave_air":
                    return True
                continue
            if body == "cave_air":
                return True
            if body not in AIR_BLOCKS or not any(
                name(1, side) in AIR_BLOCKS and name(1, 2 * side) in AIR_BLOCKS for side in (-1, 1)
            ):
                continue
            for h in range(2, 17):
                roof = name(h)
                if roof not in AIR_BLOCKS:
                    if h >= 4 and roof in STABLE_ROCK_BLOCKS:
                        return True
                    break
        return False

    def _select_terrain_retreat_target(
        self,
        bb: Blackboard,
        threat: Dict[str, Any],
        d: float,
        *,
        urgent_melee: bool = False,
    ) -> Optional[Tuple[float, Optional[float], float, bool]]:
        """Compute multi-threat repulsion points and select dry retreat using bounded single-batch probes."""
        px, py, pz = bb.pos
        fy = math.floor(py)
        start_cell = block_coord((px, py, pz))
        all_threat_pos: List[Tuple[float, float, float]] = [
            tuple(float(v) for v in ent["pos"]) for _, ent in self._last_all_near
        ]
        if not all_threat_pos:
            ep = threat["pos"]
            all_threat_pos = [(float(ep[0]), float(ep[1]), float(ep[2]))]

        vx, vz = 0.0, 0.0
        for tx, _, tz in all_threat_pos:
            dx, dz = px - tx, pz - tz
            dist_xz = math.hypot(dx, dz)
            if dist_xz < 1e-4:
                continue
            w = 1.0 / max(1.0, dist_xz * dist_xz)
            vx += (dx / dist_xz) * w
            vz += (dz / dist_xz) * w
        norm = math.hypot(vx, vz)
        if norm < 1e-6:
            ep = threat["pos"]
            vx, vz = px - float(ep[0]), pz - float(ep[2])
            norm = math.hypot(vx, vz)
        ux, uz = (vx / norm, vz / norm) if norm >= 1e-6 else (1.0, 0.0)

        retreat_step = min(max(5.5, self.threat_exit_radius - d + 2.0), 8.5)
        angles = (0.0, 45.0, -45.0, 90.0, -90.0, 135.0, -135.0)

        def _probe_pass(dist_cand: float, y_offsets: Sequence[int], stand_dys: Sequence[int], headings: Sequence[float] = angles) -> Optional[Tuple[float, Optional[float], float]]:
            probe_coords: List[Coord3] = []
            raw_candidates: List[Tuple[int, int, Tuple[Tuple[int, int], ...], float]] = []
            seen_xz: set[Tuple[int, int]] = set()
            for deg in headings:
                rad = math.radians(deg)
                ca, sa = math.cos(rad), math.sin(rad)
                dx = ux * ca - uz * sa
                dz = ux * sa + uz * ca
                bx = math.floor(px + dx * dist_cand)
                bz = math.floor(pz + dz * dist_cand)
                if (bx, bz) in seen_xz or (bx, bz) == (start_cell[0], start_cell[2]):
                    continue
                seen_xz.add((bx, bz))
                samples: List[Tuple[int, int]] = []
                for frac in (0.35, 0.5, 0.7):
                    sx = math.floor(px + dx * (dist_cand * frac))
                    sz = math.floor(pz + dz * (dist_cand * frac))
                    if (sx, sz) != (start_cell[0], start_cell[2]) and (sx, sz) != (bx, bz) and (sx, sz) not in samples:
                        samples.append((sx, sz))
                        probe_coords.append((sx, fy - 2, sz))
                        probe_coords.append((sx, fy - 1, sz))
                        probe_coords.append((sx, fy, sz))
                        probe_coords.append((sx, fy + 1, sz))
                raw_candidates.append((bx, bz, tuple(samples), abs(deg)))
                for oy in y_offsets:
                    probe_coords.append((bx, fy + oy, bz))
            if probe_coords:
                self.gateway.prefetch_blocks(bb.dimension, probe_coords)

            dry_goals: List[Tuple[float, float, Coord3]] = []
            for bx, bz, samples, abs_deg in raw_candidates:
                blocked_mid = False
                for sx, sz in samples:
                    s_floor2 = self.gateway.get_block(bb.dimension, (sx, fy - 2, sz), allow_fetch=False)
                    s_floor = self.gateway.get_block(bb.dimension, (sx, fy - 1, sz), allow_fetch=False)
                    s_feet = self.gateway.get_block(bb.dimension, (sx, fy, sz), allow_fetch=False)
                    s_head = self.gateway.get_block(bb.dimension, (sx, fy + 1, sz), allow_fetch=False)
                    if s_floor is None or s_feet is None or s_head is None:
                        blocked_mid = True
                        break
                    if bb.dimension == "overworld" and "cave_air" in (s_feet.name, s_head.name):
                        blocked_mid = True
                        break
                    if s_floor.name in (LIQUID_BLOCKS | HAZARD_BLOCKS):
                        blocked_mid = True
                        break
                    if (
                        s_floor.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS)
                        and (s_floor2 is None or s_floor2.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS))
                    ):
                        blocked_mid = True
                        break
                    if s_feet.name not in PASS_THROUGH_BLOCKS or s_feet.name in HAZARD_BLOCKS:
                        blocked_mid = True
                        break
                    if s_head.name not in PASS_THROUGH_BLOCKS or s_head.name in HAZARD_BLOCKS:
                        blocked_mid = True
                        break
                if blocked_mid:
                    continue
                stand = self._find_dry_stand_cell(bb.dimension, bx, fy, bz, allow_fetch=False, dys=stand_dys)
                if stand is None or self._retreat_blocked(bb, stand):
                    continue
                at_goal = self.gateway.peek_block(bb.dimension, stand)
                if bb.dimension == "overworld" and at_goal and at_goal.name == "cave_air":
                    continue
                min_t_dist = min(
                    math.dist((stand[0] + 0.5, float(stand[1]), stand[2] + 0.5), tp)
                    for tp in all_threat_pos
                )
                score = min_t_dist - (abs_deg / 180.0) * 1.5
                dry_goals.append((score, abs_deg, stand))

            if not dry_goals:
                return None
            dry_goals.sort(key=lambda item: (-item[0], item[1]))
            for _, _, (gx, gy, gz) in dry_goals:
                target = (gx + 0.5, float(gy), gz + 0.5)
                if not self._crosses_cave_mouth(bb, target):
                    return target[0], target[1] if gy != fy else None, target[2]
            return None

        # Under immediate attack a single verified escape lane is enough to start moving.
        creeper = threat.get("name") == "creeper"
        unarmed_hit = fy >= 58 and self._is_recently_hurt(bb) and not self._has_melee_weapon(bb.inventory_counts)
        if creeper or urgent_melee or unarmed_hit:
            direct = _probe_pass(retreat_step, (-2, -1, 0, 1, 2), (0, 1, -1), (0.0,))
            if direct is not None:
                return direct[0], direct[1], direct[2], True
            nearby_melee = unarmed_hit and not creeper and d <= 4 and threat.get("name") not in RANGED_MOBS
            if (creeper and fy >= 58 and d <= 8) or nearby_melee:
                ledge = self._short_ledge_retreat(bb, all_threat_pos, allow_descent=nearby_melee)
                if ledge is not None and not self._crosses_cave_mouth(bb, ledge):
                    return ledge[0], ledge[1], ledge[2], True
            if creeper or urgent_melee:
                short = _probe_pass(3.0, (-2, -1, 0, 1, 2), (0, 1, -1), (0.0, 45.0, -45.0))
                if short is not None:
                    return short[0], short[1], short[2], True
        best = _probe_pass(retreat_step, (-1, 0, 1), (0,))
        if best is None:
            best = _probe_pass(4.5, (-2, -1, 0, 1, 2), (0, 1, -1))
        if best is not None:
            return best[0], best[1], best[2], True

        for step_dist in (2.5, 2.0):
            best = _probe_pass(step_dist, (-2, -1, 0, 1, 2), (0, 1, -1), angles)
            if best is not None:
                return best[0], best[1], best[2], True

        return None

    def _nearby_rock_cover(self, bb: Blackboard, shooter: Dict[str, Any]) -> Optional[Tuple[float, float, float]]:
        """Use observed terrain within two steps when a close archer has a clear shot."""
        if (not bb.status.get("on_ground", True) or bb.status.get("in_water")
                or self._is_los_occluded(bb, shooter["pos"], prefetch=False)):
            return None
        x, y, z = block_coord(bb.pos)
        offsets = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1),
                   (2, 0), (-2, 0), (0, 2), (0, -2))
        for dx, dz in offsets:
            for dy in (0, -1, 1):
                cell = (x + dx, y + dy, z + dz)
                if not self._is_dry_ground_cell(bb.dimension, cell, allow_fetch=False):
                    continue
                dest = (cell[0] + 0.5, float(cell[1]), cell[2] + 0.5)
                if any(dist3(dest, mob["pos"]) < (5 if mob.get("name") == "creeper" else 2.5)
                       for _, mob in self._last_all_near):
                    continue
                if (not self._retreat_blocked(bb, cell)
                        and not self.gateway.unreachable.is_blocked(bb.dimension, cell, "arrow_cover")
                        and self.gateway.entity_sight_blocked(bb.dimension, dest, shooter["pos"], prefetch=False)):
                    return dest
        return None

    def _find_tree_cover(self, bb: Blackboard, shooter: Dict[str, Any]) -> Optional[Tuple[float, float, float]]:
        """Use a nearby trunk to interrupt the archer's line of fire."""
        now = time.monotonic()
        if (now < self._next_tree_cover_scan or bb.dimension != "overworld" or bb.pos[1] < 58 or bb.status.get("in_water")
                or any(d < 5 for d, _ in self._last_all_near) or not bb.status.get("on_ground", True)
                or self._is_los_occluded(bb, shooter["pos"], prefetch=False)):
            return None
        self._next_tree_cover_scan = now + 4.0
        logs = self.gateway.scan_blocks(bb.dimension, list(OVERWORLD_LOG_TYPES), radius=6, limit=32)
        sx, _, sz = shooter["pos"]
        fy = math.floor(bb.pos[1])
        choices = set()
        for row in logs:
            pos = row.get("pos")
            if not isinstance(pos, (list, tuple)) or len(pos) != 3:
                continue
            x, y, z = block_coord(pos)
            if y != fy + 1:
                continue
            dx, dz = x + 0.5 - sx, z + 0.5 - sz
            if abs(dx) >= abs(dz):
                x += 1 if dx >= 0 else -1
            else:
                z += 1 if dz >= 0 else -1
            candidate = (x + 0.5, float(fy), z + 0.5)
            if 0.8 < dist3(bb.pos, candidate) <= 5.5 and dist3(candidate, shooter["pos"]) >= 5:
                choices.add(candidate)
        for dest in sorted(choices, key=lambda c: dist3(bb.pos, c))[:3]:
            x, y, z = block_coord(dest)
            if (self._retreat_blocked(bb, (x, y, z))
                    or self.gateway.unreachable.is_blocked(bb.dimension, (x, y, z), "arrow_cover")):
                continue
            self.gateway.prefetch_blocks(bb.dimension, [(x, y + dy, z) for dy in (-1, 0, 1)], max_age=1.0)
            if (self._is_dry_ground_cell(bb.dimension, (x, y, z), allow_fetch=False)
                    and self.gateway.entity_sight_blocked(bb.dimension, dest, shooter["pos"], prefetch=False)):
                return dest
        return None

    def _build_arrow_cover(self, bb: Blackboard, shooter: Dict[str, Any]) -> Optional[Status]:
        """Place one of two adjacent cover blocks per tick after a confirmed arrow hit."""
        if (time.monotonic() < self._arrow_cover_retry_after or self._has_shield(bb)
                or not bb.status.get("on_ground", True) or bb.status.get("in_water")
                or any(d < 5 for d, _ in self._last_all_near)):
            return None
        materials = SCAFFOLD_BLOCKS + OVERWORLD_LOG_TYPES
        material = pick_best_item(bb.inventory_counts, materials)
        if material is None:
            return None
        px, py, pz = bb.pos
        sx, sy, sz = shooter["pos"]
        distance = math.hypot(sx - px, sz - pz)
        if not 6 <= distance <= 24 or abs(sy - py) > 3:
            return None
        along = 1.65 / distance
        x, z = math.floor(px + (sx - px) * along), math.floor(pz + (sz - pz) * along)
        y = math.floor(py)
        if math.floor(py + 1.62 + (sy + 1.5 - py - 1.62) * along) != y + 1:
            return None
        floor, base, top = (x, y - 1, z), (x, y, z), (x, y + 1, z)
        column = self.gateway.prefetch_blocks(bb.dimension, (floor, base, top), max_age=1.0)
        if any(column.get(c) is None for c in (floor, base, top)) or column[top].name not in AIR_BLOCKS:
            return None
        invalid_base = NON_SOLID_BLOCKS | HAZARD_BLOCKS | self._BURROW_PROTECTED
        if column[base].name in AIR_BLOCKS:
            stock = sum(bb.inventory_counts.get(mat, 0) for mat in materials)
            if stock < 2 or column[floor].name in invalid_base:
                return None
            cell = base
        elif column[base].name not in invalid_base:
            cell = top
        else:
            return None
        if cell in (bb.get("protected_cells") or ()) or self._is_los_occluded(bb, shooter["pos"]):
            return None
        if self._has_known_no_support(bb, cell):
            self._arrow_cover_retry_after = time.monotonic() + 8.0
            return None
        bb.last_action_outcome = "safety_arrow_cover"
        status, _, ok = self._write_action(
            bb, "place", {"item": material, "pos": list(cell)},
            lambda: self.gateway.client.place_block(material, *cell),
        )
        if ok:
            self.gateway.write_through_place(bb.dimension, cell, material)
        else:
            self._arrow_cover_retry_after = time.monotonic() + 8.0
        return status

    def _has_known_no_support(self, bb: Blackboard, cell: Coord3) -> bool:
        """Return True when all 6 orthogonal neighbors are known and non-solid."""
        cx, cy, cz = cell
        nbs = (
            (cx + 1, cy, cz),
            (cx - 1, cy, cz),
            (cx, cy + 1, cz),
            (cx, cy - 1, cz),
            (cx, cy, cz + 1),
            (cx, cy, cz - 1),
        )
        fetched = self.gateway.prefetch_blocks(bb.dimension, nbs, max_age=2.0)
        ents = [fetched.get(c) for c in nbs]
        if any(e is None for e in ents):
            return False
        return all(e.name in NON_SOLID_BLOCKS for e in ents if e is not None)

    def _burrow_threat_dist_ok(
        self,
        bb: Blackboard,
        *,
        nearby_threats: Optional[Sequence[Tuple[float, Dict[str, Any]]]] = None,
        from_pos: Optional[Sequence[float]] = None,
    ) -> bool:
        threats = nearby_threats if nearby_threats is not None else self._last_all_near
        if not threats:
            threats = self._collect_actionable_threats(bb, 8.0)
        for dist_val, ent in threats:
            d_check = dist3(from_pos, ent["pos"]) if from_pos is not None else dist_val
            min_req = 6.0 if ent.get("name") == "creeper" else 4.5
            if d_check < min_req:
                return False
        return True

    def _inspect_burrow_column(
        self,
        bb: Blackboard,
        origin: Coord3,
        *,
        needs_soil: bool,
        blocks: Optional[Dict[Coord3, Any]] = None,
    ) -> Tuple[bool, bool]:
        fx, fy, fz = origin
        column = [(fx, fy - dy, fz) for dy in (1, 2, 3)]
        sides = [(fx + dx, fy - dy, fz + dz) for dy in (1, 2) for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))]
        if blocks is None:
            blocks = self.gateway.prefetch_blocks(bb.dimension, column + sides)
        d1, d2, floor = (blocks.get(cell) for cell in column)
        if d1 is None or d1.name in (AIR_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS | self._BURROW_PROTECTED) or d1.name.endswith("_bed"):
            return False, False
        if d2 is None or d2.name in (LIQUID_BLOCKS | HAZARD_BLOCKS | self._BURROW_PROTECTED) or d2.name.endswith("_bed"):
            return False, False
        if floor is None or floor.name in (NON_SOLID_BLOCKS | HAZARD_BLOCKS):
            return False, False
        if any((nb := blocks.get(cell)) is None or nb.name in (LIQUID_BLOCKS | HAZARD_BLOCKS) for cell in sides):
            return False, False
        if needs_soil:
            # Digging fast non-gravity soils by hand supplies the block needed to close the roof.
            if any(block.name not in _FAST_DIG_SOILS for block in (d1, d2)):
                return False, False
            if any((nb := blocks.get(cell)) is None or nb.name in NON_SOLID_BLOCKS for cell in sides):
                return False, True
        return True, False

    def _in_enclosed_pit(self, bb: Blackboard, origin: Coord3) -> bool:
        """True when already standing inside an enclosed >=2-deep 1x1 pit so burrowing will not dig even deeper."""
        fx, fy, fz = origin
        sides = [
            (fx + dx, fy + oy, fz + dz)
            for oy in (1, 2)
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
        ]
        blocks = self.gateway.prefetch_blocks(bb.dimension, sides, max_age=2.0)
        solid_lower = sum(
            1 for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
            if (b := blocks.get((fx + dx, fy + 1, fz + dz))) is not None
            and b.name not in (NON_SOLID_BLOCKS | LEAF_BLOCKS | LOG_BLOCKS)
        )
        solid_upper = sum(
            1 for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
            if (b := blocks.get((fx + dx, fy + 2, fz + dz))) is not None
            and b.name not in (NON_SOLID_BLOCKS | LEAF_BLOCKS | LOG_BLOCKS)
        )
        return solid_lower >= 4 and solid_upper >= 3

    def _can_safe_burrow(
        self,
        bb: Blackboard,
        *,
        nearby_threats: Optional[Sequence[Tuple[float, Dict[str, Any]]]] = None,
    ) -> bool:
        if not self._burrow_threat_dist_ok(bb, nearby_threats=nearby_threats):
            return False
        origin = block_coord(bb.pos)
        if self._in_enclosed_pit(bb, origin):
            return False
        needs_soil = pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS) is None
        valid, _ = self._inspect_burrow_column(bb, origin, needs_soil=needs_soil)
        return valid

    def _find_adjacent_burrow_step(
        self,
        bb: Blackboard,
        *,
        nearby_threats: Optional[Sequence[Tuple[float, Dict[str, Any]]]] = None,
    ) -> Optional[Coord3]:
        st = bb.status
        if st.get("in_water") or st.get("submerged") or not st.get("on_ground", True):
            return None
        if pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS) is not None:
            return None
        if not self._burrow_threat_dist_ok(bb, nearby_threats=nearby_threats):
            return None
        fx, fy, fz = block_coord(bb.pos)
        origin = (fx, fy, fz)
        valid_here, _ = self._inspect_burrow_column(bb, origin, needs_soil=True)
        if valid_here:
            return None

        coords = [
            (fx + ox, yy, fz + oz)
            for ox in range(-2, 3)
            for oz in range(-2, 3)
            for yy in range(fy - 4, fy + 3)
        ]
        blocks = self.gateway.prefetch_blocks(bb.dimension, coords, max_age=2.0)
        passable = PASS_THROUGH_BLOCKS - HAZARD_BLOCKS
        threats = nearby_threats if nearby_threats is not None else self._last_all_near
        if not threats:
            threats = self._collect_actionable_threats(bb, 18.0)

        best_score: Optional[Tuple[float, int, int, Coord3]] = None
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
            cardinal = abs(dx) + abs(dz) == 1
            for dy in (0, -1, 1):
                cand = (fx + dx, fy + dy, fz + dz)
                if self._retreat_blocked(bb, cand) or self.gateway.unreachable.is_blocked(bb.dimension, cand, "burrow_step"):
                    continue
                if not self._is_dry_ground_cell(bb.dimension, cand, allow_fetch=False):
                    continue
                if dy == 1:
                    head_jump = blocks.get((fx, fy + 2, fz))
                    if head_jump is None or head_jump.name not in passable:
                        continue
                elif dy == -1:
                    drop_top = blocks.get((cand[0], fy + 1, cand[2]))
                    if drop_top is None or drop_top.name not in passable:
                        continue
                if not cardinal:
                    top_y = max(fy, cand[1])
                    c1 = all((b := blocks.get((fx + dx, top_y + h, fz))) is not None and b.name in passable for h in (0, 1))
                    c2 = all((b := blocks.get((fx, top_y + h, fz + dz))) is not None and b.name in passable for h in (0, 1))
                    if not (c1 or c2):
                        continue
                col_ok, _ = self._inspect_burrow_column(bb, cand, needs_soil=True, blocks=blocks)
                if not col_ok:
                    continue
                center = (cand[0] + 0.5, float(cand[1]), cand[2] + 0.5)
                if not self._burrow_threat_dist_ok(bb, nearby_threats=threats, from_pos=center):
                    continue
                min_d = min((dist3(center, ent["pos"]) for _, ent in threats), default=18.0)
                score = (round(min_d, 3), 1 if cardinal else 0, 1 if dy == 0 else 0, cand)
                if best_score is None or score[:3] > best_score[:3]:
                    best_score = score
        return best_score[3] if best_score is not None else None

    def _try_deepen_burrow(self, bb: Blackboard, bx: int, target_y: int) -> bool:
        if self._burrow_origin is None:
            return False
        bz = self._burrow_origin[2]
        d3 = self.gateway.get_block(bb.dimension, (bx, target_y - 1, bz), allow_fetch=True)
        f3 = self.gateway.get_block(bb.dimension, (bx, target_y - 2, bz), allow_fetch=True)
        if (
            d3 is not None and d3.name not in (NON_SOLID_BLOCKS | LIQUID_BLOCKS | HAZARD_BLOCKS | self._BURROW_PROTECTED)
            and f3 is not None and f3.name not in (NON_SOLID_BLOCKS | HAZARD_BLOCKS)
        ):
            self._burrow_deep = True
            return True
        return False

    def _step_emergency_burrow(
        self,
        bb: Blackboard,
        *,
        nearby_threats: Optional[Sequence[Tuple[float, Dict[str, Any]]]] = None,
    ) -> Optional[Status]:
        if self._burrow_origin is None:
            if time.monotonic() < self._burrow_cooldown_until:
                return None
            origin_now = block_coord(bb.pos)
            # If already inside a >=2-deep 1x1 pit with a cap block available, cap directly instead of digging deeper.
            if (
                self._in_enclosed_pit(bb, origin_now)
                and self._burrow_threat_dist_ok(bb, nearby_threats=nearby_threats)
                and pick_best_item(bb.inventory_counts, _BURROW_CAP_BLOCKS) is not None
            ):
                self._burrow_origin = (origin_now[0], origin_now[1] + 2, origin_now[2])
                self._burrow_deep = False
                self._burrow_settle_stalls = 0
                self._burrow_cap_failures = 0
            elif not self._can_safe_burrow(bb, nearby_threats=nearby_threats):
                step_cell = self._find_adjacent_burrow_step(bb, nearby_threats=nearby_threats)
                if step_cell is None:
                    return None
                bb.last_action_outcome = "safety_burrow_step"
                target = {
                    "x": step_cell[0] + 0.5,
                    "y": float(step_cell[1]),
                    "z": step_cell[2] + 0.5,
                    "range": 0.35,
                    "timeout_ms": 1500,
                    "stop_on": ["hurt", "death"],
                }
                status_ret, _, ok = self._write_action(
                    bb,
                    "move_to",
                    target,
                    lambda _t=target: self.gateway.client.move_to(**_t),
                )
                if not ok and not bb.get("pending_frozen"):
                    self.gateway.unreachable.record_failure(
                        bb.dimension,
                        step_cell,
                        "burrow_step",
                        self._last_write_error_code or "move_failed",
                    )
                return status_ret
            else:
                self._burrow_origin = origin_now
                self._burrow_deep = False
                self._burrow_settle_stalls = 0
                self._burrow_cap_failures = 0

        bx, start_fy, bz = self._burrow_origin
        cur = block_coord(bb.pos)
        if (cur[0], cur[2]) != (bx, bz) and cur[1] >= start_fy - 1:
            self._burrow_origin = None
            self._burrow_deep = False
            self._burrow_settle_stalls = 0
            return None

        target_y = start_fy - (3 if self._burrow_deep else 2)
        cap_y = target_y + 2

        if cur[1] > target_y:
            dig_cell = (bx, cur[1] - 1, bz)
            floor_check = self.gateway.get_block(bb.dimension, (bx, cur[1] - 2, bz), allow_fetch=True)
            dig_ent = self.gateway.get_block(bb.dimension, dig_cell, allow_fetch=True)
            if floor_check is None or floor_check.name in (LIQUID_BLOCKS | HAZARD_BLOCKS):
                self._burrow_origin = None
                self._burrow_deep = False
                self._burrow_settle_stalls = 0
                return None
            if cur[1] - 1 == target_y and floor_check.name in NON_SOLID_BLOCKS:
                self._burrow_origin = None
                self._burrow_deep = False
                self._burrow_settle_stalls = 0
                return None
            if dig_ent is not None and dig_ent.name not in AIR_BLOCKS:
                if dig_ent.name in (LIQUID_BLOCKS | HAZARD_BLOCKS | self._BURROW_PROTECTED):
                    self._burrow_origin = None
                    self._burrow_deep = False
                    self._burrow_settle_stalls = 0
                    return None
                self._burrow_settle_stalls = 0
                bb.last_action_outcome = "safety_burrow_dig"
                status_ret, _, ok = self._dig_terrain(bb, dig_cell, collect=True)
                if ok:
                    self.gateway.write_through_dig(bb.dimension, dig_cell)
                else:
                    self._burrow_origin = None
                    self._burrow_deep = False
                return status_ret
            self._burrow_settle_stalls += 1
            if self._burrow_settle_stalls >= 3:
                self._burrow_origin = None
                self._burrow_deep = False
                self._burrow_settle_stalls = 0
                self._burrow_cooldown_until = time.monotonic() + 20.0
                return None
            bb.last_action_outcome = "safety_burrow_settle"
            return Status.RUNNING

        self._burrow_settle_stalls = 0

        cap_cell = (bx, cap_y, bz)
        cap_ent = self.gateway.get_block(bb.dimension, cap_cell, max_age=2.0, allow_fetch=True)
        if cap_ent is not None and cap_ent.name not in NON_SOLID_BLOCKS:
            bb.set("in_sealed_burrow", True, writer=self.name)
            if bb.get("burrow_entered_mono") is None:
                bb.set("burrow_entered_mono", time.monotonic(), writer=self.name)
            bb.set("sealed_burrow_cap", (bb.dimension, cap_cell), writer=self.name)
            bb.set("placed_burrow_roof", None, writer=self.name)
            bb.last_action_outcome = "safety_burrow_sealed"
            self._burrow_origin = None
            self._burrow_deep = False
            self._last_retreat_failed = False
            return Status.FAILURE

        scaffold = pick_best_item(bb.inventory_counts, _BURROW_CAP_BLOCKS)
        if scaffold is None:
            self._burrow_origin = None
            self._burrow_deep = False
            return None

        if self._has_known_no_support(bb, cap_cell):
            if not self._burrow_deep and self._try_deepen_burrow(bb, bx, target_y):
                dig_cell = (bx, target_y - 1, bz)
                bb.last_action_outcome = "safety_burrow_dig"
                status_ret, _, ok = self._dig_terrain(bb, dig_cell, collect=True)
                if ok:
                    self.gateway.write_through_dig(bb.dimension, dig_cell)
                else:
                    self._burrow_origin = None
                    self._burrow_deep = False
                return status_ret
            self._burrow_origin = None
            self._burrow_deep = False
            self._burrow_cooldown_until = time.monotonic() + 10.0
            return None

        bb.last_action_outcome = "safety_burrow_cap"
        status_ret, _, ok = self._write_action(
            bb,
            "place",
            {"item": scaffold, "pos": list(cap_cell)},
            lambda _s=scaffold, _c=cap_cell: self.gateway.client.place_block(_s, _c[0], _c[1], _c[2]),
        )
        if ok:
            self.gateway.write_through_place(bb.dimension, cap_cell, scaffold)
            bb.set("in_sealed_burrow", True, writer=self.name)
            if bb.get("burrow_entered_mono") is None:
                bb.set("burrow_entered_mono", time.monotonic(), writer=self.name)
            bb.set("sealed_burrow_cap", (bb.dimension, cap_cell), writer=self.name)
            bb.set("placed_burrow_roof", (bb.dimension, cap_cell, scaffold), writer=self.name)
            bb.last_action_outcome = "safety_burrow_sealed"
            self._burrow_origin = None
            self._burrow_deep = False
            self._burrow_cap_failures = 0
            self._last_retreat_failed = False
            self._evasion_active = False
            bb.set("threat_hysteresis_active", False, writer=self.name)
        elif ("no_support" in bb.last_action_outcome or self._burrow_cap_failures == 0) and not self._burrow_deep:
            self._burrow_cap_failures += 1
            if not self._in_enclosed_pit(bb, cur) and self._try_deepen_burrow(bb, bx, target_y):
                return status_ret
            if self._burrow_cap_failures >= 2 or self._in_enclosed_pit(bb, cur):
                self._burrow_origin = None
                self._burrow_deep = False
                self._burrow_cap_failures = 0
                self._burrow_cooldown_until = time.monotonic() + 20.0
        else:
            self._burrow_origin = None
            self._burrow_deep = False
            self._burrow_cap_failures = 0
            self._burrow_cooldown_until = time.monotonic() + 20.0
        return status_ret

    def _extend_burrow_away_from_mobs(self, bb: Blackboard, hostiles: List[Dict[str, Any]]) -> Optional[Status]:
        """Move one cell into enclosed rock when a cave mob camps outside the shelter."""
        now = time.monotonic()
        if self._burrow_side_after is None:
            self._burrow_side_after = now + 45.0
        if now < self._burrow_side_after:
            return None
        x, y, z = block_coord(bb.pos)
        if (y >= 58 or not bb.status.get("on_ground") or bb.status.get("in_water")
                or not any(n.endswith("_pickaxe") and count for n, count in bb.inventory_counts.items())):
            return None
        mobs = [ent["pos"] for ent in hostiles]
        clearance = min(dist3(bb.pos, mob) for mob in mobs)
        directions = [(1, 0), (-1, 0), (0, 1), (0, -1)]

        def separation(direction: Tuple[int, int]) -> float:
            dx, dz = direction
            return min(dist3((x + .5 + dx, float(y), z + .5 + dz), mob) for mob in mobs)

        for dx, dz in sorted(directions, key=separation, reverse=True):
            first_clearance = separation((dx, dz))
            length = 2 if first_clearance <= self.threat_radius else 1
            if first_clearance <= clearance:
                # An enclosed passage can run across the mob's bearing before it leads away.
                projected = [separation((i * dx, i * dz)) for i in (1, 2, 3, 4)]
                if min(projected) < max(5.0, clearance - .4) or projected[-1] <= clearance:
                    continue
                length = 4
            nx, nz = x + dx, z + dz
            foot, head = (nx, y, nz), (nx, y + 1, nz)
            protected = bb.get("protected_cells") or ()
            if foot in protected or head in protected:
                continue
            walls = [(nx, y - 1, nz), (nx, y + 2, nz)]
            for wx, wz in ((nx + dx, nz + dz), (nx + dz, nz - dx), (nx - dz, nz + dx)):
                walls.extend(((wx, y, wz), (wx, y + 1, wz)))
            # A single pocket close to the mob can trap the miner beside unstable gravel.
            # Check that the next length of gallery can also be opened before entering it.
            walls = [(cx + i * dx, cy, cz + i * dz) for cx, cy, cz in walls for i in range(length)]
            blocks = self.gateway.prefetch_blocks(bb.dimension, [foot, head, *walls], max_age=2.0)
            if not all(blocks.get(c) and blocks[c].name in STABLE_ROCK_BLOCKS for c in walls):
                continue
            if not all(blocks.get(c) and blocks[c].name in STABLE_ROCK_BLOCKS | AIR_BLOCKS for c in (head, foot)):
                continue
            for cell in (head, foot):
                if blocks[cell].name in STABLE_ROCK_BLOCKS:
                    bb.last_action_outcome = "safety_extend_burrow"
                    result, _, ok = self._dig_terrain(bb, cell, collect=False)
                    if ok:
                        self.gateway.write_through_dig(bb.dimension, cell)
                    else:
                        self._burrow_side_after = now + 12.0
                    return result
            bb.last_action_outcome = "safety_move_inside_burrow"
            target = {"x": nx + .5, "y": float(y), "z": nz + .5, "range": .35, "timeout_ms": 2000, "stop_on": ["hurt", "death"]}
            result, _, ok = self._write_action(bb, "move_to", target, lambda: self.gateway.client.move_to(**target))
            # Track attempted side gallery target even on timeout in case the bot stepped into it before failing.
            self._burrow_side_target = (bb.dimension, foot)
            if not ok:
                self._burrow_side_after = now + 12.0
            return result
        self._burrow_side_after = now + 12.0
        return None

    def _reopen_burrow(self, bb: Blackboard) -> Optional[Status]:
        owned = bb.get("placed_burrow_roof")
        if not owned:
            return None
        dim, cell, material = owned
        x, y, z = cell
        if (dim, cell) != bb.get("sealed_burrow_cap") or block_coord(bb.pos) != (x, y - 2, z):
            return None
        sides = [(x + dx, y, z + dz) for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))]
        above = (x, y + 1, z)
        blocks = self.gateway.prefetch_blocks(dim, [cell, above] + sides, max_age=1.0)
        if not (blocks.get(cell) and blocks[cell].name == material and blocks.get(above) and blocks[above].name in AIR_BLOCKS):
            return None
        if any((block := blocks.get(c)) is None or block.name in LIQUID_BLOCKS | HAZARD_BLOCKS for c in sides):
            return None
        bb.last_action_outcome = "safety_reopen_burrow"
        status, _, ok = self._dig_terrain(bb, cell, collect=True)
        if ok:
            self.gateway.write_through_dig(dim, cell)
        return status

    def _swim_to_adjacent_air(self, bb: Blackboard) -> Optional[Status]:
        origin = x, y, z = block_coord(bb.pos)
        sides = [(x + 1, z), (x - 1, z), (x, z + 1), (x, z - 1)]
        cells = [(sx, yy, sz) for sx, sz in sides for yy in range(y - 2, y + 3)]
        blocks = self.gateway.prefetch_blocks(bb.dimension, cells + [(x, y + 2, z)], max_age=0.6)
        names = {c: e.name for c, e in blocks.items() if e is not None}
        passable = AIR_BLOCKS | WATER_BLOCKS
        for offset in (0, 1, -1):
            for sx, sz in sides:
                step = (sx, y + offset, sz)
                floor = names.get((sx, step[1] - 1, sz))
                if floor is None or floor in NON_SOLID_BLOCKS | HAZARD_BLOCKS | LIQUID_BLOCKS:
                    continue
                if names.get(step) not in passable or names.get((sx, step[1] + 1, sz)) not in AIR_BLOCKS:
                    continue
                if offset > 0 and names.get((x, y + 2, z)) not in passable:
                    continue
                if offset < 0 and names.get((sx, y + 1, sz)) not in passable:
                    continue
                key = (origin, step)
                if self._air_pocket_attempts.get(key, 0) >= 2:
                    continue
                self._air_pocket_attempts[key] = self._air_pocket_attempts.get(key, 0) + 1
                yaw = math.atan2(bb.pos[0] - (sx + 0.5), bb.pos[2] - (sz + 0.5))
                payload = {"forward": True, "jump": offset >= 0, "yaw": yaw, "ms": 300, "wait": True, "stop_on": ["death"]}
                bb.last_action_outcome = "safety_swim_to_air"
                result, _, _ = self._write_action(bb, "control", payload, lambda: self.gateway.client.control(**payload))
                return result
        return None

    def update(self, bb: Blackboard) -> Status:
        st = bb.status
        now_mono = time.monotonic()
        self._sync_recent_deaths(bb, now_mono)
        if not st.get("alive", True):
            return Status.RUNNING
        if st.get("on_ground") and not any(st.get(k) for k in ("in_lava", "on_fire", "in_water", "submerged")):
            self._last_dry_footing = (bb.dimension, block_coord(bb.pos), now_mono)
        hp_dropped = self._prev_health is not None and bb.health < self._prev_health
        self._hp_history.append((now_mono, bb.health))
        while self._hp_history and (now_mono - self._hp_history[0][0]) > 4.0:
            self._hp_history.popleft()
        max_recent_hp = max((hp for _, hp in self._hp_history), default=bb.health)
        event_burst = any(
            e.get("type") == "hurt" and float(e.get("damage") or e.get("amount") or 0.0) >= 4.0
            for e in bb.recent_events
        )
        if (max_recent_hp - bb.health) >= 4.0 or event_burst:
            self._burst_until = now_mono + 6.0
        elif bb.health >= 19.0:
            self._burst_until = 0.0
        recent_burst_damage = (now_mono < self._burst_until) or bool(bb.get("recent_burst_damage", False))

        recently_hurt = self._is_recently_hurt(bb, hp_dropped=hp_dropped)
        self._prev_health = bb.health
        if recently_hurt:
            self._exempt_threats.clear()
            self._walled_positions.clear()
            self._retreat_path_fails.clear()
            self._pending_retreat_check = None
            self._retreat_blocked_eid = None

        if not st.get("in_water") and not st.get("submerged"):
            self._swim_retreat_stalls.clear()
            self._swim_retreat_pos_stalls = 0
            self._swim_retreat_check = None
        elif self._swim_retreat_check is not None:
            s_eid, s_pos, _s_dist = self._swim_retreat_check
            self._swim_retreat_check = None
            moved = dist3(bb.pos, s_pos)
            if moved < 0.45:
                self._swim_retreat_pos_stalls += 1
                if s_eid >= 0:
                    self._swim_retreat_stalls[s_eid] = self._swim_retreat_stalls.get(s_eid, 0) + 1
                    self._retreat_path_fails[s_eid] = self._retreat_path_fails.get(s_eid, 0) + 1
            else:
                self._swim_retreat_pos_stalls = 0
                if s_eid >= 0:
                    self._swim_retreat_stalls[s_eid] = 0

        if self._pending_retreat_check is not None:
            prev_eid, start_pos, _start_dist = self._pending_retreat_check
            self._pending_retreat_check = None
            moved = dist3(bb.pos, start_pos)
            if moved < 0.35:
                self._land_retreat_pos_stalls += 1
                if prev_eid >= 0:
                    self._retreat_path_fails[prev_eid] = self._retreat_path_fails.get(prev_eid, 0) + 1
            else:
                self._land_retreat_pos_stalls = 0
                if prev_eid >= 0:
                    self._retreat_path_fails[prev_eid] = 0

        # 1) In lava or on fire -> immediate water bucket douse or jump-escape
        if st.get("in_lava") or st.get("on_fire"):
            px, py, pz = bb.pos
            if bb.inventory_counts.get("water_bucket", 0) > 0 and now_mono >= self._douse_cooldown_until:
                feet = block_coord((px, py, pz))
                bb.last_action_outcome = "safety_douse_water"
                status_ret, res, ok = self._write_action(
                    bb, "interact", {"pos": list(feet), "item": "water_bucket"},
                    lambda: self.gateway.client.interact(pos=list(feet), item="water_bucket"),
                )
                if not ok or (res is not None and res.get("changed") is False and not res.get("used")):
                    self._douse_cooldown_until = now_mono + 4.0
                return status_ret
            if not self._burning_with_land_threat(bb, recently_hurt):
                bb.last_action_outcome = "safety_escape_lava"
                pulse = {"forward": True, "jump": True, "ms": 400, "stop_on": ["death"]}
                if self._last_dry_footing is not None:
                    dim, bank, seen = self._last_dry_footing
                    bx, by, bz = bank
                    if (dim == bb.dimension and now_mono - seen <= 15
                            and dist3(bb.pos, (bx + .5, by, bz + .5)) <= 6):
                        cells = [bank, (bx, by - 1, bz), (bx, by + 1, bz)]
                        self.gateway.prefetch_blocks(dim, cells, max_age=2.0)
                        if self._is_dry_ground_cell(dim, bank, allow_fetch=False):
                            if not st.get("in_lava") and st.get("on_ground") and block_coord(bb.pos) == bank:
                                bb.last_action_outcome = "safety_wait_on_dry_bank"
                                return Status.RUNNING
                            pulse["yaw"] = math.atan2(px - bx - .5, pz - bz - .5)
                status_ret, _, _ = self._write_action(bb, "control", pulse, lambda: self.gateway.client.control(**pulse))
                return status_ret

        # 2) Low oxygen / drowning -> dig ceiling if trapped, else surface buoyancy pulse
        # The first submerged status can precede the server breath counter.
        wounded_in_mine = bb.health <= 6 and bb.pos[1] < 54
        if st.get("submerged") and (bb.oxygen <= self.low_oxygen_threshold or wounded_in_mine):
            if self._drown_last_pos is not None and (bb.pos[1] - self._drown_last_pos[1]) < 0.35:
                self._drown_stalls += 1
            else:
                self._drown_stalls = 0
            self._drown_last_pos = bb.pos
            if wounded_in_mine or self._drown_stalls >= 1:
                escape = self._swim_to_adjacent_air(bb)
                if escape is not None:
                    return escape
            fx, fy, fz = block_coord(bb.pos)
            if self._drown_stalls >= 1:
                for dy in (2, 1):
                    c = (fx, fy + dy, fz)
                    ent = self.gateway.get_block(bb.dimension, c, allow_fetch=True)
                    if ent is not None and ent.name not in NON_SOLID_BLOCKS and ent.name not in HAZARD_BLOCKS and ent.name != "bedrock":
                        bb.last_action_outcome = "safety_surface_dig_ceiling"
                        status_ret, _, ok = self._dig_terrain(bb, c, collect=False)
                        if ok:
                            self.gateway.write_through_dig(bb.dimension, c)
                            self._drown_stalls = 0
                        return status_ret
            column = [(fx, fy + dy, fz) for dy in (1, 2, 3, 4)]
            overhead = self.gateway.prefetch_blocks(bb.dimension, column, max_age=2.0)
            sustained_ascent = all((entry := overhead.get(c)) is not None and entry.name in AIR_BLOCKS | WATER_BLOCKS
                                   for c in column)
            res = self._swimmer.swim_step((bb.pos[0], bb.pos[1] + 2.0, bb.pos[2]), st, sustained_ascent=sustained_ascent)
            bb.writes_this_tick += 1
            if res.status == "UNKNOWN":
                bb.set("pending_frozen", True, writer=self.name)
            bb.last_action_outcome = f"safety_surface:{res.status.lower()}"
            return Status.RUNNING
        self._drown_stalls = 0
        self._drown_last_pos = None
        self._air_pocket_attempts.clear()

        # 2b) Void-island cliff/edge guard: avoid stepping off sheer drop into void_air
        if (
            not st.get("in_water")
            and not st.get("submerged")
            and not bool(bb.get("in_sealed_burrow", False))
        ):
            bx, by, bz = block_coord(bb.pos)
            # Check up to 6 blocks down from cached blocks (zero forced RPCs on steady ground)
            below_col = [self.gateway.get_block(bb.dimension, (bx, by - dy, bz), allow_fetch=False) for dy in range(1, 7)]
            is_void_or_cliff = all(b is not None and b.name in AIR_BLOCKS for b in below_col) and (
                not bool(st.get("on_ground", True))
                or by <= -59
                or any(b is not None and b.name == "void_air" for b in below_col)
            )
            if is_void_or_cliff:
                safe_nb = None
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nb_below = self.gateway.get_block(bb.dimension, (bx + dx, by - 1, bz + dz), allow_fetch=False)
                    nb_feet = self.gateway.get_block(bb.dimension, (bx + dx, by, bz + dz), allow_fetch=False)
                    if (
                        nb_below is not None and nb_below.name not in (NON_SOLID_BLOCKS | HAZARD_BLOCKS)
                        and (nb_feet is None or nb_feet.name in NON_SOLID_BLOCKS)
                    ):
                        safe_nb = (bx + dx + 0.5, float(by), bz + dz + 0.5)
                        break
                if safe_nb is not None:
                    bb.last_action_outcome = "safety_void_edge_guard"
                    status_ret, _, _ = self._write_action(
                        bb,
                        "move_to",
                        {"x": safe_nb[0], "y": safe_nb[1], "z": safe_nb[2], "range": 0.8, "stop_on": ["death"]},
                        lambda _s=safe_nb: self.gateway.client.move_to(x=_s[0], y=_s[1], z=_s[2], range=0.8, timeout_ms=2500, stop_on=["death"]),
                    )
                    return status_ret

        # 3) Sealed-burrow exit check (dawn arrived without close hostiles OR healed >= 14.0 and safe)
        tod = int(st.get("time_of_day", 1000)) % 24000
        is_night = bb.dimension == "overworld" and (12541 <= tod <= 23458)
        if bool(bb.get("in_sealed_burrow", False)):
            feet = block_coord(bb.pos)
            in_side_gallery = self._burrow_side_target == (bb.dimension, feet)
            if in_side_gallery:
                x, y, z = feet
                bb.set("sealed_burrow_cap", (bb.dimension, (x, y + 2, z)), writer=self.name)
                bb.set("placed_burrow_roof", None, writer=self.name)
            cap = bb.get("sealed_burrow_cap")
            exposed = hp_dropped or any(e.get("type") in {"death", "hurt"} for e in bb.recent_events)
            if cap is not None:
                dim, cell = cap
                x, y, z = block_coord(bb.pos)
                if dim != bb.dimension or (x, y + 2, z) != cell:
                    exposed = True
                else:
                    roof = self.gateway.get_block(dim, cell, max_age=2.0)
                    exposed |= roof is None or roof.name in NON_SOLID_BLOCKS
            close_hostiles = [
                ent for ent in bb.entities
                if (str(ent.get("name") or "") in HOSTILE_MOBS or str(ent.get("type") or "") == "hostile")
                and isinstance(ent.get("pos"), list) and len(ent["pos"]) == 3
                and dist3(bb.pos, ent["pos"]) <= self.threat_radius
            ]
            if cap and close_hostiles and not exposed and not recently_hurt:
                extended = self._extend_burrow_away_from_mobs(bb, close_hostiles)
                if extended is not None:
                    return extended
            entered = bb.get("burrow_entered_mono")
            burrow_age = (time.monotonic() - float(entered)) if entered is not None else 0.0
            hold_until_dawn = (
                is_night
                and block_coord(bb.pos)[1] >= 54
                and (
                    self._recent_nearby_deaths(bb, now_mono, window_s=300.0, max_dist=64.0) >= 1
                    or (
                        self._is_unarmored_unshielded(bb)
                        and bool(self._collect_actionable_threats(bb, 24.0, recently_hurt=recently_hurt))
                    )
                )
            )
            bb.set("night_shelter_hold_until_dawn", bool(hold_until_dawn), writer=self.name)
            safe_to_leave = not close_hostiles and (
                not is_night
                or (
                    not hold_until_dawn
                    and not recently_hurt
                    and (in_side_gallery or bb.health >= 14.0 or burrow_age >= 90.0)
                )
            )
            if exposed or safe_to_leave:
                reopened = None if exposed else self._reopen_burrow(bb)
                if not exposed and (reopened == Status.FAILURE or (reopened is not None and bb.get("pending_frozen"))):
                    return reopened
                bb.set("in_sealed_burrow", False, writer=self.name)
                bb.set("night_shelter_hold_until_dawn", False, writer=self.name)
                bb.set("shelter_wait_credit_exhausted", False, writer=self.name)
                bb.set("burrow_entered_mono", None, writer=self.name)
                bb.set("sealed_burrow_cap", None, writer=self.name)
                bb.set("placed_burrow_roof", None, writer=self.name)
                self._burrow_origin = None
                self._burrow_deep = False
                if reopened is not None:
                    return reopened

        if not bb.get("in_sealed_burrow"):
            if bb.get("night_shelter_hold_until_dawn"):
                bb.set("night_shelter_hold_until_dawn", False, writer=self.name)
            if bb.get("burrow_entered_mono") is not None:
                bb.set("burrow_entered_mono", None, writer=self.name)
            self._burrow_side_after = None
            self._burrow_side_target = None

        if self._burrow_origin is not None and (not is_night and not self._last_retreat_failed) and bb.health >= 14.0:
            self._burrow_origin = None
            self._burrow_deep = False

        # 4) Actionable nearby hostile threat (hysteresis + night burrow + safe eating + shield + combat/retreat)
        threat = self._find_actionable_threat(bb, recently_hurt=recently_hurt)

        archer = threat is not None and threat.get("name") in _BOW_MOBS
        if (archer and bb.health <= 10 and bb.shield_equipped
                and dist3(bb.pos, threat["pos"]) <= 3 and not self._is_los_occluded(bb, threat["pos"])):
            # A shooter sharing the shaft follows each downward dig into the player's cell.
            self._burrow_origin = None
            self._burrow_deep = False
            self._burrow_settle_stalls = 0
            name = str(threat["name"])
            if not st.get("blocking", self._shield_raised):
                return self._raise_shield(bb, name)
            tx, ty, tz = threat["pos"]
            facing = math.atan2(bb.pos[0] - tx, bb.pos[2] - tz)
            if math.cos(facing - float(st.get("yaw") or 0)) < 0.7:
                bb.last_action_outcome = f"safety_face_shooter:{name}"
                result, _, _ = self._write_action(
                    bb, "look", {"x": tx, "y": ty + 1.4, "z": tz},
                    lambda: self.gateway.client.look_at(tx, ty + 1.4, tz),
                )
                return result
            return self._strike_with_best_weapon(bb, threat, name, max_hits=1)

        shot_without_shield = (archer and bb.health <= 14 and recently_hurt and not self._has_shield(bb)
                               and bb.last_hurt_source.rsplit(":", 1)[-1] == "arrow")
        under_rock = threat is not None and self._under_rock(bb)
        if shot_without_shield and not under_rock and dist3(bb.pos, threat["pos"]) <= 8:
            cover = self._nearby_rock_cover(bb, threat)
            if cover is not None and not self._crosses_cave_mouth(bb, cover):
                return self._retreat_on_land(bb, threat, cover, precise_cover=True)

        if (threat is not None and recently_hurt and bb.health <= 12 and self._burrow_origin is None
                and not st.get("in_water") and st.get("on_ground", True) and self._last_all_near[0][0] <= 6
                and not self._has_shield(bb) and not self._has_melee_weapon(bb.inventory_counts)):
            if under_rock:
                retreat = self._tunnel_retreat_target(bb, threat)
                if retreat:
                    return self._retreat_on_land(bb, threat, retreat[:3], tunnel_step=True)
            else:
                escape = self._nearby_uphill_escape(bb)
                if escape is not None and not self._crosses_cave_mouth(bb, escape):
                    return self._retreat_on_land(bb, threat, escape)

        if shot_without_shield:
            tree = None if under_rock else self._find_tree_cover(bb, threat)
            if tree is not None and not self._crosses_cave_mouth(bb, tree):
                return self._retreat_on_land(bb, threat, tree, precise_cover=True)
            cover = self._build_arrow_cover(bb, threat)
            if cover is not None:
                return cover

        if (threat is not None and bb.dimension == "overworld" and bb.pos[1] < 54
                and self._burrow_origin is None and not st.get("in_water") and not st.get("submerged")
                and (threat.get("name") == "creeper" or bb.health <= 6)):
            if under_rock:
                retreat = self._tunnel_retreat_target(bb, threat)
                if retreat:
                    return self._retreat_on_land(bb, threat, retreat[:3], tunnel_step=True)
            else:
                escape = self._mine_stair_escape(bb)
                if escape is not None and not self._crosses_cave_mouth(bb, escape):
                    return self._retreat_on_land(bb, threat, escape)

        # A confirmed contact hit can land again before the first floor block is dug.
        if threat is not None and bb.health <= 10 and dist3(bb.pos, threat["pos"]) <= 2.5:
            hit_by_threat = any(
                e.get("type") == "hurt" and str(e.get("source", "")).rsplit(":", 1)[-1] == "mob_attack"
                and isinstance(e.get("source_entity"), dict)
                and e["source_entity"].get("id") == threat.get("id") and threat.get("id") is not None
                for e in bb.recent_events
            )
            if hit_by_threat and self._burrow_origin is None:
                self._burrow_cooldown_until = max(self._burrow_cooldown_until, now_mono + 2.5)
                creeper_near = any(d <= 6 and mob.get("name") == "creeper" for d, mob in self._last_all_near)
                if (now_mono >= self._knockback_after and not creeper_near and not self._has_shield(bb)
                        and not self._has_melee_weapon(bb.inventory_counts)):
                    self._knockback_after = now_mono + 4.0
                    return self._strike_with_best_weapon(bb, threat, str(threat.get("name")), max_hits=1)

        if (
            not bool(bb.get("in_sealed_burrow", False))
            and is_night
            and not st.get("in_water")
            and not st.get("submerged")
        ):
            fy = block_coord(bb.pos)[1]
            unarmed_unshielded = not self._has_shield(bb) and not self._has_melee_weapon(bb.inventory_counts)
            unarmored_unshielded = self._is_unarmored_unshielded(bb)
            recent_death = self._recent_nearby_deaths(bb, now_mono, window_s=300.0, max_dist=64.0) >= 1
            death_spiral = self._recent_nearby_deaths(bb, now_mono, window_s=120.0, max_dist=48.0) >= 2
            night_near = (
                self._collect_actionable_threats(bb, 22.0 if (unarmed_unshielded and unarmored_unshielded) else 18.0, recently_hurt=recently_hurt)
                if (fy >= 58 and (unarmed_unshielded or death_spiral))
                else self._last_all_near
            )
            unoccluded_night_near = (
                night_near
                if recently_hurt
                else [
                    (dist, mob)
                    for dist, mob in night_near
                    if not self._is_los_occluded(bb, mob["pos"])
                ]
            )
            early_night_shelter = (
                fy >= 58
                and (
                    (unarmed_unshielded and unarmored_unshielded and recent_death)
                    or (
                        (unarmed_unshielded or death_spiral or (not bb.active_goal_name and unarmored_unshielded))
                        and bool(unoccluded_night_near)
                        and (bb.health <= 16.0 or any(4.5 <= dist <= 18.0 for dist, _ in unoccluded_night_near))
                    )
                )
            )
            # At a shaft mouth a wounded, hungry miner can still dig while a group is approaching.
            # Once a pursuer is within striking distance, leave the immediate response to combat.
            exposed_to_group = (
                10 < bb.health <= 14 and bb.food < 18 and self._burrow_origin is None
                and len(self._last_all_near) >= 2 and self._last_all_near[0][0] >= 6
                and sum(
                    1 for distance, mob in self._last_all_near[:3]
                    if distance <= 14 and abs(mob["pos"][1] - bb.pos[1]) <= 3
                    and not self._is_los_occluded(bb, mob["pos"])
                ) >= 2
            )
            has_ranged = any(str(e.get("name") or "") in RANGED_MOBS for _, e in self._last_all_near)
            should_burrow = (
                self._burrow_origin is not None or exposed_to_group or early_night_shelter
                or (
                    bb.health <= 10 and bool(self._last_all_near)
                    and (
                        len(self._last_all_near) >= 2
                        or has_ranged
                        or self._last_retreat_failed
                        or not self._has_shield(bb)
                    )
                )
            )
            if should_burrow:
                burrow_res = self._step_emergency_burrow(
                    bb,
                    nearby_threats=night_near if early_night_shelter else None,
                )
                if burrow_res is not None:
                    return burrow_res

        if threat is None:
            self._last_retreat_failed = False
            self._retreat_blocked_eid = None
            self._land_retreat_pos_stalls = 0
            if self._shield_raised or bool(st.get("blocking", False)):
                return self._lower_shield(bb)
            return Status.FAILURE

        epos = threat["pos"]
        px, py, pz = bb.pos
        d = dist3((px, py, pz), epos)
        tname = str(threat.get("name") or "")
        eid = int(threat.get("id", -1))
        occluded = self._is_los_occluded(bb, epos, prefetch=True)

        if self._try_exempt_walled_threat(bb, threat, d, recently_hurt, occluded):
            if self._shield_raised or bool(st.get("blocking", False)):
                return self._lower_shield(bb)
            return Status.FAILURE

        # Continue in-progress dead-end burrow if started
        if self._burrow_origin is not None and not bool(bb.get("in_sealed_burrow", False)):
            burrow_res = self._step_emergency_burrow(bb)
            if burrow_res is not None:
                return burrow_res

        # Safe emergency eating BEFORE non-urgent retreat (only when food/health qualify AND safe window holds)
        if now_mono >= self._eat_cooldown_until and (bb.health <= 10.0 or recent_burst_damage):
            food_item = self._pick_emergency_food(bb, recent_burst_damage)
            if food_item is not None and self._is_safe_eating_window(bb, d):
                self._shield_raised = False
                bb.last_action_outcome = f"safety_eat:{food_item}"
                status_ret, _, ok = self._write_action(
                    bb,
                    "use_item",
                    {"item": food_item},
                    lambda _f=food_item: self.gateway.client.use_item(_f),
                )
                if not ok:
                    self._eat_cooldown_until = now_mono + 3.0
                return status_ret

        relog_res = self._try_mob_relog_escape(bb, threat, tname, d, now_mono, occluded, recently_hurt)
        if relog_res is not None:
            return relog_res

        # Dead-end / clear-LOS fallback when previous retreat was blocked with path_not_found
        has_weapon = self._has_melee_weapon(bb.inventory_counts)
        if self._retreat_blocked_eid == eid and (not occluded or recently_hurt):
            if has_weapon and tname != "creeper" and d <= 3.5:
                return self._strike_with_best_weapon(bb, threat, tname, max_hits=2)
            burrow_res = self._step_emergency_burrow(bb)
            if burrow_res is not None:
                return burrow_res
            if tname != "creeper" and d <= 2.5 and (not is_night or block_coord(bb.pos)[1] < 58 or now_mono >= self._knockback_after):
                self._knockback_after = now_mono + 3.0
                return self._strike_with_best_weapon(bb, threat, tname, max_hits=1)

        # Raise shield via posture(shield=True) against ranged mobs, creepers, or low-HP melee threats BEFORE lunging in
        wants_shield = (tname in RANGED_MOBS or tname == "creeper" or bb.health < 12.0) and self._has_shield(bb)
        if wants_shield and not bool(st.get("blocking", False)) and not self._shield_raised:
            return self._raise_shield(bb, tname)

        # Close-range (< 3.0m) or healthy (<= 3.5m) melee knockback strike against non-creepers with clear LOS
        pack_near = sum(1 for td, _ in self._last_all_near if td <= 4.5) >= 2
        unsafe_ranged_lunge = (tname in RANGED_MOBS and not self._has_shield(bb) and d >= 2.5 and bb.health < 14.0)
        urgent_melee = recent_burst_damage and bb.health <= 12.0 and bb.last_hurt_source.rsplit(":", 1)[-1] == "mob_attack"
        if (
            not urgent_melee
            and not pack_near
            and not unsafe_ranged_lunge
            and not occluded
            and tname != "creeper"
            and has_weapon
            and (d < 3.0 or (d <= 3.5 and bb.health >= 12.0))
        ):
            return self._strike_with_best_weapon(bb, threat, tname, max_hits=1 if bb.health < 12.0 else 2)

        # Terrain-aware retreat via Pathfinder3D
        if under_rock:
            retreat_target = self._tunnel_retreat_target(bb, threat)
        else:
            retreat_target = self._select_terrain_retreat_target(bb, threat, d, urgent_melee=urgent_melee)
        if retreat_target is None:
            rx, ry, rz, found_path = px, None, pz, False
        else:
            rx, ry, rz, found_path = retreat_target
        if not found_path and (not occluded or recently_hurt):
            if has_weapon and tname != "creeper" and d <= 3.5:
                return self._strike_with_best_weapon(bb, threat, tname, max_hits=2)
            burrow_res = self._step_emergency_burrow(bb)
            if burrow_res is not None:
                return burrow_res
            if tname != "creeper" and d <= 2.5 and (not is_night or block_coord(bb.pos)[1] < 58 or now_mono >= self._knockback_after):
                self._knockback_after = now_mono + 3.0
                return self._strike_with_best_weapon(bb, threat, tname, max_hits=1)

        if bool(st.get("in_water") or st.get("submerged")):
            if (eid >= 0 and self._swim_retreat_stalls.get(eid, 0) >= 2) or self._swim_retreat_pos_stalls >= 2:
                self._swim_retreat_pos_stalls = 0
                if eid >= 0:
                    self._swim_retreat_stalls[eid] = 0
                if tname != "creeper" and (not occluded or recently_hurt) and ((d <= 3.5 and has_weapon) or d <= 2.5):
                    return self._strike_with_best_weapon(bb, threat, tname, max_hits=2 if has_weapon else 1)
                if eid >= 0:
                    self._exempt_threats[eid] = now_mono + (10.0 if recently_hurt else 30.0)
                self._evasion_active = False
                bb.set("threat_hysteresis_active", False, writer=self.name)
                if self._shield_raised or bool(st.get("blocking", False)):
                    return self._lower_shield(bb)
                bb.last_action_outcome = f"safety_swim_retreat_yield:{tname}"
                return Status.FAILURE
            bb.last_action_outcome = f"safety_swim_retreat:{tname}"
            # Never swim toward unprobed dry/hazard coordinates when no path was found; tread upward safely.
            swim_target = (
                (rx, (float(ry) if ry is not None else py) + 0.5, rz)
                if found_path
                else (px, py + 2.0, pz)
            )
            swim_res = self._swimmer.swim_step(swim_target, st)
            bb.writes_this_tick += 1
            if swim_res.status == "UNKNOWN":
                bb.set("pending_frozen", True, writer=self.name)
                return Status.RUNNING
            ok = swim_res.status not in {"FAILED"}
            self._last_retreat_failed = (not ok) or (not found_path)
            self._swim_retreat_check = (eid, bb.pos, d)
            return Status.RUNNING

        if not found_path:
            # Never issue a blind unprobed move_to into unverified hazards when _probe_pass found no dry path.
            self._last_retreat_failed = True
            self._pending_retreat_check = None
            if eid >= 0:
                self._retreat_path_fails[eid] = self._retreat_path_fails.get(eid, 0) + 1
                self._retreat_blocked_eid = eid
                if self._try_exempt_walled_threat(bb, threat, d, recently_hurt, occluded):
                    if self._shield_raised or bool(st.get("blocking", False)):
                        return self._lower_shield(bb)
                    return Status.FAILURE
                if self._retreat_path_fails[eid] >= 4:
                    return self._break_stuck_land_retreat(
                        bb, threat, tname, eid, d,
                        is_night=is_night, has_weapon=has_weapon, occluded=occluded,
                        recently_hurt=recently_hurt, now_mono=now_mono, st=st,
                        yield_outcome=f"safety_retreat_blocked_yield:{tname}",
                    )
            if self._has_shield(bb) and not bool(st.get("blocking", False)) and not self._shield_raised:
                bb.last_action_outcome = f"safety_shield_raise:{tname}"
                status_ret, _, ok = self._write_action(
                    bb, "posture", {"sneak": False, "shield": True, "jump": False},
                    lambda: self.gateway.client.posture(sneak=False, shield=True, jump=False),
                )
                if ok:
                    self._shield_raised = True
                return status_ret
            bb.last_action_outcome = f"safety_retreat_blocked:{tname}"
            if under_rock or (occluded and not recently_hurt):
                return Status.RUNNING
            return Status.FAILURE

        if self._land_retreat_pos_stalls >= 4 or (eid >= 0 and self._retreat_path_fails.get(eid, 0) >= 4):
            return self._break_stuck_land_retreat(
                bb, threat, tname, eid, d,
                is_night=is_night, has_weapon=has_weapon, occluded=occluded,
                recently_hurt=recently_hurt, now_mono=now_mono, st=st,
                yield_outcome=f"safety_retreat_stalled_yield:{tname}",
            )

        return self._retreat_on_land(bb, threat, (rx, ry, rz), tunnel_step=under_rock)

    def _retreat_on_land(self, bb: Blackboard, threat: Dict[str, Any], target: Tuple[float, Optional[float], float],
                         *, precise_cover: bool = False, tunnel_step: bool = False) -> Status:
        rx, ry, rz = target
        origin = block_coord(bb.pos)
        destination = block_coord((rx, ry if ry is not None else bb.pos[1], rz))
        if self._retreat_blocked(bb, destination):
            self._last_retreat_failed = True
            return Status.FAILURE
        tname = str(threat.get("name") or "")
        eid = int(threat.get("id", -1))
        d = dist3(bb.pos, threat["pos"])
        short_climb = ry is not None and ry >= bb.pos[1] + 1 and math.hypot(rx - bb.pos[0], rz - bb.pos[2]) < 3.5
        short_level = ry in (float(origin[1]), float(origin[1] - 1)) and math.hypot(rx - bb.pos[0], rz - bb.pos[2]) < 2.6
        move_range = 0.7 if short_climb or short_level or precise_cover else 1.5
        if tunnel_step:
            move_range = 0.25
        move_payload: Dict[str, Any] = {"x": rx, "z": rz, "range": move_range, "timeout_ms": 2200, "stop_on": ["death"]}
        if ry is not None:
            move_payload["y"] = ry
        bb.last_action_outcome = f"safety_retreat:{tname}"
        status_ret, _, ok = self._write_action(
            bb,
            "move_to",
            move_payload,
            lambda: self.gateway.client.move_to(x=rx, y=ry, z=rz, range=move_range, timeout_ms=2200, stop_on=["death"]),
        )
        self._last_retreat_failed = not ok
        if not ok:
            self._pending_retreat_check = None
            if not bb.get("pending_frozen") and self._last_write_error_code in {"path_not_found", "timeout", "stalled"}:
                self.gateway.unreachable.record_blocked_edge(bb.dimension, origin, destination)
                self.gateway.unreachable.record_failure(bb.dimension, destination, "safety_retreat", self._last_write_error_code)
                if precise_cover:
                    self.gateway.unreachable.record_failure(bb.dimension, destination, "arrow_cover")
                if eid < 0:
                    return status_ret
                self._retreat_path_fails[eid] = self._retreat_path_fails.get(eid, 0) + 1
                self._retreat_blocked_eid = eid
                self._try_exempt_walled_threat(bb, threat, d, self._is_recently_hurt(bb), self._is_los_occluded(bb, threat["pos"]))
        else:
            self._retreat_blocked_eid = None
            if eid >= 0:
                self._pending_retreat_check = (eid, bb.pos, d)
        return status_ret
