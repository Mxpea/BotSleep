"""Tests for EmergencyFoodBranch, HuntFoodTask crop foraging, FOOD_HUNT scheduler injection, and Y=62 crust ascent."""

from __future__ import annotations

import tempfile
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Blackboard
from v2.bt.kernel import Status
from v2.domain import block_coord
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.planner.competition_scheduler import CompetitionScheduler
from v2.primitives import PrimitiveContext
from v2.tasks import AcquireItemTask, TaskCatalogue
from v2.tasks.base import Task
from v2.tasks.competition import CompetitionManager
from v2.tasks.food import EmergencyFoodBranch, HuntFoodTask
from v2.tasks.surface import ReturnToSurfaceTask


class _DummyGoalTask(Task):
    def __init__(self) -> None:
        super().__init__("dummy_goal")
        self.ticks = 0

    def is_finished(self, bb: Blackboard) -> bool:
        return False

    def on_tick(self, bb: Blackboard) -> str:
        self.ticks += 1
        return "RUNNING"


class _CropDropMcServer(VirtualMcApiServer):
    """VirtualMcApiServer subclass mapping melon/carrots block digs to edible item drops."""

    def handle(self, method: str, endpoint: str, payload=None, params=None):
        res = super().handle(method, endpoint, payload, params)
        if endpoint.lstrip("/") == "dig" and isinstance(res, dict) and res.get("ok"):
            dug = (res.get("result") or {}).get("dug")
            if dug == "melon":
                self.consume("melon", 1)
                self.give("melon_slice", 4)
            elif dug == "carrots":
                self.consume("carrots", 1)
                self.give("carrot", 3)
        return res


