"""Regression tests for overhead-log surface guards, respawn-only bed binding, and greedy safe vein mining."""

from __future__ import annotations

from contextlib import ExitStack
from tempfile import TemporaryDirectory
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt.blackboard import Blackboard
from v2.bt.branches.local_recovery import LocalRecoveryBranch
from v2.bt.kernel import Status
from v2.gateway.world_proxy import VirtualWorldGateway
from v2.kernel.client import MinecraftAgentClient
from v2.kernel.journal import PendingTransactionJournal
from v2.kernel.storage import UnifiedWorldDB
from v2.planner.competition_scheduler import CompetitionScheduler
from v2.primitives.base import PrimitiveContext
from v2.tasks.acquire import AcquireItemTask
from v2.tasks.advancement_actions import InteractBlockAdvTask
from v2.tasks.catalogue import TaskCatalogue
from v2.tasks.competition.manager import CompetitionManager
from v2.tasks.mining import MineResourceTask, ensure_surface_descent_wood
from v2.tasks.surface import is_underground


class TestTreeRespawnAndGreedyMining(unittest.TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        tmp = self._stack.enter_context(TemporaryDirectory())
        self.sim = VirtualMcApiServer()
        self.srv = self._stack.enter_context(VirtualMcHttpServer(self.sim))
        self.db = UnifiedWorldDB.for_scope(tmp, self.srv.base_url, "TreeBedBot", "w_44")
        self.client = MinecraftAgentClient(self.srv.base_url, "TreeBedBot", "pw")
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

    def test_tree_overhead_logs_never_trigger_is_underground_or_surface_cobble_wall(self) -> None:
        self.sim.pos = [0.5, 67.0, 0.5]
        self.sim.fill(-4, 66, -4, 4, 66, 4, "grass_block")
        # Upper trunk & canopy still standing directly above the bot inside the tree footprint
        self.sim.set_block(0, 69, 0, "oak_log")
        self.sim.set_block(0, 70, 0, "oak_log")
        self.sim.set_block(0, 71, 0, "oak_leaves")
        self.sim.give("stone_pickaxe", 1)
        self.sim.give("cobblestone", 16)
        self.db.save_landmark("overworld", "surface_entry", "latest", (10, 75, 10))
        self.observe()

        self.assertFalse(is_underground(self.bb, self.gw, min_surface_y=75))

        miner = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=16)
        # Simulates active oak_log child while bot is stepping into tree center with logs overhead
        child = AcquireItemTask(self.ctx, self.cat, "oak_log", 16)
        miner._active_child = child
        res = ensure_surface_descent_wood(miner, self.ctx, self.cat, self.bb, 67, 64)
        self.assertIsNotNone(res)
        self.assertIs(miner._active_child, child)

        # Even if _try_seal_tunnel_breach is called at Y=67 under trees, it must place zero blocks
        self.observe()
        self.assertIsNone(miner._try_seal_tunnel_breach(self.bb, 0, 67, 0))
        place_calls = [args for ep, args in self.sim.write_calls if ep == "place"]
        self.assertEqual(place_calls, [])

    def test_partially_chopped_tree_resumes_and_completes_upper_logs(self) -> None:
        self.sim.pos = [0.5, 64.0, 0.5]
        self.sim.fill(-3, 63, -3, 6, 63, 6, "grass_block")
        # Partial tree at x=3, z=0: bottom log y=64 was already dug, leaving y=65..68 floating above dirt
        for y in range(65, 69):
            self.sim.set_block(3, y, 0, "oak_log")
        # Another intact tree further away at x=5, z=5
        for y in range(64, 69):
            self.sim.set_block(5, y, 5, "oak_log")
        self.observe()

        task = AcquireItemTask(self.ctx, self.cat, "oak_log", 4)
        base, any_rows = task._select_grounded_trunk(self.bb)
        self.assertTrue(any_rows)
        self.assertEqual(base, (3, 64, 0))

        for _ in range(25):
            self.observe()
            st = task.tick(self.bb)
            if st == "COMPLETED":
                break
        self.assertEqual(self.sim.inventory_counts.get("oak_log", 0), 4)
        for y in range(65, 69):
            self.assertEqual(self.sim.block_name(3, y, 0), "air")

    def test_bed_binds_respawn_day_or_night_and_scheduler_stops_repeating(self) -> None:
        self.sim.pos = [0.5, 64.0, 0.5]
        self.sim.time_of_day = 4000  # daytime; server cannot skip night via sleeping
        self.sim.fill(-2, 63, -2, 4, 63, 4, "grass_block")
        self.sim.give("white_bed", 1)

        task = InteractBlockAdvTask(self.ctx, self.cat, "sleep_in_bed")
        final = "RUNNING"
        for _ in range(10):
            self.observe()
            final = task.tick(self.bb)
            if final in {"COMPLETED", "NEEDS_AI", "FAILED_LOCAL"}:
                break
        self.assertEqual(final, "COMPLETED")
        self.assertTrue(bool(self.bb.get("bed_spawn_bound")))

        # LocalRecoveryBranch in respawn_bind_only mode binds once on an unbound bed (daytime) and stops
        self.bb.set("bed_spawn_bound", None, writer="test")
        rec = LocalRecoveryBranch(self.gw, self.journal, enable_auto_sleep=True, respawn_bind_only=True)
        self.observe()
        st1 = rec.tick(self.bb)
        self.assertEqual(st1, Status.RUNNING)
        self.assertTrue(bool(self.bb.get("bed_spawn_bound")))
        self.observe()
        st2 = rec.tick(self.bb)
        self.assertEqual(st2, Status.FAILURE)

        # CompetitionScheduler gates sleep_in_bed out of top priorities both day and night once bed_spawn_bound is set
        mgr = CompetitionManager(self.cat)
        sched = CompetitionScheduler(self.cat, mgr)
        for tod in (4000, 18000):
            self.sim.time_of_day = tod
            self.observe()
            ids = [c.item for c in sched.select_top(self.bb, limit=40)]
            top5 = ids[:5]
            self.assertNotIn("minecraft:adventure/sleep_in_bed", top5)
            if "minecraft:adventure/sleep_in_bed" in ids and "minecraft:story/mine_stone" in ids:
                self.assertLess(ids.index("minecraft:story/mine_stone"), ids.index("minecraft:adventure/sleep_in_bed"))

    def test_greedy_vein_mining_finishes_safe_ores_and_stops_at_lava_or_cave(self) -> None:
        # 1) MineResourceTask: target count=1 raw_iron, connected safe 3-ore vein -> digs all 3 before COMPLETED
        self.sim.pos = [0.5, 20.0, 0.5]
        self.sim.fill(-2, 18, -2, 6, 23, 3, "stone")
        self.sim.set_block(0, 20, 0, "air")
        self.sim.set_block(0, 21, 0, "air")
        self.sim.set_block(1, 20, 0, "iron_ore")
        self.sim.set_block(2, 20, 0, "iron_ore")
        self.sim.set_block(2, 21, 0, "iron_ore")
        self.sim.give("stone_pickaxe", 1)

        miner = MineResourceTask(self.ctx, self.cat, "raw_iron", 1, target_y=20)
        final = "RUNNING"
        for _ in range(15):
            self.observe()
            final = miner.tick(self.bb)
            if final == "COMPLETED":
                break
        self.assertEqual(final, "COMPLETED")
        self.assertEqual(self.sim.inventory_counts.get("raw_iron", 0), 3)

        # 2) Greedy vein must NOT dig an adjacent ore block bordering lava
        self.sim.inventory_counts.clear()
        self.sim.give("iron_pickaxe", 1)
        self.sim.pos = [0.5, -16.0, 0.5]
        self.sim.fill(-2, -18, -2, 6, -13, 3, "deepslate")
        self.sim.set_block(0, -16, 0, "air")
        self.sim.set_block(0, -15, 0, "air")
        self.sim.set_block(1, -16, 0, "deepslate_diamond_ore")
        self.sim.set_block(2, -16, 0, "deepslate_diamond_ore")
        self.sim.set_block(3, -16, 0, "lava", {"level": 0})

        dminer = MineResourceTask(self.ctx, self.cat, "diamond", 1, target_y=-16)
        final_d = "RUNNING"
        for _ in range(12):
            self.observe()
            final_d = dminer.tick(self.bb)
            if final_d == "COMPLETED":
                break
        self.assertEqual(final_d, "COMPLETED")
        self.assertEqual(self.sim.inventory_counts.get("diamond", 0), 1)
        self.assertEqual(self.sim.block_name(2, -16, 0), "deepslate_diamond_ore")

        # 3) AcquireItemTask also greedily finishes a safe adjacent iron_ore vein
        self.sim.inventory_counts.clear()
        self.sim.give("stone_pickaxe", 1)
        self.sim.pos = [0.5, 20.0, 0.5]
        self.sim.fill(-2, 18, -2, 6, 23, 3, "stone")
        self.sim.set_block(0, 20, 0, "air")
        self.sim.set_block(0, 21, 0, "air")
        self.sim.set_block(1, 20, 0, "iron_ore")
        self.sim.set_block(1, 21, 0, "iron_ore")
        acq = AcquireItemTask(self.ctx, self.cat, "raw_iron", 1)
        final_a = "RUNNING"
        for _ in range(12):
            self.observe()
            final_a = acq.tick(self.bb)
            if final_a == "COMPLETED":
                break
        self.assertEqual(final_a, "COMPLETED")
        self.assertEqual(self.sim.inventory_counts.get("raw_iron", 0), 2)


if __name__ == "__main__":
    unittest.main()
