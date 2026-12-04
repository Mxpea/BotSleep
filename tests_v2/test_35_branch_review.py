"""Regression cases from the dev-ink-v2 branch review, using a scoped local world."""
from collections import deque
from contextlib import ExitStack
from tempfile import TemporaryDirectory
import time
import math
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.app import CompetitionSupervisor
from v2.bt.blackboard import Blackboard
from v2.bt.branches.hard_safety import HardSafetyBranch
from v2.bt.branches.local_recovery import LocalRecoveryBranch
from v2.bt.kernel import Status
from v2.bt.portable_stations import save_owned_station
from v2.bt.runtime import BTRuntime
from v2.bt.watchdog import LoopWatchdogNode
from v2.domain import block_coord
from v2.gateway import VirtualWorldGateway
from v2.gateway.world_proxy import BucketSightPlan
from v2.kernel import APIError, MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.planner.competition_scheduler import CompetitionScheduler
from v2.planner.deps_planner import DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.primitives import PrimitiveContext
from v2.primitives.base import ActionOutcome
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.primitives.fluid import FluidPrimitive
from v2.primitives.place_build import PlaceBuildPrimitive
from v2.tasks.acquire import AcquireItemTask, SmeltItemTask
from v2.tasks.advancement_actions import CombatAndRangedAdvTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition import CompetitionManager
from v2.tasks.corpse import RecoverDeathDropTask
from v2.tasks.food import nearby_food_animals
from v2.tasks.mining import ApproachLavaSourceTask, ApproachPortalWorksiteTask, MineResourceTask
from v2.tasks.mob_gather import GatherMobDropTask
from v2.tasks.nether_portal import EnterNetherTask
from v2.tasks.surface import ReturnToSurfaceTask