class TestEmergencyFoodAndHillsideSurface(unittest.TestCase):
    def test_hunt_food_task_harvests_melon_and_carrots_without_animals(self) -> None:
        sim = _CropDropMcServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-8, 63, -8, 8, 63, 8, "grass_block")
        sim.time_of_day = 2000
        sim.set_block(2, 64, 0, "melon")
        sim.set_block(-2, 64, 0, "carrots")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CropBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "CropBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                ctx = PrimitiveContext(gw, journal)

                task = HuntFoodTask(ctx, min_food_items=4, max_steps=12)
                rt.mount_goal(task)
                for _ in range(6):
                    rt.tick_once()
                    if rt.bb.goal_status == "COMPLETED":
                        break
                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertGreaterEqual(
                    sim.inventory_counts.get("melon_slice", 0) + sim.inventory_counts.get("carrot", 0),
                    4,
                )
            finally:
                client.close()
                db.close()

    def test_emergency_food_branch_preempts_collects_eats_and_yields(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-10, 63, -10, 10, 63, 10, "grass_block")
        sim.time_of_day = 2000
        sim.health = 2.0
        sim.food = 6
        sim.add_entity(201, "cow", [2.5, 64.0, 0.5], kind="passive", health=10.0)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "HungryBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "HungryBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(gw, journal)
                food_branch = EmergencyFoodBranch(ctx, min_food_items=2, max_steps=12, cooldown_seconds=90.0)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False, food_branch=food_branch)
                dummy = _DummyGoalTask()
                rt.mount_goal(dummy)

                # Tick 1: EmergencyFood strikes cow -> sim grants 2 beef -> active_branch == EmergencyFood
                rt.tick_once()
                self.assertEqual(rt.bb.active_branch, "EmergencyFood")
                self.assertEqual(dummy.ticks, 0)
                self.assertGreaterEqual(sim.inventory_counts.get("beef", 0), 2)

                # Tick 2: LocalRecoveryBranch runs BEFORE EmergencyFood and eats beef!
                rt.tick_once()
                self.assertEqual(rt.bb.active_branch, "LocalRecoveryBranch")
                self.assertGreater(sim.food, 6)
            finally:
                client.close()
                db.close()

    def test_emergency_food_branch_guards_underground_crust_night_and_stocked(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 62.0, 0.5))
        sim.fill(-4, 61, -4, 4, 61, 4, "stone")
        sim.fill(-4, 64, -4, 4, 64, 4, "dirt")
        sim.fill(-4, 65, -4, 4, 65, 4, "grass_block")
        sim.time_of_day = 2000
        sim.health = 4.0
        sim.food = 6

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "GuardBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "GuardBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(gw, journal)
                branch = EmergencyFoodBranch(ctx, min_food_items=3, max_steps=10)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False, food_branch=branch)

                # Under dirt/grass crust at Y=62 -> stays inactive
                rt.observe.tick(rt.bb)
                self.assertEqual(branch.update(rt.bb), Status.FAILURE)

                # Open sky at Y=66, but night -> stays inactive
                sim.pos = [0.5, 66.0, 0.5]
                sim.time_of_day = 15000
                rt.observe.tick(rt.bb)
                self.assertEqual(branch.update(rt.bb), Status.FAILURE)

                # Open sky daytime, but already holding >= 2 edible food -> stays inactive
                sim.time_of_day = 2000
                sim.give("bread", 2)
                rt.observe.tick(rt.bb)
                self.assertEqual(branch.update(rt.bb), Status.FAILURE)

                # Underground Y=40 -> stays inactive
                sim.inventory_counts.clear()
                sim.pos = [0.5, 40.0, 0.5]
                rt.observe.tick(rt.bb)
                self.assertEqual(branch.update(rt.bb), Status.FAILURE)
            finally:
                client.close()
                db.close()

    def test_emergency_food_branch_cooldown_resets_after_24m_and_stop_zero_writes(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 66.0, 0.5))
        sim.fill(-40, 65, -40, 40, 65, 40, "grass_block")
        sim.time_of_day = 2000
        sim.health = 6.0
        sim.food = 8

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CooldownBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "CooldownBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(gw, journal)
                # Use max_steps=1 so FAILED_LOCAL / NEEDS_AI hits quickly with zero animals/crops
                branch = EmergencyFoodBranch(ctx, min_food_items=3, max_steps=1, cooldown_seconds=120.0)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False, food_branch=branch)

                rt.observe.tick(rt.bb)
                # First tick runs ExploreUntilTask child step (or exhausts on next)
                branch.update(rt.bb)
                rt.observe.tick(rt.bb)
                res = branch.update(rt.bb)
                self.assertEqual(res, Status.FAILURE)
                self.assertGreater(branch._cooldown_until, 0.0)

                # Same spot -> cooldown blocks immediately with zero writes
                writes_before = len(sim.write_calls)
                self.assertEqual(branch.update(rt.bb), Status.FAILURE)
                self.assertEqual(len(sim.write_calls), writes_before)

                # Move >= 24m away from cooldown position -> cooldown resets and activates again
                sim.pos = [40.5, 66.0, 0.5]
                sim.add_entity(301, "pig", [42.0, 66.0, 0.5], kind="passive", health=10.0)
                rt.observe.tick(rt.bb)
                self.assertEqual(branch.update(rt.bb), Status.RUNNING)

                # Pure-memory stop makes zero HTTP writes
                writes_before_stop = len(sim.write_calls)
                branch.stop(rt.bb)
                self.assertEqual(len(sim.write_calls), writes_before_stop)
            finally:
                client.close()
                db.close()

    def test_competition_scheduler_injects_food_hunt_when_hungry_on_surface(self) -> None:
        cat = TaskCatalogue()
        comp = CompetitionManager(cat)
        sched = CompetitionScheduler(cat, comp)

        bb = Blackboard()
        bb.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "time_of_day": 3000, "food": 8, "health": 10.0}
        bb.inventory_counts = {"stone_pickaxe": 1}
        bb.entities = [{"id": 88, "name": "cow", "type": "passive", "pos": [5.5, 64.0, 0.5]}]

        cands = sched.select_top(bb, limit=5)
        self.assertEqual(cands[0].goal, "hunt_food")
        self.assertEqual(cands[0].priority_tag, "FOOD_HUNT")

    def test_return_to_surface_does_not_stop_at_y62_under_dirt_crust(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 60.0, 0.5))
        sim.fill(-4, 59, -4, 16, 62, 4, "stone")
        sim.fill(-4, 63, -4, 16, 64, 4, "dirt")
        sim.fill(-4, 65, -4, 16, 65, 4, "grass_block")
        # Carve pocket at spawn Y=60..62
        sim.fill(0, 60, 0, 0, 62, 0, "air")
        sim.give("iron_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "SurfaceBreakBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "SurfaceBreakBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(gw, journal)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = ReturnToSurfaceTask(ctx, target_y=62)
                rt.mount_goal(task)

                saw_y62_not_finished = False
                for _ in range(90):
                    rt.tick_once()
                    if block_coord(sim.pos)[1] == 62 and not task.is_finished(rt.bb):
                        saw_y62_not_finished = True
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertTrue(saw_y62_not_finished, "Should stay unfinished at Y=62 beneath dirt/grass crust")
                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertGreaterEqual(block_coord(sim.pos)[1], 65)
            finally:
                client.close()
                db.close()

    def test_acquire_water_bucket_at_y62_under_crust_breaks_to_sky_instead_of_cave_loop(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 62.0, 0.5))
        sim.fill(-4, 57, -4, 16, 63, 10, "stone")
        sim.fill(-4, 64, -4, 16, 64, 10, "dirt")
        sim.fill(-4, 65, -4, 16, 65, 10, "grass_block")
        sim.fill(0, 62, 0, 0, 63, 0, "air")
        # Unreachable cave water below at (8, 58, 8)
        sim.set_block(8, 58, 8, "water", {"level": 0})
        sim.give("bucket", 1)
        sim.give("diamond_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CrustWaterBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "CrustWaterBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(gw, journal)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                acq = AcquireItemTask(ctx, TaskCatalogue(), "water_bucket", 1)
                rt.mount_goal(acq)

                rt.tick_once()
                self.assertIsInstance(acq._active_child, ReturnToSurfaceTask)

                for _ in range(60):
                    rt.tick_once()
                    if block_coord(sim.pos)[1] >= 65:
                        break
                self.assertGreaterEqual(block_coord(sim.pos)[1], 65)
            finally:
                client.close()
                db.close()

    def test_hard_safety_mob_relog_escape_triggers_disconnect_connect_and_respects_cooldown(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-6, 63, -6, 6, 63, 6, "stone")
        sim.health = 6.0
        sim.food = 18
        sim.add_entity(401, "zombie", [3.5, 64.0, 0.5], kind="hostile", health=20.0)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "RelogBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "RelogBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False, enable_mob_relog=True)
                rt.hard_safety.mob_relog_pause_seconds = 0.0
                rt.hard_safety.mob_relog_cooldown_seconds = 45.0

                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_mob_relog:zombie")
                eps = [ep for ep, _ in sim.read_calls] + [ep for ep, _ in sim.write_calls]
                self.assertIn("disconnect", eps)
                self.assertIn("connect", eps)

                # Cooldown blocks immediate repeat relog
                disconnects_before = eps.count("disconnect")
                rt.tick_once()
                eps_after = [ep for ep, _ in sim.read_calls] + [ep for ep, _ in sim.write_calls]
                self.assertEqual(eps_after.count("disconnect"), disconnects_before)
            finally:
                client.close()
                db.close()

    def test_hard_safety_mob_relog_disabled_by_default_and_skips_healthy_armed_single_mob(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-6, 63, -6, 6, 63, 6, "stone")
        sim.health = 18.0
        sim.food = 18
        sim.give("iron_sword", 1)
        sim.add_entity(402, "zombie", [3.5, 64.0, 0.5], kind="hostile", health=20.0)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "HealthyRelogBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "HealthyRelogBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                # Default disabled (even at low HP)
                sim_low = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
                sim_low.fill(-6, 63, -6, 6, 63, 6, "stone")
                sim_low.health = 5.0
                sim_low.add_entity(403, "zombie", [3.5, 64.0, 0.5], kind="hostile", health=20.0)
                with VirtualMcHttpServer(sim_low) as srv_low:
                    c2 = MinecraftAgentClient(srv_low.base_url, "DefaultOffBot", "pass")
                    db2 = UnifiedWorldDB.for_scope(td, srv_low.base_url, "DefaultOffBot", "w1")
                    try:
                        c2.login()
                        gw2 = VirtualWorldGateway(c2, db=db2)
                        j2 = PendingTransactionJournal(db2)
                        rt2 = BTRuntime(gw2, j2, enable_auto_sleep=False)
                        rt2.tick_once()
                        eps2 = [ep for ep, _ in sim_low.read_calls] + [ep for ep, _ in sim_low.write_calls]
                        self.assertNotIn("disconnect", eps2)
                    finally:
                        c2.close()
                        db2.close()

                # Enabled, but healthy + armed against single zombie -> no relog
                rt = BTRuntime(gw, journal, enable_auto_sleep=False, enable_mob_relog=True)
                rt.hard_safety.mob_relog_pause_seconds = 0.0
                rt.tick_once()
                eps = [ep for ep, _ in sim.read_calls] + [ep for ep, _ in sim.write_calls]
                self.assertNotIn("disconnect", eps)
            finally:
                client.close()
                db.close()

    def test_deep_miner_accepts_diamond_pickaxe_at_y19_with_31_wood_eq(self) -> None:
        from v2.tasks import MineResourceTask

        sim = VirtualMcApiServer(spawn_pos=(0.5, 19.0, 0.5))
        sim.fill(-4, 15, -4, 8, 25, 8, "stone")
        sim.fill(0, 19, 0, 0, 20, 0, "air")
        sim.give("diamond_pickaxe", 1)
        sim.give("birch_log", 7)
        sim.give("crafting_table", 1)
        sim.give("torch", 4)
        sim.give("stick", 2)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepPickBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeepPickBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(gw, journal)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.bb.set("forbid_surface_return", True, writer="test")
                miner = MineResourceTask(ctx, TaskCatalogue(), "obsidian", 1, target_y=-53)
                rt.mount_goal(miner)
                rt.tick_once()
                self.assertEqual(rt.bb.goal_status, "RUNNING")
                self.assertNotEqual(rt.bb.last_failure_reason, "underground_surface_gather:oak_log")
                self.assertIsNone(miner._active_child)
            finally:
                client.close()
                db.close()

    def test_acquire_obsidian_approaches_lava_between_16m_and_48m_underground(self) -> None:
        from v2.tasks.mining import ApproachLavaSourceTask

        sim = VirtualMcApiServer(spawn_pos=(0.5, 0.0, 0.5))
        sim.fill(-4, -10, -4, 30, 8, 6, "stone")
        sim.fill(0, 0, 0, 0, 1, 0, "air")
        sim.set_block(24, -8, 0, "lava", {"level": 0})
        sim.set_block(24, -7, 0, "air")
        sim.give("diamond_pickaxe", 1)
        sim.give("water_bucket", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "LavaFarObsBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "LavaFarObsBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(gw, journal)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.bb.set("forbid_surface_return", True, writer="test")
                acq = AcquireItemTask(ctx, TaskCatalogue(), "obsidian", 1)
                rt.mount_goal(acq)
                rt.tick_once()
                self.assertEqual(rt.bb.goal_status, "RUNNING")
                self.assertNotEqual(rt.bb.last_failure_reason, "underground_surface_gather:obsidian")
                self.assertIsInstance(acq._active_child, ApproachLavaSourceTask)
            finally:
                client.close()
                db.close()

    def test_multihop_navigator_reuses_3d_dig_plan_and_skips_rock_collect(self) -> None:
        from v2.gateway.multihop_navigator import MultiHopNavigator

        sim = VirtualMcApiServer(spawn_pos=(0.5, 0.0, 0.5))
        sim.fill(-2, -1, -2, 8, 4, 2, "deepslate")
        sim.fill(0, 0, 0, 1, 1, 0, "air")
        sim.fill(4, 0, 0, 6, 1, 0, "air")
        sim.give("diamond_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NavCacheBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "NavCacheBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                nav = MultiHopNavigator(gw, journal)
                st = client.get_status()["result"]
                inv = {"diamond_pickaxe": 1}

                # Enter 3D pathfinder directly via prefer_3d=True
                orig_plan = nav.pathfinder.plan
                plan_calls = 0

                def counted_plan(*args, **kwargs):
                    nonlocal plan_calls
                    plan_calls += 1
                    return orig_plan(*args, **kwargs)

                nav.pathfinder.plan = counted_plan  # type: ignore[method-assign]

                out1 = nav.step_toward((5.5, 0.0, 0.5), st, inventory_counts=inv, prefer_3d=True)
                self.assertEqual(out1.action_taken, "dig")
                self.assertEqual(plan_calls, 1)

                # Second consecutive dig reuses the cached 3D plan without replanning
                st2 = client.get_status()["result"]
                out2 = nav.step_toward((5.5, 0.0, 0.5), st2, inventory_counts=inv, prefer_3d=True)
                self.assertEqual(out2.action_taken, "dig")
                self.assertEqual(plan_calls, 1)

                dig_calls = [p for ep, p in sim.write_calls if ep == "dig"]
                self.assertGreaterEqual(len(dig_calls), 2)
                self.assertFalse(dig_calls[0]["collect"])
                self.assertFalse(dig_calls[1]["collect"])

                # Third tick walks into cleared cell using the same cached 3D plan
                st3 = client.get_status()["result"]
                out3 = nav.step_toward((5.5, 0.0, 0.5), st3, inventory_counts=inv, prefer_3d=True)
                self.assertEqual(out3.action_taken, "move_to")
                self.assertEqual(plan_calls, 1)

                # Failure on next dig clears cached plan so subsequent tick replans
                sim.inject_fault("tool_broken", "dig")
                st4 = client.get_status()["result"]
                out4 = nav.step_toward((5.5, 0.0, 0.5), st4, inventory_counts=inv, prefer_3d=True)
                self.assertEqual(out4.status, "BLOCKED")
                self.assertIsNone(nav._cached_3d_plan)
            finally:
                client.close()
                db.close()

    def test_multihop_navigator_collects_ore_and_obsidian_in_3d_dig(self) -> None:
        from v2.gateway.multihop_navigator import MultiHopNavigator

        sim = VirtualMcApiServer(spawn_pos=(0.5, 0.0, 0.5))
        sim.fill(-2, -1, -2, 8, 4, 2, "bedrock")
        sim.fill(0, 0, 0, 1, 1, 0, "air")
        sim.set_block(2, 0, 0, "air")
        sim.set_block(2, 1, 0, "iron_ore")
        sim.fill(3, 0, 0, 5, 1, 0, "air")
        sim.give("diamond_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NavOreBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "NavOreBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                nav = MultiHopNavigator(gw, journal)
                st = client.get_status()["result"]
                inv = {"diamond_pickaxe": 1}

                out = nav.step_toward(
                    (5.5, 0.0, 0.5),
                    st,
                    inventory_counts=inv,
                    allow_floor_opening=True,
                    prefer_3d=True,
                )
                self.assertEqual(out.action_taken, "dig")
                dig_calls = [p for ep, p in sim.write_calls if ep == "dig"]
                self.assertEqual(len(dig_calls), 1)
                self.assertTrue(dig_calls[0]["collect"])
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
