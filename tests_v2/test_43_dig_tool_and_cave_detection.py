"""Focused regression tests for /dig explicit tool selection, /get_section cave detection, and wood/mining stability."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.branches.hard_safety import HardSafetyBranch
from v2.domain import block_coord
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.deps_planner import DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.planner.llm_client import LLMResponse, LLMToolCall
from v2.primitives.base import PrimitiveContext
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.tasks import tunnel_heading
from v2.tasks.acquire import AcquireItemTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.mining import ApproachLavaSourceTask, MineResourceTask
from v2.tasks.nether_portal import EnterNetherTask
from v2.tasks.surface import ReturnToSurfaceTask


class TestDigToolAndCaveDetection(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        tmp = self._stack.enter_context(TemporaryDirectory())
        self.sim = VirtualMcApiServer()
        self.srv = self._stack.enter_context(VirtualMcHttpServer(self.sim))
        self.db = UnifiedWorldDB.for_scope(tmp, self.srv.base_url, "CaveToolBot", "w_43")
        self.client = MinecraftAgentClient(self.srv.base_url, "CaveToolBot", "pw")
        self.client.login(max_wait_seconds=5.0)
        self.journal = PendingTransactionJournal(self.db)
        self.gw = VirtualWorldGateway(self.client, db=self.db)
        self.ctx = PrimitiveContext(self.gw, self.journal)
        self.cat = TaskCatalogue()
        self.bb = Blackboard()

    def tearDown(self) -> None:
        self.db.close()
        self.client.close()
        self._stack.close()

    def observe(self) -> None:
        self.bb.begin_tick()
        self.bb.status = self.client.get_status()["result"]
        self.bb.inventory = self.client.get_inventory()
        self.bb.inventory_counts = dict(self.sim.inventory_counts)
        self.bb.entities = list(self.sim.entities)
        self.bb.recent_events = []
        self.gw.ingest_status_stance(self.bb.status)

    def test_dig_block_selects_stone_pick_for_rock_and_reserves_iron_for_gold_diamond(self) -> None:
        self.sim.pos = [0.5, 16.0, 0.5]
        self.sim.fill(-1, 15, -1, 3, 18, 1, "stone")
        self.sim.set_block(0, 16, 0, "air")
        self.sim.set_block(0, 17, 0, "air")
        self.sim.set_block(1, 16, 0, "stone")
        self.sim.set_block(1, 17, 0, "deepslate")
        self.sim.set_block(1, 16, 1, "iron_ore")
        self.sim.set_block(1, 17, 1, "gold_ore")
        self.sim.set_block(0, 16, 1, "diamond_ore")
        self.sim.set_block(-1, 16, 0, "obsidian")
        self.sim.give("stone_pickaxe", 1)
        self.sim.give("iron_pickaxe", 1)
        self.sim.give("diamond_pickaxe", 1)

        dig = DigCollectPrimitive(self.ctx)
        targets = [
            ((1, 16, 0), "stone_pickaxe"),
            ((1, 17, 0), "stone_pickaxe"),
            ((1, 16, 1), "stone_pickaxe"),
            ((1, 17, 1), "iron_pickaxe"),
            ((0, 16, 1), "iron_pickaxe"),
            ((-1, 16, 0), "diamond_pickaxe"),
        ]
        for cell, expected_tool in targets:
            self.observe()
            out = dig.dig_block(self.bb, cell, collect=False)
            self.assertEqual(out.status, "OK", f"cell={cell} out={out}")
            last_ep, last_payload = self.sim.write_calls[-1]
            self.assertEqual(last_ep, "dig")
            self.assertEqual(last_payload.get("tool"), expected_tool, f"cell={cell} payload={last_payload}")
        # Never pollute with iron/diamond pick on stone/iron
        self.assertEqual(self.sim.write_calls[0][1].get("tool"), "stone_pickaxe")

    def test_dig_uses_reverified_block_and_shelter_uses_stone_pick(self) -> None:
        self.sim.pos = [0.5, 16, 0.5]
        cell = (1, 17, 0)
        for tier in ("stone", "iron", "diamond"):
            self.sim.give(f"{tier}_pickaxe", 1)
        self.observe()
        self.gw.write_through_dig("overworld", cell)
        self.sim.set_block(*cell, "deepslate_iron_ore")
        self.gw.invalidate_unknown_radius("overworld", cell, radius=0)
        out = DigCollectPrimitive(self.ctx).dig_block(self.bb, cell, collect=False)
        self.assertEqual(out.status, "OK")
        self.assertEqual(self.sim.write_calls[-1][1]["tool"], "stone_pickaxe")
        self.observe()
        self.sim.set_block(*cell, "tuff_bricks")
        self.gw.invalidate_unknown_radius("overworld", cell, radius=0)
        safety = HardSafetyBranch(self.gw, self.journal)
        _, _, ok = safety._dig_terrain(self.bb, cell, collect=False)
        self.assertTrue(ok)
        self.assertEqual(self.sim.write_calls[-1][1]["tool"], "stone_pickaxe")

    def test_blind_gallery_resumes_heading_after_either_side_of_a_wall(self) -> None:
        for z, side in ((0, 1), (24, -1)):
            with self.subTest(side=side):
                self.sim.fill(-8, 12, z-8, 9, 23, z+8, "stone")
                self.sim.fill(0, 16, z, 0, 17, z, "air")
                self.sim.fill(1, 16, z-1, 1, 17, z+1, "bedrock")
                self.sim.fill(0, 16, z-side, 0, 17, z-side, "bedrock")
                self.sim.give("stone_pickaxe", 1)
                self.sim.pos = [0.5, 16, z+0.5]
                self.observe()
                task = MineResourceTask(self.ctx, self.cat, "diamond", 1, target_y=16)
                path = []
                for _ in range(28):
                    self.observe()
                    pos = block_coord(self.bb.pos)
                    if not path or path[-1] != pos:
                        path.append(pos)
                    if pos[0] >= 2:
                        break
                    task._record_step_and_protect(*pos, underground=True)
                    result = task._advance_tunnel_step(self.bb, *pos, set(), False, descending=False, avoid_caves=True)
                    self.assertIsNotNone(result)
                    self.assertLessEqual(self.bb.writes_this_tick, 1)
                self.assertEqual(path, [(0, 16, z), (0, 16, z+side), (0, 16, z+2*side),
                                        (1, 16, z+2*side), (2, 16, z+2*side)])

    def test_remounted_gallery_refuses_to_cut_back_when_only_reverse_is_open(self) -> None:
        self.sim.pos = [1.5, 16, 0.5]
        self.sim.fill(-5, 11, -5, 5, 22, 5, "stone")
        self.sim.fill(1, 16, 0, 1, 17, 0, "air")
        self.sim.give("stone_pickaxe", 1)
        self.observe()
        task = MineResourceTask(self.ctx, self.cat, "diamond", 1)
        task._primary_dir_idx = 0
        tunnel_heading.note_step(self.bb, self.gw, 0, 3, 1, 1)
        task._record_step_and_protect(1, 16, 1, underground=True)
        task._record_step_and_protect(1, 16, 0, underground=True)
        task._sync_trail_to_bb_and_db(self.bb)
        resumed = MineResourceTask(self.ctx, self.cat, "diamond", 1)
        resumed._ensure_trail_loaded(self.bb)
        resumed._blocked_approaches.update({(2, 16, 0), (1, 16, -1)})
        self.assertIsNone(resumed._advance_tunnel_step(self.bb, 1, 16, 0, set(), False,
                                                       descending=False, avoid_caves=True))
        self.assertEqual(self.bb.writes_this_tick, 0)
        resumed._survey_ore = (-2, 16, 0)
        self.assertEqual(resumed._advance_tunnel_step(self.bb, 1, 16, 0, set(), False,
                                                      descending=False, avoid_caves=True), "RUNNING")
        self.assertEqual(self.sim.write_calls[-1][1]["x"], 0)

    def test_roof_guards_normal_air_chambers_falling_columns_and_intact_caps(self) -> None:
        for x, y, air, gravel in [(0, 16, "air", 0), (8, -20, "cave_air", 0),
                                  (16, 95, "air", 2), (24, -32, "air", 1)]:
            with self.subTest(y=y, air=air, gravel=gravel):
                self.sim.fill(x-2, y-3, -3, x+4, y+12, 3, "stone")
                self.sim.fill(x, y, 0, x, y+1, 0, "air")
                self.sim.pos = [x+.5, y, .5]
                self.sim.give("stone_pickaxe", 1)
                cut = (x+1, y+1, 0)
                if gravel:
                    self.sim.fill(x+1, y+2, 0, x+1, y+1+gravel, 0, "gravel")
                self.sim.fill(x-1, y+2+gravel, -2, x+3, y+5+gravel, 2, air)
                self.sim.add_entity(100+x, "zombie", [x+1.5, y+2+gravel, .5], kind="hostile")
                self.observe()
                mine = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
                out = mine._dig.dig_block(self.bb, cut, collect=False)
                self.assertIn(out.reason, {"overhead_opening", "overhead_cave", "overhead_hostile"})
                self.assertEqual(self.sim.block_name(*cut), "stone")
                self.assertEqual(self.bb.writes_this_tick, 0)
                self.sim.set_block(x+1, y+2, 0, "stone")
                self.gw.invalidate_unknown_radius(self.bb.dimension, cut, 2)
                self.assertEqual(mine._dig.dig_block(self.bb, cut, collect=False).status, "OK")
                self.assertEqual(self.sim.block_name(x+1, y+2, 0), "stone")

    def test_mob_in_a_narrow_overhead_passage_prevents_cutting_its_floor(self) -> None:
        self.sim.fill(-4, 13, -3, 5, 23, 3, "stone")
        self.sim.fill(0, 16, 0, 0, 17, 0, "air")
        self.sim.fill(1, 18, -3, 1, 19, 3, "air")
        self.sim.pos = [.5, 16, .5]
        self.sim.give("stone_pickaxe", 1)
        self.observe()
        face = (1, 17, 0)
        self.assertIsNone(self.gw.mining_roof_hazard("overworld", face))
        self.sim.add_entity(55, "zombie", [1.5, 18, .5], kind="hostile")
        self.observe()
        mine = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        self.assertEqual(mine._dig.dig_block(self.bb, face, collect=False).reason, "overhead_hostile")
        self.assertEqual(self.sim.block_name(*face), "stone")
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_unknown_roof_refuses_a_cut_and_a_heading_change(self) -> None:
        self.sim.pos = [.5, 16, .5]
        self.sim.give("iron_pickaxe", 1)
        self.sim.fill(-5, 12, -5, 5, 21, 5, "stone")
        self.observe()
        tunnel_heading.note_step(self.bb, self.gw, 0, 0, 0, 0)
        original = self.gw.get_block
        def missing(dim, cell, **kwargs):
            return None if cell == (1, 18, 0) else original(dim, cell, **kwargs)
        with patch.object(self.gw, "get_block", side_effect=missing):
            out = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)._dig.dig_block(
                self.bb, (1, 17, 0), collect=False)
            self.assertEqual(out.reason, "unknown_roof")
            self.assertFalse(tunnel_heading.request_review(self.bb, self.gw, [0]))
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_lava_stair_and_uphill_cut_leave_the_last_cave_ceiling_intact(self) -> None:
        self.sim.pos = [.5, 16, .5]
        self.sim.give("iron_pickaxe", 1)
        self.sim.fill(-5, 10, -5, 5, 25, 5, "bedrock")
        self.sim.fill(0, 16, 0, 0, 17, 0, "air")
        self.sim.fill(1, 14, 0, 1, 18, 0, "stone")
        self.sim.fill(-2, 19, -2, 3, 22, 2, "cave_air")
        self.sim.set_block(0, 18, 0, "stone")
        self.observe()
        tunnel_heading.note_step(self.bb, self.gw, 0, 0, 0, 0)
        mine = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        self.assertIsNone(mine._advance_tunnel_step(self.bb, 0, 16, 0, set(), False, ascending=True,
                                                    descending=False, avoid_caves=True))
        self.sim.set_block(1, 18, 0, "cave_air")
        self.gw.invalidate_unknown_radius(self.bb.dimension, (1, 18, 0))
        EnterNetherTask(self.ctx, self.cat, lava_target_y=11)._step_underground_lava_descent(self.bb)
        self.assertEqual(self.sim.block_name(1, 17, 0), "stone")
        self.assertEqual(self.sim.block_name(0, 18, 0), "stone")
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_lava_search_waits_for_model_before_cutting_back(self) -> None:
        self.sim.pos = [.5, 16, .5]
        self.sim.fill(-5, 10, -5, 5, 25, 5, "bedrock")
        self.sim.fill(-5, 12, 0, -1, 20, 0, "stone")
        self.sim.fill(0, 16, 0, 0, 17, 0, "air")
        self.sim.give("stone_pickaxe", 1)
        self.observe()
        self.bb.active_goal_name = "enter_nether"
        tunnel_heading.note_step(self.bb, self.gw, 0, 0, 0, 0)
        task = EnterNetherTask(self.ctx, self.cat, lava_target_y=11)
        self.assertEqual(task._step_underground_lava_descent(self.bb), "RUNNING")
        request = self.bb.get("mining_heading_review")
        self.assertEqual(request["candidates"], ["west"])
        self.assertEqual(self.bb.writes_this_tick, 0)
        self.assertEqual(self.sim.block_name(-1, 17, 0), "stone")
        self.assertTrue(tunnel_heading.apply_review(self.bb, self.gw, {
            "request_id": request["id"], "direction": "west"})["ok"])
        self.observe()
        self.assertEqual(task._step_underground_lava_descent(self.bb), "RUNNING")
        self.assertEqual(self.sim.block_name(-1, 17, 0), "air")
        self.assertEqual(self.bb.writes_this_tick, 1)

    def test_model_approval_is_bound_to_the_current_face_goal_and_ground(self) -> None:
        self.sim.pos = [.5, 16, .5]
        self.sim.fill(-5, 10, -5, 5, 25, 5, "stone")
        self.sim.fill(0, 16, 0, 0, 17, 0, "air")
        self.sim.fill(1, 10, -4, 1, 23, 4, "bedrock")
        self.observe()
        self.bb.active_goal_name = "mine:raw_iron"
        tunnel_heading.note_step(self.bb, self.gw, 0, 0, 0, 0)
        planner = DepsPlanner(None, IntentCompiler(self.ctx, self.cat), HorizonSelector(self.cat))
        self.assertTrue(tunnel_heading.request_review(self.bb, self.gw, [0, -1, 1]))
        request = self.bb.get("mining_heading_review")
        _, tools = planner.build_request_payload(self.bb)
        self.assertEqual([tool["function"]["name"] for tool in tools], ["review_mining_heading"])
        def result(direction, request_id):
            call = LLMToolCall("choice", "review_mining_heading", {"direction": direction, "request_id": request_id})
            return planner.apply_llm_response(LLMResponse("test", "test", "", [call]), self.bb)[1]
        self.assertFalse(planner.apply_llm_response(LLMResponse("test", "test", "turn south"), self.bb)[1]["ok"])
        self.assertFalse(result("south", "expired")["ok"])
        self.assertFalse(result("east", request["id"])["ok"])
        self.bb.active_goal_name = "some_other_goal"
        self.assertFalse(result("south", request["id"])["ok"])
        self.bb.active_goal_name = request["goal"]
        self.sim.fill(1, 15, 0, 1, 18, 0, "stone")
        self.assertEqual(result("south", request["id"])["error"], "terrain_changed")
        self.assertEqual(tunnel_heading.course(self.bb, self.gw)["heading"], 0)
        self.sim.fill(1, 15, 0, 1, 18, 0, "bedrock")
        self.gw.invalidate_unknown_radius(self.bb.dimension, (1, 16, 0), 3)
        self.assertTrue(tunnel_heading.request_review(self.bb, self.gw, [0]))
        second = self.bb.get("mining_heading_review")["id"]
        self.assertEqual(result("south", second)["action"], "heading_confirmed")
        self.assertFalse(result("west", second)["ok"])
        restarted = Blackboard()
        restarted.status = dict(self.bb.status)
        self.assertEqual(tunnel_heading.course(restarted, self.gw)["heading"], 1)
        restarted.status = dict(self.bb.status, dimension="the_nether")
        self.assertNotIn("heading", tunnel_heading.course(restarted, self.gw))
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_missing_model_keeps_heading_and_legacy_checkpoint_survives_restart(self) -> None:
        self.sim.pos = [.5, 16, .5]
        self.sim.fill(-5, 10, -5, 5, 25, 5, "stone")
        self.sim.fill(1, 10, -4, 1, 23, 4, "bedrock")
        self.observe()
        self.db.save_checkpoint("mine_trail", {"overworld": {"tunnel_course": {"heading": 0}}})
        self.assertTrue(tunnel_heading.request_review(self.bb, self.gw, [0]))
        planner = DepsPlanner(None, IntentCompiler(self.ctx, self.cat), HorizonSelector(self.cat))
        self.assertEqual(planner.plan_once(self.bb)[1]["action"], "keep_heading")
        self.assertFalse(tunnel_heading.request_review(self.bb, self.gw, [0]))
        self.assertEqual(tunnel_heading.course(self.bb, self.gw)["heading"], 0)
        self.assertEqual(self.bb.writes_this_tick, 0)

    def test_tunnel_retreat_checks_every_cell_even_with_a_dry_cavern_floor(self) -> None:
        self.sim.pos = [0.8, -20, 0.7]
        self.sim.fill(-5, -23, -5, 8, -14, 6, "stone")
        self.sim.fill(-4, -20, 0, 0, -19, 0, "air")
        self.sim.fill(1, -20, -4, 7, -16, 4, "air")
        self.sim.fill(0, -20, 1, 0, -19, 3, "air")
        self.sim.fill(1, -20, 1, 1, -19, 3, "stone")
        self.observe()
        safety = HardSafetyBranch(self.gw, self.journal)
        threat = {"id": 5, "name": "creeper", "pos": [-3.5, -20, 0.5]}
        self.assertEqual(safety._tunnel_retreat_target(self.bb, threat), (0.5, -20.0, 2.5, True))
        self.sim.fill(0, -23, 1, 0, -22, 1, "air")
        self.gw.invalidate_unknown_radius("overworld", (0, -22, 1))
        for bad in ("lava", "air", "water"):
            self.sim.set_block(0, -21, 1, bad)
            self.gw.invalidate_unknown_radius("overworld", (0, -21, 1), radius=0)
            self.assertIsNone(safety._tunnel_retreat_target(self.bb, threat), bad)

    def test_surface_retreat_rejects_a_chamber_between_two_open_air_endpoints(self) -> None:
        self.sim.pos = [0.5, 70, 0.5]
        self.sim.fill(-4, 69, -4, 10, 69, 4, "stone")
        self.sim.fill(3, 77, -3, 5, 78, 3, "stone")
        self.observe()
        safety = HardSafetyBranch(self.gw, self.journal)
        self.assertTrue(safety._crosses_cave_mouth(self.bb, (8.5, 70, 0.5)))
        self.assertFalse(safety._crosses_cave_mouth(self.bb, (0.5, 70, 4.5)))

    def test_get_section_detects_cave_air_column_below_descent_site(self) -> None:
        self.sim.pos = [8.5, 64.0, 8.5]
        self.sim.fill(0, 48, 0, 15, 63, 15, "stone")
        # Carve an underground cavern filled with cave_air beneath (8, 64, 8)
        self.sim.fill(5, 50, 5, 11, 55, 11, "cave_air")
        self.observe()

        sec = self.gw.get_section_blocks("overworld", (0, 3, 0))
        self.assertIsNotNone(sec)
        self.assertEqual(self.gw.section_block_name("overworld", (8, 52, 8)), "cave_air")
        self.assertIs(self.gw.has_cave_below_column("overworld", 8, 64, 8, depth=16), True)
        # Ensure "occluded" from /get_section never leaked into _voxels
        self.assertNotIn(("overworld", (2, 58, 2)), self.gw._voxels)

        task = MineResourceTask(self.ctx, self.cat, "raw_iron", 1)
        self.assertIsNone(task._evaluate_descent_site(self.bb, 8, 64, 8))

    def test_mining_and_surface_escape_refuse_cave_air_and_cave_hostiles(self) -> None:
        self.sim.pos = [4.5, -14.0, 4.5]
        self.sim.fill(0, -18, 0, 12, -10, 12, "deepslate")
        self.sim.set_block(4, -14, 4, "air")
        self.sim.set_block(4, -13, 4, "air")
        # Natural cave pocket of size >=1 right beyond 1 block of deepslate in +X
        self.sim.set_block(6, -14, 4, "cave_air")
        self.sim.set_block(6, -13, 4, "cave_air")
        self.sim.set_block(5, -14, 4, "diamond_ore")
        self.sim.give("iron_pickaxe", 1)
        self.observe()

        miner = MineResourceTask(self.ctx, self.cat, "diamond", 1)
        hard, breached, _vol = miner._assess_direction_cave_risk(self.bb, 4, -14, 4, 1, 0, descending=False)
        self.assertTrue(hard)
        self.assertTrue(breached)
        self.assertTrue(miner._ore_in_large_cave(self.bb, (5, -14, 4)))

        # ReturnToSurfaceTask also avoids cave_air staircase direction & hostile mob ahead
        ret = ReturnToSurfaceTask(self.ctx, target_y=64)
        self.sim.set_block(6, -12, 4, "cave_air")
        self.assertTrue(ret._staircase_opens_into_cave(self.bb, 4, -14, 4, 1, 0))
        self.sim.add_entity(99, "skeleton", [4.5, -14.0, 10.5], kind="hostile")
        self.observe()
        self.assertTrue(ret._staircase_opens_into_cave(self.bb, 4, -14, 4, 0, 1))

    def test_approach_lava_aborts_on_unshielded_hostiles_and_flint_skips_cave_gravel(self) -> None:
        self.sim.pos = [0.5, -10.0, 0.5]
        self.sim.fill(-4, -16, -4, 12, -6, 4, "deepslate")
        self.sim.set_block(0, -10, 0, "air")
        self.sim.set_block(0, -9, 0, "air")
        self.sim.set_block(6, -14, 0, "lava", {"level": 0})
        self.sim.health = 10.0
        self.sim.add_entity(101, "skeleton", [4.5, -14.0, 0.5], kind="hostile")
        self.sim.give("stone_pickaxe", 1)
        self.sim.give("bucket", 1)
        self.sim.give("oak_log", 8)
        self.observe()

        lava_task = ApproachLavaSourceTask(self.ctx, self.cat, (6, -14, 0))
        st = lava_task.tick(self.bb)
        self.assertEqual(st, "NEEDS_AI")
        self.assertEqual(self.bb.last_failure_reason, "lava_bucket:cave_hostiles")
        self.assertTrue(self.gw.unreachable.is_blocked("overworld", (6, -14, 0), "fluid_pickup"))

        # Underground flint acquisition rejects cave_air-exposed gravel
        self.sim.fill(-4, -16, -4, 12, -6, 12, "deepslate")
        self.sim.set_block(0, -10, 0, "air")
        self.sim.set_block(0, -9, 0, "air")
        self.sim.set_block(3, -10, 0, "gravel")
        self.sim.set_block(4, -10, 0, "cave_air")
        self.sim.set_block(4, -9, 0, "cave_air")
        self.sim.entities.clear()
        self.sim.health = 20.0
        self.observe()
        flint_task = AcquireItemTask(self.ctx, self.cat, "flint", 1)
        for _ in range(4):
            self.observe()
            flint_task.tick(self.bb)
        # Cave gravel at (3, -10, 0) must NOT be dug
        self.assertEqual(self.sim.block_name(3, -10, 0), "gravel")

    def test_wood_harvest_clears_upper_leaves_without_scaffold_placement(self) -> None:
        self.sim.pos = [0.5, 64.0, 0.5]
        self.sim.fill(-4, 63, -4, 6, 63, 6, "grass_block")
        # 5-tall oak tree at x=3, z=0 wrapped with upper canopy leaves around base_y+3..+4
        for y in range(64, 69):
            self.sim.set_block(3, y, 0, "oak_log")
        for ox in (-1, 0, 1):
            for oz in (-1, 0, 1):
                for ly in (67, 68):
                    if not (ox == 0 and oz == 0):
                        self.sim.set_block(3 + ox, ly, oz, "oak_leaves")
        # Place dirt/cobblestone in inventory to verify zero scaffold placement occurs
        self.sim.give("cobblestone", 16)
        self.sim.give("dirt", 16)

        task = AcquireItemTask(self.ctx, self.cat, "oak_log", 5)
        for _ in range(30):
            self.observe()
            res = task.tick(self.bb)
            if res == "COMPLETED":
                break
        self.assertEqual(self.sim.inventory_counts.get("oak_log", 0), 5)
        place_calls = [args for ep, args in self.sim.write_calls if ep == "place"]
        self.assertEqual(place_calls, [], f"Unexpected scaffold placements during tree chop: {place_calls}")
