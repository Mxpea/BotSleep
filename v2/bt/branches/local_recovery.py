"""L2 LocalRecoveryBranch: urgent eat, canopy descent, water shore escape, and cached/throttled auto-sleep."""

from __future__ import annotations

from collections import deque
import math
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from v2.bt.blackboard import Blackboard
from v2.bt.branches.unstuck import PhysicalUnstuckBranch
from v2.bt.kernel import Node, Status
from v2.bt.portable_stations import clear_owned_station, load_owned_stations, save_owned_station
from v2.domain import (
    AIR_BLOCKS,
    ARMOR_EQUIP_SLOT_BY_INVENTORY_KEY,
    ARMOR_RANK,
    BED_BLOCKS,
    Coord3,
    FOOD_ITEMS,
    needs_food_to_regenerate,
    HAZARD_BLOCKS,
    LEAF_BLOCKS,
    LIQUID_BLOCKS,
    LOG_BLOCKS,
    NON_SOLID_BLOCKS,
    PASS_THROUGH_BLOCKS,
    PICKAXE_TIERS,
    PLANK_ITEMS,
    RANGED_MOBS,
    SCAFFOLD_BLOCKS,
    SOFT_OCCLUDERS,
    STABLE_ROCK_BLOCKS,
    WATER_BLOCKS,
    block_coord,
    dist2_xz,
    dist3,
    pick_best_item,
    select_dig_tool_for_block,
)
from v2.gateway.surface_swim import SurfaceSwimExecutor
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import APIError
from v2.kernel.journal import PendingTransactionJournal

_SHORE_BEARINGS: Tuple[Tuple[float, float], ...] = (
    (1.0, 0.0),
    (0.707, 0.707),
    (0.0, 1.0),
    (-0.707, 0.707),
    (-1.0, 0.0),
    (-0.707, -0.707),
    (0.0, -1.0),
    (0.707, -0.707),
)
_WATER_BANK_DIG_BLOCKS = SOFT_OCCLUDERS | LEAF_BLOCKS | frozenset({
    "sand", "red_sand", "gravel", "clay", "mud", "snow_block",
})
_CARDINAL_OFFSETS_2D: Tuple[Tuple[int, int], ...] = ((1, 0), (-1, 0), (0, 1), (0, -1))
_CARDINAL_OFFSETS_3D: Tuple[Coord3, ...] = (
    (1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1),
)
_DECLUTTER_TRASH_ITEMS: Tuple[str, ...] = (
    "rotten_flesh", "poisonous_potato", "spider_eye", "leaf_litter", "dead_bush",
    "short_grass", "tall_grass", "fern", "dandelion", "poppy", "blue_orchid", "allium",
    "azure_bluet", "oxeye_daisy", "cornflower", "lily_of_the_valley", "pink_petals",
    "wildflowers", "lilac", "rose_bush", "peony", "sunflower", "cactus", "kelp",
    "seagrass", "vine", "moss_carpet", "moss_block", "pointed_dripstone",
    "snowball", "egg", "ink_sac",
)
_DECLUTTER_FILLER_ROCK: Tuple[str, ...] = (
    "diorite", "granite", "andesite", "tuff", "calcite", "dripstone_block",
    "netherrack", "basalt", "blackstone", "sandstone", "red_sandstone",
    "clay_ball", "mud", "terracotta", "deepslate",
)
_DECLUTTER_BULK_RESERVES: Tuple[Tuple[str, int], ...] = (
    ("wheat_seeds", 8),
    ("feather", 16),
    ("raw_copper", 16),
    ("redstone", 16),
    ("lapis_lazuli", 16),
    ("flint", 8),
    ("dirt", 32),
    ("coarse_dirt", 16),
    ("sand", 32),
    ("red_sand", 16),
)


