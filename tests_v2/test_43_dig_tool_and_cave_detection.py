"""Focused regression tests for /dig explicit tool selection, /get_section cave detection, and wood/mining stability."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.primitives.base import PrimitiveContext
from v2.primitives.dig_collect import DigCollectPrimitive
from v2.tasks.acquire import AcquireItemTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.mining import ApproachLavaSourceTask, MineResourceTask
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
