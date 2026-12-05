"""Part A regression tests: hysteresis + shield, hostile repulsion, Bounding-Sphere 4-level unstuck, failure state mutation."""

from __future__ import annotations

import math
import tempfile
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Blackboard, Status
from v2.gateway import MultiHopNavigator, Pathfinder3D, VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.primitives import CombatPrimitive, ContainerPrimitive, DigCollectPrimitive, PlaceBuildPrimitive, PrimitiveContext


class TestAntiDeadlockAndHysteresis(unittest.TestCase):
    def test_target_below_nearby_column_keeps_height_in_server_navigation_goal(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 76, 0.5))
        sim.fill(-3, 75, -3, 8, 75, 3, "stone")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepGoal", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeepGoal", "pass")
            try:
                client.login()
                nav = MultiHopNavigator(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                nav.step_toward((3.5, 21, 0.5), client.get_status()["result"])
                move = [body for ep, body in sim.write_calls if ep == "move_to"][-1]
                self.assertEqual(move.get("y"), 21)
            finally:
                client.close()
                db.close()

    def test_hurt_during_slow_terrain_reads_yields_to_safety_before_moving(self) -> None:
        from unittest.mock import patch

        sim = VirtualMcApiServer(spawn_pos=(0.5, 64, 0.5))
        sim.fill(-5, 63, -5, 12, 63, 5, "stone")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "HurtDuringSurvey", "w1")
            client = MinecraftAgentClient(srv.base_url, "HurtDuringSurvey", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                nav = MultiHopNavigator(gw, PendingTransactionJournal(db))
                status = client.get_status()["result"]
                batches = []
                prefetch = gw.prefetch_blocks

                def hurt_while_reading(dim, cells, **kwargs):
                    batches.append(len(cells))
                    sim.health = 8.0
                    return prefetch(dim, cells, **kwargs)

                with patch.object(gw, "prefetch_blocks", side_effect=hurt_while_reading), \
                     patch.object(nav, "ROUTE_HEALTH_RECHECK_SECONDS", 0.0, create=True):
                    out = nav.step_toward((7.5, 64, 0.5), status, prefer_3d=True, inventory_counts={"stone_pickaxe": 1})
                self.assertEqual(out.reason, "hurt_during_route_probe")
                self.assertEqual(out.action_taken, "none")
                self.assertTrue(batches and max(batches) <= 24)
                self.assertFalse(sim.write_calls)
                self.assertFalse(gw.unreachable.is_blocked("overworld", (7, 64, 0), "navigate"))

                dry_status = client.get_status()["result"]
                def flood_while_reading(dim, cells, **kwargs):
                    sim.set_block(0, 65, 0, "water")
                    return prefetch(dim, cells, **kwargs)

                with (patch.object(gw, "prefetch_blocks", side_effect=flood_while_reading),
                      patch.object(nav, "ROUTE_HEALTH_RECHECK_SECONDS", 0.0)):
                    out = nav.step_toward((7.5, 64, 0.5), dry_status, prefer_3d=True)
                self.assertEqual((out.reason, out.action_taken), ("submerged_during_route_probe", "none"))
                self.assertFalse(sim.write_calls)
                sim.set_block(0, 65, 0, "air")

                wounded_status = client.get_status()["result"]
                def respawn_while_reading(dim, cells, **kwargs):
                    sim.health = 15.0
                    sim.pos = [20.5, 67, 0.5]
                    return prefetch(dim, cells, **kwargs)

                with (patch.object(gw, "prefetch_blocks", side_effect=respawn_while_reading),
                      patch.object(nav, "ROUTE_HEALTH_RECHECK_SECONDS", 0.0)):
                    out = nav.step_toward((7.5, 64, 0.5), wounded_status, prefer_3d=True, inventory_counts={"stone_pickaxe": 1})
                self.assertEqual(out.reason, "displaced_during_route_probe")
                self.assertFalse(sim.write_calls)
            finally:
                client.close()
                db.close()

    def test_dry_route_keeps_a_liquid_backed_wall_intact(self) -> None:
        for backing in ("stone", "water", "lava"):
            with self.subTest(backing=backing):
                sim = VirtualMcApiServer(spawn_pos=(0.5, 6, 0.5))
                sim.fill(-3, 3, -3, 7, 10, 3, "bedrock")
                sim.fill(0, 6, 0, 4, 7, 0, "air")
                sim.set_block(1, 7, 0, "stone")
                sim.set_block(1, 7, 1, backing)
                with VirtualMcHttpServer(sim) as srv:
                    client = MinecraftAgentClient(srv.base_url, "WetWall", "pass")
                    try:
                        client.login()
                        route = Pathfinder3D(VirtualWorldGateway(client)).plan(
                            "overworld", (0, 6, 0), (4, 6, 0), tolerance=0.5,
                        )
                        if backing == "stone":
                            self.assertEqual((route[0].action, route[0].target), ("dig", (1, 7, 0)))
                        else:
                            self.assertIsNone(route)
                    finally:
                        client.close()

    def test_lower_drop_behind_mine_floor_uses_adjacent_dry_landing(self) -> None:
        start, goal = (0, 13, 0), (2, 10, 0)
        for leak in (False, True):
            with self.subTest(leak=leak):
                sim = VirtualMcApiServer(spawn_pos=(0.5, 13, 0.5))
                sim.fill(-4, 8, -4, 5, 16, 4, "bedrock")
                sim.fill(0, 13, 0, 2, 14, 0, "air")
                sim.fill(1, 10, 0, 2, 11, 0, "air")
                sim.set_block(1, 12, 0, "stone")
                if leak:
                    sim.set_block(1, 12, 1, "lava")
                with VirtualMcHttpServer(sim) as srv:
                    client = MinecraftAgentClient(srv.base_url, "ShelfMiner", "pass")
                    try:
                        client.login()
                        pf = Pathfinder3D(VirtualWorldGateway(client))
                        self.assertIsNone(pf.plan("overworld", start, goal, tolerance=0.5))
                        route = pf.plan("overworld", start, goal, tolerance=0.5, allow_floor_opening=True)
                        if leak:
                            self.assertIsNone(route)
                        else:
                            self.assertIsNotNone(route)
                            self.assertEqual(route[0].action, "dig")
                            self.assertEqual(route[0].target, (1, 12, 0))
                            self.assertEqual(route[0].stand_after, (1, 10, 0))
                    finally:
                        client.close()

    def test_requested_drop_under_an_andesite_ceiling_has_a_pickaxe_route(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 10, 0.5))
        sim.fill(-3, 7, -2, 5, 13, 2, "bedrock")
        sim.fill(0, 10, 0, 1, 11, 0, "air")
        sim.set_block(2, 8, 0, "cobblestone")
        sim.set_block(2, 9, 0, "air")
        sim.fill(2, 10, 0, 2, 11, 0, "andesite")
        with VirtualMcHttpServer(sim) as srv:
            client = MinecraftAgentClient(srv.base_url, "AndesiteMiner", "pass")
            try:
                client.login()
                pf = Pathfinder3D(VirtualWorldGateway(client))
                route = pf.plan("overworld", (0, 10, 0), (2, 9, 0), tolerance=0.5, allow_floor_opening=True)
                self.assertIsNotNone(route)
                digs = [s for s in route if s.action == "dig"]
                self.assertEqual(digs[0].stand_after, (2, 9, 0))
                self.assertIn(digs[0].target, {(2, 10, 0), (2, 11, 0)})
                bare = pf.plan("overworld", (0, 10, 0), (2, 9, 0), tolerance=0.5, allow_floor_opening=True,
                               avoid_block_breaking=lambda c: sim.block_name(*c) == "andesite")
                self.assertIsNone(bare)
            finally:
                client.close()

    def test_hysteresis_enter_exit_radii_and_shield_raise_lower(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-20, 63, -20, 20, 63, 20, "stone")
        sim.give("shield", 1)
        # Skeleton starts at 10m (outside enter_radius=8m, inside exit_radius=12m) -> must NOT enter yet
        sim.add_entity(101, "skeleton", (10.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "HystBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "HystBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False, threat_radius=8.0)
                rt.hard_safety.threat_dwell_seconds = 0.0  # test pure radius hysteresis deterministically

                # Distance 10m > enter_radius(8m) -> HardSafetyBranch stays inactive, still publishes repulsion coord!
                rt.tick_once()
                self.assertNotEqual(rt.bb.active_branch, "HardSafetyBranch")
                self.assertEqual(len(rt.bb.get("active_threat_positions") or []), 1)

                # Skeleton closes to 6m (<= enter_radius=8m) -> enters evasion and raises shield!
                sim.entities[0]["pos"] = [6.5, 64.0, 0.5]
                rt.tick_once()
                self.assertEqual(rt.bb.active_branch, "HardSafetyBranch")
                self.assertEqual(rt.bb.last_action_outcome, "safety_shield_raise:skeleton")
                self.assertTrue(sim.blocking)
                self.assertTrue(rt.bb.get("threat_hysteresis_active"))

                # Skeleton backs off to 10m (between enter=8m and exit=12m) -> MUST stay in hysteresis evasion!
                sim.entities[0]["pos"] = [sim.pos[0] + 10.0, 64.0, sim.pos[2]]
                rt.tick_once()
                self.assertEqual(rt.bb.active_branch, "HardSafetyBranch")
                self.assertTrue(rt.bb.last_action_outcome.startswith("safety_retreat"))

                # Skeleton moves past exit_radius (18m) -> exits hysteresis and lowers shield!
                sim.entities[0]["pos"] = [sim.pos[0] + 18.0, 64.0, sim.pos[2]]
                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_shield_lower")
                self.assertFalse(sim.blocking)
                self.assertFalse(rt.bb.get("threat_hysteresis_active"))
            finally:
                client.close()
                db.close()

    def test_pathfinder_and_navigator_deflect_around_active_hostile(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -12, 16, 63, 12, "stone")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "RepulseBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "RepulseBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                pf = Pathfinder3D(gw)
                nav = MultiHopNavigator(gw, journal, pathfinder=pf)

                # Threat sitting directly on the straight line (5, 64, 0) between (0,64,0) and (10,64,0)
                threat = [(5.5, 64.0, 0.5)]
                steps = pf.plan("overworld", (0, 64, 0), (10, 64, 0), tolerance=1.0, threat_positions=threat)
                self.assertIsNotNone(steps)
                # At least one step must bow laterally away from z=0 to reduce threat proximity cost!
                max_abs_z = max(abs(s.stand_after[2]) for s in (steps or []))
                self.assertGreaterEqual(max_abs_z, 2)

                # Direct navigator waypoint must also deflect laterally when straight path crosses threat!
                wx, wz, deflected = nav._deflect_waypoint_from_threats((0.5, 64.0, 0.5), 14.5, 0.5, threat)
                self.assertTrue(deflected)
                self.assertGreaterEqual(abs(wz - 0.5), 8.0)
            finally:
                client.close()
                db.close()

    def test_bounding_sphere_catches_ab_oscillation_and_escalates_l1_to_l4(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-50, 63, -50, 50, 63, 50, "stone")
        # Place a soft leaf block next to player for L2 to clear
        sim.set_block(0, 65, 1, "oak_leaves")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "UnstuckBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "UnstuckBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                # Tune window small for fast deterministic test
                rt.watchdog.sphere_window = 6
                rt.watchdog.escalation_ticks = 2

                class _OscillatingGoal:
                    name = "ab_oscillate"
                    def __init__(self) -> None:
                        self.toggle = False
                    def tick(self, bb: Blackboard) -> str:
                        self.toggle = not self.toggle
                        # Ping-pong between two adjacent spots (0.5 and 1.2) -> never repeats exact sig 6x in a row,
                        # yet stays strictly inside bounding sphere radius < 1.6m!
                        sim.pos[0] = 1.2 if self.toggle else 0.5
                        bb.last_action_outcome = "ping" if self.toggle else "pong"
                        return "RUNNING"
                    def stop(self, bb: Blackboard) -> None:
                        pass

                rt.mount_goal(_OscillatingGoal())
                seen_outcomes = []
                for _ in range(24):
                    rt.tick_once()
                    seen_outcomes.append(rt.bb.last_action_outcome)
                    # Keep sim.pos pinned near origin until L4 triggers so we observe full L1 -> L2 -> L4 ladder
                    if rt.bb.last_action_outcome.startswith("unstuck_l1"):
                        sim.pos[0] = 0.5
                        sim.pos[2] = 0.5
                    if rt.bb.last_action_outcome.startswith("unstuck_l4"):
                        break

                self.assertTrue(any(o == "unstuck_l1_control_pulse" for o in seen_outcomes), seen_outcomes)
                self.assertTrue(any(o == "unstuck_l2_soft_clear" for o in seen_outcomes), seen_outcomes)
                self.assertEqual(sim.block_name(0, 65, 1), "air")  # L2 actually dug the soft leaf!
                self.assertTrue(any(o.startswith("unstuck_l4_relocate") for o in seen_outcomes), seen_outcomes)
                # L4 must have recorded excluded sector on Blackboard!
                self.assertTrue(bool(rt.bb.get("excluded_sectors")))
            finally:
                client.close()
                db.close()

    def test_l3_tall_canopy_lateral_to_trunk_descent_without_lethal_drop(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 80.0, 0.5))
        sim.fill(-6, 63, -6, 6, 63, 6, "grass_block")
        # Canopy leaf platform at y=79 from x=0..2 with a tree trunk column at x=2, y=64..79!
        sim.set_block(0, 79, 0, "jungle_leaves")
        sim.set_block(1, 79, 0, "jungle_leaves")
        for y in range(64, 80):
            sim.set_block(2, y, 0, "jungle_log")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CanopyL3Bot", "w1")
            client = MinecraftAgentClient(srv.base_url, "CanopyL3Bot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)

                # Tick 1: perched on tall leaf (16m above ground) -> must NOT dig (0,79,0); must step laterally toward trunk!
                rt.tick_once()
                self.assertEqual(sim.block_name(0, 79, 0), "jungle_leaves")
                self.assertEqual(rt.bb.last_action_outcome, "unstuck_l3_canopy_lateral_to_trunk")
                self.assertGreater(sim.pos[0], 0.9)
            finally:
                client.close()
                db.close()

    def test_primitive_failures_mutate_blackboard_and_unreachable_costs(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-4, 63, -4, 4, 63, 4, "stone")
        sim.set_block(2, 64, 0, "stone")  # Occupied cell
        sim.give("cobblestone", 4)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "FailMutBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "FailMutBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                place = PlaceBuildPrimitive(ctx)
                bb = Blackboard()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = {"cobblestone": 4}

                # Place into occupied cell -> fails and mutates BB + unreachable + invalidates stale cache!
                gw.put_voxel("overworld", (2, 64, 0), "air", source="EXACT")
                out = place.place_at(bb, "cobblestone", (2, 64, 0))
                self.assertEqual(out.status, "FAILED_LOCAL")
                self.assertIn("place:", bb.last_failure_reason)
                self.assertTrue(bool(bb.get("recent_primitive_failures")))
                self.assertTrue(gw.peek_block("overworld", (2, 64, 0)).must_reverify)
            finally:
                client.close()
                db.close()

    def test_night_sleep_scan_is_typed_and_throttled_not_untyped_spam(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-6, 63, -6, 6, 63, 6, "stone")
        sim.time_of_day = 15000  # night, NO beds nearby

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NightBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "NightBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=True)

                for _ in range(6):
                    rt.tick_once()

                find_calls = [args for ep, args in sim.read_calls if ep == "find_blocks"]
                # Must have scanned AT MOST ONCE across 6 night ticks, and ALWAYS with explicit typed bed list!
                self.assertEqual(len(find_calls), 1)
                self.assertTrue(bool(find_calls[0].get("types")))
                self.assertIn("white_bed", find_calls[0]["types"])
            finally:
                client.close()
                db.close()

    def test_wounded_player_leaves_a_four_block_canopy_drop_by_a_lower_ledge(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 76, 0.5))
        sim.fill(-3, 71, -3, 3, 71, 3, "stone")
        sim.set_block(0, 75, 0, "birch_leaves")
        sim.set_block(1, 72, 0, "stone")
        sim.health = 14
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "CanopyLedge", "w1")
            client = MinecraftAgentClient(srv.base_url, "CanopyLedge", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.tick_once()
                self.assertEqual(sim.block_name(0, 75, 0), "birch_leaves")
                self.assertEqual(rt.bb.last_action_outcome, "unstuck_l3_canopy_lateral_to_trunk")
                self.assertLessEqual(rt.bb.writes_this_tick, 1)
                self.assertEqual(rt.bb.status["health"], 14)
                # Two unsuccessful moves to the same ledge switch to a short control pulse.
                sim.pos = [.5, 76, .5]
                rt.unstuck._canopy_stall_count = 1
                rt.tick_once()
                controls = [body for ep, body in sim.write_calls if ep == "control"]
                self.assertAlmostEqual(controls[-1]["yaw"], -math.pi / 2)
                self.assertTrue(controls[-1]["forward"])
                self.assertEqual(controls[-1]["ms"], 180)
            finally:
                client.close()
                db.close()


    def test_tall_canopy_leaf_roof_moves_to_trunk_not_corner_and_steps_down(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 72.0, 0.5))
        sim.fill(-4, 63, -4, 8, 63, 4, "stone")
        # 8-block trunk at (5, 64..71, 0) and 7x5 leaf roof at y=71
        sim.fill(5, 64, 0, 5, 71, 0, "oak_log")
        sim.fill(0, 71, -2, 6, 71, 2, "oak_leaves")
        sim.set_block(5, 71, 0, "oak_log")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "Canopy7mBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "Canopy7mBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)

                # Tick 1 must step east toward trunk x=5, NEVER retreat to leaf corner (-2/-2)
                rt.tick_once()
                self.assertGreater(sim.pos[0], 0.5)
                self.assertEqual(rt.bb.last_action_outcome, "unstuck_l3_canopy_lateral_to_trunk")

                for _ in range(30):
                    rt.tick_once()
                    if sim.pos[1] <= 66.0:
                        break
                self.assertLessEqual(sim.pos[1], 66.0)
                self.assertGreater(sim.health, 14.0)
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