class LocalRecoveryBranch(Node):
    """Handles low-priority local self-maintenance before active long-horizon goals."""

    def __init__(
        self,
        gateway: VirtualWorldGateway,
        journal: PendingTransactionJournal,
        *,
        food_threshold: int = 14,
        low_health_threshold: float = 10.0,
        enable_auto_sleep: bool = True,
        sleep_radius: int = 16,
        bed_scan_interval: float = 8.0,
        respawn_bind_only: bool = False,
        unstuck: Optional[PhysicalUnstuckBranch] = None,
    ) -> None:
        super().__init__("LocalRecoveryBranch")
        self.gateway = gateway
        self.journal = journal
        self.food_threshold = int(food_threshold)
        self.low_health_threshold = float(low_health_threshold)
        self.enable_auto_sleep = bool(enable_auto_sleep)
        self.sleep_radius = int(sleep_radius)
        self.bed_scan_interval = max(1.0, float(bed_scan_interval))
        self.respawn_bind_only = bool(respawn_bind_only)
        self._swimmer = SurfaceSwimExecutor(gateway.client, journal)
        self._unstuck = unstuck or PhysicalUnstuckBranch(gateway, journal)
        self._last_bed_scan_at: float = 0.0
        self._last_bed_scan_pos: Optional[Tuple[float, float, float]] = None
        self._cached_beds: List[Coord3] = []
        self._swim_consec: int = 0
        self._swim_anchor: Optional[Tuple[float, float, float]] = None
        self._swim_cooldown_until: float = 0.0
        self._shore_goal: Optional[Coord3] = None
        self._shore_scan_after = 0.0
        self._open_water_bearing_idx: int = 0
        self._open_water_bearing_steps: int = 0
        self._open_water_total_steps: int = 0
        self._equip_cooldown_until: Dict[str, float] = {}
        self._armor_craft_after: float = 0.0
        self._declutter_pit: Optional[Coord3] = None
        self._declutter_stand: Optional[Coord3] = None
        self._declutter_stage: str = ""
        self._declutter_queue: List[Tuple[str, int]] = []
        self._declutter_cooldown_until: float = 0.0
        self._declutter_spot_cooldowns: Dict[Coord3, float] = {}
        self._declutter_bury_after: float = 0.0
        self._declutter_last_drop: Optional[Tuple[str, int]] = None
        self._bed_attempts: Dict[Coord3, int] = {}
        self._shelter_craft_after = 0.0
        self._shelter_bench: Optional[Coord3] = None

    def _reset_declutter_state(self) -> None:
        self._declutter_pit = None
        self._declutter_stand = None
        self._declutter_stage = ""
        self._declutter_queue.clear()
        self._declutter_bury_after = 0.0
        self._declutter_last_drop = None

    def _record_declutter_drop_zone(self, bb: Blackboard, pos: Coord3, now: float) -> None:
        raw = bb.get("declutter_drop_zones")
        zones = [
            z for z in (raw if isinstance(raw, list) else [])
            if isinstance(z, (list, tuple)) and len(z) == 3 and float(z[2]) > now
        ]
        zones.append((bb.dimension, (int(pos[0]), int(pos[1]), int(pos[2])), now + 300.0))
        if len(zones) > 16:
            zones = zones[-16:]
        bb.set("declutter_drop_zones", zones, writer=self.name)

    def stop(self, bb: Blackboard) -> None:
        self._reset_declutter_state()
        self._declutter_cooldown_until = 0.0
        self._declutter_spot_cooldowns.clear()
        super().stop(bb)

    def _collect_declutter_batch(self, bb: Blackboard, max_stacks: int = 6) -> List[Tuple[str, int]]:
        """Collect up to max_stacks trash/surplus (item, count) stacks when slots are nearly full."""
        inv = bb.inventory_counts
        raw_items = bb.inventory.get("items") if isinstance(bb.inventory.get("items"), list) else ()
        occupied_slots = max(
            len(raw_items),
            sum((int(v) + 63) // 64 for v in inv.values() if int(v) > 0),
        )
        inv_full_err = str(bb.last_failure_reason or "").endswith(":inventory_full")
        if occupied_slots < 34 and not inv_full_err:
            return []

        batch: List[Tuple[str, int]] = []
        seen: Set[str] = set()

        def _add(item: str, qty: int) -> None:
            if qty > 0 and item not in seen and len(batch) < max_stacks:
                seen.add(item)
                batch.append((item, qty))

        for item in _DECLUTTER_TRASH_ITEMS:
            if inv.get(item, 0) > 0:
                _add(item, min(64, int(inv[item])))

        for item in _DECLUTTER_FILLER_ROCK:
            if inv.get(item, 0) > 0:
                _add(item, min(64, int(inv[item])))

        gravel_keep = 32 if (inv.get("flint_and_steel", 0) > 0 or inv.get("flint", 0) >= 2) else 64
        if inv.get("gravel", 0) > gravel_keep:
            _add("gravel", min(64, int(inv["gravel"]) - gravel_keep))

        for item, keep in _DECLUTTER_BULK_RESERVES:
            if inv.get(item, 0) > keep:
                _add(item, min(64, int(inv[item]) - keep))

        for item in sorted(inv):
            if item.endswith("_sapling") and inv[item] > 2:
                _add(item, min(64, int(inv[item]) - 2))

        cobble = int(inv.get("cobblestone", 0))
        deepslate = int(inv.get("cobbled_deepslate", 0))
        if cobble + deepslate > 192:
            drop_deep = 0
            if deepslate > 64:
                drop_deep = min(64, deepslate - 64, cobble + deepslate - 128)
                _add("cobbled_deepslate", drop_deep)
            if cobble > 128:
                drop_cob = min(64, cobble - 128, (cobble + deepslate - drop_deep) - 128)
                _add("cobblestone", drop_cob)

        if inv.get("stone_pickaxe", 0) > 3:
            _add("stone_pickaxe", 1)
        if inv.get("wooden_pickaxe", 0) > 0 and any(inv.get(t, 0) >= 1 for t in ("stone_pickaxe", "iron_pickaxe", "diamond_pickaxe")):
            _add("wooden_pickaxe", 1)
        if inv.get("wooden_sword", 0) > 0 and any(inv.get(t, 0) >= 1 for t in ("stone_sword", "iron_sword", "diamond_sword")):
            _add("wooden_sword", 1)
        if not batch and (inv_full_err or occupied_slots >= 36):
            # Emergency 1-slot free when 36 slots are mixed with non-trash items so crafting/tools never deadlock
            emergency_order = (
                "dirt", "coarse_dirt", "cobbled_deepslate", "cobblestone", "gravel",
                "sand", "red_sand", "wheat_seeds", "beetroot_seeds", "raw_copper",
                "redstone", "flint", "bone", "string", "feather", "arrow",
            )
            for item in emergency_order:
                cnt = int(inv.get(item, 0))
                if cnt <= 0:
                    continue
                if item in {"cobblestone", "cobbled_deepslate"}:
                    if cnt > 16:
                        _add(item, min(64, cnt - 16))
                        break
                    if inv_full_err:
                        _add(item, min(64, cnt))
                        break
                else:
                    _add(item, min(64, cnt))
                    break
        return batch

    def _find_declutter_pit(self, bb: Blackboard, stand: Coord3) -> Optional[Coord3]:
        """Find a safe adjacent 2-block-deep dry column to bury decluttered items away from pickup range."""
        fx, fy, fz = stand
        candidates: List[Coord3] = [(fx + dx, fy, fz + dz) for dx, dz in _CARDINAL_OFFSETS_2D]
        probe_set: Set[Coord3] = set()
        for cx, cy, cz in candidates:
            probe_set.update(((cx, cy, cz), (cx, cy - 1, cz), (cx, cy - 2, cz), (cx, cy - 3, cz)))
            for sdx, sdz in _CARDINAL_OFFSETS_2D:
                probe_set.add((cx + sdx, cy - 1, cz + sdz))
                probe_set.add((cx + sdx, cy - 2, cz + sdz))
        fetched = self.gateway.prefetch_blocks(bb.dimension, sorted(probe_set), max_age=2.0)

        protected: Set[Coord3] = set()
        for slot in ("protected_cells", "mining_protected_treads"):
            raw = bb.get(slot)
            if raw:
                for c in raw:
                    if isinstance(c, (list, tuple)) and len(c) == 3:
                        protected.add((int(c[0]), int(c[1]), int(c[2])))
        for st in load_owned_stations(bb, self.gateway.db).values():
            if isinstance(st, dict) and st.get("dim") == bb.dimension:
                pos = st.get("pos")
                if isinstance(pos, (list, tuple)) and len(pos) == 3:
                    protected.add((int(pos[0]), int(pos[1]), int(pos[2])))

        has_pick = pick_best_item(bb.inventory_counts, PICKAXE_TIERS) is not None
        forbidden_dig = HAZARD_BLOCKS | LIQUID_BLOCKS | {
            "bedrock", "obsidian", "crafting_table", "furnace", "blast_furnace",
            "smoker", "chest", "trapped_chest", "barrel", "spawner",
        }
        for cx, cy, cz in candidates:
            top = fetched.get((cx, cy, cz))
            if (
                top is None
                or top.name not in PASS_THROUGH_BLOCKS
                or top.name in HAZARD_BLOCKS
                or str(top.properties.get("waterlogged", "")).lower() == "true"
            ):
                continue
            p1 = (cx, cy - 1, cz)
            p2 = (cx, cy - 2, cz)
            p3 = (cx, cy - 3, cz)
            floor = fetched.get(p3)
            if floor is None or floor.name in NON_SOLID_BLOCKS or floor.name in HAZARD_BLOCKS:
                continue
            cell_ok = True
            for p in (p1, p2):
                if p in protected or self.gateway.unreachable.is_blocked(bb.dimension, p, "dig"):
                    cell_ok = False
                    break
                ent = fetched.get(p)
                if (
                    ent is None
                    or ent.name in NON_SOLID_BLOCKS
                    or ent.name in forbidden_dig
                    or ent.name.endswith("_bed")
                    or (ent.name in STABLE_ROCK_BLOCKS and not has_pick)
                ):
                    cell_ok = False
                    break
                for sdx, sdz in _CARDINAL_OFFSETS_2D:
                    nbr = fetched.get((p[0] + sdx, p[1], p[2] + sdz))
                    if nbr is not None and nbr.name in (HAZARD_BLOCKS | LIQUID_BLOCKS):
                        cell_ok = False
                        break
                if not cell_ok:
                    break
            if cell_ok:
                return (cx, cy, cz)
        return None

    def _try_declutter_inventory(self, bb: Blackboard) -> Optional[Status]:
        now = time.monotonic()
        stand = block_coord(bb.pos)
        if self._declutter_stage:
            if (
                self._declutter_stand is None
                or dist3(
                    bb.pos,
                    (self._declutter_stand[0] + 0.5, float(self._declutter_stand[1]), self._declutter_stand[2] + 0.5),
                ) > 1.8
            ):
                self._reset_declutter_state()

        if not self._declutter_stage:
            inv_full_err = str(bb.last_failure_reason or "").endswith(":inventory_full")
            if (not inv_full_err and now < self._declutter_cooldown_until) or now < self._declutter_spot_cooldowns.get(stand, 0.0):
                return None
            batch = self._collect_declutter_batch(bb, max_stacks=6)
            if not batch:
                return None
            pit = self._find_declutter_pit(bb, stand)
            if pit is None:
                self._declutter_spot_cooldowns[stand] = now + 180.0
                if str(bb.last_failure_reason or "").endswith(":inventory_full"):
                    item, cnt = batch[0]
                    bb.last_action_outcome = f"recovery_declutter:{item}x{cnt}"
                    res = self._write_action(
                        bb, "drop", {"item": item, "count": cnt},
                        lambda _i=item, _c=cnt: self.gateway.client.drop(_i, _c),
                    )
                    if res == Status.RUNNING and not bb.get("pending_frozen"):
                        bb.last_failure_reason = ""
                        self._record_declutter_drop_zone(bb, stand, now)
                    return res
                return None
            self._declutter_pit = pit
            self._declutter_stand = stand
            self._declutter_queue = batch
            self._declutter_stage = "dig1"

        assert self._declutter_pit is not None
        cx, fy, cz = self._declutter_pit

        if self._declutter_stage == "dig1":
            p1 = (cx, fy - 1, cz)
            p1_ent = self.gateway.peek_block(bb.dimension, p1)
            t1 = select_dig_tool_for_block(p1_ent.name if p1_ent is not None else None, bb.inventory_counts)
            pl1: Dict[str, Any] = {"pos": list(p1), "collect": False}
            if t1 is not None:
                pl1["tool"] = t1
            bb.last_action_outcome = "recovery_declutter_dig_pit"
            res = self._write_action(
                bb, "dig", pl1,
                lambda _c=p1, _t=t1: self.gateway.client.dig(list(_c), collect=False, tool=_t),
            )
            if res == Status.RUNNING and not bb.get("pending_frozen"):
                self.gateway.write_through_dig(bb.dimension, p1)
                self._declutter_stage = "dig2"
            elif res == Status.FAILURE:
                self.gateway.unreachable.record_failure(bb.dimension, p1, "dig", bb.last_action_outcome)
                self._reset_declutter_state()
                self._declutter_spot_cooldowns[stand] = now + 60.0
            return res

        if self._declutter_stage == "dig2":
            p2 = (cx, fy - 2, cz)
            p2_ent = self.gateway.peek_block(bb.dimension, p2)
            t2 = select_dig_tool_for_block(p2_ent.name if p2_ent is not None else None, bb.inventory_counts)
            pl2: Dict[str, Any] = {"pos": list(p2), "collect": False}
            if t2 is not None:
                pl2["tool"] = t2
            bb.last_action_outcome = "recovery_declutter_dig_pit"
            res = self._write_action(
                bb, "dig", pl2,
                lambda _c=p2, _t=t2: self.gateway.client.dig(list(_c), collect=False, tool=_t),
            )
            if res == Status.RUNNING and not bb.get("pending_frozen"):
                self.gateway.write_through_dig(bb.dimension, p2)
                self._declutter_stage = "look"
            elif res == Status.FAILURE:
                self.gateway.unreachable.record_failure(bb.dimension, p2, "dig", bb.last_action_outcome)
                self._declutter_queue.clear()
                self._declutter_stage = "bury"
                self._declutter_spot_cooldowns[stand] = now + 60.0
            return res

        if self._declutter_stage == "look":
            # Aim at the top opening of the adjacent pit so tossed items clear the rim instead of falling at feet.
            tx, ty, tz = cx + 0.5, float(fy) + 0.25, cz + 0.5
            bb.last_action_outcome = "recovery_declutter_aim_pit"
            res = self._write_action(
                bb, "look", {"x": tx, "y": ty, "z": tz},
                lambda _x=tx, _y=ty, _z=tz: self.gateway.client.look_at(_x, _y, _z),
            )
            if res == Status.RUNNING and not bb.get("pending_frozen"):
                self._declutter_stage = "drop"
            elif res == Status.FAILURE:
                self._declutter_queue.clear()
                self._declutter_stage = "bury"
            return res

        if self._declutter_stage == "drop":
            if self._declutter_last_drop is not None:
                prev_item, prev_have = self._declutter_last_drop
                if int(bb.inventory_counts.get(prev_item, 0)) >= prev_have:
                    self._declutter_queue.clear()
                    self._declutter_stage = "bury"
                    self._declutter_spot_cooldowns[stand] = now + 60.0
            while self._declutter_queue and self._declutter_stage == "drop":
                item, cnt = self._declutter_queue.pop(0)
                have = int(bb.inventory_counts.get(item, 0))
                if have <= 0:
                    continue
                qty = min(cnt, have)
                self._declutter_last_drop = (item, have)
                bb.last_action_outcome = f"recovery_declutter:{item}x{qty}"
                res = self._write_action(
                    bb, "drop", {"item": item, "count": qty},
                    lambda _i=item, _q=qty: self.gateway.client.drop(_i, _q),
                )
                if res == Status.RUNNING and not bb.get("pending_frozen"):
                    self._declutter_bury_after = time.monotonic() + 0.5
                    if str(bb.last_failure_reason or "").endswith(":inventory_full"):
                        bb.last_failure_reason = ""
                if not self._declutter_queue or res == Status.FAILURE:
                    self._declutter_stage = "bury"
                return res
            self._declutter_stage = "bury"

        if self._declutter_stage == "bury":
            rem = self._declutter_bury_after - time.monotonic()
            if rem > 0.0:
                time.sleep(min(0.5, rem))
            p1 = (cx, fy - 1, cz)
            self._record_declutter_drop_zone(bb, p1, time.monotonic())
            cap = pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS)
            self._reset_declutter_state()
            self._declutter_cooldown_until = now + 30.0
            if cap is not None:
                bb.last_action_outcome = f"recovery_declutter_bury:{cap}"
                res = self._write_action(
                    bb, "place", {"item": cap, "pos": list(p1)},
                    lambda _cap=cap, _c=p1: self.gateway.client.place_block(_cap, _c[0], _c[1], _c[2]),
                )
                if res == Status.RUNNING and not bb.get("pending_frozen"):
                    self.gateway.write_through_place(bb.dimension, p1, cap)
                return res
            return None

        return None

    def _find_open_water_bank(self, bb: Blackboard) -> Optional[Coord3]:
        """Find dry footing at the waterline beyond the local shore search."""
        fx, fy, fz = block_coord(bb.pos)
        anchor = bb.get("last_surface_anchor")
        has_anchor = (
            isinstance(anchor, (list, tuple))
            and len(anchor) == 3
            and dist2_xz(bb.pos, anchor) <= 256.0
        )
        groups = (
            ["grass_block", "dirt", "mud", "podzol", "mycelium"],
            ["sand", "red_sand", "gravel", "clay"],
            ["stone", "andesite", "diorite", "granite", "snow_block", "terracotta"],
        )
        for materials in groups:
            blocks = self.gateway.scan_blocks(bb.dimension, materials, radius=40, limit=24)
            floors = [block_coord(row["pos"]) for row in blocks if row.get("pos")]
            floors = sorted(
                (c for c in floors if fy - 1 <= c[1] <= fy + 2),
                key=lambda c: (
                    (c[0] - fx) ** 2 + (c[2] - fz) ** 2
                    + (0.25 * ((c[0] - float(anchor[0])) ** 2 + (c[2] - float(anchor[2])) ** 2) if has_anchor else 0.0)
                ),
            )[:8]
            clearance = [(x, y + dy, z) for x, y, z in floors for dy in (1, 2)]
            fetched = self.gateway.prefetch_blocks(bb.dimension, clearance)
            for x, y, z in floors:
                if all((e := fetched.get((x, y + dy, z))) is not None
                       and e.name in AIR_BLOCKS | {"short_grass", "tall_grass"}
                       and str(e.properties.get("waterlogged")).lower() != "true" for dy in (1, 2)):
                    return x, y + 1, z
        return None

    def _pick_swim_target(self, bb: Blackboard) -> Tuple[float, float, float]:
        """Prefetch 5x3x5 (+headroom) around player and BFS for the nearest reachable standable dry shore cell."""
        fx, fy, fz = block_coord(bb.pos)
        coords = [
            (fx + dx, fy + dy, fz + dz)
            for dx in range(-2, 3)
            for dz in range(-2, 3)
            for dy in (-1, 0, 1, 2)
        ]
        fetched = self.gateway.prefetch_blocks(bb.dimension, coords)

        def is_standable_shore(cand: Coord3) -> bool:
            below = fetched.get((cand[0], cand[1] - 1, cand[2]))
            feet = fetched.get(cand)
            head = fetched.get((cand[0], cand[1] + 1, cand[2]))
            return (
                feet is not None and feet.name in PASS_THROUGH_BLOCKS and feet.name not in HAZARD_BLOCKS
                and (head is None or (head.name in PASS_THROUGH_BLOCKS and head.name not in HAZARD_BLOCKS))
                and below is not None and below.name not in NON_SOLID_BLOCKS and below.name not in HAZARD_BLOCKS
            )

        def is_passable_swim(cell: Coord3) -> bool:
            ent = fetched.get(cell)
            head = fetched.get((cell[0], cell[1] + 1, cell[2]))
            return (
                ent is not None and ent.name in NON_SOLID_BLOCKS and ent.name not in HAZARD_BLOCKS and ent.name != "lava"
                and (head is None or (head.name in NON_SOLID_BLOCKS and head.name not in HAZARD_BLOCKS and head.name != "lava"))
            )

        start: Coord3 = (fx, fy, fz)
        queue: deque[Coord3] = deque([start])
        visited: Set[Coord3] = {start}
        while queue:
            cx, cy, cz = queue.popleft()
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, nz = cx + dx, cz + dz
                if abs(nx - fx) > 2 or abs(nz - fz) > 2:
                    continue
                # Check diagonal climb-up shore (cy + 1) and same-level shore (cy)
                for ny in (cy + 1, cy):
                    if ny < fy - 1 or ny > fy + 1:
                        continue
                    cand = (nx, ny, nz)
                    if cand != start and is_standable_shore(cand):
                        if ny == cy + 1:
                            above_cur = fetched.get((cx, cy + 2, cz))
                            if above_cur is not None and (above_cur.name not in NON_SOLID_BLOCKS or above_cur.name in HAZARD_BLOCKS):
                                continue
                        return (cand[0] + 0.5, float(cand[1]) + 0.5, cand[2] + 0.5)
                nxt = (nx, cy, nz)
                if nxt not in visited and is_passable_swim(nxt):
                    visited.add(nxt)
                    queue.append(nxt)
            if cy + 1 <= fy + 1:
                up = (cx, cy + 1, cz)
                if up not in visited and is_passable_swim(up):
                    visited.add(up)
                    queue.append(up)

        submerged = bool(bb.status.get("submerged"))
        if submerged and (self._shore_goal is None or bb.oxygen <= 10 or fy < self._shore_goal[1] - 2):
            return (bb.pos[0], bb.pos[1] + 2.0, bb.pos[2])
        if self._shore_goal is None and self._swim_consec >= 2 and time.monotonic() >= self._shore_scan_after:
            self._shore_scan_after = time.monotonic() + 20
            self._shore_goal = self._find_open_water_bank(bb)
        if self._shore_goal is not None:
            x, y, z = self._shore_goal
            return (x + .5, float(y), z + .5)
        if bb.oxygen < 16:
            return (bb.pos[0], bb.pos[1] + 2.0, bb.pos[2])
        anchor = bb.get("last_surface_anchor")
        if (
            isinstance(anchor, (list, tuple))
            and len(anchor) == 3
            and 6.0 <= dist2_xz(bb.pos, anchor) <= 256.0
        ):
            return (float(anchor[0]) + 0.5, float(bb.pos[1]) + 1.0, float(anchor[2]) + 0.5)
        if self._open_water_bearing_steps >= 48:
            self._open_water_bearing_idx = (self._open_water_bearing_idx + 2) % len(_SHORE_BEARINGS)
            self._open_water_bearing_steps = 0
        bx, bz = _SHORE_BEARINGS[self._open_water_bearing_idx % len(_SHORE_BEARINGS)]
        self._open_water_bearing_steps += 1
        return (bb.pos[0] + bx * 8.0, bb.pos[1] + 1.0, bb.pos[2] + bz * 8.0)

    def _dig_swim_cell(self, bb: Blackboard, c: Coord3, outcome: str) -> Status:
        bb.last_action_outcome = outcome
        ent = self.gateway.peek_block(bb.dimension, c)
        dig_tool = select_dig_tool_for_block(ent.name if ent is not None else None, bb.inventory_counts)
        payload: Dict[str, Any] = {"pos": list(c), "collect": False}
        if dig_tool is not None:
            payload["tool"] = dig_tool
        res_status = self._write_action(
            bb, "dig", payload,
            lambda _c=c, _t=dig_tool: self.gateway.client.dig(list(_c), collect=False, tool=_t),
        )
        if res_status == Status.RUNNING and not bb.get("pending_frozen"):
            self.gateway.write_through_dig(bb.dimension, c)
        elif res_status == Status.FAILURE:
            self.gateway.unreachable.record_failure(bb.dimension, c, "dig", bb.last_action_outcome)
        return res_status

    def _try_dig_swim_ceiling(self, bb: Blackboard) -> Optional[Status]:
        """If trapped in water beneath a ceiling or riverbank overhang, dig an opening or climb-out step."""
        fx, fy, fz = block_coord(bb.pos)
        for dy in (2, 1):
            c = (fx, fy + dy, fz)
            ent = self.gateway.get_block(bb.dimension, c, allow_fetch=True)
            if (
                ent is not None
                and ent.name not in NON_SOLID_BLOCKS
                and ent.name not in HAZARD_BLOCKS
                and ent.name != "bedrock"
                and not self.gateway.unreachable.is_blocked(bb.dimension, c, "dig")
            ):
                return self._dig_swim_cell(bb, c, "recovery_swim_dig_ceiling")

        bank_coords = [
            (fx + dx, fy + dy, fz + dz)
            for dy in (1, 0, 2)
            for dx, dz in _CARDINAL_OFFSETS_2D
        ]
        has_pickaxe = pick_best_item(bb.inventory_counts, PICKAXE_TIERS) is not None
        probe_coords: List[Coord3] = list(bank_coords) + [
            (fx + dx, fy + 3, fz + dz) for dx, dz in _CARDINAL_OFFSETS_2D
        ]
        if has_pickaxe:
            for dy in (1, 2):
                for dx, dz in _CARDINAL_OFFSETS_2D:
                    cx, cy, cz = fx + dx, fy + dy, fz + dz
                    for ndx, ndy, ndz in _CARDINAL_OFFSETS_3D:
                        probe_coords.append((cx + ndx, cy + ndy, cz + ndz))
        bank_fetched = self.gateway.prefetch_blocks(bb.dimension, probe_coords)

        def _has_dry_headroom_above(cell: Coord3) -> bool:
            above = bank_fetched.get((cell[0], cell[1] + 1, cell[2]))
            return (
                above is not None
                and above.name in PASS_THROUGH_BLOCKS
                and above.name not in WATER_BLOCKS
                and above.name not in HAZARD_BLOCKS
            )

        for c in bank_coords:
            if not _has_dry_headroom_above(c):
                continue
            ent = bank_fetched.get(c)
            if (
                ent is not None
                and ent.name in _WATER_BANK_DIG_BLOCKS
                and ent.name not in NON_SOLID_BLOCKS
                and ent.name not in HAZARD_BLOCKS
                and not self.gateway.unreachable.is_blocked(bb.dimension, c, "dig")
            ):
                return self._dig_swim_cell(bb, c, "recovery_swim_dig_bank")

        if has_pickaxe:
            hard_candidates: List[Tuple[int, int, Coord3]] = []
            for dy in (1, 2):
                for dx, dz in _CARDINAL_OFFSETS_2D:
                    c = (fx + dx, fy + dy, fz + dz)
                    if not _has_dry_headroom_above(c):
                        continue
                    ent = bank_fetched.get(c)
                    if (
                        ent is None
                        or ent.name not in STABLE_ROCK_BLOCKS
                        or ent.name in HAZARD_BLOCKS
                        or ent.name in {"bedrock", "obsidian"}
                        or self.gateway.unreachable.is_blocked(bb.dimension, c, "dig")
                    ):
                        continue
                    if any(
                        (nbr := bank_fetched.get((c[0] + ndx, c[1] + ndy, c[2] + ndz))) is not None
                        and nbr.name in HAZARD_BLOCKS
                        for ndx, ndy, ndz in _CARDINAL_OFFSETS_3D
                    ):
                        continue
                    above = bank_fetched.get((c[0], c[1] + 1, c[2]))
                    has_headroom = 0 if (above is not None and above.name in NON_SOLID_BLOCKS) else 1
                    hard_candidates.append((0 if dy == 1 else 1, has_headroom, c))
            hard_candidates.sort(key=lambda item: (item[0], item[1]))
            if hard_candidates:
                return self._dig_swim_cell(bb, hard_candidates[0][2], "recovery_swim_dig_bank")
        return None

    def _try_plug_water(self, bb: Blackboard) -> Optional[Status]:
        """Plug adjacent or feet water cells with scaffold blocks to kill flow and pillar out."""
        scaffold = pick_best_item(bb.inventory_counts, SCAFFOLD_BLOCKS)
        if scaffold is None:
            return None
        fx, fy, fz = block_coord(bb.pos)
        candidates: List[Coord3] = [
            (fx + dx, fy + dy, fz + dz)
            for dy in (0, 1)
            for dx, dz in _CARDINAL_OFFSETS_2D
        ]
        candidates.append((fx, fy, fz))
        probe_coords: List[Coord3] = []
        for c in candidates:
            probe_coords.append(c)
            for ndx, ndy, ndz in _CARDINAL_OFFSETS_3D:
                probe_coords.append((c[0] + ndx, c[1] + ndy, c[2] + ndz))
        fetched = self.gateway.prefetch_blocks(bb.dimension, probe_coords, max_age=0.0)

        for cell in candidates:
            if self.gateway.unreachable.is_blocked(bb.dimension, cell, "place"):
                continue
            ent = fetched.get(cell)
            if ent is None or ent.name not in WATER_BLOCKS:
                continue
            nbrs = [fetched.get((cell[0] + ndx, cell[1] + ndy, cell[2] + ndz)) for ndx, ndy, ndz in _CARDINAL_OFFSETS_3D]
            if any(nbr is not None and nbr.name in HAZARD_BLOCKS for nbr in nbrs):
                continue
            if not any(nbr is not None and nbr.name not in NON_SOLID_BLOCKS for nbr in nbrs):
                continue
            bb.last_action_outcome = "recovery_swim_plug_water"
            res_status = self._write_action(
                bb, "place", {"item": scaffold, "pos": list(cell)},
                lambda _s=scaffold, _c=cell: self.gateway.client.place_block(_s, _c[0], _c[1], _c[2]),
            )
            if res_status == Status.RUNNING and not bb.get("pending_frozen"):
                self.gateway.write_through_place(bb.dimension, cell, scaffold)
            elif res_status == Status.FAILURE:
                self.gateway.unreachable.record_failure(bb.dimension, cell, "place", bb.last_action_outcome)
            return res_status
        return None

    def _find_nearby_beds(self, bb: Blackboard) -> List[Coord3]:
        """Return cached nearby beds, running typed gateway scan at most once per bed_scan_interval (or 6m move)."""
        now = time.monotonic()
        moved_far = (
            self._last_bed_scan_pos is None
            or dist3(bb.pos, self._last_bed_scan_pos) >= 6.0
        )
        if moved_far or (now - self._last_bed_scan_at) >= self.bed_scan_interval:
            rows = self.gateway.scan_blocks(
                bb.dimension,
                list(BED_BLOCKS),
                radius=self.sleep_radius,
                limit=8,
            )
            found: List[Coord3] = []
            for row in rows:
                bpos = row.get("pos")
                if isinstance(bpos, list) and len(bpos) == 3:
                    found.append((int(bpos[0]), int(bpos[1]), int(bpos[2])))
            self._cached_beds = found
            self._last_bed_scan_at = now
            self._last_bed_scan_pos = bb.pos

        valid = [
            c for c in self._cached_beds
            if dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)) <= self.sleep_radius + 2.0
            and not self.gateway.unreachable.is_blocked(bb.dimension, c, "sleep")
        ]
        valid.sort(key=lambda c: dist3(bb.pos, (c[0] + 0.5, c[1] + 0.5, c[2] + 0.5)))
        return valid

    def _best_food(self, counts: Dict[str, int]) -> Optional[str]:
        avail = [(val, name) for name, val in FOOD_ITEMS.items() if counts.get(name, 0) > 0]
        if not avail:
            return None
        avail.sort(reverse=True)
        return avail[0][1]

    def _shelter_shield_recipe(self, bb: Blackboard) -> Optional[str]:
        inv = bb.inventory_counts
        if (bb.health > 8 or bb.shield_equipped or inv.get("shield") or not inv.get("iron_ingot")
                or not (inv.get("crafting_table") or self._shelter_bench)):
            return None
        if not any(e.get("name") in RANGED_MOBS and isinstance(e.get("pos"), (tuple, list))
                   and len(e["pos"]) == 3 and dist3(bb.pos, e["pos"]) <= 16 for e in bb.entities):
            return None
        planks = sum(inv.get(p, 0) for p in PLANK_ITEMS)
        if planks >= 6:
            return "shield"
        if planks + 4 * sum(inv.get(log, 0) for log in LOG_BLOCKS) >= 6:
            log = pick_best_item(inv, sorted(LOG_BLOCKS))
            if log:
                return log.removesuffix("_log") + "_planks"
        return None

    def _prepare_shelter_workbench(self, bb: Blackboard, *, collect_only: bool = False) -> None:
        inv = bb.inventory_counts
        if time.monotonic() < self._shelter_craft_after:
            return
        armed = any(n and item.endswith(("_sword", "_axe")) for item, n in inv.items())
        shield_recipe = self._shelter_shield_recipe(bb) if armed and not collect_only else None
        if self._shelter_bench is not None:
            pos = self._shelter_bench
            if dist3(bb.pos, pos) > 4.0:
                return
            block = self.gateway.get_block(bb.dimension, pos, max_age=1.0)
            if block is None:
                return
            if block.name != "crafting_table":
                clear_owned_station(bb, self.gateway.db, "crafting_table", writer=self.name, shelter=True)
                self._shelter_bench = None
                return
            if (armed and not shield_recipe) or collect_only:
                bb.last_action_outcome = "shelter_recover_workbench"
                res = self._write_action(bb, "dig", {"pos": list(pos), "collect": True}, lambda: self.gateway.client.dig(pos))
                if res == Status.RUNNING and not bb.get("pending_frozen"):
                    self.gateway.write_through_dig(bb.dimension, pos)
                    clear_owned_station(bb, self.gateway.db, "crafting_table", writer=self.name, shelter=True)
                    self._shelter_bench = None
                else:
                    self._shelter_craft_after = time.monotonic() + 60.0
                return
            item = shield_recipe or ("stone_sword" if inv.get("stick") else "stick")
        elif shield_recipe:
            if shield_recipe == "shield":
                self._place_sheltered_workbench(bb)
                return
            item = shield_recipe
        elif armed or max(inv.get("cobblestone", 0), inv.get("cobbled_deepslate", 0)) < 2:
            return
        elif inv.get("crafting_table"):
            if inv.get("stick"):
                self._place_sheltered_workbench(bb)
                return
            item = "stick"
        elif any(inv.get(plank, 0) >= 4 for plank in PLANK_ITEMS):
            item = "crafting_table"
        else:
            log = pick_best_item(inv, sorted(LOG_BLOCKS))
            if not log:
                return
            item = log.removesuffix("_log") + "_planks"
        if item == "stick" and not any(inv.get(p, 0) >= 2 for p in PLANK_ITEMS):
            log = pick_best_item(inv, sorted(LOG_BLOCKS))
            if not log:
                return
            item = log.removesuffix("_log") + "_planks"
        bb.last_action_outcome = f"shelter_craft:{item}"
        res = self._write_action(bb, "craft", {"item": item, "count": 1}, lambda: self.gateway.client.craft(item, 1))
        if res == Status.FAILURE:
            self._shelter_craft_after = time.monotonic() + 60.0

    def _place_sheltered_workbench(self, bb: Blackboard) -> None:
        x, y, z = block_coord(bb.pos)
        for dx, dz in _CARDINAL_OFFSETS_2D:
            cx, cz = x + dx, z + dz
            pos = (cx, y, cz)
            if pos in (bb.get("protected_cells") or ()):
                continue
            shell = [(cx, y - 1, cz), (cx, y + 1, cz), (cx + dx, y, cz + dz),
                     (cx + dz, y, cz - dx), (cx - dz, y, cz + dx)]
            blocks = self.gateway.prefetch_blocks(bb.dimension, [pos, *shell], max_age=2.0)
            if any((entry := blocks.get(c)) is None or entry.name not in STABLE_ROCK_BLOCKS for c in shell):
                continue
            target = blocks.get(pos)
            if target is None:
                continue
            if target.name in STABLE_ROCK_BLOCKS:
                if not any(bb.inventory_counts.get(pick) for pick in PICKAXE_TIERS):
                    continue
                dig_tool = select_dig_tool_for_block(target.name, bb.inventory_counts)
                payload: Dict[str, Any] = {"pos": list(pos), "collect": True}
                if dig_tool is not None:
                    payload["tool"] = dig_tool
                bb.last_action_outcome = "shelter_cut_workbench_space"
                res = self._write_action(
                    bb, "dig", payload,
                    lambda _p=pos, _t=dig_tool: self.gateway.client.dig(_p, tool=_t),
                )
                if res == Status.RUNNING and not bb.get("pending_frozen"):
                    self.gateway.write_through_dig(bb.dimension, pos)
                    return
            elif target.name in AIR_BLOCKS:
                bb.last_action_outcome = "shelter_place_workbench"
                res = self._write_action(bb, "place", {"pos": list(pos), "item": "crafting_table"},
                                         lambda: self.gateway.client.place_block("crafting_table", *pos))
                if res == Status.RUNNING and not bb.get("pending_frozen"):
                    self.gateway.write_through_place(bb.dimension, pos, "crafting_table")
                    save_owned_station(bb, self.gateway.db, "crafting_table", bb.dimension, pos, writer=self.name, shelter=True)
                    self._shelter_bench = pos
                    return
            else:
                continue
            break
        self._shelter_craft_after = time.monotonic() + 30.0

    def _write_action(self, bb: Blackboard, endpoint: str, payload: Dict[str, Any], fn: Any) -> Status:
        tx_id = self.journal.begin_write(endpoint, payload, dimension=bb.dimension, pos=bb.pos)
        bb.writes_this_tick += 1
        try:
            fn()
        except APIError as err:
            if err.details.get("action_state") == "unknown":
                self.journal.resolve_write(tx_id, "unknown", details={"code": err.code, "message": err.message})
                self.gateway.invalidate_unknown_radius(bb.dimension, block_coord(bb.pos))
                bb.set("pending_frozen", True, writer=self.name)
                bb.last_action_outcome = "recovery_unknown"
                return Status.RUNNING
            self.journal.resolve_write(tx_id, "failed_known", details={"code": err.code})
            bb.last_action_outcome = f"recovery_failed:{err.code}"
            return Status.FAILURE
        self.journal.resolve_write(tx_id, "confirmed")
        return Status.RUNNING

    def _try_auto_equip(self, bb: Blackboard) -> Optional[Status]:
        """Auto-equip strictly better armor piece or offhand shield using L0 domain tables."""
        now = time.monotonic()
        armor_state = bb.inventory.get("armor") if isinstance(bb.inventory.get("armor"), dict) else {}
        suffix_by_inv_key = {"head": "_helmet", "chest": "_chestplate", "legs": "_leggings", "feet": "_boots"}

        for inv_key, suffix in suffix_by_inv_key.items():
            cur_piece = armor_state.get(inv_key)
            cur_name = cur_piece.get("name", "") if isinstance(cur_piece, dict) else ""
            cur_rank = next((r for mat, r in ARMOR_RANK.items() if cur_name.startswith(mat + "_")), 0)
            best_name: Optional[str] = None
            best_rank = cur_rank
            for item_name, cnt in bb.inventory_counts.items():
                if cnt > 0 and item_name.endswith(suffix) and now >= self._equip_cooldown_until.get(item_name, 0.0):
                    rank = next((r for mat, r in ARMOR_RANK.items() if item_name.startswith(mat + "_")), 0)
                    if rank > best_rank:
                        best_rank = rank
                        best_name = item_name
            if best_name is not None:
                equip_slot = ARMOR_EQUIP_SLOT_BY_INVENTORY_KEY[inv_key]
                bb.last_action_outcome = f"recovery_equip:{best_name}"
                res = self._write_action(
                    bb, "equip", {"item": best_name, "slot": equip_slot},
                    lambda bn=best_name, es=equip_slot: self.gateway.client.equip(bn, slot=es),
                )
                if res == Status.FAILURE:
                    self._equip_cooldown_until[best_name] = now + 10.0
                return res

        offhand = bb.inventory.get("offhand")
        off_name = offhand.get("name", "") if isinstance(offhand, dict) else ""
        if off_name != "shield" and bb.inventory_counts.get("shield", 0) > 0 and now >= self._equip_cooldown_until.get("shield", 0.0):
            bb.last_action_outcome = "recovery_equip:shield"
            res = self._write_action(
                bb, "equip", {"item": "shield", "slot": "off-hand"},
                lambda: self.gateway.client.equip("shield", slot="off-hand"),
            )
            if res == Status.FAILURE:
                self._equip_cooldown_until["shield"] = now + 10.0
            return res
        return None

    def _try_craft_surplus_iron_armor(self, bb: Blackboard) -> Optional[Status]:
        """Craft missing iron armor pieces only after iron_pickaxe, bucket, and shield needs are met."""
        now = time.monotonic()
        if now < self._armor_craft_after or bb.writes_this_tick >= 1:
            return None
        inv = bb.inventory_counts
        if (
            not any(inv.get(p, 0) > 0 for p in ("iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe"))
            or not any(inv.get(b, 0) > 0 for b in ("bucket", "water_bucket", "lava_bucket"))
            or not (bb.shield_equipped or inv.get("shield", 0) > 0)
        ):
            return None
        reserve = 0 if any(inv.get(p, 0) > 0 for p in ("diamond_pickaxe", "netherite_pickaxe")) else 3
        iron_ingots = int(inv.get("iron_ingot", 0))
        if iron_ingots < 4 + reserve:
            return None

        armor_state = bb.inventory.get("armor") if isinstance(bb.inventory.get("armor"), dict) else {}
        iron_rank = ARMOR_RANK["iron"]
        plan: Tuple[Tuple[str, str, str, int], ...] = (
            ("chest", "_chestplate", "iron_chestplate", 8),
            ("legs", "_leggings", "iron_leggings", 7),
            ("head", "_helmet", "iron_helmet", 5),
            ("feet", "_boots", "iron_boots", 4),
        )
        target_piece: Optional[str] = None
        for inv_key, suffix, piece, cost in plan:
            cur = armor_state.get(inv_key)
            cur_name = cur.get("name", "") if isinstance(cur, dict) else ""
            cur_rank = next((r for mat, r in ARMOR_RANK.items() if cur_name.startswith(mat + "_")), 0)
            carried_rank = max(
                (
                    next((r for mat, r in ARMOR_RANK.items() if item.startswith(mat + "_")), 0)
                    for item, cnt in inv.items()
                    if cnt > 0 and item.endswith(suffix)
                ),
                default=0,
            )
            if max(cur_rank, carried_rank) >= iron_rank:
                continue
            if iron_ingots >= cost + reserve:
                target_piece = piece
                break
        if target_piece is None:
            return None

        has_nearby_table = False
        owned_tbl = load_owned_stations(bb, self.gateway.db).get("crafting_table")
        if isinstance(owned_tbl, dict) and owned_tbl.get("dim") == bb.dimension:
            tpos = owned_tbl.get("pos")
            if isinstance(tpos, (list, tuple)) and len(tpos) == 3 and dist3(bb.pos, (tpos[0] + 0.5, tpos[1] + 0.5, tpos[2] + 0.5)) <= 4.0:
                blk = self.gateway.get_block(bb.dimension, (int(tpos[0]), int(tpos[1]), int(tpos[2])), allow_fetch=True)
                has_nearby_table = blk is not None and blk.name == "crafting_table"
        if not has_nearby_table:
            rows = self.gateway.scan_blocks(bb.dimension, ["crafting_table"], radius=4, limit=1)
            has_nearby_table = bool(rows)
        if not has_nearby_table:
            self._armor_craft_after = now + 15.0
            return None

        bb.last_action_outcome = f"recovery_craft_armor:{target_piece}"
        res = self._write_action(
            bb, "craft", {"item": target_piece, "count": 1},
            lambda _p=target_piece: self.gateway.client.craft(_p, 1),
        )
        if res == Status.FAILURE or bb.get("pending_frozen"):
            self._armor_craft_after = now + 20.0
        return res

    def update(self, bb: Blackboard) -> Status:
        st = bb.status
        in_water = bool(st.get("in_water") or st.get("submerged"))
        on_ground = bool(st.get("on_ground", False))
        mining_shore = bb.get("mining_shore_goal")
        if mining_shore is not None and mining_shore != (bb.dimension, bb.active_goal_name):
            bb.set("mining_shore_goal", None, writer=self.name)
            mining_shore = None
        if mining_shore is not None and not in_water:
            if st.get("on_ground") is False:
                bb.last_action_outcome = "recovery_wait_for_shore_landing"
                return Status.RUNNING
            bb.set("mining_shore_goal", None, writer=self.name)
            mining_shore = None
        if in_water:
            dry_streak = 0
            bb.set("last_wet_at", time.monotonic(), writer=self.name)
        elif on_ground:
            dry_streak = int(bb.get("dry_footing_streak", 0) or 0) + 1
        else:
            dry_streak = int(bb.get("dry_footing_streak", 0) or 0)
        bb.set("dry_footing_streak", dry_streak, writer=self.name)

        # 0) Auto-equip best armor / offhand shield when not drowning
        if not (in_water and (bool(st.get("submerged")) or bb.oxygen < 16)):
            equip_res = self._try_auto_equip(bb)
            if equip_res is not None:
                return equip_res
            armor_craft_res = self._try_craft_surplus_iron_armor(bb)
            if armor_craft_res is not None:
                return armor_craft_res

        # 1) Urgent eating when hungry or low health
        needs_regeneration = needs_food_to_regenerate(bb.health, bb.food)
        if bb.food <= self.food_threshold or needs_regeneration or (bb.health <= self.low_health_threshold and bb.food < 20):
            food = self._best_food(bb.inventory_counts)
            if food is not None:
                bb.last_action_outcome = f"recovery_eat:{food}"
                return self._write_action(
                    bb, "use_item", {"item": food},
                    lambda: self.gateway.client.use_item(food),
                )

        owned = load_owned_stations(bb, self.gateway.db).get("crafting_table", {})
        self._shelter_bench = tuple(owned["pos"]) if owned.get("shelter") and owned.get("dim") == bb.dimension else None
        burrow_entered = bb.get("burrow_entered_mono")
        burrow_age = (time.monotonic() - float(burrow_entered)) if burrow_entered is not None else 0.0
        tod = int(st.get("time_of_day", 1000)) % 24000
        is_night = bb.dimension == "overworld" and (12541 <= tod <= 23458)
        night_shelter_hold = bool(bb.get("night_shelter_hold_until_dawn")) and is_night and burrow_age < 360.0
        if bb.get("in_sealed_burrow") and burrow_age >= 90.0 and not night_shelter_hold:
            bb.set("shelter_wait_credit_exhausted", True, writer=self.name)
        if (
            not in_water
            and bb.get("in_sealed_burrow")
            and bb.get("sealed_burrow_cap")
            and not bb.get("shelter_wait_credit_exhausted")
            and (burrow_age < 90.0 or night_shelter_hold)
            and not bb.get("unstuck_needed")
        ):
            if self._declutter_stage or str(bb.last_failure_reason or "").endswith(":inventory_full"):
                declutter_res = self._try_declutter_inventory(bb)
                if declutter_res is not None:
                    return declutter_res
            bb.last_action_outcome = "waiting_in_shelter"
            self._prepare_shelter_workbench(bb)
            return Status.RUNNING
        if self._shelter_bench is not None and not in_water:
            self._prepare_shelter_workbench(bb, collect_only=True)
            if bb.writes_this_tick:
                return Status.RUNNING
        if not in_water:
            declutter_res = self._try_declutter_inventory(bb)
            if declutter_res is not None:
                return declutter_res

        # 2) Water shore buoyancy: escape drowning or do a bounded shore-hop without starving AI replan
        if not in_water:
            self._shore_goal = None
            self._shore_scan_after = 0.0
            self._swim_consec = 0
            self._swim_anchor = None
            self._open_water_bearing_steps = 0
            self._open_water_total_steps = 0
            self._swimmer.reset()
        else:
            needs_air = bool(st.get("submerged")) or bb.oxygen < 16
            critically_drowning = bb.oxygen < 8
            now = time.monotonic()
            if critically_drowning or (now >= self._swim_cooldown_until and (needs_air or mining_shore or not bb.active_goal_name)):
                if self._swim_anchor is None:
                    self._swim_anchor = bb.pos
                stalled_in_water = (
                    (self._swim_consec >= 2 and dist3(bb.pos, self._swim_anchor) < 1.2)
                    or (self._swim_consec >= 5 and dist3(bb.pos, self._swim_anchor) < 2.2)
                )
                if self._shore_goal is not None and self._swim_consec >= 12:
                    x, y, z = self._shore_goal
                    bank = (x + .5, float(y), z + .5)
                    if dist3(self._swim_anchor, bank) - dist3(bb.pos, bank) >= 2.0:
                        self._swim_consec = 0
                        self._swim_anchor = bb.pos
                    else:
                        self._shore_goal = None
                elif self._swim_consec >= 12 and dist3(bb.pos, self._swim_anchor) >= 2.0:
                    self._swim_consec = 0
                    self._swim_anchor = bb.pos
                if stalled_in_water:
                    self._shore_goal = None
                    dig_res = self._try_dig_swim_ceiling(bb)
                    if dig_res is not None:
                        if dig_res == Status.RUNNING:
                            self._swim_consec = 0
                            self._swim_anchor = bb.pos
                        return dig_res
                    plug_res = self._try_plug_water(bb)
                    if plug_res is not None:
                        if plug_res == Status.RUNNING:
                            self._swim_consec = 0
                            self._swim_anchor = bb.pos
                        return plug_res
                    self._open_water_bearing_idx = (self._open_water_bearing_idx + 2) % len(_SHORE_BEARINGS)
                    self._open_water_bearing_steps = 0
                if not critically_drowning and ((stalled_in_water and self._swim_consec >= 3) or (not needs_air and self._open_water_total_steps >= 48)):
                    # Yield to PhysicalUnstuckBranch & briefly lock LLM replanning until dry footing returns
                    self._swim_cooldown_until = now + 8.0
                    bb.set("mining_shore_goal", None, writer=self.name)
                    bb.set("mining_shore_cooldown_until", now + 8.0, writer=self.name)
                    self._swim_consec = 0
                    self._swim_anchor = None
                    self._open_water_total_steps = 0
                    bb.set("unstuck_needed", True, writer=self.name)
                    if int(bb.get("unstuck_level", 0) or 0) <= 0:
                        bb.set("unstuck_level", 1, writer=self.name)
                    bb.set("water_replan_lock_until", now + 6.0, writer=self.name)
                    bb.last_action_outcome = "recovery_swim_yield"
                    return Status.FAILURE
                target_pos = self._pick_swim_target(bb)
                res = self._swimmer.swim_step(target_pos, st)
                bb.writes_this_tick += 1
                self._swim_consec += 1
                self._open_water_total_steps += 1
                if res.status == "UNKNOWN":
                    bb.set("pending_frozen", True, writer=self.name)
                bb.last_action_outcome = f"recovery_swim:{res.status.lower()}"
                return Status.RUNNING

        # 3) Descend from leaves without damaging a wounded player.
        fx, fy, fz = block_coord(bb.pos)
        below = self.gateway.get_block(bb.dimension, (fx, fy - 1, fz), allow_fetch=True)
        if below is not None and below.name in LEAF_BLOCKS:
            column = [(fx, fy - d, fz) for d in range(2, 7)]
            fetched = self.gateway.prefetch_blocks(bb.dimension, column)
            sub_block = fetched.get((fx, fy - 2, fz))
            safe_tree_step = sub_block is not None and sub_block.name in (LEAF_BLOCKS | LOG_BLOCKS)
            if safe_tree_step or self._unstuck.canopy_drop_depth(bb, (fx, fy, fz), fetched, start_d=2) is not None:
                bb.last_action_outcome = "recovery_canopy_descend"
                res_status = self._write_action(
                    bb, "dig", {"pos": [fx, fy - 1, fz]},
                    lambda: self.gateway.client.dig([fx, fy - 1, fz], collect=False),
                )
                if res_status == Status.RUNNING and not bb.get("pending_frozen"):
                    self.gateway.write_through_dig(bb.dimension, (fx, fy - 1, fz))
                return res_status
            # Move toward a trunk or a lower ledge instead of breaking the leaf underfoot.
            lateral_res = self._unstuck.try_canopy_lateral_to_trunk(bb)
            if lateral_res is not None:
                return lateral_res
        elif below is not None and below.name in LOG_BLOCKS:
            trunk_probe = [(fx, fy - 2, fz)] + [
                (fx + dx, fy - d, fz + dz)
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
                for d in (1, 2)
            ]
            fetched_t = self.gateway.prefetch_blocks(bb.dimension, trunk_probe)
            sub_log = fetched_t.get((fx, fy - 2, fz))
            if sub_log is not None and sub_log.name in LOG_BLOCKS:
                has_low_step = any(
                    (ent := fetched_t.get((fx + dx, fy - d, fz + dz))) is not None
                    and ent.name not in NON_SOLID_BLOCKS
                    and ent.name not in LEAF_BLOCKS
                    for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
                    for d in (1, 2)
                )
                if not has_low_step:
                    trunk_res = self._unstuck.try_canopy_lateral_to_trunk(bb)
                    if trunk_res is not None:
                        return trunk_res

        # 4) Opportunistic auto-sleep / respawn-point bind using cached/throttled typed gateway bed scan
        if self.enable_auto_sleep and not st.get("is_sleeping", False):
            tod = int(st.get("time_of_day", 1000)) % 24000
            if self.respawn_bind_only:
                if bb.dimension != "overworld" or bool(bb.get("bed_spawn_bound")):
                    return Status.FAILURE
            elif not (12541 <= tod <= 23458):
                return Status.FAILURE
            beds = self._find_nearby_beds(bb)
            if beds:
                bed_coord = beds[0]
                bpos = list(bed_coord)
                attempts = self._bed_attempts.get(bed_coord, 0) + 1
                self._bed_attempts[bed_coord] = attempts
                if attempts > 4:
                    self._bed_attempts.pop(bed_coord, None)
                    self.gateway.unreachable.record_failure(
                        bb.dimension, bed_coord, "sleep", "bed_approach_stalled", threshold=1,
                    )
                    return Status.FAILURE
                dist = math.dist(bb.pos, (bpos[0] + 0.5, bpos[1] + 0.5, bpos[2] + 0.5))
                if dist > 2.5:
                    bb.last_action_outcome = "recovery_approach_bed"
                    res = self._write_action(
                        bb, "move_to", {"x": bpos[0], "y": bpos[1], "z": bpos[2], "range": 2.0},
                        lambda: self.gateway.client.move_to(bpos[0], bpos[1], bpos[2], range=2.0, timeout_ms=8000),
                    )
                    if res == Status.FAILURE:
                        self.gateway.unreachable.record_failure(bb.dimension, bed_coord, "sleep", "approach_failed")
                    return res
                bb.last_action_outcome = "recovery_bind_respawn" if self.respawn_bind_only else "recovery_sleep"
                res = self._write_action(
                    bb, "interact", {"pos": bpos},
                    lambda: self.gateway.client.interact(pos=bpos),
                )
                if res == Status.FAILURE:
                    self.gateway.unreachable.record_failure(bb.dimension, bed_coord, "sleep", "interact_failed")
                elif self.respawn_bind_only and res == Status.RUNNING and not bb.get("pending_frozen"):
                    bb.set("bed_spawn_bound", (bb.dimension, bed_coord), writer=self.name)
                    if self.gateway.db is not None and hasattr(self.gateway.db, "save_landmark"):
                        self.gateway.db.save_landmark(bb.dimension, "spawn_bed", "latest", bed_coord)
                    self.gateway.unreachable.record_failure(
                        bb.dimension, bed_coord, "sleep", "respawn_bound", threshold=1,
                    )
                return res

        return Status.FAILURE
