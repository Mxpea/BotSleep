"""Regression tests for hotfixes discovered during WatchBot10 8h live monitoring."""

from __future__ import annotations

import tempfile
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import Status
from v2.bt.blackboard import Blackboard
from v2.bt.branches.hard_safety import HardSafetyBranch
from v2.bt.goal_mount import ActiveGoalMount
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.planner.deps_planner import AsyncLLMReplanNode, DepsPlanner
from v2.planner.horizon_selector import HorizonSelector
from v2.planner.intent_compiler import IntentCompiler
from v2.planner.model_worker import SerialModelWorker
from v2.primitives import PrimitiveContext
from v2.tasks import TaskCatalogue
from v2.tasks.surface import ReturnToSurfaceTask


class _StubBrain:
    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None):
        self.calls += 1
        raise RuntimeError("stub_should_not_spam")


class TestWatchBotHotfixes(unittest.TestCase):
    def test_underwater_swim_retreat_yields_when_bot_stalled_despite_mob_jitter(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(2492.3, -30.9, 2330.3))
        sim.fill(2484, -32, 2328, 2494, -28, 2332, "air")
        sim.fill(2484, -32, 2328, 2494, -32, 2332, "deepslate")
        sim.fill(2484, -28, 2328, 2494, -28, 2332, "deepslate")
        sim.set_block(2492, -31, 2330, "water", {"level": "0"})
        sim.set_block(2492, -30, 2330, "water", {"level": "0"})

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "WatchBot10", "w_hotfix")
            client = MinecraftAgentClient(srv.base_url, "WatchBot10", "pw")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                safety = HardSafetyBranch(gw, PendingTransactionJournal(db))
                bb = Blackboard()

                outcomes = []
                statuses = []
                for idx in range(3):
                    bb.begin_tick()
                    bb.status = {
                        "pos": [2492.3, -30.9 if idx % 2 == 0 else -30.8, 2330.3],
                        "dimension": "overworld",
                        "health": 12.0,
                        "food": 15,
                        "in_water": True,
                        "submerged": False,
                        "oxygen": 20,
                        "blocking": False,
                    }
                    bb.inventory = [{"name": "iron_pickaxe", "count": 1}]
                    bb.inventory_counts = {"iron_pickaxe": 1}
                    bb.entities = [
                        {
                            "id": 991,
                            "name": "silverfish",
                            "pos": [2488.0 - idx * 0.6, -31.0, 2330.3],
                            "distance": 4.3 + idx * 0.6,
                        }
                    ]
                    bb.recent_events = []
                    st = safety.tick(bb)
                    statuses.append(st)
                    outcomes.append(bb.last_action_outcome)

                self.assertEqual(statuses[:2], [Status.RUNNING, Status.RUNNING])
                self.assertEqual(outcomes[:2], ["safety_swim_retreat:silverfish", "safety_swim_retreat:silverfish"])
                self.assertEqual(statuses[2], Status.FAILURE)
                self.assertEqual(outcomes[2], "safety_swim_retreat_yield:silverfish")
            finally:
                client.close()
                db.close()

    def test_safety_retreat_blocked_yields_after_four_fails(self) -> None:
        # Under-rock enclosed stall facing unreachable creeper > 3.5m away.
        sim = VirtualMcApiServer(spawn_pos=(0.5, 40.0, 0.5))
        sim.fill(-3, 38, -3, 3, 44, 3, "stone")
        sim.fill(0, 40, 0, 0, 41, 0, "air")
        sim.fill(1, 40, -1, 5, 41, 1, "air")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "RetreatBot", "w_retreat")
            client = MinecraftAgentClient(srv.base_url, "RetreatBot", "pw")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                safety = HardSafetyBranch(gw, PendingTransactionJournal(db))
                bb = Blackboard()

                statuses = []
                outcomes = []
                for _ in range(5):
                    bb.begin_tick()
                    bb.status = {
                        "pos": [0.5, 40.0, 0.5],
                        "dimension": "overworld",
                        "health": 20.0,
                        "food": 20,
                        "in_water": False,
                        "submerged": False,
                        "blocking": False,
                    }
                    bb.inventory = {"offhand": None, "slots": [{"name": "stone_pickaxe", "count": 1}]}
                    bb.inventory_counts = {"stone_pickaxe": 1}
                    bb.entities = [
                        {
                            "id": 701,
                            "name": "creeper",
                            "pos": [4.5, 40.0, 0.5],
                            "distance": 4.0,
                        }
                    ]
                    bb.recent_events = []
                    statuses.append(safety.tick(bb))
                    outcomes.append(bb.last_action_outcome)

                self.assertIn("safety_retreat_blocked:creeper", outcomes[:3])
                self.assertEqual(statuses[-1], Status.FAILURE)
                self.assertEqual(outcomes[-1], "safety_retreat_blocked_yield:creeper")
            finally:
                client.close()
                db.close()

    def test_repeated_l4_and_mine_blocked_cooldown_and_surface_escape(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 36.0, 0.5))
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ReplanBot", "w_replan")
            client = MinecraftAgentClient(srv.base_url, "ReplanBot", "pw")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, PendingTransactionJournal(db))
                cat = TaskCatalogue()
                compiler = IntentCompiler(ctx, cat, objective="daily")
                horizon = HorizonSelector(cat, objective="daily")
                brain = _StubBrain()
                planner = DepsPlanner(brain, compiler, horizon)

                # 1) Second consecutive unstuck_l4_exhausted at same spot keeps finite cooldown (never infinitely extended) & triggers unstuck
                mount1 = ActiveGoalMount()
                replan1 = AsyncLLMReplanNode(planner, mount1, worker=SerialModelWorker())
                bb1 = Blackboard()
                bb1.status = {"dimension": "overworld", "pos": [0.5, 64.0, 0.5], "health": 20.0, "food": 20}
                bb1.inventory_counts = {"stone_pickaxe": 1}
                bb1.last_failure_reason = "unstuck_l4_exhausted"
                replan1._same_pos_l4_streak = 1
                replan1._same_pos_l4_pos = (0.5, 64.0, 0.5)
                st1 = replan1.update(bb1)
                self.assertEqual(st1, Status.RUNNING)
                self.assertEqual(bb1.last_action_outcome, "llm_same_pos_cooldown")
                self.assertTrue(bb1.get("unstuck_needed"))
                self.assertEqual(brain.calls, 0)
                cd_first = replan1._same_pos_cooldown_until
                st1b = replan1.update(bb1)
                self.assertEqual(st1b, Status.RUNNING)
                self.assertEqual(replan1._same_pos_cooldown_until, cd_first)

                # 2) Second consecutive mine:all_directions_blocked underground mounts ReturnToSurfaceTask
                mount2 = ActiveGoalMount()
                replan2 = AsyncLLMReplanNode(planner, mount2, worker=SerialModelWorker())
                bb2 = Blackboard()
                bb2.status = {"dimension": "overworld", "pos": [0.5, 36.0, 0.5], "health": 20.0, "food": 20}
                bb2.inventory_counts = {"stone_pickaxe": 1}
                bb2.last_failure_reason = "mine:all_directions_blocked"
                replan2._mine_blocked_streak = 1
                replan2._mine_blocked_pos = (0.5, 36.0, 0.5)
                st2 = replan2.update(bb2)
                self.assertEqual(st2, Status.SUCCESS)
                self.assertIsInstance(mount2.goal, ReturnToSurfaceTask)
            finally:
                client.close()
                db.close()

    def test_land_retreat_zero_displacement_yields_even_with_valid_path(self) -> None:
        # Open flat terrain where retreat pathfinder finds a path every tick, but bot stays at same pos
        # (e.g. target within move_to range=1.5) while spider jitters >= 0.4m.
        sim = VirtualMcApiServer(spawn_pos=(6056.5, 73.0, 39.3))
        sim.fill(6045, 72, 28, 6068, 72, 50, "grass_block")
        sim.fill(6045, 73, 28, 6068, 76, 50, "air")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "LandStallBot", "w_land")
            client = MinecraftAgentClient(srv.base_url, "LandStallBot", "pw")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                safety = HardSafetyBranch(gw, PendingTransactionJournal(db))
                bb = Blackboard()

                statuses = []
                outcomes = []
                for idx in range(5):
                    bb.begin_tick()
                    bb.status = {
                        "pos": [6056.5, 73.0, 39.3],
                        "dimension": "overworld",
                        "health": 20.0,
                        "food": 20,
                        "in_water": False,
                        "submerged": False,
                        "blocking": False,
                    }
                    bb.inventory = {"offhand": None, "slots": [{"name": "stone_pickaxe", "count": 1}]}
                    bb.inventory_counts = {"stone_pickaxe": 1}
                    bb.entities = [
                        {
                            "id": 882,
                            "name": "spider",
                            "pos": [6052.0 - idx * 0.5, 73.0, 39.3],
                            "distance": 4.5 + idx * 0.5,
                        }
                    ]
                    bb.recent_events = []
                    statuses.append(safety.tick(bb))
                    outcomes.append(bb.last_action_outcome)

                self.assertEqual(statuses[:4], [Status.RUNNING] * 4)
                self.assertEqual(statuses[4], Status.FAILURE)
                self.assertEqual(outcomes[4], "safety_retreat_stalled_yield:spider")
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