class TestBranchReview(unittest.TestCase):
    def setUp(self):
        self.sim = VirtualMcApiServer(spawn_pos=(0.5, 46, 0.5))
        stack = ExitStack()
        self.addCleanup(stack.close)
        server = stack.enter_context(VirtualMcHttpServer(self.sim))
        self.db = UnifiedWorldDB.for_scope(stack.enter_context(TemporaryDirectory()), server.base_url, "ReviewBot", "review")
        self.addCleanup(self.db.close)
        self.client = MinecraftAgentClient(server.base_url, "ReviewBot", "pw")
        self.addCleanup(self.client.close)
        self.client.login()
        self.gw = VirtualWorldGateway(self.client, db=self.db)
        self.ctx = PrimitiveContext(self.gw, PendingTransactionJournal(self.db))
        self.cat = TaskCatalogue()
        self.bb = Blackboard()
        self.observe()

    def observe(self):
        self.bb.begin_tick()
        self.bb.status = self.client.get_status()["result"]
        self.bb.inventory_counts = dict(self.sim.inventory_counts)

    def test_small_iron_order_collects_the_six_individually_finished_ingots(self):
        self.sim.fill(-3, 45, -3, 3, 45, 3, "stone")
        self.sim.set_block(1, 46, 0, "furnace")
        self.sim.smelt_items_per_cycle = 1
        self.sim.smelt_ticks_required = 1
        for item, count in {"raw_iron": 6, "coal": 1, "stick": 2}.items():
            self.sim.give(item, count)
        parent = AcquireItemTask(self.ctx, self.cat, "iron_ingot", 1)
        output_seen = set()
        for _ in range(48):
            self.observe()
            result = parent.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if isinstance(parent._active_child, SmeltItemTask):
                parent._active_child.poll_interval_seconds = 0
                parent._active_child._next_inspect_at = 0
                output_seen.add(parent._active_child.observed_output_count)
            if result == "COMPLETED":
                break
        self.assertTrue({1, 2, 3, 4, 5}.issubset(output_seen))
        self.assertEqual(self.sim.inventory_counts.get("iron_ingot"), 6)
        takes = [op for ep, args in self.sim.write_calls if ep == "window/act"
                 for op in args["ops"] if op.get("from") == "output"]
        self.assertEqual(len(takes), 1)

    def test_workstation_placement_tries_new_sites_after_confirmed_server_refusals(self):
        self.sim.fill(-3, 45, -3, 3, 45, 3, "stone")
        self.sim.set_block(-2, 46, 0, "torch")
        self.sim.give("furnace", 1)
        self.sim.inject_fault("place_failed", "place")
        self.sim.inject_fault("place_failed", "place")
        primitive = PlaceBuildPrimitive(self.ctx)
        with patch.object(self.client, "place_block", wraps=self.client.place_block) as place:
            for expected in ("PROGRESSED", "PROGRESSED", "OK"):
                self.observe()
                self.assertEqual(primitive.place_near_player(self.bb, "furnace").status, expected)
                self.assertEqual(self.bb.writes_this_tick, 1)
        self.assertEqual(place.call_args_list[0].args, ("furnace",))
        self.assertNotEqual(place.call_args_list[1].args, place.call_args_list[2].args)
        self.assertEqual(self.sim.block_name(*place.call_args_list[2].args[1:]), "furnace")
        self.assertEqual(self.sim.block_name(-2, 46, 0), "torch")

    def test_crafter_reserves_its_table_ingredient_while_crafting_the_mining_pick(self):
        from tests_v2.sim.virtual_mc_api import SIM_RECIPES

        self.sim.fill(-5, 45, -5, 5, 45, 5, "stone")
        for item, count in {"crafting_table": 1, "iron_ingot": 8, "stick": 2, "oak_planks": 4, "dropper": 1}.items():
            self.sim.give(item, count)
        task = AcquireItemTask(self.ctx, self.cat, "crafter", 1)
        recipe = self.cat.get_best_recipe("crafter", self.sim.inventory_counts)
        with patch.dict(SIM_RECIPES, {"crafter": (True, 1, recipe.ingredients)}):
            for _ in range(24):
                self.observe()
                result = task.tick(self.bb)
                self.assertLessEqual(self.bb.writes_this_tick, 1)
                if self.sim.inventory_counts.get("iron_pickaxe") and not self.sim.inventory_counts.get("redstone"):
                    self.sim.give("redstone", 2)
                if result == "COMPLETED":
                    break
        self.assertEqual(result, "COMPLETED")
        self.assertEqual(self.sim.inventory_counts.get("crafter"), 1)
        self.assertEqual(self.sim.inventory_counts.get("iron_pickaxe"), 1)
        self.assertEqual(self.sim.inventory_counts.get("crafting_table"), 1)

    def _check_partial_batch_harvest(self, *, burning, timeout):
        pos = (1, 46, 0)
        self.sim.fill(-2, 45, -2, 2, 45, 2, "stone")
        self.sim.set_block(*pos, "furnace")
        self.sim.containers[pos] = {
            "type": "furnace", "input": {"name": "raw_iron", "count": 5},
            "output": {"name": "iron_ingot", "count": 1}, "remaining_ticks": 20,
            "fuel": {"name": "coal", "count": 1} if burning else None,
        }
        task = SmeltItemTask(self.ctx, self.cat, "iron_ingot", 1)
        task._surplus_batch_pos = pos
        task._surplus_batch_until = time.monotonic() + timeout
        for _ in range(4):
            self.observe()
            task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.inventory_counts.get("iron_ingot") == 1:
                break
        self.assertEqual(self.sim.inventory_counts.get("iron_ingot"), 1)
        self.assertEqual(self.sim.containers[pos]["input"]["count"], 5)

    def test_mined_drop_beyond_a_diorite_lintel_keeps_its_pickup_route(self):
        self.sim.fill(0, 46, -2, 10, 54, 2, "bedrock")
        self.sim.fill(4, 50, 0, 8, 51, 0, "air")
        self.sim.set_block(6, 51, 0, "diorite")
        self.sim.pos = [5.45, 50, 0.5]
        self.sim.give("stone_pickaxe", 1)
        self.observe()
        self.bb.entities = [{"id": 7, "name": "item", "item": "raw_ironx1", "pos": [7.5, 50, 0.5]}]
        prim = DigCollectPrimitive(self.ctx)
        prim._record_post_dig_drop_hint(self.bb, (7, 50, 0))
        with patch.object(self.client, "move_to", side_effect=APIError("path_not_found", "blocked by lintel")):
            for _ in range(3):
                self.observe()
                prim.pickup_pending_drop(self.bb)
                self.assertLessEqual(self.bb.writes_this_tick, 1)
                if self.sim.block_name(6, 51, 0) == "air":
                    break
        self.assertEqual(self.sim.block_name(6, 51, 0), "air")
        self.assertEqual(self.sim.block_name(6, 49, 0), "bedrock")

    def test_nested_miners_share_a_failed_drop_route_until_the_approach_changes(self):
        pos = (3.9, 46.0, 2.4)
        self.bb.entities = [{"name": "item", "item": "raw_iron", "id": 71, "pos": list(pos)}]
        parent, child = DigCollectPrimitive(self.ctx), DigCollectPrimitive(self.ctx)
        with (patch.object(parent._nav, "step_to", return_value=ActionOutcome("FAILED_LOCAL", "navigate", reason="no_3d_path")) as first,
              patch.object(child._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as retry):
            parent._record_post_dig_drop_hint(self.bb, (1, 46, 0))
            parent.pickup_pending_drop(self.bb)
            first.assert_called_once()
            self.observe()
            child._record_post_dig_drop_hint(self.bb, (1, 46, 0))
            self.assertIsNone(child.pickup_pending_drop(self.bb))
            retry.assert_not_called()
            self.sim.pos = [1.5, 46, 0.5]
            self.observe()
            child._record_post_dig_drop_hint(self.bb, (2, 46, 0))
            self.assertEqual(child.pickup_pending_drop(self.bb).status, "PROGRESSED")
            retry.assert_called_once()

    def test_furnace_order_survives_rejected_workbench_sites_in_a_tight_shaft(self):
        self.sim.fill(-3, 45, -3, 3, 45, 3, "deepslate")
        self.sim.give("crafting_table", 1)
        self.sim.give("cobblestone", 8)
        normal = self.client.place_block
        attempts = []
        def reject_first_sites(item, x=None, y=None, z=None):
            if item == "crafting_table":
                pos = (x, y, z)
                attempts.append(pos)
                if len(attempts) <= 3:
                    code = "blocked_by_self" if len(attempts) == 3 else "no_support"
                    raise APIError(code, "rejected placement")
            return normal(item, x, y, z)
        parent = AcquireItemTask(self.ctx, self.cat, "furnace", 1)
        with patch.object(self.client, "place_block", side_effect=reject_first_sites):
            for _ in range(15):
                self.observe()
                result = parent.tick(self.bb)
                self.assertIn(result, ("RUNNING", "COMPLETED"))
                self.assertLessEqual(self.bb.writes_this_tick, 1)
                if result == "COMPLETED":
                    break
        self.assertEqual(result, "COMPLETED")
        self.assertEqual(len(attempts), 4)
        self.assertEqual(attempts[0], (None, None, None))
        self.assertEqual(len(set(attempts)), 4)
        self.assertEqual(self.sim.inventory_counts.get("furnace"), 1)

    def test_critically_wounded_miner_seeks_air_on_first_submerged_sample(self):
        self.sim.fill(-2, 5, -2, 2, 5, 2, "stone")
        self.sim.set_block(0, 7, 0, "water")
        self.sim.health = 2
        for missing in (True, False):
            with self.subTest(missing=missing):
                self.sim.pos = [0.5, 6, 0.5]
                self.observe()
                if missing:
                    self.bb.status.pop("oxygen", None)
                else:
                    self.bb.status["oxygen"] = 20
                safety = HardSafetyBranch(self.gw, self.ctx.journal)
                self.assertEqual(safety.update(self.bb), Status.RUNNING)
                self.assertEqual(self.bb.last_action_outcome, "safety_swim_to_air")
                self.assertEqual(self.bb.writes_this_tick, 1)

    def test_mineshaft_spiders_behind_thick_rock_do_not_preempt_open_or_contact_threats(self):
        self.sim.pos = [0.5, -21, 0.5]
        self.sim.fill(1, -22, -1, 4, -19, 1, "deepslate")
        self.observe()
        safety = HardSafetyBranch(self.gw, self.ctx.journal)
        spider = {"id": 8, "name": "cave_spider", "pos": [6.5, -21, 0.5]}
        open_spider = {"id": 9, "name": "cave_spider", "pos": [0.5, -21, 6.5]}
        self.bb.entities = [spider, open_spider]
        threats = safety._collect_actionable_threats(self.bb, 12, recently_hurt=False)
        self.assertEqual([e["id"] for _, e in threats], [9])
        self.assertEqual(len(safety._collect_actionable_threats(self.bb, 12, recently_hurt=True)), 2)
        self.bb.entities = [dict(spider, pos=[2.5, -21, 0.5])]
        self.assertTrue(safety._collect_actionable_threats(self.bb, 12, recently_hurt=False))
        self.bb.entities = [spider]
        for x in range(1, 5):
            self.sim.set_block(x, -21, 0, "air")
            self.gw.write_through_dig("overworld", (x, -21, 0))
        self.assertTrue(safety._collect_actionable_threats(self.bb, 12, recently_hurt=False))
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_unarmed_wounded_miner_reacts_to_an_exposed_zombie_before_contact(self):
        self.sim.pos = [0.5, 70, 0.5]
        self.observe()
        self.bb.status["health"] = 7
        zombie = {"name": "zombie", "id": 11, "pos": [11.5, 70, 0.5]}
        self.bb.entities = [zombie]

        def detect():
            safety = HardSafetyBranch(self.gw, self.ctx.journal)
            return safety._find_actionable_threat(self.bb, recently_hurt=False)

        self.assertEqual(detect(), zombie)
        self.bb.inventory_counts = {"shield": 1}
        self.assertIsNone(detect())
        self.bb.inventory_counts = {}
        self.bb.status["health"] = 18
        self.assertIsNone(detect())
        self.bb.status["health"] = 7
        self.sim.fill(4, 70, 0, 4, 72, 0, "stone")
        self.gw.invalidate_unknown_radius("overworld", (4, 71, 0), radius=1)
        self.assertIsNone(detect())

    def test_overhead_archer_needs_two_intact_rock_layers_and_no_recent_damage(self):
        self.sim.pos = [0.5, 72, 0.5]
        self.sim.fill(-2, 74, -2, 2, 75, 2, "diorite")
        self.observe()
        safety = HardSafetyBranch(self.gw, self.ctx.journal)
        shooter = {"id": 12, "name": "skeleton", "pos": [-0.4, 78, -1.7]}
        lower_archer = {"id": 13, "name": "stray", "pos": [2.2, 73, 0.5]}
        self.bb.entities = [shooter, lower_archer]
        threats = safety._collect_actionable_threats(self.bb, 12, recently_hurt=False)
        self.assertEqual([e["id"] for _, e in threats], [13])
        self.assertEqual(len(safety._collect_actionable_threats(self.bb, 12, recently_hurt=True)), 2)
        # The direct roof remains intact, but the upper cell crossed by the arrow is open.
        self.sim.set_block(0, 75, -1, "air")
        self.gw.write_through_dig("overworld", (0, 75, -1))
        self.assertEqual(len(safety._collect_actionable_threats(self.bb, 12, recently_hurt=False)), 2)
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_underground_portal_opens_a_gallery_to_the_first_frame_block(self):
        self.sim.pos = [0.5, -54, 0.5]
        self.sim.fill(-10, -60, -9, 6, -48, 5, "deepslate")
        self.sim.fill(0, -54, 0, 0, -53, 0, "air")
        self.sim.set_block(3, -55, 1, "lava")
        for item in ("diamond_pickaxe", "flint_and_steel", "water_bucket", "bucket"):
            self.sim.give(item, 1)
        self.sim.give("cobblestone", 64)
        task = EnterNetherTask(self.ctx, self.cat)
        task._portal_anchor = (-6, -55, -6)
        first = task._frame_cells(task._portal_anchor)[0]
        for _ in range(130):
            self.observe()
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.block_name(*first) == "air":
                break
        self.assertEqual(self.sim.block_name(*first), "air")
        self.assertEqual(self.sim.block_name(-6, -56, -5), "air")
        self.assertEqual(self.sim.block_name(-6, -57, -5), "deepslate")
        self.assertEqual(self.sim.block_name(-6, -56, -4), "deepslate")

    def test_underground_worksite_does_not_open_a_water_backed_wall(self):
        self.sim.pos = [0.5, -55, 2.5]
        self.sim.fill(-4, -59, -4, 5, -49, 5, "deepslate")
        self.sim.fill(0, -55, 2, 0, -54, 2, "air")
        self.sim.set_block(0, -53, 1, "water")
        self.sim.give("stone_pickaxe", 1)
        task = ApproachPortalWorksiteTask(self.ctx, self.cat, (0, -55, 2), (0, -56, 0))
        self.observe()
        self.assertEqual(task.tick(self.bb), "NEEDS_AI")
        self.assertEqual(self.bb.last_failure_reason, "nether:unsafe_worksite_bank")
        self.assertEqual(self.bb.writes_this_tick, 0)
        self.assertEqual(self.sim.block_name(0, -53, 2), "deepslate")

    def test_gallery_return_uses_dry_steps_on_the_build_side_of_the_frame(self):
        self.sim.pos = [0.5, -55, 7.5]
        self.sim.fill(-3, -56, -2, 3, -56, 8, "deepslate")
        self.sim.fill(-1, -55, 2, 1, -55, 2, "water")
        self.observe()
        task = EnterNetherTask(self.ctx, self.cat)
        anchor = (0, -55, 0)
        task._excavated_worksite = anchor
        with patch.object(task._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as walk:
            self.assertEqual(task._approach_work_stair(self.bb, anchor, (0, -54, 0)), "RUNNING")
            self.assertEqual(walk.call_args.args[1], (2.5, -55.0, 2.5))
            self.sim.pos = [.5, -55.0, 2.5]
            self.observe()
            self.assertIsNone(task._approach_work_stair(self.bb, anchor, (0, -54, 0), returning=True))
            self.assertEqual(walk.call_count, 1)

    def test_excavated_gallery_keeps_water_in_its_bucket_while_fetching_lava(self):
        self.sim.pos = [.5, 64, 2.5]
        self.sim.fill(-8, 63, -8, 8, 63, 8, "stone")
        self.sim.set_block(3, 64, 2, "lava", {"level": 0})
        for item in ("water_bucket", "bucket", "diamond_pickaxe", "flint_and_steel"):
            self.sim.give(item, 1)
        task = EnterNetherTask(self.ctx, self.cat)
        task._portal_anchor = task._excavated_worksite = (0, 65, 0)
        self.observe()
        self.bb.status["in_water"] = True
        task._quench_reclaimed_at = time.monotonic()
        with patch.object(task._fluid, "pickup_liquid", return_value=ActionOutcome("PROGRESSED", "navigate")) as pickup:
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertEqual(self.bb.get("mining_shore_goal"), (self.bb.dimension, self.bb.active_goal_name))
            pickup.assert_not_called()
            task._quench_reclaimed_at -= 13
            self.assertEqual(task.tick(self.bb), "RUNNING")
            pickup.assert_called_once()
        for _ in range(8):
            self.observe()
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.inventory_counts.get("lava_bucket"):
                break
        self.assertEqual(self.sim.inventory_counts.get("water_bucket"), 1)
        self.assertEqual(self.sim.inventory_counts.get("lava_bucket"), 1)
        for _ in range(8):
            self.observe()
            task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.block_name(0, 64, 0) == "obsidian":
                break
        self.assertEqual(self.sim.block_name(0, 64, 0), "obsidian")

    def test_dry_top_beam_is_poured_before_flooding_the_high_step(self):
        task = EnterNetherTask(self.ctx, self.cat)
        anchor = (0, 65, 0)
        task._portal_anchor = task._excavated_worksite = anchor
        self.sim.pos = [1.5, 67, 2.5]
        self.sim.fill(-4, 63, -4, 5, 63, 6, "stone")
        top = task._frame_cells(anchor)[-1]
        for cell in task._frame_cells(anchor)[:-1]:
            self.sim.set_block(*cell, "obsidian")
        for cell in task._work_stair_cells(anchor):
            self.sim.set_block(*cell, "cobblestone")
        self.sim.set_block(top[0], top[1] - 1, top[2], "stone")
        for item in ("lava_bucket", "water_bucket", "diamond_pickaxe", "flint_and_steel"):
            self.sim.give(item, 1)
        self.observe()
        with patch.object(task, "_next_mold_cell", return_value=None), patch.object(
            task._fluid, "pour_liquid", return_value=ActionOutcome("OK", "interact")
        ) as pour:
            self.assertEqual(task.tick(self.bb), "RUNNING")
            pour.assert_called_once_with(self.bb, top, bucket_item="lava_bucket")

    def test_lit_gallery_fills_its_trench_and_clears_the_lip_from_the_work_side(self):
        task = EnterNetherTask(self.ctx, self.cat)
        anchor = (0, 65, 0)
        self.db.save_landmark("overworld", "portal_gallery", "latest", anchor)
        self.sim.pos = [.5, 65, 2.5]
        self.sim.fill(-2, 63, -2, 4, 64, 4, "stone")
        self.sim.set_block(0, 64, 1, "air")
        self.sim.set_block(0, 67, 1, "cobblestone")
        for cell in task._frame_cells(anchor):
            self.sim.set_block(*cell, "obsidian")
        for cell in task._interior_cells(anchor):
            self.sim.set_block(*cell, "nether_portal")
        self.sim.give("cobblestone", 8)
        self.sim.give("diamond_pickaxe", 1)
        for _ in range(6):
            self.observe()
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.block_name(0, 67, 1) == "air":
                break
        self.assertEqual(self.sim.block_name(0, 64, 1), "cobblestone")
        self.assertEqual(self.sim.block_name(0, 67, 1), "air")
        self.assertTrue(all(self.sim.block_name(*cell) == "obsidian" for cell in task._frame_cells(anchor)))

    def test_lit_portal_digs_after_a_read_only_route_failure_and_yields_after_a_failed_move(self):
        from v2.gateway.multihop_navigator import NavOutcome

        self.sim.pos = [0.5, 63, 3.5]
        self.sim.fill(-4, 62, -4, 4, 62, 4, "stone")
        self.sim.set_block(0, 63, 0, "nether_portal")
        self.sim.set_block(0, 63, 1, "cobblestone")
        self.sim.give("stone_pickaxe", 1)
        task = EnterNetherTask(self.ctx, self.cat)
        for action, expected in (("move_to_fallback_3d", "cobblestone"), ("pathfinder_3d", "air")):
            with self.subTest(action=action):
                self.observe()
                with patch.object(self.ctx.navigator, "step_toward", return_value=NavOutcome(
                    "BLOCKED", action_taken=action, reason="no_3d_path",
                )):
                    self.assertEqual(task.tick(self.bb), "RUNNING")
                self.assertEqual(self.bb.writes_this_tick, 1)
                self.assertEqual(self.sim.block_name(0, 63, 1), expected)

    def test_portal_makes_bucket_with_stone_spares_after_iron_pick_breaks(self):
        self.sim.pos = [0.5, 65, 0.5]
        self.sim.fill(-4, 64, -4, 4, 64, 4, "grass_block")
        self.sim.set_block(1, 65, 1, "furnace")
        self.sim.set_block(-1, 65, 0, "crafting_table")
        self.sim.set_block(2, 64, 0, "water")
        for item, count in {"iron_pickaxe": 1, "stone_pickaxe": 2, "iron_ingot": 2, "raw_iron": 1,
                            "coal": 1, "stick": 2, "flint_and_steel": 1}.items():
            self.sim.give(item, count)
        task = EnterNetherTask(self.ctx, self.cat)
        self.observe()
        self.assertEqual(task.tick(self.bb), "RUNNING")
        self.assertEqual(task._active_child.item, "water_bucket")
        self.sim.consume("iron_pickaxe", 1)
        for _ in range(25):
            self.observe()
            task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.inventory_counts.get("water_bucket"):
                break
        self.assertEqual(self.sim.inventory_counts.get("water_bucket"), 1)
        self.assertFalse(self.sim.inventory_counts.get("iron_ingot"))
        crafts = [args.get("item") for ep, args in self.sim.write_calls if ep == "craft"]
        self.assertIn("bucket", crafts)
        self.assertNotIn("iron_pickaxe", crafts)

    def test_portal_supplies_reserve_ignition_iron_while_preparing_for_a_visible_archer(self):
        self.sim.pos = [.5, 72, .5]
        self.sim.fill(-4, 71, -4, 4, 71, 4, "grass_block")
        for item in ("bucket", "lava_bucket", "iron_ingot", "crafting_table"):
            self.sim.give(item, 1)
        self.sim.give("birch_log", 8)
        archer = {"name": "skeleton", "pos": [19.5, 75, 5.7]}
        self.observe()
        self.bb.entities = [archer]
        with patch.object(AcquireItemTask, "tick", return_value="RUNNING"):
            before = EnterNetherTask(self.ctx, self.cat)
            before.tick(self.bb)
            self.assertEqual(before._active_child.item, "water_bucket")
        self.sim.give("iron_ingot", 1)
        task = EnterNetherTask(self.ctx, self.cat)
        for _ in range(16):
            self.observe()
            self.bb.entities = [archer]
            task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.inventory_counts.get("shield"):
                break
        self.assertEqual(self.sim.inventory_counts.get("shield"), 1)
        self.assertEqual(self.sim.inventory_counts.get("iron_ingot"), 1)
        self.assertEqual(self.sim.inventory_counts.get("lava_bucket"), 1)

    def test_carrying_lava_fills_the_spare_bucket_before_leaving_water_for_flint(self):
        self.sim.pos = [0.5, 65, 0.5]
        self.sim.fill(-4, 64, -4, 4, 64, 4, "grass_block")
        self.sim.set_block(2, 64, 0, "water")
        for item in ("bucket", "lava_bucket", "stone_pickaxe", "iron_ingot"):
            self.sim.give(item, 1)
        task = EnterNetherTask(self.ctx, self.cat)
        for _ in range(8):
            self.observe()
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.inventory_counts.get("water_bucket"):
                break
        self.assertEqual(self.sim.inventory_counts.get("water_bucket"), 1)
        self.assertEqual(self.sim.inventory_counts.get("lava_bucket"), 1)
        self.assertIsNone(task._portal_anchor)

    def test_portal_mines_and_smelts_iron_for_both_missing_tools_in_one_batch(self):
        self.sim.pos = [0.5, 40, 0.5]
        self.sim.fill(-6, 36, -6, 6, 39, 6, "stone")
        self.sim.fill(2, 40, 0, 2, 41, 1, "iron_ore")
        self.sim.set_block(-2, 40, 0, "furnace")
        self.sim.set_block(0, 40, 2, "crafting_table")
        self.sim.set_block(1, 39, -1, "water")
        self.sim.smelt_ticks_required = 1
        for item, count in {"stone_pickaxe": 2, "birch_log": 8, "stick": 4, "coal": 1, "flint": 1}.items():
            self.sim.give(item, count)
        task = EnterNetherTask(self.ctx, self.cat)
        raw_peak = 0
        for _ in range(95):
            self.observe()
            raw_peak = max(raw_peak, self.bb.inventory_counts.get("raw_iron", 0))
            result = task.tick(self.bb)
            self.assertEqual(result, "RUNNING", self.bb.last_failure_reason)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            child = task._active_child
            if child and isinstance(child._active_child, SmeltItemTask):
                child._active_child.poll_interval_seconds = 0
                child._active_child._next_inspect_at = 0
            if self.sim.inventory_counts.get("bucket") and self.sim.inventory_counts.get("flint_and_steel"):
                break
        self.assertEqual(raw_peak, 4)
        self.assertEqual(self.sim.inventory_counts.get("bucket"), 1)
        self.assertEqual(self.sim.inventory_counts.get("flint_and_steel"), 1)
        loads = [op["count"] for ep, req in self.sim.write_calls if ep == "window/act"
                 for op in req["ops"] if op.get("item") == "raw_iron" and op.get("op") == "put"]
        self.assertEqual(loads, [4])

    def test_surface_stair_turns_before_moving_under_submerged_gravel(self):
        self.sim.pos = [1.5, 49, 0.5]
        self.sim.fill(-4, 45, -5, 6, 56, 5, "stone")
        self.sim.fill(1, 49, 0, 1, 51, 0, "air")
        self.sim.fill(0, 50, 0, 0, 51, 0, "air")
        self.sim.set_block(0, 52, 0, "diorite")
        self.sim.set_block(0, 53, 0, "gravel")
        self.sim.set_block(0, 54, 0, "water")
        self.sim.give("iron_pickaxe", 1)
        task = ReturnToSurfaceTask(self.ctx, target_y=56)
        task._dir_idx = 2
        for _ in range(12):
            self.observe()
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            self.assertNotEqual(block_coord(self.sim.pos), (0, 50, 0))
        self.assertGreater(self.sim.pos[1], 49)
        self.assertEqual(self.sim.block_name(0, 52, 0), "diorite")
        self.assertEqual(self.sim.block_name(0, 53, 0), "gravel")

        self.sim.pos = [0.5, 50, 0.5]
        self.observe()
        task = ReturnToSurfaceTask(self.ctx)
        self.assertFalse(task._is_safe_to_dig(self.bb, (0, 52, 0)))
        with patch.object(task._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as nav:
            self.assertEqual(task._step_out_from_under_gravel(self.bb, (0, 50, 0)), "RUNNING")
            self.assertEqual(nav.call_args.args[1], (1.5, 49.0, 0.5))

    def test_ascending_miner_keeps_the_roof_under_gravel_or_lava(self):
        self.sim.pos = [0.5, -26, 0.5]
        self.sim.fill(-3, -29, -3, 3, -19, 3, "deepslate")
        self.sim.fill(0, -26, 0, 0, -25, 0, "air")
        self.sim.give("stone_pickaxe", 1)
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        task._survey_ore = (6, -18, 0)
        for hazard in ("gravel", "lava"):
            self.sim.set_block(0, -23, 0, hazard)
            self.gw.write_through_place("overworld", (0, -23, 0), hazard)
            self.observe()
            step = task._advance_tunnel_step(self.bb, 0, -26, 0, {"deepslate_iron_ore"}, False,
                                             descending=False, ascending=True, avoid_caves=False)
            self.assertIsNone(step)
            self.assertEqual(self.bb.writes_this_tick, 0)
            self.assertEqual(self.sim.block_name(0, -24, 0), "deepslate")

    def test_only_recovered_gravel_extends_flint_rolls_and_retries_are_bounded(self):
        task = AcquireItemTask(self.ctx, self.cat, "flint", 1)
        self.bb.active_goal_name = "enter_nether"
        watcher = LoopWatchdogNode()
        with patch.object(task._place, "place_near_player", return_value=ActionOutcome("OK", "place")):
            for roll in range(52):
                self.bb.begin_tick()
                self.bb.inventory_counts = {"gravel": 2}
                self.bb.last_action_outcome = "dig:ok@(1, 46, 0)"
                watcher.update(self.bb)
                if roll <= 44:
                    self.assertFalse(watcher.stalled)
                task._replant_gravel(self.bb)
                self.bb.begin_tick()
                self.bb.inventory_counts = {"gravel": 1}
                self.bb.last_action_outcome = "place:ok@(1, 46, 0)"
                watcher.update(self.bb)
            self.assertTrue(watcher.stalled)
        self.assertEqual(task._gravel_replants, 44)
        watcher.reset()
        for _ in range(12):
            self.bb.begin_tick()
            self.bb.set("planted_gravel_for_flint", (self.bb.tick_index - 1, "enter_nether", 2), writer="test")
            self.bb.inventory_counts = {"gravel": 1}
            self.bb.last_action_outcome = "dig:ok@(1, 46, 0)"
            watcher.update(self.bb)
        self.assertTrue(watcher.stalled)

    def test_flint_maker_recovers_loose_gravel_after_excavating_the_vein(self):
        self.sim.pos = [0.5, -40, 0.5]
        self.observe()
        self.bb.entities = [{"id": 5, "name": "item", "item": "gravelx1", "pos": [2.5, -38, 0.5]}]
        task = AcquireItemTask(self.ctx, self.cat, "flint", 1)
        with patch.object(task._dig._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as nav:
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertEqual(nav.call_args.args[1], (2.5, -38.0, 0.5))
            self.bb.entities.append({"id": 6, "name": "item", "item": "flintx1", "pos": [3.5, -40, 0.5]})
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertEqual(nav.call_args.args[1], (3.5, -40.0, 0.5))

    def test_flint_descends_to_gravel_below_the_mine_through_checked_steps(self):
        self.sim.pos = [0.5, 7, 0.5]
        self.sim.fill(-3, -22, -5, 18, 11, 6, "deepslate")
        self.sim.fill(0, 7, 0, 0, 9, 0, "air")
        self.sim.set_block(15, 7, 0, "gravel")
        self.sim.set_block(16, 7, 0, "air")
        self.sim.set_block(4, -6, 1, "gravel")
        self.sim.set_block(4, -6, 2, "lava")
        self.sim.set_block(4, -5, 1, "air")
        self.sim.set_block(9, -19, -2, "gravel")
        self.sim.set_block(9, -18, -2, "air")
        for item, count in {"stone_pickaxe": 2, "coal": 7, "torch": 4, "cobblestone": 35,
                            "birch_log": 2, "stick": 6, "crafting_table": 1}.items():
            self.sim.give(item, count)
        task = AcquireItemTask(self.ctx, self.cat, "flint", 1)
        for _ in range(12):
            self.observe()
            self.assertEqual(task.tick(self.bb), "RUNNING")
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            self.assertIsInstance(task._active_child, MineResourceTask)
            self.assertEqual(task._active_child._survey_ore, (9, -19, -2))
            self.assertEqual(self.bb.get("active_mining_level")[-1], -19)
        self.assertLess(self.sim.pos[1], 7)
        self.assertEqual(self.sim.block_name(0, 6, 0), "deepslate")
        self.assertEqual(self.sim.block_name(4, -6, 1), "gravel")

    def test_finding_flint_climbs_a_checked_stair_to_high_gravel(self):
        self.sim.pos = [0.5, -53, 0.5]
        self.sim.fill(-3, -56, -3, 17, -33, 16, "deepslate")
        self.sim.fill(0, -53, 0, 0, -52, 0, "air")
        self.sim.fill(13, -38, 12, 14, -38, 12, "gravel")
        self.sim.fill(13, -38, 13, 14, -37, 13, "air")
        for item, n in (("stone_pickaxe", 2), ("birch_log", 5), ("cobblestone", 30),
                        ("crafting_table", 1), ("stick", 4), ("torch", 5)):
            self.sim.give(item, n)
        task = AcquireItemTask(self.ctx, self.cat, "flint", 1)
        heights = []
        for _ in range(180):
            self.observe()
            status = task.tick(self.bb)
            heights.append(self.bb.pos[1])
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            self.assertIn(status, ("RUNNING", "COMPLETED"))
            if self.sim.inventory_counts.get("flint"):
                break
        self.assertGreaterEqual(max(heights), -40)
        self.assertEqual(self.sim.inventory_counts.get("flint"), 1)

    def test_deep_miner_climbs_to_surveyed_iron_eight_blocks_above(self):
        self.sim.pos = [0.5, -26, 0.5]
        self.sim.fill(-4, -29, -4, 13, -12, 4, "deepslate")
        self.sim.fill(0, -26, 0, 0, -25, 0, "air")
        self.sim.set_block(8, -18, 0, "deepslate_iron_ore")
        self.sim.set_block(8, -18, 1, "cave_air")
        for item, n in {"stone_pickaxe": 2, "coal": 4, "torch": 4, "cobblestone": 30,
                        "oak_log": 6, "stick": 4, "crafting_table": 1}.items():
            self.sim.give(item, n)
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        heights = []
        for _ in range(80):
            self.observe()
            status = task.tick(self.bb)
            heights.append(self.bb.pos[1])
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            self.assertIn(status, ("RUNNING", "COMPLETED"))
            if self.sim.inventory_counts.get("raw_iron"):
                break
        self.assertGreaterEqual(max(heights) - min(heights), 4)
        self.assertEqual(self.sim.inventory_counts.get("raw_iron"), 1)
        self.assertEqual(self.sim.block_name(0, -27, 0), "deepslate")

    def test_burning_on_dry_ground_does_not_preempt_contact_defense(self):
        self.sim.pos = [0.5, 72, 0.5]
        self.sim.fill(-3, 71, -3, 3, 71, 3, "grass_block")
        self.sim.on_fire = True
        self.sim.health, self.sim.food = 3, 17
        self.sim.add_entity(9, "zombie", [1.5, 72, 0.5], kind="hostile")
        self.observe()
        self.bb.entities = [{"id": 9, "name": "zombie", "type": "hostile", "pos": [1.5, 72, 0.5]}]
        self.bb.recent_events = [{"type": "hurt", "source": "mob_attack", "source_entity": {"id": 9}}]
        safety = HardSafetyBranch(self.gw, self.ctx.journal)
        self.assertEqual(safety.update(self.bb), Status.RUNNING)
        self.assertEqual(self.sim.write_calls[-1][0], "attack")
        self.assertEqual(self.bb.writes_this_tick, 1)
        self.sim.set_block(0, 72, 0, "lava")
        self.observe()
        self.assertEqual(safety.update(self.bb), Status.RUNNING)
        self.assertEqual(self.sim.write_calls[-1][0], "control")
        self.assertEqual(self.bb.writes_this_tick, 1)

    def test_extinguished_furnace_releases_finished_iron(self):
        self._check_partial_batch_harvest(burning=False, timeout=60)

    def test_still_burning_furnace_releases_finished_iron_after_deadline(self):
        self._check_partial_batch_harvest(burning=True, timeout=-1)

    def test_unreachable_lower_furnace_replaced_locally_without_losing_smelt_goal(self):
        self.sim.pos = [0.5, 40, 0.5]
        self.sim.fill(-3, 39, -3, 3, 39, 3, "stone")
        lower = (-6, 31, 9)
        self.sim.set_block(*lower, "furnace")
        self.sim.set_block(2, 40, 0, "crafting_table")
        self.sim.smelt_ticks_required = 1
        for item, count in {"raw_iron": 3, "coal": 1, "cobblestone": 16, "stone_pickaxe": 1, "stick": 2}.items():
            self.sim.give(item, count)
        task = SmeltItemTask(self.ctx, self.cat, "iron_ingot", 3, poll_interval_seconds=0)
        normal = task._container._nav.step_to
        rejected = []
        def blocked_by_rock(bb, point, **options):
            if block_coord(point) == lower:
                rejected.append(lower)
                return ActionOutcome("FAILED_LOCAL", "navigate", "no_3d_path")
            return normal(bb, point, **options)
        with patch.object(task._container._nav, "step_to", side_effect=blocked_by_rock):
            for _ in range(32):
                self.observe()
                result = task.tick(self.bb)
                self.assertIn(result, {"RUNNING", "COMPLETED"})
                self.assertLessEqual(self.bb.writes_this_tick, 1)
                if result == "COMPLETED":
                    break
        self.assertEqual(rejected, [lower])
        self.assertEqual(self.sim.block_name(*lower), "furnace")
        self.assertGreaterEqual(self.sim.inventory_counts.get("iron_ingot", 0), 3)
        self.assertTrue(any(ep == "place" and req.get("item") == "furnace" for ep, req in self.sim.write_calls))

    def test_critically_injured_daytime_miner_leaves_the_vein_for_surface_food(self):
        self.sim.pos = [0.5, 4, 0.5]
        self.sim.health, self.sim.food, self.sim.time_of_day = 0.5, 17, 1000
        self.sim.fill(-4, 2, -4, 6, 12, 6, "stone")
        self.sim.fill(0, 4, 0, 0, 5, 0, "air")
        self.sim.set_block(1, 4, 0, "iron_ore")
        self.sim.give("stone_pickaxe", 2)
        self.observe()
        miner = MineResourceTask(self.ctx, self.cat, "raw_iron", 4)
        self.assertEqual(miner.tick(self.bb), "RUNNING")
        self.assertEqual(miner._active_child.name, "return_to_surface")
        self.assertEqual(self.sim.block_name(1, 4, 0), "iron_ore")
        self.sim.pos = [0.5, 72, 0.5]
        self.sim.set_block(0, 71, 0, "grass_block")
        self.observe()
        miner.tick(self.bb)
        self.assertEqual(miner._active_child.name, "hunt_food")
        self.assertTrue(miner._active_child.search_pasture)

    def test_healthy_daytime_miner_stocks_food_at_the_open_mine_entrance(self):
        self.sim.pos = [0.5, 76, 0.5]
        self.sim.health, self.sim.food, self.sim.time_of_day = 20, 18, 10040
        self.sim.fill(-3, 75, -3, 18, 75, 3, "grass_block")
        for name, count in (("stone_pickaxe", 2), ("stone_sword", 1), ("birch_log", 8)):
            self.sim.give(name, count)
        self.sim.add_entity(37, "chicken", [8.5, 76, 0.5], kind="passive")
        animal = {"id": 37, "name": "chicken", "pos": [8.5, 76, 0.5]}
        for roof, should_hunt in (("stone", False), ("air", True)):
            with self.subTest(roof=roof):
                self.sim.set_block(0, 79, 0, roof)
                self.gw.invalidate_unknown_radius("overworld", (0, 79, 0), 1)
                self.observe()
                self.bb.entities = [animal]
                miner = MineResourceTask(self.ctx, self.cat, "raw_iron", 4)
                miner.tick(self.bb)
                self.assertEqual(getattr(miner._active_child, "name", "") == "hunt_food", should_hunt)

    def test_wounded_tool_maker_can_reach_seen_food_before_night(self):
        self.sim.pos = [0.5, 66, 0.5]
        self.sim.fill(-1, 65, -1, 29, 65, 1, "grass_block")
        self.sim.health, self.sim.food, self.sim.time_of_day = 4, 16, 9872
        self.sim.add_entity(67, "chicken", [25.5, 66, 0.5], kind="passive")
        self.observe()
        self.bb.entities = [{"id": 67, "name": "chicken", "pos": [25.5, 66, 0.5]}]
        danger = {"id": 68, "name": "zombie", "pos": [19.5, 66, 0.5]}
        self.bb.entities.append(danger)
        self.assertFalse(nearby_food_animals(self.bb))
        self.bb.entities.pop()
        task = AcquireItemTask(self.ctx, self.cat, "stone_pickaxe", 1)
        self.assertEqual(task.tick(self.bb), "RUNNING")
        self.assertEqual(task._active_child.name, "hunt_food")
        self.assertEqual(self.bb.writes_this_tick, 1)
        self.assertGreater(self.sim.pos[0], 0.5)
        self.sim.time_of_day = 18000
        self.sim.pos = [0.5, 66, 0.5]
        self.observe()
        self.assertFalse(nearby_food_animals(self.bb))

    def test_flat_retreat_and_recorded_stairs_skip_failed_edges(self):
        safety = HardSafetyBranch(self.gw, self.ctx.journal)
        mob = {"id": 8, "name": "creeper", "pos": [7.5, 46, 0.5]}
        safety._last_all_near = [(7.0, mob)]
        treads = [[-i, 45, 0] for i in range(5)]
        self.sim.fill(-4, 45, 0, 0, 45, 0, "stone")
        self.bb.set("mine_trail_state", {"overworld": {"protected_treads": treads}})
        longest = safety._mine_stair_escape(self.bb)
        self.assertEqual(longest, (-3.5, 46.0, 0.5))
        flat = (longest[0], None, longest[2])
        with patch.object(self.client, "move_to", side_effect=APIError("path_not_found", "blocked")) as move:
            self.assertEqual(safety._retreat_on_land(self.bb, mob, flat), Status.RUNNING)
            self.assertEqual(self.bb.writes_this_tick, 1)
            self.bb.begin_tick()
            self.assertEqual(safety._retreat_on_land(self.bb, mob, longest), Status.FAILURE)
            self.assertEqual(self.bb.writes_this_tick, 0)
            self.assertEqual(move.call_count, 1)
        self.assertNotEqual(safety._mine_stair_escape(self.bb), longest)

    def test_known_write_failure_yields_in_coal_gather_and_surface_exit(self):
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        self.bb.inventory_counts = {"stone_pickaxe": 1}
        def reject(bb, *args, **kwargs):
            bb.writes_this_tick += 1
            return ActionOutcome("FAILED_LOCAL", "move_to", "path_not_found")
        with patch.object(task._dig, "dig_nearest_of_types", side_effect=reject) as dig:
            self.assertEqual(task._mine_opportunistic_ores(self.bb, 46), "RUNNING")
            self.assertIn("coal_ore", dig.call_args.args[1])
            self.assertEqual(self.bb.writes_this_tick, 1)
        self.bb.begin_tick()
        self.sim.fill(-2, 46, -2, 2, 46, 2, "stone")
        self.sim.set_block(0, 46, 0, "air")
        task = ReturnToSurfaceTask(self.ctx)
        with patch.object(task._nav, "step_to", side_effect=reject) as nav:
            self.assertEqual(task.on_tick(self.bb), "RUNNING")
            self.assertEqual(nav.call_count, 1)
            self.assertEqual(self.bb.writes_this_tick, 1)

    def test_sealed_wait_expires_and_watchdog_resumes_across_reentries(self):
        mgr = CompetitionManager(self.cat)
        aid = "minecraft:story/lava_bucket"
        mgr.select_task(aid)
        sup = CompetitionSupervisor(mgr, start_mono=100)
        self.bb.active_goal_name = aid
        self.bb.last_action_outcome = "waiting_in_shelter"
        self.bb.set("in_sealed_burrow", True)
        rt = SimpleNamespace(bb=self.bb, goal_mount=Mock())
        wd = LoopWatchdogNode(max_repeats=3)
        with patch.object(mgr, "get_timeout_seconds", return_value=240):
            for t in (100, 165, 200):
                sup.step(rt, self.client, now_mono=t)
                wd.update(self.bb)
                self.assertFalse(wd.stalled)
            self.bb.set("in_sealed_burrow", False)
            sup.step(rt, self.client, now_mono=201)
            self.bb.set("in_sealed_burrow", True)
            sup.step(rt, self.client, now_mono=205)
            sup.step(rt, self.client, now_mono=290)
            self.assertEqual(sup.shelter_credited_seconds, 180)
            self.assertEqual(sup.start_mono, 100)
            self.assertTrue(self.bb.get("shelter_wait_credit_exhausted"))
            wd.update(self.bb)
            self.assertTrue(wd.stalled)
            self.assertEqual(sup.step(rt, self.client, now_mono=1300), f"timeout:{aid}")
            self.assertIn(aid, mgr.deferred_until)

    def test_wounded_miner_crafts_a_shield_on_this_side_of_a_buried_workbench(self):
        self.sim.pos = [.4, 5, .5]
        self.sim.health = 6.5
        self.sim.fill(-4, 4, -4, 6, 4, 4, "stone")
        self.sim.fill(1, 5, -3, 1, 7, 3, "stone")
        old = (3, 5, -2)
        self.sim.set_block(*old, "crafting_table")
        self.sim.give("birch_log", 8)
        self.sim.give("iron_ingot", 5)
        self.observe()
        save_owned_station(self.bb, self.db, "crafting_table", "overworld", old, writer="test")
        task = AcquireItemTask(self.ctx, self.cat, "shield", 1)
        for _ in range(20):
            self.observe()
            task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.inventory_counts.get("shield"):
                break
        self.assertEqual(self.sim.inventory_counts.get("shield"), 1)
        self.assertEqual(self.sim.block_name(*old), "crafting_table")
        self.assertEqual(self.sim.block_name(1, 6, 0), "stone")
        self.assertLess(self.sim.pos[0], 1)

    def test_acquisition_children_recover_workbench_after_output_or_target_disappears(self):
        pos = (1, 46, 0)
        for parent_type, item in (("adv", "shield"), ("mob", "stone_sword")):
            with self.subTest(parent_type=parent_type):
                self.sim.set_block(*pos, "crafting_table")
                self.gw.write_through_place("overworld", pos, "crafting_table")
                self.bb.begin_tick()
                self.bb.inventory_counts = {item: 1}
                save_owned_station(self.bb, self.db, "crafting_table", "overworld", pos, writer="test")
                child = AcquireItemTask(self.ctx, self.cat, item, 1)
                if parent_type == "adv":
                    task = CombatAndRangedAdvTask(self.ctx, self.cat, "deflect_arrow")
                    task._active_child = child
                    result = task._ensure_items(self.bb, [(item, 1)])
                else:
                    task = GatherMobDropTask(self.ctx, "string", 1, ("spider",), catalogue=self.cat)
                    task._active_child = child
                    self.bb.inventory_counts["string"] = 1
                    result = task.tick(self.bb)
                self.assertEqual(result, "RUNNING")
                self.assertEqual(self.sim.block_name(*pos), "air")
                self.assertEqual(self.bb.writes_this_tick, 1)

    def _covered_lava_pool(self):
        self.sim.pos = [0.5, -27, 0.5]
        self.sim.fill(-4, -30, -4, 5, -23, 4, "bedrock")
        self.sim.set_block(0, -28, 0, "deepslate")
        self.sim.fill(0, -27, 0, 0, -26, 0, "air")
        self.sim.fill(1, -27, 0, 1, -26, 0, "deepslate")
        self.sim.set_block(1, -28, 0, "lava")
        self.sim.give("stone_pickaxe", 1)
        self.sim.give("bucket", 1)

    def test_lava_escape_turns_back_to_verified_ground_and_stays_on_the_bank(self):
        self.sim.pos = [.5, 76, .5]
        self.sim.set_block(0, 75, 0, "stone")
        self.sim.set_block(1, 75, 0, "lava")
        self.observe()
        self.bb.status["on_ground"] = True
        branch = BTRuntime(self.gw, self.ctx.journal).hard_safety
        branch.update(self.bb)
        self.sim.pos = [1.4, 75.2, .5]
        self.observe()
        self.bb.status.update(in_lava=True, on_ground=False)
        with patch.object(self.client, "control", wraps=self.client.control) as pulse:
            branch.update(self.bb)
            self.assertAlmostEqual(pulse.call_args.kwargs["yaw"], math.pi / 2)
        self.sim.pos = [.5, 76, .5]
        self.observe()
        self.bb.status.update(in_lava=False, on_ground=True, on_fire=True)
        self.assertEqual(branch.update(self.bb), Status.RUNNING)
        self.assertEqual(self.bb.last_action_outcome, "safety_wait_on_dry_bank")
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_unarmed_surface_miner_takes_a_short_verified_drop_under_melee_pressure(self):
        self.sim.pos = [0.5, 73, 0.5]
        self.sim.fill(-8, 68, -8, 8, 76, 8, "air")
        self.sim.set_block(0, 72, 0, "grass_block")
        self.sim.fill(-2, 71, 0, -1, 71, 0, "grass_block")
        self.observe()
        self.bb.recent_events = [{"type": "hurt", "source": "mob_attack"}]
        branch = BTRuntime(self.gw, self.ctx.journal).hard_safety
        mob = {"name": "zombie", "pos": [2.8, 73, 0.6]}
        with patch.object(self.gw, "prefetch_blocks", wraps=self.gw.prefetch_blocks) as reads:
            self.assertEqual(branch._select_terrain_retreat_target(self.bb, mob, 2.3), (-1.5, 72.0, .5, True))
            self.assertEqual(reads.call_count, 2)
        self.sim.set_block(-1, 74, 0, "stone")
        self.gw.invalidate_unknown_radius("overworld", (-1, 74, 0), 1)
        self.assertIsNone(branch._short_ledge_retreat(self.bb, [mob["pos"]], allow_descent=True))

    def test_close_creeper_uses_two_connected_dry_cells_on_a_mountain_ledge(self):
        self.sim.pos = [0.5, 78, 0.5]
        self.sim.fill(-10, 74, -10, 10, 82, 10, "air")
        self.sim.fill(0, 77, -2, 0, 77, 0, "grass_block")
        self.sim.add_entity(912, "creeper", (5.2, 78, 3.5), kind="hostile")
        rt = BTRuntime(self.gw, self.ctx.journal, enable_auto_sleep=False)
        rt.tick_once()
        self.assertEqual(rt.bb.last_action_outcome, "safety_retreat:creeper")
        self.assertEqual(self.sim.pos, [0.5, 78.0, -1.5])
        self.assertEqual(rt.bb.writes_this_tick, 1)
        self.sim.pos = [0.5, 78, 0.5]
        self.sim.set_block(0, 78, -1, "seagrass")
        self.gw.invalidate_unknown_radius("overworld", (0, 78, -1), radius=1)
        self.observe()
        self.assertIsNone(rt.hard_safety._short_ledge_retreat(self.bb, [(5.2, 78, 3.5)]))

    def test_lava_staircase_uses_another_source_at_the_reached_bank(self):
        self.sim.pos = [0.5, -54, 0.5]
        self.sim.fill(-4, -59, -4, 4, -49, 8, "bedrock")
        self.sim.fill(0, -54, 0, 1, -53, 3, "air")
        self.sim.set_block(1, -55, 3, "air")
        self.sim.set_block(1, -56, 3, "lava")
        original = (-1, -55, 6)
        self.sim.set_block(*original, "lava")
        self.sim.give("stone_pickaxe", 1)
        self.sim.give("bucket", 1)
        task = AcquireItemTask(self.ctx, self.cat, "lava_bucket", 1)
        task._active_child = ApproachLavaSourceTask(self.ctx, self.cat, original)
        for _ in range(12):
            self.observe()
            status = task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if status == "COMPLETED":
                break
        self.assertEqual(self.sim.inventory_counts.get("lava_bucket"), 1)
        self.assertEqual(self.sim.block_name(*original), "lava")

    def test_bucket_picks_a_dry_pool_roof_before_a_buried_source(self):
        self.sim.fill(-3, -31, -3, 8, -23, 3, "deepslate")
        self.sim.pos = [0.5, -28, 0.5]
        self.sim.fill(0, -28, 0, 0, -27, 0, "air")
        buried, bank = (2, -29, 0), (4, -28, 0)
        self.sim.set_block(*buried, "lava")
        self.sim.set_block(2, -28, 0, "lava")
        self.sim.set_block(*bank, "lava")
        self.observe()
        fluid = FluidPrimitive(self.ctx)
        self.assertEqual(fluid.choose_lava_source(self.bb, [buried, bank]), bank)
        self.sim.fill(1, -28, 0, 2, -27, 0, "air")
        self.gw.invalidate_unknown_radius("overworld", buried, radius=4)
        self.assertEqual(fluid.choose_lava_source(self.bb, [buried, bank]), buried)
        self.assertEqual(self.sim.write_calls, [])

    def test_bucket_opens_a_dry_shaft_above_a_covered_lava_source(self):
        self._covered_lava_pool()
        fluid = FluidPrimitive(self.ctx)
        for _ in range(5):
            self.observe()
            out = fluid.pickup_liquid(self.bb, (1, -28, 0))
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if out.action == "dig":
                self.assertEqual(out.status, "PROGRESSED")
            if self.sim.inventory_counts.get("lava_bucket"):
                break
        self.assertEqual(self.sim.inventory_counts.get("lava_bucket"), 1)
        self.assertEqual(self.sim.block_name(0, -28, 0), "deepslate")
        self.assertEqual(self.sim.block_name(1, -28, 0), "air")

    def test_bucket_preserves_a_lava_roof_with_water_against_its_side(self):
        self._covered_lava_pool()
        self.sim.set_block(1, -27, 1, "water")
        self.observe()
        result = FluidPrimitive(self.ctx).pickup_liquid(self.bb, (1, -28, 0))
        self.assertEqual(result.status, "FAILED_LOCAL")
        self.assertEqual(self.sim.write_calls, [])
        self.assertEqual(self.sim.block_name(1, -27, 0), "deepslate")

    def test_miner_places_treads_before_opening_rock_over_a_gap(self):
        self.sim.pos = [0.5, 8.0, 0.5]
        self.sim.set_block(0, 7, 0, "cobblestone")
        self.sim.fill(1, 8, -1, 7, 10, 1, "stone")
        self.sim.fill(3, 6, -1, 7, 7, 1, "stone")
        self.sim.set_block(7, 8, 0, "iron_ore")
        for item, count in {"stone_pickaxe": 2, "cobblestone": 16, "coal": 4, "stick": 8}.items():
            self.sim.give(item, count)
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        for _ in range(45):
            self.observe()
            status = task.tick(self.bb)
            self.assertIn(status, {"RUNNING", "COMPLETED"}, self.bb.last_failure_reason)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if status == "COMPLETED":
                break
        self.assertEqual(self.sim.inventory_counts.get("raw_iron"), 1)
        writes = [(ep, (args["x"], args["y"], args["z"])) for ep, args in self.sim.write_calls if ep in {"dig", "place"}]
        for x in (1, 2):
            support = writes.index(("place", (x, 7, 0)))
            self.assertLess(support, writes.index(("dig", (x, 8, 0))))
            self.assertEqual(self.sim.block_name(x, 7, 0), "cobblestone")

    def test_iron_descent_turns_toward_a_distant_vein_on_the_planned_staircase(self):
        self.sim.pos = [0.5, 48.0, 0.5]
        self.sim.fill(-6, 33, -19, 2, 50, 2, "stone")
        self.sim.set_block(0, 48, 0, "air")
        self.sim.set_block(0, 49, 0, "air")
        self.sim.set_block(0, 34, 0, "iron_ore")
        self.sim.set_block(1, 34, 0, "air")
        self.sim.set_block(-3, 35, -17, "iron_ore")
        self.sim.set_block(-4, 35, -17, "air")
        self.observe()
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        task._orient_tunnel_to_ore(self.bb, (0, 48, 0), ("iron_ore",))
        self.assertEqual(task._survey_ore, (-3, 35, -17))
        self.assertEqual(task._dirs[task._dir_idx], (0, -1))
        self.sim.set_block(-3, 35, -17, "water")
        self.assertIsNone(task._survey_nearby_ore(self.bb, (0, 48, 0), ("iron_ore",)))

        self.sim.pos = [0.5, 16.0, 0.5]
        self.sim.set_block(-14, 2, -4, "iron_ore")
        self.observe()
        self.assertEqual(task._survey_nearby_ore(self.bb, (0, 16, 0), ("iron_ore",)), (-14, 2, -4))

    def test_iron_descent_surveys_and_crosses_a_ledge_above_y48(self):
        self.sim.pos = [0.5, 50.0, 0.5]
        self.sim.set_block(0, 49, 0, "cobblestone")
        self.sim.fill(1, 50, -1, 7, 52, 1, "diorite")
        self.sim.fill(3, 48, -1, 7, 49, 1, "stone")
        self.sim.set_block(7, 50, 0, "iron_ore")
        self.sim.give("stone_pickaxe", 2)
        self.sim.give("cobblestone", 16)
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        for _ in range(65):
            self.observe()
            result = task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if result != "RUNNING":
                break
        self.assertEqual(result, "COMPLETED", self.bb.last_failure_reason)
        self.assertEqual(self.sim.inventory_counts.get("raw_iron"), 1)

    def test_unsurveyed_iron_descent_uses_only_a_solid_rock_face_on_its_last_pass(self):
        self.sim.pos = [0.5, 50.0, 0.5]
        self.sim.set_block(0, 49, 0, "diorite")
        self.sim.give("cobblestone", 16)
        self.observe()
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        origin = (0, 50, 0)
        self.assertIsNone(task._fill_level_gap(self.bb, origin, 1, 0, require_rock_face=False))
        self.sim.fill(1, 50, 0, 1, 51, 0, "diorite")
        self.gw.invalidate_unknown_radius("overworld", (1, 50, 0), radius=2)
        self.assertIsNone(task._fill_level_gap(self.bb, origin, 1, 0, require_rock_face=True))
        self.assertFalse(self.sim.write_calls)
        self.assertEqual(task._fill_level_gap(self.bb, origin, 1, 0, require_rock_face=False), "RUNNING")
        self.assertEqual(self.sim.block_name(1, 49, 0), "cobblestone")
        self.assertEqual(self.bb.writes_this_tick, 1)

    def test_miner_does_not_extend_into_open_void_or_past_lava(self):
        self.sim.pos = [0.5, 8.0, 0.5]
        self.sim.set_block(0, 7, 0, "stone")
        self.sim.give("cobblestone", 16)
        self.observe()
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        task._survey_ore = (7, 8, 0)
        for head, side in (("air", "air"), ("gravel", "air"), ("stone", "lava")):
            with self.subTest(head=head, side=side):
                self.sim.set_block(1, 8, 0, "stone")
                self.sim.set_block(1, 9, 0, head)
                self.sim.set_block(1, 7, 1, side)
                self.gw.invalidate_unknown_radius("overworld", (1, 8, 0), radius=2)
                for require_rock in (True, False):
                    self.assertIsNone(task._fill_level_gap(self.bb, (0, 8, 0), 1, 0, require_rock_face=require_rock))
                self.assertFalse(self.sim.write_calls)

    def test_detour_crosses_grid_boundary_and_failed_direction_keeps_task(self):
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 2)
        self.sim.fill(-3, 45, -3, 3, 45, 3, "stone")
        self.sim.pos = [0.95, 46, 0.5]
        self.observe()
        task._detour = deque([(1, 46, 0)])
        self.assertEqual(task._follow_detour(self.bb, block_coord(self.bb.pos)), "RUNNING")
        self.assertEqual(block_coord(self.sim.pos), (1, 46, 0))
        self.assertEqual(self.bb.writes_this_tick, 1)
        self.observe()
        self.assertIsNone(task._follow_detour(self.bb, block_coord(self.bb.pos)))
        attempted = []
        def fail_once(bb, dest, *, tolerance, avoid_block_breaking):
            self.assertTrue(avoid_block_breaking((1, 47, 0)))
            attempted.append(dest)
            self.assertLess(tolerance, 0.5)
            if len(attempted) == 1:
                bb.writes_this_tick += 1
                return ActionOutcome("FAILED_LOCAL", "move_to", "stalled")
            return ActionOutcome("PROGRESSED", "move_to")
        with patch.object(task._nav, "step_to", side_effect=fail_once):
            for _ in range(2):
                self.bb.begin_tick()
                self.assertEqual(task._advance_tunnel_step(self.bb, 1, 46, 0, set(), False, descending=False, avoid_caves=False), "RUNNING")
            self.assertEqual(len(set(attempted)), 2)

    def test_cold_probe_batches_and_interrupted_navigation_do_not_increment_stalls(self):
        nav = self.ctx.navigator
        self.sim.fill(-5, 45, -4, 12, 45, 4, "stone")
        with patch.object(self.gw, "prefetch_blocks", wraps=self.gw.prefetch_blocks) as fetch:
            steps = nav.pathfinder.plan("overworld", (0, 46, 0), (8, 46, 0), should_interrupt=lambda: False)
            self.assertTrue(steps)
            batches = [a.args[1] for a in fetch.call_args_list]
            coords = [p for batch in batches for p in batch]
            self.assertEqual(len(coords), len(set(coords)))
            self.assertEqual(len(batches[0]), 24)
            self.assertEqual(max(map(len, batches)), 96)
            self.assertLess(len(batches), 1 + len(coords) // 24)
        target = (8.5, 46, 0.5)
        key = ("overworld", block_coord(target))
        nav._stall_counts[key] = 2
        nav._last_pos_for_target[key] = self.bb.pos
        for response in ({"result": {"health": None}}, APIError("network_error", "read timeout")):
            with patch.object(nav, "ROUTE_HEALTH_RECHECK_SECONDS", 0), patch.object(self.client, "get_status") as status:
                if isinstance(response, Exception):
                    status.side_effect = response
                else:
                    status.return_value = response
                out = nav.step_toward(target, self.bb.status, prefer_3d=True)
                self.assertEqual(out.reason, "status_unavailable_during_route_probe")
                self.assertEqual(out.action_taken, "none")
                status.assert_called_once_with(timeout_seconds=1.5)
                self.assertEqual(nav._stall_counts[key], 2)
        self.assertFalse(self.sim.write_calls)

    def test_corpse_rejoins_offset_entrance_and_follows_connected_long_tunnel(self):
        task = RecoverDeathDropTask(self.ctx, self.cat)
        treads = [[x, max(45, 64-x)-1, 0] for x in range(49)]
        self.bb.set("mine_trail_state", {"overworld": {"protected_treads": treads}})
        self.bb.set("last_surface_anchor", (0, 64, 0))
        self.bb.set("active_corpse_drop", {"dim": "overworld", "pos": [48.5, 45, 0.5]})
        self.bb.status["pos"] = [-9.5, 64, 0.5]
        with patch.object(task._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as nav:
            self.assertEqual(task.on_tick(self.bb), "RUNNING")
            self.assertEqual(nav.call_args.args[1], (0.5, 64.0, 0.5))
            self.bb.status["pos"] = [-1.5, 64, 0.5]
            task.on_tick(self.bb)
            self.assertEqual(nav.call_args.args[1], (0.5, 64.0, 0.5))
            self.assertLess(nav.call_args.kwargs["tolerance"], 0.5)
            self.bb.status["pos"] = [0.5, 64, 0.5]
            task.on_tick(self.bb)
            self.assertLess(nav.call_args.args[1][1], 64)
            self.bb.status["pos"] = [33.5, 45, 0.5]
            task.on_tick(self.bb)
            self.assertGreater(nav.call_args.args[1][0], 33.5)
        task.stop(self.bb)
        self.bb.status["pos"] = [-9.5, 64, 0.5]
        self.bb.set("mine_trail_state", {"overworld": {"protected_treads": treads[:4] + treads[12:]}})
        with patch.object(task._nav, "step_to", return_value=ActionOutcome("PROGRESSED", "navigate")) as nav:
            task.on_tick(self.bb)
            self.assertNotEqual(nav.call_args.args[1], (0.5, 64.0, 0.5))

    def test_cooled_and_off_level_sheep_skipped_and_naked_night_search_yields(self):
        task = GatherMobDropTask(self.ctx, "white_wool", 1, ("sheep",), catalogue=self.cat)
        self.bb.status.update(pos=[0.5, 70, 0.5], time_of_day=17000)
        self.bb.entities = [{"id": i, "name": "sheep", "pos": pos} for i, pos in
                            [(1, [2,70,0]), (2, [0,59,0]), (3, [9,70,0])]]
        self.bb.set("failed_combat_entities", {1: time.time()+60})
        self.assertEqual(task._find_target_mob(self.bb)["id"], 3)
        wool = AcquireItemTask(self.ctx, self.cat, "white_wool", 1)
        self.assertEqual(wool.tick(self.bb), "NEEDS_AI")
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_nested_string_recipe_and_release_skip_ineligible_earlier_task(self):
        mgr = CompetitionManager(self.cat)
        bed, mining = "minecraft:adventure/sleep_in_bed", "minecraft:story/mine_stone"
        mgr.completed_ids = set(mgr.catalog) - {bed, mining}
        now = time.time()
        mgr.deferred_until = {bed: now+10, mining: now+20}
        self.bb.set("string_search_miss", (self.bb.dimension, self.bb.pos, time.monotonic()))
        scheduler = CompetitionScheduler(self.cat, mgr)
        self.assertTrue(scheduler._requires_missing_string([("white_bed", 1)], {"string": 11}, can_gather_wool=False))
        self.assertFalse(scheduler._requires_missing_string([("white_bed", 1)], {"white_wool": 2, "string": 4}, can_gather_wool=False))
        self.assertFalse(scheduler._requires_missing_string([("white_bed", 1)], {}, can_gather_wool=True))
        planner = DepsPlanner(None, IntentCompiler(self.ctx, self.cat, objective="competition", competition=mgr),
                              HorizonSelector(self.cat, objective="competition", competition=mgr))
        task, result = planner._competition_idle_fallback(self.bb, "test")
        self.assertIsNotNone(task)
        self.assertTrue(result["ok"])
        self.assertEqual(mgr.active_task_id, mining)
        self.assertIn(bed, mgr.deferred_until)


    def test_seven_log_quota_keeps_the_same_tree_child_across_budget_boundary(self):
        self.bb.status.update(pos=[0.5, 70, 0.5], time_of_day=5000)
        self.bb.inventory_counts = {"stone_pickaxe": 1, "oak_planks": 12}
        task = AcquireItemTask(self.ctx, self.cat, "diamond", 1)
        children = []
        def harvest(child, bb):
            children.append(child)
            if len(children) % 5 == 0:
                bb.inventory_counts["birch_log"] = bb.inventory_counts.get("birch_log", 0) + 1
            return "RUNNING"
        with (patch("v2.tasks.acquire.nearest_overworld_log", side_effect=[("birch_log", True)]) as scan,
              patch("v2.tasks.acquire.is_underground", return_value=False),
              patch.object(AcquireItemTask, "tick", autospec=True, side_effect=harvest)):
            for _ in range(35):
                self.bb.begin_tick()
                self.assertEqual(task.on_tick(self.bb), "RUNNING")
        self.assertEqual(self.bb.inventory_counts["birch_log"], 7)
        self.assertEqual(len(set(children)), 1)
        self.assertEqual((children[0].item, children[0].count), ("birch_log", 7))
        scan.assert_called_once()

    def test_wounded_sheltered_swordsman_makes_shield_before_leaving_archers(self):
        self.sim.fill(-3, 44, -3, 3, 49, 3, "stone")
        self.sim.fill(0, 46, 0, 0, 47, 0, "air")
        self.sim.health, self.sim.food = 5, 15
        for item, qty in {"stone_pickaxe": 1, "stone_sword": 1, "crafting_table": 1,
                          "iron_ingot": 1, "birch_log": 4, "birch_planks": 5}.items():
            self.sim.give(item, qty)
        rec = LocalRecoveryBranch(self.gw, self.ctx.journal, enable_auto_sleep=False)
        self.bb.set("in_sealed_burrow", True)
        self.bb.set("sealed_burrow_cap", ("overworld", (0, 48, 0)))
        self.observe()
        self.bb.entities = [{"name": "skeleton", "pos": [25, 46, 0]}]
        rec.update(self.bb)
        self.assertEqual(self.bb.writes_this_tick, 0)
        self.bb.entities = [{"name": "skeleton", "pos": [10, 45, 0]}]
        for _ in range(8):
            self.observe()
            self.bb.inventory = self.client.get_inventory()["result"]
            rec.update(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.offhand_item == "shield" and self.sim.inventory_counts.get("crafting_table"):
                break
        self.assertEqual(self.sim.offhand_item, "shield")
        self.assertEqual(self.sim.inventory_counts.get("crafting_table"), 1)
        self.assertEqual(self.sim.block_name(0, 48, 0), "stone")
        self.assertFalse(self.sim.inventory_counts.get("iron_ingot"))

    def test_healed_player_recovers_shelter_bench_after_restart_and_makes_sticks(self):
        self.sim.fill(-3, 44, -3, 3, 49, 3, "stone")
        self.sim.fill(0, 46, 0, 0, 47, 0, "air")
        for item, qty in {"stone_pickaxe": 1, "crafting_table": 1, "cobblestone": 4, "oak_planks": 2}.items():
            self.sim.give(item, qty)
        self.sim.health, self.sim.food = 5, 14
        rec = LocalRecoveryBranch(self.gw, self.ctx.journal, enable_auto_sleep=False)
        self.bb.set("in_sealed_burrow", True)
        self.bb.set("sealed_burrow_cap", ("overworld", (0, 48, 0)))
        for _ in range(3):
            self.observe()
            rec.update(self.bb)
            self.assertEqual(self.bb.writes_this_tick, 1)
        self.assertGreater(self.sim.inventory_counts.get("stick", 0), 0)
        self.assertEqual([ep for ep, _ in self.sim.write_calls], ["craft", "dig", "place"])
        record = self.db.load_checkpoint("owned_portable_stations")["crafting_table"]
        self.assertTrue(record["shelter"])
        self.bb = Blackboard()
        self.sim.health = 16
        self.observe()
        restarted = LocalRecoveryBranch(self.gw, self.ctx.journal, enable_auto_sleep=False)
        self.assertEqual(restarted.update(self.bb), Status.RUNNING)
        self.assertEqual(self.sim.write_calls[-1][0], "dig")
        self.assertEqual(self.sim.inventory_counts.get("crafting_table"), 1)
        self.assertNotIn("crafting_table", self.db.load_checkpoint("owned_portable_stations"))

    def test_historical_capabilities_and_new_gear_each_extend_goal_only_once(self):
        mgr = CompetitionManager(self.cat)
        mgr.select_task("minecraft:story/lava_bucket")
        mgr.completed_ids.add("minecraft:story/smelt_iron")
        sup = CompetitionSupervisor(mgr, start_mono=100)
        rt = SimpleNamespace(bb=self.bb, goal_mount=Mock())
        with patch.object(CompetitionScheduler, "owned_capabilities", wraps=CompetitionScheduler.owned_capabilities) as caps:
            sup.step(rt, self.client, now_mono=100)
            self.assertEqual(caps.call_args.args[1], mgr.completed_ids)
        self.bb.inventory_counts["bucket"] = 1
        sup.step(rt, self.client, now_mono=115)
        self.assertEqual(sup.started_mono, 115)
        self.bb.inventory_counts.clear()
        sup.step(rt, self.client, now_mono=120)
        self.bb.inventory_counts["bucket"] = 1
        sup.step(rt, self.client, now_mono=124)
        self.assertEqual(sup.started_mono, 115)

    def test_arrow_cover_respects_reserved_cells_and_stop_clears_local_attempts(self):
        safety = HardSafetyBranch(self.gw, self.ctx.journal)
        self.sim.fill(-2, 45, -1, 12, 45, 1, "stone")
        self.bb.inventory_counts["cobblestone"] = 3
        shooter = {"id": 2, "name": "skeleton", "pos": [10.5, 46, 0.5]}
        self.bb.set("protected_cells", {(2, 46, 0)})
        self.assertIsNone(safety._build_arrow_cover(self.bb, shooter))
        self.assertFalse(self.sim.write_calls)
        safety._air_pocket_attempts[((0, 46, 0), (1, 46, 0))] = 3
        safety._knockback_after = 99999
        safety._drown_stalls = 4
        safety.stop(self.bb)
        self.assertEqual(safety._air_pocket_attempts, {})
        self.assertEqual((safety._knockback_after, safety._drown_stalls), (0, 0))
        self.assertFalse(self.sim.write_calls)

    def test_reachable_covered_water_is_opened_from_the_dry_bank(self):
        self.sim.pos = [3.6, 53, 2.5]
        self.sim.fill(-2, 49, -2, 9, 57, 9, "stone")
        self.sim.fill(3, 53, 2, 3, 54, 3, "air")
        source = (4, 52, 4)
        self.sim.set_block(*source, "water", {"level": 0})
        self.sim.set_block(5, 52, 4, "air")
        self.sim.set_block(3, 52, 2, "coal_ore")
        self.sim.give("stone_pickaxe", 1)
        self.sim.give("bucket", 1)
        task = AcquireItemTask(self.ctx, self.cat, "water_bucket", 1)
        for _ in range(6):
            self.observe()
            task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.inventory_counts.get("water_bucket"):
                break
        self.assertEqual(self.sim.inventory_counts.get("water_bucket"), 1)
        self.assertEqual(self.sim.pos, [3.6, 53, 2.5])
        self.assertEqual(self.sim.block_name(3, 52, 2), "coal_ore")

    def test_water_bank_leaves_cover_intact_above_a_wet_side_or_under_gravel(self):
        self.sim.pos = [3.6, 53, 2.5]
        self.sim.fill(-2, 49, -2, 9, 57, 9, "stone")
        self.sim.fill(3, 53, 2, 3, 54, 3, "air")
        source = (4, 52, 4)
        self.sim.set_block(*source, "water")
        self.sim.give("stone_pickaxe", 1)
        fluid = FluidPrimitive(self.ctx)
        for pos, obstacle in [((5, 53, 3), "water"), ((4, 54, 3), "gravel")]:
            self.sim.set_block(*pos, obstacle)
            self.gw.invalidate_unknown_radius("overworld", pos, radius=1)
            self.observe()
            self.assertIsNone(fluid._expose_water_from_bank(self.bb, source))
            self.assertEqual(self.bb.writes_this_tick, 0)
            self.sim.set_block(*pos, "stone")
            self.gw.invalidate_unknown_radius("overworld", pos, radius=1)

    def test_dry_bank_torch_grass_and_liquid_fire_blockers(self):
        fluid = FluidPrimitive(self.ctx)
        source = (4, 45, 1)
        self.sim.fill(-1, 45, -1, 5, 45, 1, "stone")
        self.sim.set_block(1, 46, 0, "torch")
        self.sim.set_block(2, 46, 0, "short_grass")
        plan = BucketSightPlan("READY", source, (3, 46, 0))
        with patch.object(self.gw, "plan_liquid_interaction", return_value=plan):
            self.assertEqual(fluid.approach_dry_bank(self.bb, source).status, "PROGRESSED")
            self.assertEqual(self.bb.writes_this_tick, 1)
            for hazard in ("lava", "fire", "water"):
                self.sim.pos = [0.5, 46, 0.5]
                self.observe()
                self.sim.set_block(1, 46, 0, hazard)
                self.gw.invalidate_unknown_radius("overworld", (1, 46, 0), radius=0)
                self.assertEqual(fluid.approach_dry_bank(self.bb, source).reason, "no_dry_bank_path")
                self.assertEqual(self.bb.writes_this_tick, 0)

    def test_surface_miner_keeps_building_spare_while_the_original_pick_is_usable(self):
        self.sim.pos = [.5, 72, .5]
        self.sim.fill(-4, 71, -4, 4, 71, 4, "stone")
        for item, qty in {"iron_pickaxe": 1, "birch_log": 8, "iron_ingot": 2, "raw_iron": 2,
                          "stick": 3, "coal": 3, "cobblestone": 64, "crafting_table": 1}.items():
            self.sim.give(item, qty)
        self.sim.smelt_ticks_required = 1
        task = MineResourceTask(self.ctx, self.cat, "diamond", 3)
        for _ in range(40):
            self.observe()
            self.bb.inventory = {"items": [{"name": "iron_pickaxe", "count": 1, "durability": [174, 250]}]}
            task.tick(self.bb)
            self.assertLessEqual(self.bb.writes_this_tick, 1)
            if self.sim.inventory_counts.get("iron_pickaxe") == 2:
                break
            child = task._active_child
            while child:
                if isinstance(child, SmeltItemTask):
                    child.poll_interval_seconds = 0
                    child._next_inspect_at = 0
                child = child._active_child
        self.assertEqual(self.sim.inventory_counts.get("iron_pickaxe"), 2)

    def test_broken_original_pick_rebases_existing_replacement_and_finishes_cleanup(self):
        task = MineResourceTask(self.ctx, self.cat, "diamond", 1)
        self.bb.inventory_counts = {"iron_pickaxe": 1, "iron_ingot": 3, "stick": 2, "crafting_table": 1}
        self.bb.inventory = {"items": [{"name": "iron_pickaxe", "durability": 3, "count": 1}]}
        with patch.object(AcquireItemTask, "tick", autospec=True, return_value="RUNNING"):
            task.on_tick(self.bb)
            child = task._active_child
            self.assertIsInstance(child, AcquireItemTask)
            self.assertEqual((child.item, child.count), ("iron_pickaxe", 2))
            self.bb.inventory_counts.pop("iron_pickaxe")
            self.bb.inventory = {"items": []}
            task.on_tick(self.bb)
            self.assertIs(task._active_child, child)
            self.assertEqual(child.count, 1)
        self.bb.inventory_counts = {"iron_pickaxe": 1}
        table = (1, 46, 0)
        self.sim.set_block(*table, "crafting_table")
        child._placed_table_pos = table
        task.on_tick(self.bb)
        self.assertEqual(self.sim.write_calls[-1][0], "dig")
        self.assertFalse(any(ep == "craft" for ep, _ in self.sim.write_calls))

    def test_exhausted_tunnel_accepts_other_vein_and_lava_descent_preserves_checkpoint(self):
        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        task._survey_ore = (6, 45, 1)
        task._blocked_approaches = {(x, 46, 0) for x in (0, 1, 2)}
        task._find_detour((0, 46, 0))
        self.assertFalse(task._detour)
        with patch.object(task, "_survey_nearby_ore", return_value=(-8, 44, 0)) as scan:
            self.assertTrue(task._try_alternate_vein(self.bb, (0, 46, 0), ("iron_ore",), exhausted=True))
            self.assertEqual(scan.call_args.kwargs["skip_vein"], (6, 45, 1))
            self.assertEqual(task._survey_ore, (-8, 44, 0))
        other = {"protected_treads": [[30, 19, 30]], "visited_air": [[30, 20, 30]]}
        self.db.save_checkpoint("mine_trail", {"overworld": {"protected_treads": [[8, 37, 0]], "visited_air": []}, "the_nether": other})
        lava = ApproachLavaSourceTask(self.ctx, self.cat, (5, 20, 0))
        self.bb.inventory_counts = {"stone_pickaxe": 1}
        lava._trail_dirty_steps = lava.TRAIL_CHECKPOINT_INTERVAL
        with patch.object(lava, "_advance_tunnel_step", return_value="RUNNING"):
            self.assertEqual(lava.on_tick(self.bb), "RUNNING")
        checkpoint = self.db.load_checkpoint("mine_trail")
        self.assertEqual(checkpoint["the_nether"], other)
        for old_or_new in ([8, 37, 0], [0, 45, 0]):
            self.assertIn(old_or_new, checkpoint["overworld"]["protected_treads"])
