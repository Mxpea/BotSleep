"""L4 CompetitionScheduler: non-serial PPM + UnlockSynergy + TimeFit + 24m OpportunisticHit + FailureDecay."""

from __future__ import annotations

import math
import time
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from v2.bt.blackboard import Blackboard
from v2.domain import BED_BLOCKS, FOOD_ITEMS, HOSTILE_MOBS, PASSIVE_ANIMALS, dist3
from v2.tasks.acquire import _has_pickaxe_tier
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition.graph import ADVANCEMENT_GRAPH, can_prepare_sniper_duel, unlocked_capability_fanout
from v2.tasks.competition.manager import CompetitionManager


_TIME_FIT_WINDOW = 0.85
_MINING_PRIORITY_BOOST: Dict[str, float] = {
    "minecraft:story/smelt_iron": 2.4,
    "minecraft:story/iron_tools": 3.0,
    "minecraft:story/obtain_armor": 2.8,
    "minecraft:story/mine_diamond": 3.2,
    "minecraft:story/shiny_gear": 2.8,
    "minecraft:story/form_obsidian": 1.8,
    "minecraft:story/lava_bucket": 1.1,
}
_UNDERGROUND_CORE_REMAINING: FrozenSet[str] = frozenset({
    "minecraft:story/obtain_armor",
    "minecraft:story/mine_diamond",
    "minecraft:story/shiny_gear",
})
# Advancements requiring rare/specific world entities/features that should ONLY rank high when seen nearby or mats already held
_ENTITY_GATED_ADVANCEMENTS: FrozenSet[str] = frozenset({
    "minecraft:husbandry/breed_an_animal",
    "minecraft:husbandry/tame_an_animal",
    "minecraft:husbandry/make_a_sign_glow",
    "minecraft:husbandry/tactical_fishing",
    "minecraft:husbandry/axolotl_in_a_bucket",
    "minecraft:husbandry/safely_harvest_honey",
    "minecraft:husbandry/wax_on",
    "minecraft:husbandry/wax_off",
    "minecraft:husbandry/ride_a_boat_with_a_goat",
    "minecraft:adventure/brush_armadillo",
    "minecraft:adventure/spyglass_at_parrot",
    "minecraft:adventure/spyglass_at_ghast",
    "minecraft:adventure/sniper_duel",
    "minecraft:adventure/ol_betsy",
    "minecraft:adventure/shoot_arrow",
    "minecraft:story/deflect_arrow",
    "minecraft:nether/distract_piglin",
})
_ULTRA_RARE_ENTITY_ADVANCEMENTS: FrozenSet[str] = frozenset({
    "minecraft:husbandry/ride_a_boat_with_a_goat",
    "minecraft:adventure/sniper_duel",
    "minecraft:adventure/brush_armadillo",
    "minecraft:adventure/spyglass_at_parrot",
})
_SURFACE_COMBAT_ADVANCEMENTS: FrozenSet[str] = frozenset({
    "minecraft:adventure/kill_a_mob",
    "minecraft:story/deflect_arrow",
    "minecraft:adventure/shoot_arrow",
    "minecraft:adventure/ol_betsy",
    "minecraft:adventure/sniper_duel",
})
_SPINE_STAGE_0: FrozenSet[str] = frozenset({
    "minecraft:story/mine_stone",
    "minecraft:story/upgrade_tools",
    "minecraft:husbandry/plant_seed",
})
_SPINE_STAGE_1: FrozenSet[str] = frozenset({
    "minecraft:story/smelt_iron",
    "minecraft:story/iron_tools",
    "minecraft:story/obtain_armor",
})
_SPINE_STAGE_2: FrozenSet[str] = frozenset({
    "minecraft:story/mine_diamond",
    "minecraft:story/shiny_gear",
})
_SPINE_STAGE_3: FrozenSet[str] = frozenset({
    "minecraft:story/enchant_item",
    "minecraft:story/deflect_arrow",
    "minecraft:story/lava_bucket",
    "minecraft:story/form_obsidian",
    "minecraft:story/enter_the_nether",
})


def _horizon_candidate_cls():
    from v2.planner.horizon_selector import HorizonCandidate

    return HorizonCandidate


