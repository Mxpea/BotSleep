"""Regression tests for WatchBot10 safety/unstuck deadlock fixes and night burrow preservation."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import Status
from v2.bt.blackboard import Blackboard
from v2.bt.branches.hard_safety import HardSafetyBranch
from v2.bt.branches.unstuck import PhysicalUnstuckBranch
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB


class TestWatchBotSafetyFixes(unittest.TestCase):
    def test_underwater_swim_retreat_yields_when_bot_stalled_despite_mob_jitter(self) -> None:
        # Open cavern ceiling over water: silverfish is visible at ~4.3m, while the bot is pinned
        # bobbing 0.1m vertically and silverfish jitters >= 0.5m.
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
                    bb.inventory = {"offhand": None, "slots": [{"name": "iron_pickaxe", "count": 1}]}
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
                    statuses.append(safety.tick(bb))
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

    def test_land_retreat_zero_displacement_yields_even_with_valid_path(self) -> None:
        # Open flat terrain where retreat pathfinder finds a path every tick, but bot stays at same pos
        # while spider jitters >= 0.4m during daytime.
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

    def test_unarmed_night_stuck_retreat_attempts_burrow_before_barehand_attack(self) -> None:
        # Case A: Unarmed (pickaxe + shield, no sword/axe) on night surface soil stalls 4 retreat ticks
        # at 4.8m from a zombie -> tick 5 must initiate emergency burrow instead of yielding or attacking.
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-12, 60, -12, 12, 63, 12, "dirt")
        sim.fill(-12, 64, -12, 12, 68, 12, "air")
        sim.time_of_day = 15000
        sim.give("stone_pickaxe", 1)
        sim.give("shield", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NightBurrowStallBot", "w_nb")
            client = MinecraftAgentClient(srv.base_url, "NightBurrowStallBot", "pw")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                safety = HardSafetyBranch(gw, PendingTransactionJournal(db))
                bb = Blackboard()

                for idx in range(4):
                    bb.begin_tick()
                    bb.status = {
                        "pos": [0.5, 64.0, 0.5],
                        "dimension": "overworld",
                        "time_of_day": 15000,
                        "health": 20.0,
                        "food": 20,
                        "in_water": False,
                        "submerged": False,
                        "on_ground": True,
                        "blocking": False,
                    }
                    bb.inventory = {"offhand": {"name": "shield", "count": 1}, "slots": [{"name": "stone_pickaxe", "count": 1}]}
                    bb.inventory_counts = {"stone_pickaxe": 1, "shield": 1}
                    bb.entities = [{"id": 910, "name": "zombie", "pos": [5.3 + idx * 0.4, 64.0, 0.5], "distance": 4.8 + idx * 0.4}]
                    bb.recent_events = []
                    self.assertEqual(safety.tick(bb), Status.RUNNING)
                    self.assertEqual(bb.last_action_outcome, "safety_retreat:zombie")

                bb.begin_tick()
                bb.status = {
                    "pos": [0.5, 64.0, 0.5],
                    "dimension": "overworld",
                    "time_of_day": 15000,
                    "health": 20.0,
                    "food": 20,
                    "in_water": False,
                    "submerged": False,
                    "on_ground": True,
                    "blocking": False,
                }
                bb.entities = [{"id": 910, "name": "zombie", "pos": [6.9, 64.0, 0.5], "distance": 6.4}]
                bb.recent_events = []
                st5 = safety.tick(bb)
                self.assertEqual(st5, Status.RUNNING)
                self.assertEqual(bb.last_action_outcome, "safety_burrow_dig")
                self.assertEqual([w for w in sim.write_calls if w[0] == "attack"], [])
            finally:
                client.close()
                db.close()

        # Case B: Unarmed on night surface with close zombie (2.2m <= 2.5m) stalled 4 ticks ->
        # _step_emergency_burrow MUST be attempted BEFORE barehand _strike_with_best_weapon,
        # and _can_safe_burrow distance guard refuses point-blank burrow before falling back to knockback.
        sim2 = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim2.fill(-12, 60, -12, 12, 63, 12, "dirt")
        sim2.fill(-12, 64, -12, 12, 68, 12, "air")
        sim2.time_of_day = 15000
        sim2.add_entity(911, "zombie", (2.7, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim2) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NightOrderBot", "w_no")
            client = MinecraftAgentClient(srv.base_url, "NightOrderBot", "pw")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                safety = HardSafetyBranch(gw, PendingTransactionJournal(db))
                bb = Blackboard()

                with patch.object(client, "move_to", return_value={"ok": True, "result": {"status": "REACHED"}}):
                    for _ in range(4):
                        bb.begin_tick()
                        bb.status = {
                            "pos": [0.5, 64.0, 0.5],
                            "dimension": "overworld",
                            "time_of_day": 15000,
                            "health": 20.0,
                            "food": 20,
                            "in_water": False,
                            "submerged": False,
                            "on_ground": True,
                            "blocking": False,
                        }
                        bb.inventory = {"offhand": None, "slots": []}
                        bb.inventory_counts = {}
                        bb.entities = [{"id": 911, "name": "zombie", "pos": [2.7, 64.0, 0.5], "distance": 2.2}]
                        bb.recent_events = []
                        self.assertEqual(safety.tick(bb), Status.RUNNING)
                        self.assertEqual(bb.last_action_outcome, "safety_retreat:zombie")

                call_order = []
                orig_burrow = safety._step_emergency_burrow
                orig_strike = safety._strike_with_best_weapon

                def spy_burrow(*args, **kwargs):
                    call_order.append("burrow")
                    return orig_burrow(*args, **kwargs)

                def spy_strike(*args, **kwargs):
                    call_order.append("strike")
                    return orig_strike(*args, **kwargs)

                bb.begin_tick()
                bb.recent_events = []
                with patch.object(safety, "_step_emergency_burrow", side_effect=spy_burrow), patch.object(
                    safety, "_strike_with_best_weapon", side_effect=spy_strike
                ):
                    st_break = safety.tick(bb)
                self.assertEqual(st_break, Status.RUNNING)
                self.assertEqual(call_order, ["burrow", "strike"])
                self.assertEqual(bb.last_action_outcome, "safety_strike:zombie")
            finally:
                client.close()
                db.close()

    def test_unstuck_l4_exhausted_rotates_bearing_underground_even_with_pickaxe(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 30.0, 0.5))
        sim.fill(-3, 28, -3, 3, 34, 3, "stone")
        sim.fill(0, 30, 0, 0, 31, 0, "air")
        sim.give("stone_pickaxe", 1)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "BearingBot", "w_bearing")
            client = MinecraftAgentClient(srv.base_url, "BearingBot", "pw")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                unstuck = PhysicalUnstuckBranch(gw, PendingTransactionJournal(db))
                bb = Blackboard()
                bb.begin_tick()
                bb.status = {"pos": [0.5, 30.0, 0.5], "dimension": "overworld", "health": 20.0, "food": 20}
                bb.inventory_counts = {"stone_pickaxe": 1}
                unstuck._l4_consecutive_fails = 1
                unstuck._l4_last_pos = (0.5, 30.0, 0.5)
                start_idx = unstuck._l4_bearing_idx

                with patch.object(
                    unstuck.navigator,
                    "step_toward",
                    return_value=type("NavOut", (), {"action_taken": "none", "status": "BLOCKED"})(),
                ):
                    unstuck._run_l4_sector_relocate(bb)

                self.assertNotEqual(unstuck._l4_bearing_idx, start_idx)
                self.assertFalse(bool(bb.get("underground_unstuck_escape_needed")))
                self.assertEqual(bb.last_failure_reason, "unstuck_l4_exhausted")
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
