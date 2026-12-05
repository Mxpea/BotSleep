"""Tests for night safety (dry retreat deflection, low-HP burrow), fast nether gate, underground water escape, and bounded lava search."""

from __future__ import annotations

import math
import tempfile
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Blackboard, Status
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.planner import HorizonSelector
from v2.primitives import PrimitiveContext
from v2.tasks import AcquireItemTask, EnterNetherTask, ReturnToSurfaceTask, TaskCatalogue, is_underground
from v2.tasks.competition import CompetitionManager
from v2.tasks.explore import ExploreUntilTask


class TestNightSafetyAndFastNether(unittest.TestCase):
    def test_hard_safety_retreat_deflects_laterally_away_from_water_and_lava(self) -> None:
        # Platform dry on x <= 0 (z in [-14, 14]), water across x in [1, 12]
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-12, 63, -14, 0, 63, 14, "stone")
        sim.fill(1, 63, -14, 12, 63, 14, "water", {"level": "0"})
        # Zombie west at (-2.5, 64, 0.5) -> naive retreat vector is +X straight into water!
        sim.add_entity(101, "zombie", (-2.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DryRetreatBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DryRetreatBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False, threat_radius=8.0)

                rt.tick_once()
                self.assertEqual(rt.bb.active_branch, "HardSafetyBranch")
                self.assertEqual(rt.bb.last_action_outcome, "safety_retreat:zombie")
                # Must have deflected laterally along Z on dry stone (x <= 0.5), NOT stepped into water (x >= 1)!
                self.assertLessEqual(sim.pos[0], 0.5)
                self.assertGreaterEqual(abs(sim.pos[2] - 0.5), 4.0)
                self.assertNotEqual(sim.block_name(math.floor(sim.pos[0]), 63, math.floor(sim.pos[2])), "water")
            finally:
                client.close()
                db.close()

        # Repeat with lava directly behind bot at x >= 1
        sim_lava = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_lava.fill(-12, 63, -14, 0, 63, 14, "stone")
        sim_lava.fill(1, 63, -14, 12, 63, 14, "lava", {"level": "0"})
        sim_lava.add_entity(102, "skeleton", (-2.5, 64.0, 0.5), kind="hostile")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_lava) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DryLavaBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DryLavaBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False, threat_radius=8.0)
                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_retreat:skeleton")
                self.assertLessEqual(sim_lava.pos[0], 0.5)
                self.assertGreaterEqual(abs(sim_lava.pos[2] - 0.5), 4.0)
            finally:
                client.close()
                db.close()

    def test_unarmed_confirmed_melee_hit_breaks_contact_before_trying_to_dig(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 72, 0.5))
        sim.fill(-14, 68, -14, 14, 71, 14, "stone")
        sim.health = 5.5
        sim.time_of_day = 20500
        sim.give("dirt", 3)
        sim.add_entity(211, "zombie", [2.0, 72, 0.5], kind="hostile")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ContactBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ContactBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, PendingTransactionJournal(db), enable_auto_sleep=False)
                sim.push_event("hurt", source="mob_attack", source_entity={"id": 211, "name": "zombie"})
                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_strike:zombie")
                self.assertEqual(sim.block_name(0, 71, 0), "stone")
                sim.push_event("hurt", source="mob_attack", source_entity={"id": 211, "name": "zombie"})
                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_retreat:zombie")
            finally:
                client.close()
                db.close()

    def test_empty_handed_night_shelter_uses_its_excavated_soil(self) -> None:
        for ground, sealed in (("grass_block", True), ("stone", False)):
            with self.subTest(ground=ground), tempfile.TemporaryDirectory() as td:
                sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
                sim.fill(-12, 60, -12, 12, 63, 12, "dirt" if sealed else "stone")
                sim.set_block(0, 63, 0, ground)
                sim.time_of_day, sim.health, sim.food = 19000, 7, 15
                sim.add_entity(211, "zombie", [7.5, 64, 0.5], kind="hostile")
                with VirtualMcHttpServer(sim) as srv:
                    db = UnifiedWorldDB.for_scope(td, srv.base_url, "SoilShelterBot", "w1")
                    client = MinecraftAgentClient(srv.base_url, "SoilShelterBot", "pass")
                    try:
                        client.login()
                        rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                        for _ in range(5 if sealed else 1):
                            rt.tick_once()
                            self.assertLessEqual(rt.bb.writes_this_tick, 1)
                            if rt.bb.get("in_sealed_burrow"):
                                break
                        self.assertEqual(bool(rt.bb.get("in_sealed_burrow")), sealed)
                        if sealed:
                            self.assertEqual(sim.block_name(0, 63, 0), "dirt")
                            self.assertEqual(sim.pos[1], 61)
                            sim.entities.clear()
                            sim.time_of_day = 500
                            rt.tick_once()
                            self.assertFalse(rt.bb.get("in_sealed_burrow"))
                            self.assertEqual(sim.block_name(0, 63, 0), "air")
                            self.assertLessEqual(rt.bb.writes_this_tick, 1)
                        else:
                            self.assertEqual(sim.block_name(0, 63, 0), "stone")
                    finally:
                        client.close()
                        db.close()

    def test_night_low_hp_emergency_burrow_shelter_and_exit_rules(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        # Thick 4-layer solid ground y=60..63 so digging 2 blocks down leaves safe floor y=61 and y=60
        sim.fill(-10, 60, -10, 10, 63, 10, "stone")
        sim.time_of_day = 15000  # night
        sim.health = 7.0  # <= 8.0 low HP
        sim.food = 12
        sim.give("cobblestone", 4)
        sim.give("bread", 4)
        sim.add_entity(201, "skeleton", (5.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "BurrowBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "BurrowBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)

                for _ in range(5):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if rt.bb.get("in_sealed_burrow"):
                        break

                self.assertTrue(rt.bb.get("in_sealed_burrow"))
                self.assertEqual(sim.pos[1], 61.0)  # dug down 3 blocks (63, 62, 61) for solid side support
                self.assertEqual(sim.block_name(0, 63, 0), "cobblestone")  # capped overhead with side support!

                # While night and health < 14.0, burrow stays sealed and HardSafety yields to LocalRecovery (eat)
                rt.tick_once()
                self.assertTrue(rt.bb.get("in_sealed_burrow"))
                self.assertEqual(rt.bb.active_branch, "LocalRecoveryBranch")
                self.assertEqual(rt.bb.last_action_outcome, "recovery_eat:bread")

                # If health >= 14.0 while skeleton is STILL within threat_radius, stay sealed!
                sim.health = 16.0
                rt.tick_once()
                self.assertTrue(rt.bb.get("in_sealed_burrow"))
                sim.food = 20
                rt.mount_goal(AcquireItemTask(PrimitiveContext(gw, journal), TaskCatalogue(), "iron_pickaxe", 1))
                for _ in range(12):
                    rt.tick_once()
                    self.assertEqual(rt.bb.last_action_outcome, "waiting_in_shelter")
                    self.assertEqual(rt.bb.writes_this_tick, 0)
                self.assertEqual(sim.block_name(0, 63, 0), "cobblestone")
                rt.mount_goal(None)

                # Once threats move away (safe) and health >= 14.0, clear in_sealed_burrow!
                sim.entities.clear()
                rt.tick_once()
                self.assertFalse(rt.bb.get("in_sealed_burrow"))

                # Re-verify dawn clearing: if sealed at low HP and dawn arrives, clear in_sealed_burrow!
                rt.bb.set("in_sealed_burrow", True, writer="test")
                sim.health = 7.0
                sim.time_of_day = 1000  # day
                rt.tick_once()
                self.assertFalse(rt.bb.get("in_sealed_burrow"))

                # A blast or teleport may expose a shelter before daylight.
                sim.time_of_day = 15000
                for pos in ([0.5, 62, 0.5], [3.5, 62, 0.5]):
                    sim.pos = pos
                    rt.bb.set("in_sealed_burrow", True, writer="test")
                    rt.bb.set("sealed_burrow_cap", ("overworld", (0, 64, 0)), writer="test")
                    sim.set_block(0, 64, 0, "air")
                    gw.write_through_dig("overworld", (0, 64, 0))
                    rt.tick_once()
                    self.assertFalse(rt.bb.get("in_sealed_burrow"))
                    sim.set_block(0, 64, 0, "cobblestone")
                    gw.write_through_place("overworld", (0, 64, 0), "cobblestone")
            finally:
                client.close()
                db.close()

    def test_sheltered_unarmed_miner_prepares_a_portable_workbench_without_opening_the_roof(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 69, 0.5))
        sim.fill(-1, 68, -1, 1, 71, 1, "stone")
        sim.fill(0, 69, 0, 0, 70, 0, "air")
        sim.health, sim.food, sim.time_of_day = 3.33, 14, 16000
        sim.give("birch_log", 7)
        sim.give("stick", 4)
        sim.give("cobblestone", 100)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ShelterBenchBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ShelterBenchBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                rt = BTRuntime(VirtualWorldGateway(client, db=db), journal, enable_auto_sleep=False)
                rt.bb.set("in_sealed_burrow", True, writer="test")
                rt.bb.set("sealed_burrow_cap", ("overworld", (0, 71, 0)), writer="test")
                for _ in range(4):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                self.assertEqual(sim.inventory_counts.get("crafting_table"), 1)
                self.assertEqual(sim.inventory_counts.get("birch_log"), 6)
                self.assertEqual([ep for ep, _ in sim.write_calls], ["craft", "craft"])
                self.assertEqual(sim.block_name(0, 71, 0), "stone")
                self.assertEqual(rt.bb.last_action_outcome, "waiting_in_shelter")
            finally:
                client.close()
                db.close()

    def test_sheltered_miner_can_make_a_sword_inside_a_fully_backed_workbench_alcove(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 20, 0.5))
        sim.fill(-3, 18, -3, 3, 23, 3, "stone")
        sim.fill(0, 20, 0, 0, 21, 0, "air")
        sim.set_block(2, 20, 0, "lava", {"level": "0"})
        sim.health, sim.food, sim.time_of_day = 3.33, 14, 19000
        sim.give("crafting_table", 1)
        sim.give("stone_pickaxe", 1)
        sim.give("stick", 5)
        sim.give("cobblestone", 100)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ShelterSwordBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ShelterSwordBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                rt = BTRuntime(VirtualWorldGateway(client, db=db), journal, enable_auto_sleep=False)
                rt.bb.set("in_sealed_burrow", True, writer="test")
                rt.bb.set("sealed_burrow_cap", ("overworld", (0, 22, 0)), writer="test")
                for _ in range(7):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                self.assertEqual(sim.inventory_counts.get("stone_sword"), 1)
                self.assertEqual(sim.inventory_counts.get("crafting_table"), 1)
                self.assertEqual(sim.block_name(0, 22, 0), "stone")
                self.assertEqual(sim.block_name(1, 20, 0), "stone")
                self.assertEqual([ep for ep, _ in sim.write_calls], ["dig", "place", "craft", "dig"])
            finally:
                client.close()
                db.close()

    def test_night_burrow_refuses_lava_below_and_respects_pending_unknown(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-10, 60, -10, 10, 63, 10, "stone")
        # Lava right below burrow target (0, 61, 0) -> MUST refuse to dig down!
        sim.set_block(0, 61, 0, "lava", {"level": "0"})
        sim.time_of_day = 15000
        sim.health = 6.0
        sim.give("cobblestone", 4)
        sim.add_entity(202, "skeleton", (5.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "SafeBurrowBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "SafeBurrowBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)

                rt.tick_once()
                self.assertFalse(rt.bb.get("in_sealed_burrow"))
                self.assertEqual(sim.pos[1], 64.0)
                self.assertEqual(rt.bb.last_action_outcome, "safety_retreat:skeleton")

                # PendingUnknownGuard still freezes before HardSafetyBranch
                tx_id = journal.begin_write("dig", {"pos": [0, 63, 0]}, dimension="overworld", pos=sim.pos)
                journal.resolve_write(tx_id, "unknown", details={"code": "timeout"})
                writes_before = len(sim.write_calls)
                rt.tick_once()
                self.assertEqual(rt.bb.active_branch, "PendingUnknownGuard")
                self.assertEqual(len(sim.write_calls), writes_before)
            finally:
                client.close()
                db.close()

    def test_horizon_selector_fast_tracks_portal_gate_and_suppresses_obsolete_loops(self) -> None:
        cat = TaskCatalogue()
        hs_daily = HorizonSelector(cat, objective="daily")
        bb = Blackboard()
        bb.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5]}
        bb.inventory_counts = {"iron_ingot": 4, "oak_planks": 8}
        top = hs_daily.select_top(bb, limit=5)
        self.assertEqual(top[0].goal, "enter_nether")
        self.assertEqual(top[0].priority_tag, "PORTAL_GATE_READY")
        items = [c.item for c in top]
        self.assertNotIn("wooden_pickaxe", items)
        self.assertNotIn("stone_pickaxe", items)
        self.assertNotIn("furnace", items)

        # Competition mode also fast-tracks enter_the_nether #1 even with conditional overrides expanding pool > 24
        comp = CompetitionManager(cat, eligibility_overrides={"minecraft:story/enter_the_end": True})
        hs_comp = HorizonSelector(cat, objective="competition", competition=comp)
        top_comp = hs_comp.select_top(bb, limit=5)
        self.assertEqual(top_comp[0].item, "minecraft:story/enter_the_nether")
        self.assertEqual(top_comp[0].priority_tag, "PORTAL_GATE_READY")

    def test_nether_supplier_crafts_a_carried_stone_weapon_before_the_cave_trip(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 12, 0.5))
        sim.fill(-15, 11, -4, 15, 11, 4, "stone")
        for name, qty in (("cobblestone", 40), ("stick", 2), ("crafting_table", 1),
                          ("flint_and_steel", 1), ("iron_pickaxe", 1), ("bucket", 1)):
            sim.give(name, qty)
        sim.add_entity(304, "spider", [14.5, 12, 0.5], kind="hostile")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CaveDefence", "w1")
            client = MinecraftAgentClient(srv.base_url, "CaveDefence", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(EnterNetherTask(ctx, TaskCatalogue()))
                for _ in range(5):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if sim.inventory_counts.get("stone_sword"):
                        break
                self.assertEqual(sim.inventory_counts.get("stone_sword"), 1)
                self.assertEqual(sim.inventory_counts.get("bucket"), 1)
            finally:
                client.close()
                db.close()

    def test_underground_miner_fills_bucket_from_visible_source_at_its_feet(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 12, 0.5))
        sim.fill(-4, 10, -4, 4, 16, 4, "stone")
        sim.fill(-1, 12, -1, 3, 13, 1, "air")
        sim.set_block(2, 12, 0, "water", {"level": "0"})
        sim.give("bucket", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CaveTap", "w1")
            client = MinecraftAgentClient(srv.base_url, "CaveTap", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(AcquireItemTask(ctx, TaskCatalogue(), "water_bucket", 1))
                rt.tick_once()
                self.assertEqual(sim.inventory_counts.get("water_bucket"), 1)
                self.assertEqual(rt.bb.writes_this_tick, 1)
                self.assertFalse(any(ep == "move_to" for ep, _ in sim.write_calls))
            finally:
                client.close()
                db.close()

    def test_return_to_surface_replaces_a_broken_pickaxe_without_spending_the_bucket_iron(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 26, 0.5))
        sim.fill(-4, 23, -4, 12, 31, 4, "stone")
        sim.fill(-2, 26, 0, 0, 27, 0, "air")
        for item, count in {"cobblestone": 24, "birch_planks": 6, "birch_log": 2,
                            "stick": 5, "iron_ingot": 3, "bucket": 1}.items():
            sim.give(item, count)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ExitPick", "w1")
            client = MinecraftAgentClient(srv.base_url, "ExitPick", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(ReturnToSurfaceTask(ctx, target_y=32))
                for _ in range(60):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    self.assertIn(rt.bb.goal_status, ("RUNNING", "COMPLETED"))
                    if rt.bb.goal_status == "COMPLETED":
                        break
                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertGreater(sim.pos[1], 26)
                self.assertEqual(sim.inventory_counts.get("stone_pickaxe"), 1)
                self.assertEqual(sim.inventory_counts.get("crafting_table"), 1)
                self.assertEqual(sim.inventory_counts.get("iron_ingot"), 3)
                self.assertEqual(sim.inventory_counts.get("bucket"), 1)
            finally:
                client.close()
                db.close()

    def test_underground_flint_opens_a_gallery_to_gravel(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 48, 0.5))
        sim.fill(-3, 44, -3, 12, 52, 3, "diorite")
        sim.fill(0, 48, 0, 0, 49, 0, "air")
        sim.fill(7, 48, 0, 8, 48, 0, "gravel")
        sim.fill(7, 48, 1, 8, 49, 1, "air")
        sim.give("stone_pickaxe", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "GravelGallery", "w1")
            client = MinecraftAgentClient(srv.base_url, "GravelGallery", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(AcquireItemTask(ctx, TaskCatalogue(), "flint", 1))
                for _ in range(60):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    self.assertEqual(sim.pos[1], 48)
                    if sim.inventory_counts.get("flint"):
                        break
                self.assertEqual(sim.inventory_counts.get("flint"), 1)
                self.assertEqual(sim.block_name(1, 48, 0), "air")
            finally:
                client.close()
                db.close()

    def test_lava_bucket_rechecks_a_deep_remembered_source_before_returning_to_surface(self) -> None:
        from v2.tasks.mining import ApproachLavaSourceTask

        source = (27, -20, 70)
        for name in ("lava", "stone"):
            with self.subTest(source=name), tempfile.TemporaryDirectory() as td:
                sim = VirtualMcApiServer(spawn_pos=(0.5, 48, 0.5))
                sim.fill(-3, 42, -3, 3, 52, 3, "stone")
                sim.fill(0, 48, 0, 0, 49, 0, "air")
                sim.set_block(*source, name, {"level": "0"} if name == "lava" else {})
                sim.give("bucket", 1)
                sim.give("stone_pickaxe", 1)
                with VirtualMcHttpServer(sim) as srv:
                    db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepLavaMemory", "w1")
                    client = MinecraftAgentClient(srv.base_url, "DeepLavaMemory", "pass")
                    try:
                        client.login()
                        db.save_landmark("overworld", "lava_cave", "latest", source)
                        journal = PendingTransactionJournal(db)
                        ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                        rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                        task = AcquireItemTask(ctx, TaskCatalogue(), "lava_bucket", 1)
                        rt.mount_goal(task)
                        rt.tick_once()
                        self.assertEqual(isinstance(task._active_child, ApproachLavaSourceTask), name == "lava")
                        if name == "lava":
                            self.assertEqual(task._active_child.source, source)
                            self.assertEqual(sim.write_calls[-1][0], "dig")
                        self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    finally:
                        client.close()
                        db.close()

    def test_lava_bucket_miner_descends_from_above_a_surveyed_pool(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 21.0, 0.5))
        sim.fill(-16, -33, -16, 16, 24, 16, "stone")
        sim.fill(0, 21, 0, 0, 22, 0, "air")
        sim.fill(-5, -25, -10, 4, -23, -4, "air")
        sim.set_block(-1, -26, -7, "lava", {"level": "0"})
        sim.give("bucket", 1)
        sim.give("stone_pickaxe", 2)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "LavaDescentBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "LavaDescentBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(AcquireItemTask(ctx, TaskCatalogue(), "lava_bucket", 1))
                rt.tick_once()
                self.assertEqual(sim.write_calls[-1][0], "dig")
                for _ in range(405):
                    old_y = sim.pos[1]
                    rt.tick_once()
                    self.assertLessEqual(abs(sim.pos[1] - old_y), 1.0)
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if sim.inventory_counts.get("lava_bucket"):
                        break
                self.assertEqual(sim.inventory_counts.get("lava_bucket"), 1)
            finally:
                client.close()
                db.close()

    def test_mine_water_bucket_uses_a_dry_gallery_but_rejects_a_lava_gap(self) -> None:
        for gap in (False, True):
            with self.subTest(lava_gap=gap):
                sim = VirtualMcApiServer(spawn_pos=(0.5, 36, 0.5))
                sim.fill(-3, 35, -2, 15, 35, 2, "deepslate")
                sim.fill(-3, 39, -2, 15, 39, 2, "deepslate")
                sim.set_block(11, 36, 0, "water", {"level": "0"})
                if gap:
                    sim.fill(5, 35, -2, 5, 35, 2, "lava")
                sim.give("bucket", 1)
                with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
                    db = UnifiedWorldDB.for_scope(td, srv.base_url, "WaterGallery", "w1")
                    client = MinecraftAgentClient(srv.base_url, "WaterGallery", "pass")
                    try:
                        client.login()
                        ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                        rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                        task = AcquireItemTask(ctx, TaskCatalogue(), "water_bucket", 1)
                        rt.mount_goal(task)
                        if gap:
                            rt.bb.status = client.get_status()["result"]
                            blocked = task._fluid.approach_dry_bank(rt.bb, (11, 36, 0))
                            self.assertEqual(blocked.reason, "no_dry_bank_path")
                            self.assertEqual(rt.bb.writes_this_tick, 0)
                        else:
                            for _ in range(8):
                                rt.tick_once()
                                self.assertLessEqual(rt.bb.writes_this_tick, 1)
                                if sim.inventory_counts.get("water_bucket"):
                                    break
                            self.assertEqual(sim.inventory_counts.get("water_bucket", 0), 1)
                            self.assertEqual(sim.pos[1], 36)
                    finally:
                        client.close()
                        db.close()

    def test_water_above_a_covered_mountain_shaft_sets_the_exit_height_without_a_landmark(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 68, 0.5))
        sim.fill(-5, 66, -5, 16, 74, 5, "stone")
        sim.fill(0, 68, 0, 0, 70, 0, "air")
        sim.set_block(4, 75, 0, "water", {"level": "0"})
        sim.give("stone_pickaxe", 1)
        sim.give("bucket", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "HighPond", "w1")
            client = MinecraftAgentClient(srv.base_url, "HighPond", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                goal = AcquireItemTask(PrimitiveContext(gw, journal), TaskCatalogue(), "water_bucket", 1)
                rt.mount_goal(goal)
                rt.tick_once()
                self.assertEqual(goal._active_child.name, "return_to_surface")
                self.assertEqual(goal._active_child.target_y, 76)
                self.assertEqual(sim.write_calls[-1][0], "dig")
            finally:
                client.close()
                db.close()

    def test_water_seeker_finishes_the_shaft_below_a_hillside_pond(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 58, 0.5))
        sim.fill(-3, 56, -3, 15, 62, 4, "stone")
        sim.fill(-1, 58, 0, 1, 59, 0, "air")
        sim.set_block(10, 63, 0, "water", {"level": "0"})
        sim.give("stone_pickaxe", 1)
        sim.give("bucket", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "PondExit", "w1")
            client = MinecraftAgentClient(srv.base_url, "PondExit", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)
                bb.set("last_surface_anchor", (0, 67, 2), writer="surface")
                task = AcquireItemTask(ctx, TaskCatalogue(), "water_bucket", 1)
                task.on_tick(bb)
                self.assertIsInstance(task._active_child, ReturnToSurfaceTask)
                self.assertEqual(task._active_child.target_y, 67)
                bb.begin_tick()
                explore = ExploreUntilTask(ctx, lambda *_: False, name="find_lava")
                explore.on_tick(bb)
                self.assertIsInstance(explore._active_child, ReturnToSurfaceTask)
                self.assertEqual(explore._active_child.target_y, 67)
            finally:
                client.close()
                db.close()

    def test_acquire_water_bucket_underground_returns_to_surface_and_flint_uses_carried_gravel(self) -> None:
        # 1) Underground with bucket and distant cave water pocket -> must trigger ReturnToSurfaceTask first!
        sim = VirtualMcApiServer(spawn_pos=(0.5, 42.0, 0.5))
        sim.fill(-6, 40, -6, 6, 48, 6, "stone")
        sim.fill(0, 42, 0, 2, 43, 0, "air")
        # Distant exposed cave water 16m away (should NOT wander caves for it!)
        sim.fill(14, 41, 0, 18, 43, 0, "air")
        sim.set_block(17, 41, 0, "water", {"level": "0"})
        sim.give("bucket", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CaveWaterBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "CaveWaterBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim.inventory_counts)

                self.assertTrue(is_underground(bb, gw))
                task = AcquireItemTask(ctx, cat, "water_bucket", 1)
                res = task.on_tick(bb)
                self.assertEqual(res, "RUNNING")
                self.assertIsInstance(task._active_child, ReturnToSurfaceTask)
            finally:
                client.close()
                db.close()

        # 2) Carried gravel place->dig loop for flint runs BEFORE distant natural gravel!
        sim2 = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim2.fill(-6, 63, -6, 26, 63, 6, "stone")
        # Distant natural gravel at x=22 (within radius=32)
        sim2.set_block(22, 64, 0, "gravel")
        sim2.give("gravel", 2)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim2) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "FlintBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "FlintBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(AcquireItemTask(ctx, cat, "flint", 1))

                for _ in range(8):
                    rt.tick_once()
                    if sim2.inventory_counts.get("flint", 0) >= 1:
                        break
                self.assertGreaterEqual(sim2.inventory_counts.get("flint", 0), 1)
                # Must NOT have walked 22m to distant gravel!
                self.assertLess(sim2.pos[0], 6.0)
                self.assertEqual(sim2.block_name(22, 64, 0), "gravel")
            finally:
                client.close()
                db.close()

    def test_enter_nether_bounded_lava_search_excludes_visited_sectors_and_descends_to_y11(self) -> None:
        # Case A: Surface has zero lava; the fourth wide sector has a continuous eastward descent toward a deep lava pool.
        sim_deep = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5), loaded_radius=140)
        sim_deep.fill(-60, 63, -60, 60, 63, 60, "stone")
        # Keep the full eastward staircase in rock; a blind switchback now needs explicit model approval.
        sim_deep.fill(-6, 8, -58, 62, 63, -46, "stone")
        # The pool is outside the surface survey and enters range late in the descent.
        sim_deep.fill(114, 9, -49, 118, 12, -45, "stone")
        sim_deep.fill(115, 10, -48, 117, 12, -46, "air")
        sim_deep.set_block(116, 10, -47, "lava", {"level": "0"})
        sim_deep.give("iron_pickaxe", 1)
        sim_deep.give("water_bucket", 1)
        sim_deep.give("flint_and_steel", 1)
        sim_deep.give("cobblestone", 16)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_deep) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepLavaBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeepLavaBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = EnterNetherTask(ctx, cat)
                rt.mount_goal(task)

                found_lava = False
                lowest_y = sim_deep.pos[1]
                for _ in range(280):
                    lowest_y = min(lowest_y, sim_deep.pos[1])
                    rt.tick_once()
                    if task._portal_anchor is not None:
                        found_lava = True
                        break
                self.assertTrue(bool(rt.bb.get("excluded_sectors")))
                self.assertGreaterEqual(len(rt.bb.get("excluded_sectors") or {}), 4)
                self.assertTrue(found_lava, f"Failed to find y=10 lava; pos={sim_deep.pos}, anchor={task._portal_anchor}")
                self.assertLessEqual(lowest_y, 12.0)
            finally:
                client.close()
                db.close()

        # Case B: Completely lava-free flat world -> must bound exploration, exclude sectors, and exit cleanly with NEEDS_AI
        sim_empty = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5), loaded_radius=128)
        sim_empty.fill(-120, 63, -120, 120, 63, 120, "stone")
        sim_empty.give("iron_pickaxe", 1)
        sim_empty.give("water_bucket", 1)
        sim_empty.give("flint_and_steel", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_empty) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NoLavaBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "NoLavaBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = EnterNetherTask(ctx, cat)
                rt.mount_goal(task)

                for _ in range(80):
                    rt.tick_once()
                    if rt.bb.goal_status == "NEEDS_AI":
                        break
                self.assertEqual(rt.bb.goal_status, "NEEDS_AI")
                self.assertEqual(rt.bb.last_failure_reason, "no_lava_pool_found")
                self.assertGreaterEqual(len(rt.bb.get("excluded_sectors") or {}), 8)
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