class CompetitionScheduler:
    """Computes dynamic non-serial PPM priority across all eligible advancements."""

    def __init__(self, catalogue: TaskCatalogue, competition: CompetitionManager) -> None:
        self.catalogue = catalogue
        self.competition = competition

    @staticmethod
    def owned_capabilities(bb: Blackboard, completed: Set[str]) -> Set[str]:
        """Return capabilities backed by the supplied inventory and advancement snapshots."""
        inv = bb.inventory_counts
        caps: Set[str] = set()
        if inv.get("cobblestone", 0) > 0 or inv.get("stone_pickaxe", 0) > 0:
            caps.add("stone_avail")
        if any(inv.get(t, 0) > 0 for t in ("stone_pickaxe", "iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe")):
            caps.add("stone_pick")
        if any(inv.get(t, 0) > 0 for t in ("iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe")):
            caps.add("iron_pick")
        if inv.get("diamond_pickaxe", 0) > 0 or inv.get("netherite_pickaxe", 0) > 0:
            caps.add("diamond_pick")
        if inv.get("iron_ingot", 0) > 0 or "minecraft:story/smelt_iron" in completed:
            caps.add("iron_ingot")
        if inv.get("shield", 0) > 0 or bb.shield_equipped:
            caps.add("shield")
        if bb.dimension == "the_nether" or "minecraft:story/enter_the_nether" in completed:
            caps.add("nether")
        return caps

    @staticmethod
    def _world_signals(bb: Blackboard) -> Tuple[Set[str], Dict[str, int]]:
        """Return (entity_or_block_names_within_24m, entity_counts)."""
        signals: Set[str] = set()
        counts: Dict[str, int] = {}
        for ent in bb.entities:
            if not isinstance(ent, dict):
                continue
            name = str(ent.get("name") or "")
            if not name:
                continue
            epos = ent.get("pos")
            if isinstance(epos, (list, tuple)) and len(epos) == 3:
                if dist3(bb.pos, epos) > 24.0:
                    continue
                if (name in HOSTILE_MOBS or ent.get("type") == "hostile") and abs(epos[1] - bb.pos[1]) > 8.0:
                    continue
            elif ent.get("dist") is not None and float(ent["dist"]) > 24.0:
                continue
            signals.add(name)
            counts[name] = counts.get(name, 0) + 1
            if str(ent.get("type") or "") == "hostile":
                signals.add("hostile")
        if bb.get("nearby_sculk_sensor"):
            signals.add("sculk_sensor")
        recon = bb.get("island_recon")
        if isinstance(recon, dict):
            for key, rows in recon.items():
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    rpos = row.get("pos") if isinstance(row, dict) else None
                    if not isinstance(rpos, (list, tuple)) or len(rpos) != 3 or row.get("dim", bb.dimension) != bb.dimension:
                        continue
                    if key in HOSTILE_MOBS and abs(rpos[1] - bb.pos[1]) > 8.0:
                        continue
                    if dist3(bb.pos, rpos) <= 32.0:
                        signals.add(str(key))
                        break
        return signals, counts

    @staticmethod
    def _is_portal_gate_ready(bb: Blackboard) -> bool:
        if bb.dimension != "overworld":
            return False
        inv = bb.inventory_counts
        return _has_pickaxe_tier(inv, "iron_pickaxe") or inv.get("iron_ingot", 0) >= 4

    def _requires_missing_string(self, requirements, inv, *, can_gather_wool: bool) -> bool:
        stock = dict(inv)

        def missing(item, count, ancestors):
            available = min(count, stock.get(item, 0))
            stock[item] = stock.get(item, 0) - available
            count -= available
            if count <= 0 or item in ancestors:
                return False
            if item == "string":
                return True
            if (item == "white_wool" and can_gather_wool) or item in self.catalogue.gathering or item in self.catalogue.smelting:
                return False
            recipe = self.catalogue.get_best_recipe(item, inv)
            if not recipe:
                return False
            batches = math.ceil(count / recipe.output_count)
            return any(missing(name, qty * batches, ancestors | {item}) for name, qty in recipe.ingredients.items())

        return any(missing(item, count, set()) for item, count in requirements)

    def release_eligible_deferred(
        self,
        bb: Blackboard,
        *,
        exclude: Optional[Set[str]] = None,
    ) -> Optional[str]:
        if not self.competition.deferred_until:
            return None
        candidates = self.select_top(bb, include_deferred=True, limit=len(self.competition.catalog))
        eligible = {c.item for c in candidates}
        if exclude and (eligible - exclude):
            eligible = eligible - exclude
        return self.competition.release_earliest_deferred(force=True, eligible=eligible)

    def select_top(
        self,
        bb: Blackboard,
        *,
        corpse_cand: Any = None,
        limit: int = 5,
        include_deferred: bool = False,
    ) -> List[Any]:
        from v2.planner.steering import apply_steering_candidates, get_steering

        HorizonCandidate = _horizon_candidate_cls()
        inv = bb.inventory_counts
        steering = get_steering(bb)
        pinned_st = steering.get("pinned")
        if (
            isinstance(pinned_st, dict)
            and pinned_st.get("goal") == "select_task"
            and pinned_st.get("item") in self.competition.deferred_until
            and not include_deferred
        ):
            self.competition.deferred_until.pop(str(pinned_st["item"]), None)
        inv = bb.inventory_counts
        if bb.shield_equipped and not inv.get("shield"):
            inv = {**inv, "shield": 1}
        caps = self.owned_capabilities(bb, self.competition.completed_ids)
        signals, sig_counts = self._world_signals(bb)
        rem_s = bb.get("competition_remaining_seconds")
        rem_sec = float(rem_s) if isinstance(rem_s, (int, float)) and math.isfinite(float(rem_s)) else None
        portal_ready = self._is_portal_gate_ready(bb)
        is_underground_band = bb.dimension == "overworld" and bb.pos[1] < 54.0
        fail_counts = getattr(self.competition, "failure_counts", {})
        tod = int(bb.status.get("time_of_day", 1000)) % 24000
        is_night_or_rain = (12541 <= tod <= 23458) or bool(bb.status.get("is_raining"))
        has_bed_item = any(inv.get(b, 0) > 0 for b in BED_BLOCKS)
        bed_spawn_bound = bool(bb.get("bed_spawn_bound"))
        armor_list = bb.inventory.get("armor") if isinstance(bb.inventory, dict) else None
        has_armor = bool(isinstance(armor_list, list) and any(isinstance(a, dict) and a.get("name") for a in armor_list))
        has_armor_or_shield = has_armor or ("shield" in caps)
        from v2.tasks.surface import wood_equivalents
        dusk_ready_to_descend = (
            bb.dimension == "overworld"
            and bb.pos[1] >= 56.0
            and 11500 <= tod < 13000
            and "stone_pick" in caps
            and wood_equivalents(inv) >= 32
        )
        failed = bb.get("failed_combat_entities") or {}
        now = time.time()

        def reachable_mob(e):
            pos = e.get("pos")
            return (isinstance(pos, list) and len(pos) == 3 and abs(pos[1] - bb.pos[1]) <= 8
                    and failed.get(e.get("id"), 0) <= now)

        can_gather_wool = (tod < 12000 or any(n and it.endswith(("_sword", "_axe")) for it, n in inv.items())) and any(
            e.get("name") == "sheep" and reachable_mob(e) for e in bb.entities)
        string_miss = bb.get("string_search_miss")
        string_unavailable = bool(
            string_miss and string_miss[0] == bb.dimension and dist3(bb.pos, string_miss[1]) <= 32.0
            and time.monotonic() - string_miss[2] < 120.0
            and not any(e.get("name") in {"spider", "cave_spider"} and reachable_mob(e) for e in bb.entities)
        )
        selectable = self.competition.selectable_tasks(now=math.inf) if include_deferred else self.competition.selectable_tasks()
        selectable_ids = {e.id for e in selectable}
        has_unfinished_ug_core = any(aid in selectable_ids for aid in _UNDERGROUND_CORE_REMAINING)
        if "stone_pick" not in caps and (
            "minecraft:story/mine_stone" in selectable_ids
            or "minecraft:story/upgrade_tools" in selectable_ids
        ):
            active_spine_stage = 0
        elif any(aid in selectable_ids for aid in _SPINE_STAGE_1):
            active_spine_stage = 1
        elif any(aid in selectable_ids for aid in _SPINE_STAGE_2):
            active_spine_stage = 2
        else:
            active_spine_stage = 3

        scored: List[Tuple[int, float, int, Any]] = []
        for entry in selectable:
            aid = entry.id
            route = self.catalogue.advancement_route(aid)
            if route is None:
                continue
            kind, target = route
            spec = ADVANCEMENT_GRAPH.get(aid)
            if spec is not None and "nether" in spec.capabilities_req and bb.dimension != "the_nether":
                continue
            if (
                aid == "minecraft:story/form_obsidian"
                and not _has_pickaxe_tier(inv, "diamond_pickaxe")
                and inv.get("obsidian", 0) < 1
            ):
                continue

            # Compute 24m opportunistic trigger early so ultra-rare entity tasks can be skipped when unseen
            is_opp = False
            if spec is not None and spec.world_triggers and (spec.world_triggers & signals):
                if aid == "minecraft:husbandry/breed_an_animal":
                    is_opp = (
                        any(sig_counts.get(a, 0) >= 2 for a in ("chicken", "cow", "sheep"))
                        or (
                            sig_counts.get("pig", 0) >= 2
                            and any(inv.get(f, 0) >= 2 for f in ("carrot", "potato", "beetroot"))
                        )
                    )
                else:
                    is_opp = True
            if aid == "minecraft:adventure/summon_iron_golem" and is_underground_band:
                iron_supply = inv.get("iron_block", 0) * 9 + inv.get("iron_ingot", 0) + inv.get("raw_iron", 0)
                if iron_supply < 36 and not (is_opp or inv.get("pumpkin") or inv.get("carved_pumpkin")):
                    continue
            if aid in _ULTRA_RARE_ENTITY_ADVANCEMENTS and not is_opp:
                continue
            if aid == "minecraft:husbandry/tame_an_animal":
                can_tame_nearby = is_opp and (
                    bool(signals & {"horse", "donkey"})
                    or ("wolf" in signals and inv.get("bone", 0) >= 1)
                    or ("cat" in signals and any(inv.get(f, 0) > 0 for f in ("cod", "salmon", "raw_cod", "raw_salmon")))
                )
                if not can_tame_nearby:
                    continue
            if aid == "minecraft:husbandry/make_a_sign_glow":
                if inv.get("glow_ink_sac", 0) < 1 and not is_opp:
                    continue
            if aid == "minecraft:husbandry/safely_harvest_honey":
                if not is_opp and "bee" not in signals:
                    continue
            if aid == "minecraft:husbandry/fishy_business":
                if (
                    inv.get("fishing_rod", 0) < 1
                    and inv.get("string", 0) < 2
                    and not (is_opp or (signals & {"spider", "cave_spider"}))
                ):
                    continue
            if target == "sniper_duel" and not can_prepare_sniper_duel(bb.dimension, bb.pos[1], inv):
                continue

            # Estimate remaining step cost cleanly (preserving test_23 est_steps=44 for avoid_vibration)
            if kind == "enter_nether":
                if portal_ready:
                    step_est = 8
                else:
                    step_est = (
                        self.catalogue.estimate_steps("iron_pickaxe", 1, inv)
                        + self.catalogue.estimate_steps("water_bucket", 1, inv)
                        + self.catalogue.estimate_steps("flint_and_steel", 1, inv)
                        + 16
                    )
                est_minutes = 0.8 if portal_ready else (spec.base_minutes if spec else 5.5)
            elif kind == "avoid_vibration":
                step_est = 4 + max(0, entry.difficulty - 1) * 40
                est_minutes = spec.base_minutes if spec else 1.0
            else:
                req_items = spec.required_items if (spec and spec.required_items) else ((target, 1),)
                if string_unavailable and self._requires_missing_string(req_items, inv, can_gather_wool=can_gather_wool):
                    continue
                miss_steps = sum(max(0, self.catalogue.estimate_steps(it, cnt, inv)) for it, cnt in req_items)
                step_est = max(1, miss_steps + max(0, entry.difficulty - 1) * 18)
                base_min = spec.base_minutes if spec else (1.5 + entry.difficulty * 1.5)
                if miss_steps == 0:
                    est_minutes = max(0.35, base_min * 0.35)
                else:
                    est_minutes = max(0.5, base_min * (0.4 + 0.6 * min(1.5, miss_steps / 20.0)))

            # 1) Hard capability gate (don't try diamond/nether tasks before unlocked unless close)
            unmet_caps = (spec.capabilities_req - caps) if spec is not None else frozenset()
            gate_mult = 0.08 if unmet_caps else 1.0
            if aid == "minecraft:adventure/sleep_in_bed" and bb.dimension == "overworld" and bed_spawn_bound:
                # Server cannot sleep; once respawn point is bound, stop re-scheduling bed interaction day or night
                gate_mult *= 0.02

            # 2) Opportunistic 24m trigger boost + unseen-entity gating (all unseen entity tasks gated regardless of inventory)
            opp_mult = 2.2 if (is_opp and not unmet_caps) else (1.25 if is_opp else 1.0)
            if aid in _ENTITY_GATED_ADVANCEMENTS and not is_opp:
                # Avoid blind wandering for rare mobs/structures even when items are held; let deterministic mining/crafting lead!
                gate_mult *= 0.12
            if (
                target == "sniper_duel"
                and (
                    (active_spine_stage < 3 and not (is_opp and inv.get("bow", 0) > 0 and inv.get("arrow", 0) >= 8))
                    or (bb.health < 14.0 and (inv.get("bow", 0) == 0 or inv.get("arrow", 0) < 2))
                )
            ):
                gate_mult *= 0.05

            # Critical HP, underground low-HP guard & unarmored night surface combat guard
            combat_hp_mult = 1.0
            if (bb.health < 8.0 or (is_underground_band and bb.health < 10.0)) and aid in _SURFACE_COMBAT_ADVANCEMENTS:
                combat_hp_mult = 0.03
                opp_mult = 1.0
            elif (
                bb.dimension == "overworld"
                and bb.pos[1] >= 56.0
                and is_night_or_rain
                and not has_armor_or_shield
                and aid in _SURFACE_COMBAT_ADVANCEMENTS
            ):
                has_weapon = any(qty > 0 and it.endswith(("_sword", "_axe")) for it, qty in inv.items())
                if target == "sniper_duel" and not has_weapon and inv.get("bow", 0) == 0 and inv.get("string", 0) < 3:
                    continue
                combat_hp_mult = 0.02 if not has_weapon else 0.15
                opp_mult = 1.0

            # 3) UnlockSynergy fanout (prioritize T0/T1 unlockers naturally)
            fanout_pts = unlocked_capability_fanout(aid, self.competition.completed_ids, self.competition.catalog)
            eff_pts = float(entry.points) + min(35.0, 0.25 * fanout_pts)

            # 4) Time-fit endgame pruning
            time_fit = 1.0
            if rem_sec is not None and rem_sec > 0.0 and not is_opp:
                if est_minutes * 60.0 > rem_sec * _TIME_FIT_WINDOW:
                    time_fit = 0.05

            # 5) Exponential failure decay + surface-first T0 sweep + Soft Spine progression
            fails = int(fail_counts.get(aid, 0))
            decay = 0.55 ** fails
            surface_mult = 1.0
            if bb.dimension == "overworld" and bb.pos[1] >= 56.0:
                if aid == "minecraft:adventure/sleep_in_bed":
                    if has_bed_item and not bed_spawn_bound:
                        surface_mult = 2.5
                    elif not has_bed_item and not bed_spawn_bound and tod < 12000 and "sheep" in signals:
                        surface_mult = 2.6
                elif tod < 11500 and not is_night_or_rain:
                    if aid == "minecraft:husbandry/plant_seed":
                        surface_mult = 1.35
                    elif aid == "minecraft:adventure/kill_a_mob" and "hostile" in signals:
                        surface_mult = 1.25
                elif dusk_ready_to_descend and aid in _MINING_PRIORITY_BOOST and not unmet_caps:
                    surface_mult = 1.35

            if aid == "minecraft:story/form_obsidian" and _has_pickaxe_tier(inv, "diamond_pickaxe"):
                mining_mult = 4.5 if is_underground_band else 3.2
            elif aid in _MINING_PRIORITY_BOOST and not unmet_caps:
                mining_mult = _MINING_PRIORITY_BOOST[aid] * (2.5 if is_underground_band else 1.0)
            elif is_underground_band and (
                aid in _SURFACE_COMBAT_ADVANCEMENTS
                or aid.startswith("minecraft:husbandry/")
                or aid == "minecraft:adventure/sleep_in_bed"
            ):
                mining_mult = 0.08
            elif is_underground_band and aid != "minecraft:story/enter_the_nether":
                mining_mult = 0.25
            else:
                mining_mult = 1.0

            task_stage: Optional[int] = (
                0 if aid in _SPINE_STAGE_0 else (
                    1 if aid in _SPINE_STAGE_1 else (
                        2 if aid in _SPINE_STAGE_2 else (
                            3 if aid in _SPINE_STAGE_3 else None
                        )
                    )
                )
            )
            if task_stage is None:
                spine_mult = 1.0
            elif task_stage == active_spine_stage:
                spine_mult = 1.45
            elif task_stage < active_spine_stage:
                spine_mult = 1.0
            elif is_opp and not unmet_caps:
                spine_mult = 0.85
            else:
                spine_mult = max(0.55, 1.0 - 0.18 * (task_stage - active_spine_stage))

            ppm = (
                (eff_pts / max(0.35, est_minutes))
                * opp_mult
                * gate_mult
                * combat_hp_mult
                * time_fit
                * decay
                * surface_mult
                * mining_mult
                * spine_mult
            )

            allow_portal_pin = (
                not is_underground_band
                or not has_unfinished_ug_core
                or (rem_sec is not None and rem_sec <= 360.0)
            )
            is_portal_top = (aid == "minecraft:story/enter_the_nether" and portal_ready and allow_portal_pin)
            if is_portal_top:
                tag = "PORTAL_GATE_READY"
            elif is_opp and not unmet_caps:
                tag = f"OPP_{entry.points}pt"
            else:
                tag = f"PPM_{entry.points}pt"

            cand = HorizonCandidate(
                goal="select_task",
                item=aid,
                count=1,
                est_steps=max(1, int(step_est)),
                priority_tag=tag,
                points=entry.points,
            )
            pin_rank = 0 if is_portal_top else 1
            scored.append((pin_rank, -ppm, step_est, cand))

        scored.sort(key=lambda row: (row[0], row[1], row[2]))
        out = [row[3] for row in scored]

        # Survival-in-competition injections: active corpse drop #1, low-food daytime hunt
        if corpse_cand is not None:
            out = [corpse_cand] + out
        if (
            bb.dimension == "overworld"
            and 0 <= tod < 12000
            and bb.pos[1] >= 54.0
            and (bb.food <= 12 or (bb.health <= 10.0 and bb.food < 18))
        ):
            total_food = sum(inv.get(k, 0) for k in FOOD_ITEMS if k != "rotten_flesh")
            if total_food < 2 and any((signals & PASSIVE_ANIMALS)):
                food_cand = HorizonCandidate("hunt_food", "food", 4, 4, "FOOD_HUNT")
                if corpse_cand is not None:
                    out = [out[0], food_cand] + out[1:]
                else:
                    out = [food_cand] + out
        choices = apply_steering_candidates(
            out,
            bb,
            horizon_cls=HorizonCandidate,
            catalogue=self.catalogue,
            competition=self.competition,
            limit=limit,
        )
        # On a long run the planner should still see a core progression option after a setback.
        if 3 <= limit < len(out) and (rem_sec is None or rem_sec >= 600):
            stage = (_SPINE_STAGE_0, _SPINE_STAGE_1, _SPINE_STAGE_2, _SPINE_STAGE_3)[active_spine_stage]
            has_pin = any(c.priority_tag == "OPERATOR_PIN" for c in choices)
            if not has_pin and not any(c.item in stage for c in choices):
                core = next((c for c in out[limit:] if c.item in stage), None)
                if core is not None:
                    choices[-1] = core
        return choices
