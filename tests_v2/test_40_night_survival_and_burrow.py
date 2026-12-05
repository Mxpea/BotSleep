"""Tests for P0-1 night surface survival: verified retreat, early night shelter, relaxed burrow, and 6-neighbor support precheck."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime, Blackboard, Status
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB


class TestNightSurvivalAndBurrow(unittest.TestCase):
    def test_retreat_probes_shorter_lateral_90_and_135_before_returning_none(self) -> None:
        # Case A: +X (0 deg), +/-45 deg, and 4.5m lateral are all drops/water; dry stone exists 2.0m at +90 deg (+Z).
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.set_block(0, 63, 0, "stone")
        sim.fill(0, 63, 1, 0, 63, 3, "stone")
        sim.add_entity(101, "zombie", (-2.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "Lat90Bot", "w1")
            client = MinecraftAgentClient(srv.base_url, "Lat90Bot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_retreat:zombie")
                self.assertEqual(sim.pos[0], 0.5)
                self.assertGreaterEqual(sim.pos[2], 2.5)
            finally:
                client.close()
                db.close()

        # Case B: 0, +/-45, +/-90 all blocked by drops; dry stone exists at -135 deg (-X, -Z) at ~2.5m.
        sim_135 = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_135.set_block(0, 63, 0, "stone")
        sim_135.fill(-2, 63, -2, -1, 63, -1, "stone")
        sim_135.set_block(0, 63, -1, "stone")
        sim_135.add_entity(102, "zombie", (-3.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_135) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "Lat135Bot", "w1")
            client = MinecraftAgentClient(srv.base_url, "Lat135Bot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_retreat:zombie")
                self.assertLess(sim_135.pos[0], 0.0)
                self.assertLess(sim_135.pos[2], 0.0)
            finally:
                client.close()
                db.close()

        # Case C: Completely surrounded by drops -> _select_terrain_retreat_target returns None and NO blind move_to is sent.
        sim_none = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_none.set_block(0, 63, 0, "stone")
        sim_none.set_block(-4, 63, 0, "stone")
        sim_none.add_entity(103, "creeper", (-3.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_none) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NoRetreatBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "NoRetreatBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.observe.update(rt.bb)
                creeper = rt.hard_safety._find_actionable_threat(rt.bb)
                self.assertIsNotNone(creeper)
                self.assertIsNone(rt.hard_safety._select_terrain_retreat_target(rt.bb, creeper, 4.0))
                rt.tick_once()
                self.assertEqual([w for w in sim_none.write_calls if w[0] == "move_to"], [])
                self.assertEqual(rt.bb.last_action_outcome, "safety_retreat_blocked:creeper")
            finally:
                client.close()
                db.close()

    def test_early_night_unarmed_unshielded_surface_burrow_and_death_spiral(self) -> None:
        # Case A: Unarmed/unshielded on surface at night, hp=15.5 <= 16.0, zombie at 15.5m (<= 18m) -> burrows early!
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-12, 60, -12, 12, 63, 12, "dirt")
        sim.fill(-12, 63, -12, 12, 63, 12, "grass_block")
        sim.time_of_day = 15000
        sim.health = 15.5
        sim.add_entity(201, "zombie", (16.0, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "EarlyHp16Bot", "w1")
            client = MinecraftAgentClient(srv.base_url, "EarlyHp16Bot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                for _ in range(5):
                    rt.tick_once()
                    if rt.bb.get("in_sealed_burrow"):
                        break
                self.assertTrue(rt.bb.get("in_sealed_burrow"))
            finally:
                client.close()
                db.close()

        # Case B: Full HP (20.0), unarmed/unshielded, zombie at 10.0m (within 4.5..14m) -> burrows early!
        sim_mid = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_mid.fill(-12, 60, -12, 12, 63, 12, "dirt")
        sim_mid.fill(-12, 63, -12, 12, 63, 12, "grass_block")
        sim_mid.time_of_day = 15000
        sim_mid.health = 20.0
        sim_mid.add_entity(202, "zombie", (10.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_mid) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "EarlyMidBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "EarlyMidBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                for _ in range(5):
                    rt.tick_once()
                    if rt.bb.get("in_sealed_burrow"):
                        break
                self.assertTrue(rt.bb.get("in_sealed_burrow"))
            finally:
                client.close()
                db.close()

        # Case C: Full HP (20.0), zombie at 20.0m (outside 18.0m early shelter range) -> does NOT burrow prematurely.
        sim_far = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_far.fill(-12, 60, -12, 12, 63, 12, "dirt")
        sim_far.time_of_day = 15000
        sim_far.health = 20.0
        sim_far.add_entity(203, "zombie", (20.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_far) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "FarMobBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "FarMobBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.tick_once()
                self.assertFalse(rt.bb.get("in_sealed_burrow"))
                self.assertEqual(sim_far.write_calls, [])
            finally:
                client.close()
                db.close()

        # Case D: Armed (has stone_sword) BUT >=2 recent deaths within 120s nearby -> burrows early!
        sim_death = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_death.fill(-12, 60, -12, 12, 63, 12, "dirt")
        sim_death.time_of_day = 15000
        sim_death.health = 15.5
        sim_death.give("stone_sword", 1)
        sim_death.add_entity(204, "zombie", (11.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_death) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeathSpiralBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeathSpiralBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.bb.death_positions.extend([("overworld", [2.0, 64.0, 1.0]), ("overworld", [-1.0, 64.0, 2.0])])
                for _ in range(5):
                    rt.tick_once()
                    if rt.bb.get("in_sealed_burrow"):
                        break
                self.assertTrue(rt.bb.get("in_sealed_burrow"))
            finally:
                client.close()
                db.close()

    def test_no_scaffold_burrow_allows_fast_dig_soils_and_4_5m_non_creeper(self) -> None:
        for soil in ("podzol", "coarse_dirt", "rooted_dirt", "mud"):
            with self.subTest(soil=soil), tempfile.TemporaryDirectory() as td:
                sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
                sim.fill(-12, 60, -12, 12, 63, 12, soil)
                sim.time_of_day = 16000
                sim.health = 14.0
                # Non-creeper at 4.6m (>= 4.5m relaxed threshold)
                sim.add_entity(301, "zombie", (5.1, 64.0, 0.5), kind="hostile")
                with VirtualMcHttpServer(sim) as srv:
                    db = UnifiedWorldDB.for_scope(td, srv.base_url, "SoilTypeBot", "w1")
                    client = MinecraftAgentClient(srv.base_url, "SoilTypeBot", "pass")
                    try:
                        client.login()
                        rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                        for _ in range(5):
                            rt.tick_once()
                            if rt.bb.get("in_sealed_burrow"):
                                break
                        self.assertTrue(rt.bb.get("in_sealed_burrow"))
                        self.assertEqual(sim.block_name(0, 63, 0), soil)
                    finally:
                        client.close()
                        db.close()

        # Creeper at 5.5m (< 6.0m) and zombie at 4.2m (< 4.5m) must still be refused by _can_safe_burrow
        sim_dist = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_dist.fill(-10, 60, -10, 10, 63, 10, "dirt")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_dist) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DistGuardBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DistGuardBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.observe.update(rt.bb)
                rt.hard_safety._last_all_near = [(5.5, {"id": 1, "name": "creeper", "pos": [6.0, 64.0, 0.5]})]
                self.assertFalse(rt.hard_safety._can_safe_burrow(rt.bb))
                rt.hard_safety._last_all_near = [(4.2, {"id": 2, "name": "zombie", "pos": [4.7, 64.0, 0.5]})]
                self.assertFalse(rt.hard_safety._can_safe_burrow(rt.bb))
                rt.hard_safety._last_all_near = [(4.6, {"id": 3, "name": "zombie", "pos": [5.1, 64.0, 0.5]})]
                self.assertTrue(rt.hard_safety._can_safe_burrow(rt.bb))
            finally:
                client.close()
                db.close()

    def test_slope_lacking_side_walls_steps_to_adjacent_3x3_enclosed_column_first(self) -> None:
        # Bot at (0.5, 65.0, 0.5) on a 1-block slope: east cell (1, 64, 0) is air (open side wall).
        # Stepping 1 block west to (-1, 65, 0) puts the bot over a fully enclosed dirt column!
        sim = VirtualMcApiServer(spawn_pos=(0.5, 65.0, 0.5))
        sim.fill(-6, 60, -6, 6, 63, 6, "dirt")
        sim.fill(-6, 64, -6, 0, 64, 6, "dirt")
        sim.fill(-6, 64, -6, 0, 64, 6, "grass_block")
        sim.time_of_day = 16000
        sim.health = 15.0
        sim.add_entity(401, "zombie", (0.5, 65.0, 10.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "SlopeBurrowBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "SlopeBurrowBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "safety_burrow_step")
                self.assertNotEqual((int(sim.pos[0] // 1), int(sim.pos[2] // 1)), (0, 0))
                for _ in range(6):
                    rt.tick_once()
                    if rt.bb.get("in_sealed_burrow"):
                        break
                self.assertTrue(rt.bb.get("in_sealed_burrow"))
            finally:
                client.close()
                db.close()

    def test_support_precheck_deepens_shallow_burrow_and_skips_floating_arrow_cover(self) -> None:
        # Case A: Flat terrain (cap_cell=(0, 64, 0) has all 6 neighbors air) -> zero place calls to (0,64,0),
        # immediately sets _burrow_deep=True, digs 3rd block (0, 61, 0), and caps at (0, 63, 0).
        sim = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim.fill(-10, 60, -10, 10, 63, 10, "stone")
        sim.time_of_day = 16000
        sim.health = 8.0
        sim.give("cobblestone", 4)
        sim.add_entity(501, "skeleton", (7.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepPrecheckBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeepPrecheckBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                for _ in range(5):
                    rt.tick_once()
                    if rt.bb.get("in_sealed_burrow"):
                        break
                self.assertTrue(rt.bb.get("in_sealed_burrow"))
                self.assertEqual(sim.pos[1], 61.0)
                self.assertEqual(sim.block_name(0, 63, 0), "cobblestone")
                place_calls = [pl for ep, pl in sim.write_calls if ep == "place"]
                self.assertEqual(len(place_calls), 1)
                self.assertEqual(place_calls[0]["y"], 63)
            finally:
                client.close()
                db.close()

        # Case B: Adjacent solid wall at (1, 64, 0) provides support for shallow cap_cell=(0, 64, 0) -> stays at y=62!
        sim_wall = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_wall.fill(-10, 60, -10, 10, 63, 10, "stone")
        sim_wall.set_block(1, 64, 0, "stone")
        sim_wall.time_of_day = 16000
        sim_wall.health = 8.0
        sim_wall.give("cobblestone", 4)
        sim_wall.add_entity(502, "skeleton", (-7.5, 64.0, 0.5), kind="hostile")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_wall) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ShallowCapBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ShallowCapBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                for _ in range(4):
                    rt.tick_once()
                    if rt.bb.get("in_sealed_burrow"):
                        break
                self.assertTrue(rt.bb.get("in_sealed_burrow"))
                self.assertEqual(sim_wall.pos[1], 62.0)
                self.assertEqual(sim_wall.block_name(0, 64, 0), "cobblestone")
            finally:
                client.close()
                db.close()

        # Case C: _build_arrow_cover skips place write when _has_known_no_support returns True
        sim_cov = VirtualMcApiServer(spawn_pos=(0.5, 64.0, 0.5))
        sim_cov.fill(-2, 63, -2, 10, 63, 2, "stone")
        sim_cov.give("cobblestone", 4)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_cov) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ArrowNoSupBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ArrowNoSupBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.observe.update(rt.bb)
                shooter = {"id": 503, "name": "skeleton", "pos": [8.5, 64.0, 0.5]}
                with patch.object(rt.hard_safety, "_has_known_no_support", return_value=True):
                    res = rt.hard_safety._build_arrow_cover(rt.bb, shooter)
                self.assertIsNone(res)
                self.assertEqual([w for w in sim_cov.write_calls if w[0] == "place"], [])
            finally:
                client.close()
                db.close()

    def test_thick_canopy_steps_down_onto_leaf_or_log_layer_safely(self) -> None:
        # Standing on oak_leaves at y=102 with another oak_leaves directly underneath at y=101
        # and >6m air gap below -> must dig (0, 102, 0) to step down 1 block instead of looping laterally.
        sim = VirtualMcApiServer(spawn_pos=(0.5, 103.0, 0.5))
        sim.fill(-4, 90, -4, 4, 90, 4, "stone")
        sim.set_block(0, 102, 0, "oak_leaves")
        sim.set_block(0, 101, 0, "oak_leaves")
        sim.set_block(4, 102, 0, "oak_log")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ThickCanopyBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ThickCanopyBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                rt.tick_once()
                self.assertEqual(rt.bb.last_action_outcome, "recovery_canopy_descend")
                self.assertEqual(sim.block_name(0, 102, 0), "air")
                self.assertEqual(sim.pos[1], 102.0)
            finally:
                client.close()
                db.close()

    def test_stuck_canopy_bounds_retries_and_sets_cooldown_returning_none(self) -> None:
        # Perched on tall oak_leaves at y=102 (>6m above stone), surrounded by leaves with an unreachable trunk
        # (move_to leaves position unchanged) -> must clear/retry boundedly, hit canopy_escape_cooldown, and yield None!
        sim = VirtualMcApiServer(spawn_pos=(0.5, 103.0, 0.5))
        sim.fill(-6, 90, -6, 6, 90, 6, "stone")
        sim.fill(-2, 102, -2, 2, 102, 2, "oak_leaves")
        sim.set_block(1, 103, 0, "oak_leaves")
        sim.set_block(1, 104, 0, "oak_leaves")
        sim.fill(5, 91, 0, 5, 102, 0, "oak_log")

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "StuckCanopyBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "StuckCanopyBot", "pass")
            try:
                client.login()
                rt = BTRuntime(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db), enable_auto_sleep=False)
                with patch.object(client, "move_to", return_value={"arrived": True, "pos": [0.5, 103.0, 0.5]}):
                    for _ in range(25):
                        rt.tick_once()
                        if rt.unstuck._canopy_cooldown_until > 0.0:
                            break
                self.assertGreater(rt.unstuck._canopy_cooldown_until, 0.0)
                self.assertTrue(any(e.op == "canopy_escape_cooldown" for e in rt.bb.activity))
                self.assertIsNone(rt.unstuck.try_canopy_lateral_to_trunk(rt.bb))
                rt.bb.begin_tick()
                self.assertEqual(rt.local_recovery.update(rt.bb), Status.FAILURE)
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
