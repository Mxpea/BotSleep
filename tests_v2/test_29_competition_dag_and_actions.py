"""Tests for Competition DAG Graph, PPM Scheduler, GatherMobDropTask, 6 Behavioral Plugins, Recon & Telemetry."""

from __future__ import annotations

import tempfile
import time
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.observe_node import SyncBlackboardNode
from v2.bt.runtime import BTRuntime
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.competition_scheduler import CompetitionScheduler
from v2.planner.deps_planner import DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.primitives.base import PrimitiveContext
from v2.tasks.acquire import AcquireItemTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition import CompetitionManager
from v2.tasks.competition.graph import ADVANCEMENT_GRAPH, validate_graph
from v2.tasks.mob_gather import GatherMobDropTask


def _make_runtime_ctx(sim: VirtualMcApiServer, td: str, url: str, name: str = "CompTestBot"):
    db = UnifiedWorldDB.for_scope(td, url, name, "w1")
    journal = PendingTransactionJournal(db)
    client = MinecraftAgentClient(url, name, "pass")
    client.login()
    from v2.gateway.world_proxy import VirtualWorldGateway

    gw = VirtualWorldGateway(client, db=db)
    ctx = PrimitiveContext(gw, journal)
    return db, journal, client, gw, ctx


class TestCompetitionDagAndActions(unittest.TestCase):
    def test_underground_sniper_requires_a_bow_or_its_string(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, -6, 0.5))
        sim.add_entity(501, "skeleton", [8.5, -6, 0.5], kind="hostile")
        sim.offhand_item = "shield"
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                cat = TaskCatalogue()
                mgr = CompetitionManager(cat)
                sched = CompetitionScheduler(cat, mgr)
                aid = "minecraft:adventure/sniper_duel"
                bb = Blackboard()
                SyncBlackboardNode(gw).tick(bb)
                def offered():
                    return aid in {c.item for c in sched.select_top(bb, limit=100)}
                self.assertFalse(offered())
                self.assertEqual(mgr.build_task(ctx, aid).tick(bb), "NEEDS_AI")
                self.assertEqual(bb.last_failure_reason, "sniper_duel:missing_bow_underground")
                self.assertFalse(sim.write_calls)
                bb.inventory_counts["string"] = 3
                self.assertTrue(offered())
                bb.inventory_counts = {"bow": 1, "arrow": 6}
                self.assertTrue(offered())
                bb.inventory_counts = {}
                bb.status["pos"] = [0.5, 66, 0.5]
                bb.entities[0]["pos"] = [8.5, 66, 0.5]
                self.assertTrue(offered())
            finally:
                client.close()
                db.close()

    def test_string_hunter_crafts_a_sword_before_walking_toward_a_cave_spider(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, -6, 0.5))
        sim.fill(-4, -7, -4, 18, -7, 4, "deepslate")
        sim.add_entity(502, "spider", [12.5, -6, 0.5], kind="hostile")
        sim.give("crafting_table", 1)
        sim.give("cobblestone", 4)
        sim.give("stick", 4)
        sim.offhand_item = "shield"
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                bb = Blackboard()
                obs = SyncBlackboardNode(gw)
                task = AcquireItemTask(ctx, TaskCatalogue(), "string", 3)
                for _ in range(6):
                    obs.tick(bb)
                    task.tick(bb)
                    if sim.inventory_counts.get("stone_sword"):
                        break
                self.assertEqual(sim.inventory_counts.get("stone_sword"), 1)
                self.assertFalse(any(ep in {"attack", "move_to"} for ep, _ in sim.write_calls))
            finally:
                client.close()
                db.close()

    def test_unsuccessful_string_search_applies_to_both_bow_and_rod(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64, 0.5))
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                bb = Blackboard()
                SyncBlackboardNode(gw).tick(bb)
                gather = GatherMobDropTask(ctx, "string", 3, ("spider", "cave_spider"))
                gather._explore_steps = 4
                self.assertEqual(gather.tick(bb), "NEEDS_AI")
                cat = TaskCatalogue()
                sched = CompetitionScheduler(cat, CompetitionManager(cat))
                def offered():
                    return {c.item for c in sched.select_top(bb, limit=50)}
                fish, shoot = "minecraft:husbandry/fishy_business", "minecraft:adventure/shoot_arrow"
                self.assertTrue({fish, shoot}.isdisjoint(offered()))
                bb.inventory_counts["string"] = 2
                self.assertIn(fish, offered())
                self.assertNotIn(shoot, offered())
                bb.entities = [{"name": "spider", "type": "hostile", "pos": [5.5, 64, 0.5]}]
                self.assertIn(shoot, offered())
            finally:
                client.close()
                db.close()

    def test_daylight_spider_hunt_prepares_wooden_sword_and_tracks_visible_target(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 72, 0.5))
        sim.fill(-4, 71, -3, 14, 71, 3, "grass_block")
        sim.add_entity(503, "spider", [9.5, 72, 0.5], kind="hostile")
        sim.health, sim.food, sim.time_of_day = 15.5, 17, 1800
        sim.give("birch_log", 1)
        sim.give("birch_planks", 2)
        sim.give("stick", 4)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                bb = Blackboard()
                obs = SyncBlackboardNode(gw)
                task = AcquireItemTask(ctx, TaskCatalogue(), "string", 3)
                for _ in range(14):
                    obs.tick(bb)
                    task.tick(bb)
                    if any(ep == "attack" for ep, _ in sim.write_calls):
                        break
                self.assertEqual(sim.inventory_counts.get("wooden_sword"), 1)
                attacks = [req for ep, req in sim.write_calls if ep == "attack"]
                self.assertEqual([(r["entity_id"], r["timeout"]) for r in attacks], [(503, 2000)])
                self.assertFalse(any(ep == "move_to" for ep, _ in sim.write_calls))
            finally:
                client.close()
                db.close()

    def test_surface_combat_skips_buried_and_recently_unreachable_mobs(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 68, 0.5))
        sim.give("stone_sword", 1)
        sim.add_entity(201, "zombie", [1.5, 47.0, 0.5], kind="hostile")
        sim.add_entity(202, "zombie", [4.5, 68.0, 0.5], kind="hostile")
        sim.add_entity(203, "zombie", [12.5, 62.0, 0.5], kind="hostile")
        sim.add_entity(204, "enderman", [2.5, 68.0, 0.5], kind="hostile")
        sim.add_entity(205, "zombie", [28.5, 68.0, 0.5], kind="hostile")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, journal, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                task = CompetitionManager(TaskCatalogue()).build_task(ctx, "minecraft:adventure/kill_a_mob")
                bb = Blackboard()
                SyncBlackboardNode(gw).tick(bb)
                bb.set("failed_combat_entities", {202: time.time() + 20}, writer="test")
                self.assertEqual(task.tick(bb), "NEEDS_AI")
                self.assertFalse(any(ep in {"move_to", "attack"} for ep, _ in sim.write_calls))
                bb.set("failed_combat_entities", {}, writer="test")
                task.tick(bb)
                calls = [args for ep, args in sim.write_calls if ep == "attack"]
                self.assertEqual([(args["entity_id"], args["timeout"]) for args in calls], [(202, 2000)])
                self.assertFalse(any(ep == "move_to" for ep, _ in sim.write_calls))
            finally:
                client.close()
                db.close()

    def test_deflection_ignores_a_shooter_in_a_separate_walled_cave(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 12, 0.5))
        sim.offhand_item = "shield"
        sim.fill(2, 9, -3, 4, 15, 3, "stone")
        sim.add_entity(219, "skeleton", [15.5, 7, 1.5], kind="hostile")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                task = CompetitionManager(TaskCatalogue()).build_task(ctx, "minecraft:story/deflect_arrow")
                bb = Blackboard()
                obs = SyncBlackboardNode(gw)
                obs.tick(bb)
                self.assertEqual(task.tick(bb), "NEEDS_AI")
                self.assertFalse(any(ep in {"dig", "move_to", "posture"} for ep, _ in sim.write_calls))
                sim.add_entity(220, "skeleton", [-8.5, 12, 0.5], kind="hostile")
                obs.tick(bb)
                self.assertEqual(task.tick(bb), "RUNNING")
                self.assertEqual(sim.write_calls[-1][0], "posture")
            finally:
                client.close()
                db.close()

    def test_deflection_uses_equipped_shield_with_empty_inventory(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 18, 0.5))
        sim.offhand_item = "shield"
        sim.add_entity(220, "skeleton", [2.5, 1, 0.5], kind="hostile")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, journal, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                cat = TaskCatalogue()
                task = CompetitionManager(cat).build_task(ctx, "minecraft:story/deflect_arrow")
                bb = Blackboard()
                obs = SyncBlackboardNode(gw)
                obs.tick(bb)
                self.assertNotIn("shield", bb.inventory_counts)
                self.assertIn("shield", CompetitionScheduler.owned_capabilities(bb, set()))
                self.assertEqual(task.tick(bb), "NEEDS_AI")
                self.assertEqual(bb.last_failure_reason, "deflect_arrow:no_skeleton")
                sim.add_entity(221, "skeleton", [6.5, 18, 0.5], kind="hostile")
                obs.tick(bb)
                self.assertEqual(task.tick(bb), "RUNNING")
                self.assertEqual(sim.write_calls[-1][0], "posture")
                self.assertFalse(any(ep in {"craft","equip","dig","move_to"} for ep, _ in sim.write_calls))
            finally:
                client.close()
                db.close()

    def test_advancement_preserves_preparation_while_mining_descends(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 48, 0.5))
        sim.fill(-5, 10, -5, 48, 51, 6, "stone")
        sim.set_block(0, 48, 0, "air")
        sim.set_block(0, 49, 0, "air")
        for item, count in (("stone_pickaxe", 2), ("oak_log", 8), ("crafting_table", 1), ("coal", 4)):
            sim.give(item, count)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, journal, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                mgr = CompetitionManager(TaskCatalogue())
                task = mgr.build_task(ctx, "minecraft:adventure/summon_iron_golem")
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(task)
                for _ in range(task.max_steps + 12):
                    rt.tick_once()
                    self.assertNotEqual(rt.bb.goal_status, "NEEDS_AI", rt.bb.last_failure_reason)
                self.assertLess(sim.pos[1], 40.0)
                # Mere passage of ticks at the same best depth still consumes the local allowance.
                task._steps = task.max_steps
                self.assertEqual(task.tick(rt.bb), "NEEDS_AI")
                self.assertEqual(rt.bb.last_failure_reason, "adv_timeout:summon_iron_golem")
            finally:
                client.close()
                db.close()

    def test_enchanting_with_lapis_keeps_ascending_for_paper_while_gaining_height(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 12, 0.5))
        sim.fill(-4, 10, -4, 55, 74, 5, "stone")
        sim.set_block(0, 12, 0, "air")
        sim.set_block(0, 13, 0, "air")
        sim.give("stone_pickaxe", 2)
        sim.give("lapis_lazuli", 6)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, journal, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                task = CompetitionManager(TaskCatalogue()).build_task(ctx, "minecraft:story/enchant_item")
                bb = Blackboard()
                observe = SyncBlackboardNode(gw)
                for _ in range(task.max_steps + 10):
                    bb.begin_tick()
                    observe.tick(bb)
                    self.assertEqual(task.tick(bb), "RUNNING", bb.last_failure_reason)
                    self.assertLessEqual(bb.writes_this_tick, 1)
                self.assertGreaterEqual(sim.pos[1], 20.0)
            finally:
                client.close()
                db.close()

    def test_graph_validation_and_catalogue_sync(self) -> None:
        validate_graph()
        cat = TaskCatalogue()
        self.assertGreaterEqual(len(ADVANCEMENT_GRAPH), 35)
        self.assertEqual(cat.advancement_route("minecraft:story/obtain_armor"), ("acquire", "iron_boots"))
        self.assertEqual(cat.advancement_route("minecraft:story/shiny_gear"), ("acquire", "diamond_boots"))
        self.assertEqual(cat.advancement_route("minecraft:husbandry/breed_an_animal"), ("interact_entity", "breed_an_animal"))
        self.assertEqual(cat.advancement_route("minecraft:adventure/trade"), ("window_action", "trade"))
        self.assertTrue(cat.can_produce("white_wool"))
        self.assertTrue(cat.can_produce("wheat_seeds"))
        self.assertTrue(cat.can_produce("lodestone"))
        self.assertTrue(cat.can_produce("glow_ink_sac"))

    def test_ppm_scheduler_synergy_time_fit_opportunistic_and_decay(self) -> None:
        cat = TaskCatalogue()
        mgr = CompetitionManager(cat)
        sched = CompetitionScheduler(cat, mgr)

        # 1) Blank start prioritizes T0 unlockers/low-cost stone over diamond/obsidian
        bb = Blackboard()
        bb.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 1000, "food": 20}
        bb.inventory_counts = {}
        top = sched.select_top(bb, limit=8)
        top_ids = [c.item for c in top]
        self.assertTrue(any(aid in top_ids[:5] for aid in ("minecraft:story/mine_stone", "minecraft:story/upgrade_tools", "minecraft:husbandry/plant_seed")))
        self.assertNotIn("minecraft:story/shiny_gear", top_ids[:3])

        # 2) Opportunistic 24m trigger boosts trade / breed / deflect_arrow
        bb_opp = Blackboard()
        bb_opp.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "food": 20}
        bb_opp.inventory_counts = {"stone_pickaxe": 1, "shield": 1}
        bb_opp.entities = [
            {"id": 10, "name": "skeleton", "type": "hostile", "pos": [8.0, 64.0, 0.5]},
            {"id": 11, "name": "villager", "type": "passive", "pos": [5.0, 64.0, 0.5]},
        ]
        opp_top = sched.select_top(bb_opp, limit=6)
        opp_tags = {c.item: c.priority_tag for c in opp_top}
        self.assertIn("OPP_", opp_tags.get("minecraft:adventure/trade", "") + opp_tags.get("minecraft:story/deflect_arrow", ""))

        # 3) Time-fit endgame pruning: with 45s left, 8m shiny_gear plunges below quick plant_seed
        bb_end = Blackboard()
        bb_end.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "food": 20}
        bb_end.inventory_counts = {"iron_pickaxe": 1, "wheat_seeds": 1, "wooden_hoe": 1}
        bb_end.set("competition_remaining_seconds", 45.0, writer="test")
        end_ids = [c.item for c in HorizonSelector(cat, objective="competition", competition=mgr).select_top(bb_end, limit=8)]
        self.assertNotIn("minecraft:story/shiny_gear", end_ids[:4])

        # 4) Failure exponential backoff & decay
        mgr.select_task("minecraft:husbandry/fishy_business")
        exit_res = mgr.force_exit_task("timeout")
        self.assertEqual(exit_res["fails"], 1)
        self.assertGreaterEqual(exit_res["defer_seconds"], 300.0)
        self.assertNotIn("minecraft:husbandry/fishy_business", [e.id for e in mgr.selectable_tasks(now=time.time())])

        # 5) Trigger-gating: without glow_squid nearby, iron_tools/smelt_iron outrank make_a_sign_glow;
        # once glow_squid appears, make_a_sign_glow becomes OPP and surges!
        bb_det = Blackboard()
        bb_det.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 2000, "food": 20}
        bb_det.inventory_counts = {"stone_pickaxe": 1, "cobblestone": 8, "oak_planks": 8}
        det_ids = [c.item for c in sched.select_top(bb_det, limit=6)]
        self.assertIn("minecraft:story/iron_tools", det_ids)
        self.assertNotIn("minecraft:husbandry/make_a_sign_glow", det_ids[:3])

        bb_det.entities = [{"id": 99, "name": "glow_squid", "type": "passive", "pos": [5.0, 62.0, 0.5]}]
        glow_top = [c.item for c in sched.select_top(bb_det, limit=4)]
        self.assertIn("minecraft:husbandry/make_a_sign_glow", glow_top)

        # 6) Nether dimension gate: Nether-only tasks excluded while in overworld
        all_ow_ids = [c.item for c in sched.select_top(bb_det, limit=50)]
        self.assertNotIn("minecraft:adventure/spyglass_at_ghast", all_ow_ids)
        self.assertNotIn("minecraft:nether/distract_piglin", all_ow_ids)
        self.assertNotIn("minecraft:nether/obtain_crying_obsidian", all_ow_ids)

    def test_walled_close_spider_exemption_and_mine_prep_wood(self) -> None:
        from v2.bt.branches.hard_safety import HardSafetyBranch
        from v2.kernel.journal import PendingTransactionJournal

        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 4, 63, 4, "stone")
        sim.set_block(1, 65, 0, "stone")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, journal, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url, "SpiderBot")
            try:
                hs = HardSafetyBranch(gw, journal)
                bb = Blackboard()
                bb.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5]}
                threat = {"id": 88, "name": "spider", "type": "hostile", "pos": [2.5, 64.0, 0.5]}
                hs._retreat_path_fails[88] = 2
                self.assertFalse(hs._try_exempt_walled_threat(bb, threat, 2.0, False, True))
                hs._retreat_path_fails[88] = 3
                self.assertTrue(hs._try_exempt_walled_threat(bb, threat, 2.0, False, True))
            finally:
                client.close()
                db.close()

    def test_armed_daylight_wool_search_tries_sheep_before_falling_back_to_string(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64, 0.5))
        sim.fill(-25, 63, -25, 25, 63, 25, "grass_block")
        sim.give("stone_sword", 1)
        sim.give("string", 2)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                bb = Blackboard()
                obs = SyncBlackboardNode(gw)
                obs.tick(bb)
                task = AcquireItemTask(ctx, TaskCatalogue(), "white_wool", 3)
                self.assertEqual(task.tick(bb), "RUNNING")
                search = task._active_child
                self.assertIsInstance(search, GatherMobDropTask)
                self.assertEqual(search.mob_names, ("sheep",))
                search._explore_steps = 4
                obs.tick(bb)
                self.assertEqual(task.tick(bb), "RUNNING")
                # A remount at the same spot uses the crafting fallback after an empty survey.
                remount = AcquireItemTask(ctx, TaskCatalogue(), "white_wool", 3)
                obs.tick(bb)
                remount.tick(bb)
                self.assertEqual(remount._active_child.name, "acquire:stringx12")
                # A fresh sheep sighting supersedes the remembered local miss.
                x, y, z = bb.pos
                sim.add_entity(301, "sheep", [x + 2, y, z], kind="passive", health=8.0)
                obs.tick(bb)
                remount.tick(bb)
                self.assertIsInstance(remount._active_child, GatherMobDropTask)
                self.assertEqual(remount._active_child.mob_names, ("sheep",))
            finally:
                client.close()
                db.close()

    def test_gather_mob_drop_shears_and_cobweb(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-6, 63, -6, 6, 63, 6, "grass_block")
        sim.give("shears", 1)
        sim.add_entity(201, "sheep", [2.0, 64.0, 0.5], kind="passive", health=8.0)
        sim.set_block(2, 64, 2, "cobweb")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _j, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url, "MobBot")
            try:
                bb = Blackboard()
                obs = SyncBlackboardNode(gw)
                # Exercise recipe dispatch as well as shearing when live sheep are nearby.
                t_wool = AcquireItemTask(ctx, TaskCatalogue(), "white_wool", 1)
                for _ in range(6):
                    obs.tick(bb)
                    if t_wool.tick(bb) == "COMPLETED":
                        break
                self.assertGreaterEqual(bb.inventory_counts.get("white_wool", 0), 1)
                self.assertTrue(any(e["id"] == 201 for e in sim.entities))  # sheep still alive!

                # Cobweb harvest shortcut for string
                t_str = GatherMobDropTask(ctx, "string", 1, ("spider",))
                for _ in range(6):
                    obs.tick(bb)
                    res = t_str.tick(bb)
                    if res == "COMPLETED":
                        break
                # cobweb dug cleanly
                self.assertEqual(sim.block_name(2, 64, 2), "air")
            finally:
                client.close()
                db.close()

    def test_string_search_in_mine_ignores_surface_spider_and_stale_sightings(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 13, 0.5))
        sim.add_entity(230, "spider", [0.5, 32, 0.5], kind="hostile")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, journal, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url)
            try:
                bb = Blackboard()
                SyncBlackboardNode(gw).tick(bb)
                bb.set("island_recon", {"spider": [
                    {"dim": "the_nether", "pos": [4.5, 13, 0.5], "ts": time.time()},
                    {"dim": "overworld", "pos": [11.5, 13, 0.5], "ts": time.time() - 100},
                ]}, writer="test")
                task = GatherMobDropTask(ctx, "string", 2, ("spider",))
                self.assertEqual(task.tick(bb), "NEEDS_AI")
                self.assertEqual(bb.last_failure_reason, "mob_not_found:string")
                self.assertIsNotNone(bb.get("string_search_miss"))
                self.assertFalse(any(ep in {"move_to", "attack"} for ep, _ in sim.write_calls))
            finally:
                client.close()
                db.close()

    def test_all_six_behavioral_advancement_plugins(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-16, 63, -16, 16, 63, 16, "grass_block")
        sim.set_block(4, 63, 0, "water", {"level": "0"})
        sim.give("wheat_seeds", 4)
        sim.give("wooden_hoe", 1)
        sim.give("fishing_rod", 1)
        sim.give("stick", 8)
        sim.give("bow", 1)
        sim.give("arrow", 4)
        sim.give("enchanting_table", 1)
        sim.give("lapis_lazuli", 2)
        sim.give("stone_pickaxe", 1)
        sim.give("iron_block", 4)
        sim.give("carved_pumpkin", 1)
        sim.add_entity(301, "chicken", [2.0, 64.0, 0.5], kind="passive")
        sim.add_entity(302, "chicken", [2.5, 64.0, 1.5], kind="passive")
        sim.add_entity(303, "villager", [-2.0, 64.0, 0.5], kind="passive")
        sim.add_entity(304, "zombie", [0.5, 64.0, 5.0], kind="hostile", health=8.0)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, _j, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url, "PluginBot")
            try:
                cat = TaskCatalogue()
                mgr = CompetitionManager(cat, eligibility_overrides={"minecraft:adventure/trade": True})
                bb = Blackboard()
                obs = SyncBlackboardNode(gw)

                for adv_id in (
                    "minecraft:husbandry/plant_seed",
                    "minecraft:husbandry/breed_an_animal",
                    "minecraft:husbandry/fishy_business",
                    "minecraft:adventure/shoot_arrow",
                    "minecraft:adventure/trade",
                    "minecraft:story/enchant_item",
                    "minecraft:adventure/summon_iron_golem",
                ):
                    task = mgr.build_task(ctx, adv_id)
                    self.assertIsNotNone(task, f"missing plugin for {adv_id}")
                    status = "RUNNING"
                    for _ in range(18):
                        obs.tick(bb)
                        bb.writes_this_tick = 0
                        status = task.tick(bb)
                        self.assertLessEqual(bb.writes_this_tick, 1)
                        if status in {"COMPLETED", "NEEDS_AI", "FAILED_LOCAL"}:
                            break
                    self.assertEqual(status, "COMPLETED", f"{adv_id} ended with {status} ({bb.last_failure_reason})")

                self.assertEqual(sim.inventory_counts.get("emerald", 0), 1)
                self.assertTrue(any(rec.get("name") == "carved_pumpkin" for rec in sim.blocks.values()))
            finally:
                client.close()
                db.close()

    def test_void_edge_guard_supervisor_timeout_recon_and_prompt_budget(self) -> None:
        # 1) HardSafety void-edge guard retreats from void column
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-2, 63, -2, 2, 63, 2, "grass_block")
        for y in range(58, 64):
            sim.set_block(0, y, 0, "void_air")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db, journal, client, gw, ctx = _make_runtime_ctx(sim, td, srv.base_url, "VoidBot")
            try:
                from v2.app import CompetitionSupervisor, update_island_recon

                rt = BTRuntime(gw, journal, mode="survival")
                rt.observe.tick(rt.bb)
                prefetched = gw.prefetch_blocks("overworld", [(0, y, 0) for y in range(58, 64)] + [(1, 63, 0), (1, 64, 0)])
                sim.add_entity(401, "villager", [3.0, 64.0, 0.5], kind="passive")
                rt.observe.tick(rt.bb)
                recon = update_island_recon(rt.bb, gw)
                self.assertIn("villager", recon)

                res_status = rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_void_edge_guard", f"prefetched={[(k, v.name if v else None) for k, v in prefetched.items()]} fail={rt.bb.last_failure_reason}")
                self.assertEqual(res_status.value, "RUNNING")

                # 2) Timeout stoploss + DepsPlanner payload <= 6600 bytes
                cat = TaskCatalogue()
                mgr = CompetitionManager(cat, defer_seconds=120.0)
                mgr.select_task("minecraft:husbandry/fishy_business")
                sup = CompetitionSupervisor(mgr, start_mono=100.0)
                sup.step(rt, client, now_mono=100.0)
                rt.bb.set("in_sealed_burrow", True, writer="test")
                rt.bb.last_action_outcome = "waiting_in_shelter"
                sup.step(rt, client, now_mono=110.0)
                self.assertIsNone(sup.step(rt, client, now_mono=450.0))
                rt.bb.set("in_sealed_burrow", False, writer="test")
                rt.bb.last_action_outcome = "navigate"
                self.assertIsNone(sup.step(rt, client, now_mono=460.0))
                out_t = sup.step(rt, client, now_mono=740.0)
                self.assertEqual(out_t, "timeout:minecraft:husbandry/fishy_business")
                self.assertIsNone(mgr.active_task_id)

                comp_c = IntentCompiler(ctx, cat, objective="competition", competition=mgr)
                hs_comp = HorizonSelector(cat, objective="competition", competition=mgr)
                planner = DepsPlanner(None, comp_c, hs_comp)
                msgs, tools = planner.build_request_payload(rt.bb)
                import json

                payload_bytes = len(json.dumps({"messages": msgs, "tools": tools}, ensure_ascii=False).encode("utf-8"))
                self.assertLessEqual(payload_bytes, 6600)
            finally:
                client.close()
                db.close()

    def test_confirmed_prerequisite_grants_time_for_the_next_part_of_the_goal(self) -> None:
        from v2.app import CompetitionSupervisor

        mgr = CompetitionManager(TaskCatalogue())
        mgr.select_task("minecraft:story/mine_diamond")
        sup = CompetitionSupervisor(mgr, start_mono=100.0)
        mgr.completed_ids.add("minecraft:husbandry/plant_seed")
        sup.flush_score_delta(now_mono=420.0)
        self.assertEqual(sup.started_mono, 100.0)
        mgr.completed_ids.add("minecraft:story/iron_tools")
        sup.flush_score_delta(now_mono=610.0)
        self.assertEqual(sup.started_mono, 610.0)
        self.assertIsNone(sup.flush_score_delta(now_mono=700.0))
        self.assertEqual(sup.started_mono, 610.0)
        self.assertEqual(sup.start_mono, 100.0)

    def test_portal_water_and_lava_each_extend_the_task_once(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock
        from v2.app import CompetitionSupervisor

        mgr = CompetitionManager(TaskCatalogue())
        target = "minecraft:story/enter_the_nether"
        mgr.select_task(target)
        sup = CompetitionSupervisor(mgr, start_mono=0)
        rt = SimpleNamespace(bb=Blackboard(), goal_mount=Mock())
        rt.bb.inventory_counts = {"flint_and_steel": 1, "stone_pickaxe": 1, "bucket": 1}
        sup.step(rt, None, now_mono=0)
        rt.bb.inventory_counts["cobblestone"] = 8
        sup.step(rt, None, now_mono=390)
        rt.bb.inventory_counts["water_bucket"] = 1
        sup.step(rt, None, now_mono=480)
        self.assertEqual(sup.started_mono, 480)
        self.assertIsNone(sup.step(rt, None, now_mono=630))
        rt.bb.inventory_counts.clear()
        sup.step(rt, None, now_mono=640)
        rt.bb.inventory_counts["water_bucket"] = 1
        sup.step(rt, None, now_mono=680)
        self.assertEqual(sup.started_mono, 480)
        rt.bb.inventory_counts["lava_bucket"] = 1
        sup.step(rt, None, now_mono=750)
        self.assertEqual(sup.started_mono, 750)
        self.assertEqual(sup.step(rt, None, now_mono=1400), f"timeout:{target}")
        self.assertEqual(sup.start_mono, 0)

    def test_crafting_a_bucket_extends_lava_search_once(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock
        from v2.app import CompetitionSupervisor

        mgr = CompetitionManager(TaskCatalogue())
        mgr.select_task("minecraft:story/lava_bucket")
        sup = CompetitionSupervisor(mgr, start_mono=0)
        rt = SimpleNamespace(bb=Blackboard(), goal_mount=Mock())
        rt.bb.inventory_counts = {"stone_pickaxe": 1}
        sup.step(rt, None, now_mono=0)
        rt.bb.inventory_counts["raw_iron"] = 3
        sup.step(rt, None, now_mono=240)
        rt.bb.inventory_counts["bucket"] = 1
        sup.step(rt, None, now_mono=330)
        self.assertIsNone(sup.step(rt, None, now_mono=450))
        del rt.bb.inventory_counts["bucket"]
        sup.step(rt, None, now_mono=460)
        rt.bb.inventory_counts["bucket"] = 1
        sup.step(rt, None, now_mono=490)
        self.assertEqual(sup.started_mono, 330)

    def test_rebuilding_required_pick_after_death_extends_only_one_task_phase(self) -> None:
        from types import SimpleNamespace
        from v2.app import CompetitionSupervisor

        mgr = CompetitionManager(TaskCatalogue())
        mgr.completed_ids.add("minecraft:story/iron_tools")
        mgr.select_task("minecraft:story/mine_diamond")
        sup = CompetitionSupervisor(mgr, start_mono=0.0)
        rt = SimpleNamespace(bb=Blackboard())
        rt.bb.inventory_counts = {"stone_pickaxe": 2}
        sup.step(rt, None, now_mono=5.0)
        rt.bb.inventory_counts["iron_pickaxe"] = 1
        sup.step(rt, None, now_mono=570.0)
        self.assertEqual(sup.started_mono, 570.0)
        self.assertIsNone(sup.step(rt, None, now_mono=611.0))
        rt.bb.inventory_counts.pop("iron_pickaxe")
        sup.step(rt, None, now_mono=620.0)
        rt.bb.inventory_counts["iron_pickaxe"] = 1
        sup.step(rt, None, now_mono=635.0)
        self.assertEqual(sup.started_mono, 570.0)
        self.assertEqual(sup.start_mono, 0.0)

    def test_active_mining_descent_grants_one_task_phase_for_distinct_lower_levels(self) -> None:
        from types import SimpleNamespace
        from v2.app import CompetitionSupervisor

        mgr = CompetitionManager(TaskCatalogue())
        mgr.select_task("minecraft:story/shiny_gear")
        sup = CompetitionSupervisor(mgr, start_mono=0)
        rt = SimpleNamespace(bb=Blackboard())
        def sample(y, now):
            rt.bb.begin_tick()
            rt.bb.set("active_mining_level", (rt.bb.tick_index, "overworld", "raw_iron", y, 16), writer="mining")
            sup.step(rt, None, now_mono=now)
        sample(80, 5)
        sample(65, 10)
        for i in range(20):
            sample(65+i % 2, 12+i)
        self.assertEqual(sup.started_mono, 0)
        for i in range(1, 16):
            sample(65-i, 40+i)
        self.assertEqual(sup.started_mono, 55)
        for i in range(1, 25):
            sample(50-i, 60+i)
        self.assertEqual(sup.started_mono, 55)
        self.assertEqual(sup.start_mono, 0)

    def test_unlimited_miner_earns_time_for_each_new_sixteen_levels_then_times_out_on_a_plateau(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from v2.app import CompetitionSupervisor

        aid = "minecraft:story/form_obsidian"
        mgr = CompetitionManager(TaskCatalogue(), unlimited=True)
        self.assertTrue(mgr.select_task(aid)["ok"])
        sup = CompetitionSupervisor(mgr, start_mono=0)
        rt = SimpleNamespace(bb=Blackboard(), goal_mount=Mock())
        for index, y in enumerate(range(76, 21, -1)):
            rt.bb.begin_tick()
            rt.bb.set("active_mining_level", (rt.bb.tick_index, "overworld", "raw_iron", y, 16))
            self.assertIsNone(sup.step(rt, None, now_mono=index * 12))
        self.assertEqual(sup.started_mono, 48 * 12)
        self.assertEqual(sup.start_mono, 0)
        rt.bb.begin_tick()
        rt.bb.set("active_mining_level", (rt.bb.tick_index, "overworld", "raw_iron", 22, 16))
        self.assertEqual(sup.step(rt, None, now_mono=1300), "timeout:" + aid)
        rt.goal_mount.mount.assert_called_once_with(None, rt.bb)

    def test_unlimited_surface_return_counts_distinct_grounded_height_records(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import Mock
        from v2.app import CompetitionSupervisor

        aid = "minecraft:husbandry/tactical_fishing"
        for unlimited in (False, True):
            with self.subTest(unlimited=unlimited):
                mgr = CompetitionManager(TaskCatalogue(), unlimited=unlimited)
                mgr.select_task(aid)
                sup = CompetitionSupervisor(mgr, start_mono=0)
                rt = SimpleNamespace(bb=Blackboard(), goal_mount=Mock())
                rt.bb.inventory_counts = {"bucket": 1}
                for i in range(37):
                    rt.bb.begin_tick()
                    rt.bb.set("active_surface_level", (rt.bb.tick_index, 4 + i), writer="surface")
                    result = sup.step(rt, None, now_mono=i * 7.3)
                    if result:
                        break
                if not unlimited:
                    self.assertEqual(result, f"timeout:{aid}")
                    continue
                self.assertIsNone(result)
                self.assertEqual(sup.started_mono, 32 * 7.3)
                for i in range(12):
                    rt.bb.begin_tick()
                    rt.bb.set("active_surface_level", (rt.bb.tick_index, 39 + i % 2), writer="surface")
                    sup.step(rt, None, now_mono=270 + i)
                self.assertEqual(sup.last_progress_mono, 36 * 7.3)
                rt.bb.begin_tick()
                self.assertEqual(sup.step(rt, None, now_mono=450), f"timeout:{aid}")

    def test_multi_bot_runner_and_workbench_competition_summary(self) -> None:
        from scripts.multi_bot_runner import build_bot_config
        from scripts.debug_workbench import summarize_competition_scores
        from pathlib import Path

        cfg, _, _ = build_bot_config(
            {"agent": {}, "mc_api": {}, "survival": {"objective": "competition"}, "debug": {}},
            index=1,
            run_id="r_test",
            api_base_url="http://127.0.0.1:18900/api/v1",
            runtime_root=Path("runtime"),
            log_root=Path("logs"),
            max_runtime_seconds=7200,
            max_steps=16000,
        )
        self.assertEqual(cfg["survival"]["max_steps"], 10000)
        self.assertEqual(cfg["survival"]["competition"]["max_seconds"], 7200)
        self.assertEqual(cfg["survival"]["competition"]["max_steps"], 16000)

        comp = summarize_competition_scores(
            {"bots": [{"bot_id": "bot_1", "total_ticks": 120, "total_stuck_ticks": 6}]},
            {"bots": {"bot_1": {"player": "SleepBot1", "comp_timeouts": 1, "comp_selects": 3, "comp_scores": []}}},
            {"players": {"SleepBot1": {"advancements": [{"key": "minecraft:story/mine_stone", "ts_ms": 1000}], "deaths": [], "bare_hand_rock_breaks": []}}},
        )
        self.assertTrue(comp["has_scores"])
        self.assertEqual(comp["max_score"], 5)


if __name__ == "__main__":
    unittest.main()
