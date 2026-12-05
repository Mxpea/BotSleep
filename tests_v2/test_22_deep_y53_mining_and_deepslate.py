"""Tests for deep Y=-53 mining readiness, Y=-54 lava safety, opportunistic deep ores, and cobbled_deepslate portal casting."""

from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import BTRuntime
from v2.bt.blackboard import Blackboard
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB
from v2.primitives import PrimitiveContext
from v2.tasks import AcquireItemTask, EnterNetherTask, MineResourceTask, TaskCatalogue
from v2.tasks.mining import deep_mining_ready


class TestDeepY53MiningAndDeepslate(unittest.TestCase):
    def test_diamond_descent_turns_to_a_surveyed_vein_above_the_default_mining_level(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 6, 0.5))
        sim.fill(-18, -14, -6, 15, 10, 9, "stone")
        sim.fill(0, 6, 0, 0, 7, 0, "air")
        sim.set_block(-12, -2, 3, "deepslate_diamond_ore")
        sim.set_block(-13, -2, 3, "air")
        for item, count in {"iron_pickaxe": 1, "stone_pickaxe": 1, "crafting_table": 1,
                            "birch_log": 5, "torch": 6, "coal": 4}.items():
            sim.give(item, count)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DescentDiamond", "w1")
            client = MinecraftAgentClient(srv.base_url, "DescentDiamond", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), journal)
                rt = BTRuntime(ctx.gateway, journal, enable_auto_sleep=False)
                rt.mount_goal(MineResourceTask(ctx, TaskCatalogue(), "diamond", 1))
                for _ in range(85):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if sim.inventory_counts.get("diamond"):
                        break
                self.assertEqual(sim.inventory_counts.get("diamond"), 1)
                self.assertGreaterEqual(sim.pos[1], -3)
                self.assertEqual(sim.block_name(0, 5, 0), "stone")
            finally:
                client.close()
                db.close()

    def test_dry_iron_ledge_only_seals_an_isolated_water_face(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 21, 0.5))
        sim.fill(-3, 18, -3, 4, 25, 4, "stone")
        sim.fill(0, 21, 0, 1, 22, 0, "air")
        sim.set_block(2, 21, 0, "iron_ore")
        sim.set_block(2, 21, 1, "water")
        sim.give("cobblestone", 8)
        sim.give("stone_pickaxe", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "WetIron", "w1")
            client = MinecraftAgentClient(srv.base_url, "WetIron", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.tick_once()
                bb = rt.bb
                bb.status.update(on_ground=True, in_water=False)
                task = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "raw_iron", 1)
                ore = ["iron_ore"]
                for neighbor in ("water", "lava"):
                    sim.set_block(2, 22, 0, neighbor)
                    gw.invalidate_unknown_radius(bb.dimension, (2, 22, 0), 1)
                    self.assertIsNone(task._seal_ore_water_face(bb, ore))
                sim.set_block(2, 22, 0, "stone")
                gw.invalidate_unknown_radius(bb.dimension, (2, 22, 0), 1)
                self.assertEqual(task._seal_ore_water_face(bb, ore), "RUNNING")
                self.assertEqual(bb.writes_this_tick, 1)
                self.assertEqual(sim.block_name(2, 21, 1), "cobblestone")
                self.assertEqual(sim.block_name(2, 21, 0), "iron_ore")
                self.assertTrue(task._is_safe_to_dig(bb, (2, 21, 0)))
            finally:
                client.close()
                db.close()

    def test_deep_descent_can_budget_a_bench_from_wood_but_not_from_sticks(self) -> None:
        for logs, needs_spare in ((5, False), (4, True)):
            with self.subTest(logs=logs), tempfile.TemporaryDirectory() as td:
                sim = VirtualMcApiServer(spawn_pos=(0.5, 5.0, 0.5))
                sim.fill(-3, -3, -3, 7, 8, 5, "stone")
                sim.fill(0, 5, 0, 0, 6, 0, "air")
                for item, count in (("iron_pickaxe", 1), ("stone_pickaxe", 2), ("birch_log", logs),
                                    ("stick", 40), ("coal", 4), ("cobblestone", 32)):
                    sim.give(item, count)
                with VirtualMcHttpServer(sim) as srv:
                    db = UnifiedWorldDB.for_scope(td, srv.base_url, "BenchStock", "w1")
                    client = MinecraftAgentClient(srv.base_url, "BenchStock", "pass")
                    try:
                        client.login()
                        journal = PendingTransactionJournal(db)
                        gw = VirtualWorldGateway(client, db=db)
                        rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                        task = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "diamond", 3)
                        rt.mount_goal(task)
                        with patch("v2.tasks.mining._pickaxe_effective_durability", return_value=218):
                            rt.tick_once()
                        self.assertEqual(getattr(task._active_child, "name", "") == "acquire:iron_pickaxex2", needs_spare)
                        if not needs_spare:
                            self.assertEqual(sim.write_calls[-1][0], "dig")
                    finally:
                        client.close()
                        db.close()

    def test_worn_iron_pick_reaches_surveyed_diamonds_before_making_a_spare(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 0, 0.5))
        sim.fill(-4, -5, -5, 12, 5, 5, "deepslate")
        sim.fill(0, 0, 0, 0, 1, 0, "air")
        sim.set_block(6, 0, 0, "deepslate_diamond_ore")
        sim.set_block(7, 0, 0, "air")
        for item, count in {"iron_pickaxe": 1, "stone_pickaxe": 1, "crafting_table": 1,
                            "birch_log": 4, "coal": 2, "stick": 1}.items():
            sim.give(item, count)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "NearVein", "w1")
            client = MinecraftAgentClient(srv.base_url, "NearVein", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                mine = MineResourceTask(ctx, TaskCatalogue(), "diamond", 1)
                rt.mount_goal(mine)
                with patch("v2.tasks.mining._pickaxe_effective_durability", return_value=40):
                    for _ in range(32):
                        rt.tick_once()
                        self.assertLessEqual(rt.bb.writes_this_tick, 1)
                        self.assertIsNone(mine._active_child)
                        if sim.inventory_counts.get("diamond"):
                            break
                self.assertEqual(sim.inventory_counts.get("diamond"), 1)
            finally:
                client.close()
                db.close()

    def test_acquire_keeps_digging_the_tunnel_when_a_surveyed_vein_is_behind_rock(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16, 0.5))
        sim.fill(-3, 12, -3, 8, 19, 3, "stone")
        sim.fill(0, 16, 0, 0, 17, 0, "air")
        sim.set_block(5, 16, 0, "iron_ore")
        sim.set_block(6, 16, 0, "air")
        sim.give("stone_pickaxe", 1)
        sim.give("coal", 4)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ApproachOre", "w1")
            client = MinecraftAgentClient(srv.base_url, "ApproachOre", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                ctx, cat = PrimitiveContext(gw, journal), TaskCatalogue()
                root = AcquireItemTask(ctx, cat, "raw_iron", 1)
                mine = MineResourceTask(ctx, cat, "raw_iron", 1)
                mine._survey_ore = (5, 16, 0)
                root._active_child = mine
                rt.mount_goal(root)
                rt.tick_once()
                self.assertEqual(sim.write_calls[-1][0], "dig")
                self.assertEqual(sim.write_calls[-1][1]["x"], 1)
                for _ in range(20):
                    rt.tick_once()
                    if sim.inventory_counts.get("raw_iron"):
                        break
                self.assertGreaterEqual(sim.inventory_counts.get("raw_iron", 0), 1)
            finally:
                client.close()
                db.close()

    def test_level_tunnel_turns_toward_ore_without_rescanning_each_tick(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16, 0.5))
        sim.fill(-4, 14, -4, 4, 19, 12, "stone")
        sim.set_block(0, 16, 0, "air")
        sim.set_block(0, 17, 0, "air")
        sim.set_block(0, 16, 9, "iron_ore")
        sim.set_block(0, 16, 10, "air")
        sim.give("stone_pickaxe", 1)
        sim.give("coal", 4)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "ProspectBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "ProspectBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "raw_iron", 1))
                for _ in range(3):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                digs = [[args["x"], args["y"], args["z"]] for name, args in sim.write_calls if name == "dig"]
                self.assertEqual(digs[:2], [[0, 17, 1], [0, 16, 1]])
                surveys = [args for name, args in sim.read_calls if name == "find_blocks"
                           and "iron_ore" in args.get("types", []) and args.get("radius") == 24]
                self.assertEqual(len(surveys), 1)
            finally:
                client.close()
                db.close()

    def test_miner_follows_ore_through_its_existing_passage(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16, 0.5))
        sim.fill(-5, 13, -5, 5, 19, 12, "stone")
        for z in range(-2, 4):
            sim.set_block(0, 16, z, "air")
            sim.set_block(0, 17, z, "air")
        sim.set_block(0, 16, 9, "iron_ore")
        sim.set_block(0, 16, 10, "air")
        sim.give("stone_pickaxe", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "PassageBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "PassageBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "raw_iron", 1)
                for z in range(-2, 4):
                    task._record_step_and_protect(0, 16, z)
                rt.mount_goal(task)
                for _ in range(40):
                    rt.tick_once()
                    if sim.inventory_counts.get("raw_iron"):
                        break
                self.assertEqual(sim.inventory_counts.get("raw_iron"), 1)
                moves = [p for ep, p in sim.write_calls if ep == "move_to"]
                self.assertGreater(moves[0]["z"], 0.5)
                self.assertFalse(any(p["z"] < 0 for p in moves))
            finally:
                client.close()
                db.close()

    def test_blocked_miner_backtracks_to_open_a_new_face(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16, 0.5))
        sim.fill(-6, 13, -5, 12, 20, 12, "stone")
        for x in (-1, 0):
            sim.set_block(x, 16, 0, "air")
            sim.set_block(x, 17, 0, "air")
        for x, z in ((0, 1), (1, 0), (0, -1)):
            sim.set_block(x, 16, z, "obsidian")
            sim.set_block(x, 17, z, "obsidian")
        sim.set_block(8, 16, 3, "iron_ore")
        sim.set_block(9, 16, 3, "air")
        sim.give("stone_pickaxe", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "BranchBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "BranchBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "raw_iron", 1)
                task._record_step_and_protect(-1, 16, 0)
                rt.mount_goal(task)
                for _ in range(50):
                    rt.tick_once()
                    if sim.inventory_counts.get("raw_iron"):
                        break
                self.assertEqual(sim.inventory_counts.get("raw_iron"), 1)
                self.assertEqual(sim.block_name(0, 16, 1), "obsidian")
            finally:
                client.close()
                db.close()

    def test_blocked_primary_heading_uses_second_forward_axis(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 12, 0.5))
        sim.fill(-4, 10, -4, 12, 14, 12, "stone")
        sim.set_block(0, 12, 0, "air")
        sim.set_block(0, 13, 0, "air")
        sim.set_block(0, 13, 1, "obsidian")
        sim.give("stone_pickaxe", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "TwoAxesBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "TwoAxesBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                bb = Blackboard()
                bb.status = client.get_status()["result"]
                task = MineResourceTask(PrimitiveContext(gw, PendingTransactionJournal(db)), TaskCatalogue(), "raw_iron", 2)
                task._survey_ore = (6, 12, 11)
                task._dir_idx = 1
                task._advance_tunnel_step(bb, 0, 12, 0, {"iron_ore"}, False, descending=False, avoid_caves=True)
                self.assertEqual(sim.block_name(1, 13, 0), "air")
                self.assertEqual(sim.block_name(-1, 13, 0), "stone")
            finally:
                client.close()
                db.close()

    def test_level_miner_fills_dry_gap_before_stepping(self) -> None:
        for below in ("stone", "lava"):
            with self.subTest(below=below):
                sim = VirtualMcApiServer(spawn_pos=(0.5, 13, 0.5))
                sim.fill(-2, 11, -2, 4, 15, 2, "stone")
                sim.set_block(0, 13, 0, "air")
                sim.set_block(0, 14, 0, "air")
                sim.set_block(1, 12, 0, "air")
                sim.set_block(1, 11, 0, below)
                for x, z in ((-1, 0), (0, 1), (0, -1)):
                    sim.set_block(x, 13, z, "obsidian")
                sim.give("cobblestone", 32)
                with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
                    db = UnifiedWorldDB.for_scope(td, srv.base_url, "GapBot", "w1")
                    client = MinecraftAgentClient(srv.base_url, "GapBot", "pass")
                    try:
                        client.login()
                        gw = VirtualWorldGateway(client, db=db)
                        bb = Blackboard()
                        bb.status = client.get_status()["result"]
                        bb.inventory_counts = dict(sim.inventory_counts)
                        task = MineResourceTask(PrimitiveContext(gw, PendingTransactionJournal(db)), TaskCatalogue(), "raw_iron", 2)
                        task._survey_ore = (9, 12, 0)
                        task._advance_tunnel_step(bb, 0, 13, 0, {"iron_ore"}, False, descending=False, avoid_caves=False)
                        self.assertEqual(sim.block_name(1, 12, 0), "cobblestone" if below == "stone" else "air")
                        self.assertEqual(list(sim.pos), [0.5, 13.0, 0.5])
                        self.assertLessEqual(bb.writes_this_tick, 1)
                    finally:
                        client.close()
                        db.close()

    def test_depleted_vein_refreshes_from_current_depth(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 7, 0.5))
        sim.set_block(1, 6, 0, "iron_ore")
        sim.set_block(8, 1, 3, "iron_ore")
        sim.set_block(4, -2, 0, "iron_ore")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "MinedVeinBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "MinedVeinBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                bb = Blackboard()
                bb.status = client.get_status()["result"]
                task = MineResourceTask(PrimitiveContext(gw, PendingTransactionJournal(db)), TaskCatalogue(), "raw_iron", 2)
                origin = (0, 7, 0)
                task._orient_tunnel_to_ore(bb, origin, ["iron_ore"])
                self.assertEqual(task._survey_ore, (1, 6, 0))
                sim.set_block(1, 6, 0, "air")
                gw.write_through_dig(bb.dimension, (1, 6, 0))
                task._orient_tunnel_to_ore(bb, origin, ["iron_ore"])
                self.assertEqual(task._survey_ore, (8, 1, 3))
                sim.set_block(8, 1, 3, "air")
                gw.write_through_dig(bb.dimension, (8, 1, 3))
                sim.set_block(3, 0, 0, "iron_ore")
                sim.set_block(22, 7, 0, "iron_ore")
                task._orient_tunnel_to_ore(bb, origin, ["iron_ore"])
                self.assertEqual(task._survey_ore, (3, 0, 0))
            finally:
                client.close()
                db.close()

    def test_tunnel_leaves_water_backed_iron_for_a_dry_vein_below_zero(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 2, 0.5))
        sim.fill(-15, -8, -6, 12, 8, 6, "deepslate")
        sim.fill(0, 2, 0, 0, 3, 0, "air")
        sim.set_block(2, 2, 0, "deepslate_iron_ore")
        sim.set_block(3, 2, 0, "water")
        sim.set_block(-8, -2, 1, "deepslate_iron_ore")
        sim.set_block(-9, -2, 1, "air")
        sim.give("stone_pickaxe", 1)
        sim.give("coal", 4)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DryIron", "w1")
            client = MinecraftAgentClient(srv.base_url, "DryIron", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                mine = MineResourceTask(ctx, TaskCatalogue(), "raw_iron", 1)
                rt.mount_goal(mine)
                for _ in range(70):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if sim.inventory_counts.get("raw_iron"):
                        break
                self.assertEqual(sim.inventory_counts.get("raw_iron", 0), 1)
                self.assertEqual(sim.block_name(2, 2, 0), "deepslate_iron_ore")
            finally:
                client.close()
                db.close()

    def test_switches_veins_after_three_distinct_blocked_faces(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16, 0.5))
        sim.set_block(5, 16, 0, "iron_ore")
        sim.set_block(6, 16, 0, "iron_ore")
        sim.set_block(-8, 10, -2, "iron_ore")
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "AlternateVeinBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "AlternateVeinBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, PendingTransactionJournal(db))
                bb = Blackboard()
                bb.status = client.get_status()["result"]
                task = MineResourceTask(ctx, TaskCatalogue(), "raw_iron", 3)
                origin = (0, 16, 0)
                task._orient_tunnel_to_ore(bb, origin, ["iron_ore"])
                self.assertEqual(task._survey_ore, (5, 16, 0))
                self.assertFalse(task._try_alternate_vein(bb, origin, ["iron_ore"]))
                task._blocked_approaches.update({(0, 16, 2), (0, 16, 1)})
                self.assertTrue(task._try_alternate_vein(bb, origin, ["iron_ore"]))
                self.assertEqual(task._survey_ore, (-8, 10, -2))
                another = MineResourceTask(ctx, TaskCatalogue(), "raw_iron", 1)
                another._orient_tunnel_to_ore(bb, origin, ["iron_ore"])
                self.assertEqual(another._survey_ore, (-8, 10, -2))
            finally:
                client.close()
                db.close()

    def test_iron_descent_takes_an_upper_vein_for_one_ingot(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 40, 0.5))
        sim.fill(-17, 13, -5, 16, 44, 5, "stone")
        sim.fill(0, 40, 0, 0, 41, 0, "air")
        sim.set_block(-9, 37, 1, "iron_ore")
        sim.set_block(-10, 37, 1, "air")
        sim.give("stone_pickaxe", 1)
        sim.give("birch_log", 5)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "UpperIron", "w1")
            client = MinecraftAgentClient(srv.base_url, "UpperIron", "pass")
            try:
                client.login()
                ctx = PrimitiveContext(VirtualWorldGateway(client, db=db), PendingTransactionJournal(db))
                rt = BTRuntime(ctx.gateway, ctx.journal, enable_auto_sleep=False)
                rt.mount_goal(MineResourceTask(ctx, TaskCatalogue(), "raw_iron", 1))
                for _ in range(45):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    if sim.inventory_counts.get("raw_iron"):
                        break
                self.assertEqual(sim.inventory_counts.get("raw_iron", 0), 1)
                self.assertGreaterEqual(sim.pos[1], 37)
            finally:
                client.close()
                db.close()

    def test_iron_tunnel_descends_safely_to_observed_lower_vein(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, 16, 0.5))
        sim.fill(-4, 3, -4, 4, 19, 17, "stone")
        sim.set_block(0, 16, 0, "air")
        sim.set_block(0, 17, 0, "air")
        sim.set_block(0, 7, 13, "iron_ore")
        sim.set_block(0, 7, 14, "air")
        sim.give("stone_pickaxe", 1)
        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "LowerIronBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "LowerIronBot", "pass")
            try:
                client.login()
                gw = VirtualWorldGateway(client, db=db)
                journal = PendingTransactionJournal(db)
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(MineResourceTask(PrimitiveContext(gw, journal), TaskCatalogue(), "raw_iron", 1))
                for _ in range(80):
                    rt.tick_once()
                    if sim.inventory_counts.get("raw_iron"):
                        break
                self.assertEqual(sim.inventory_counts.get("raw_iron"), 1)
                self.assertEqual(sim.block_name(0, 15, 0), "stone")
                self.assertGreaterEqual(sim.pos[1], 7)
            finally:
                client.close()
                db.close()

    def test_deep_mining_ready_threshold_gates(self) -> None:
        bb = Blackboard()
        bb.status = {"pos": [0.5, 64.0, 0.5], "dimension": "overworld", "health": 14.0}
        bb.inventory_counts = {
            "iron_pickaxe": 1,
            "water_bucket": 1,
            "cobblestone": 6,
            "cobbled_deepslate": 10,
            "bread": 4,
        }
        self.assertTrue(deep_mining_ready(bb))

        # Diamond/netherite pickaxe + cooked meat + cobbled_deepslate alone -> True
        bb.inventory_counts = {
            "diamond_pickaxe": 1,
            "water_bucket": 1,
            "cobbled_deepslate": 16,
            "cooked_beef": 4,
        }
        self.assertTrue(deep_mining_ready(bb))

        # Missing iron+ pickaxe (only stone_pickaxe) -> False
        bb.inventory_counts = {
            "stone_pickaxe": 1,
            "water_bucket": 1,
            "cobbled_deepslate": 16,
            "bread": 4,
        }
        self.assertFalse(deep_mining_ready(bb))

        # Missing water_bucket -> False
        bb.inventory_counts = {
            "iron_pickaxe": 1,
            "bucket": 1,
            "cobbled_deepslate": 16,
            "bread": 4,
        }
        self.assertFalse(deep_mining_ready(bb))

        # Insufficient cobblestone + cobbled_deepslate (< 16) -> False
        bb.inventory_counts = {
            "iron_pickaxe": 1,
            "water_bucket": 1,
            "cobblestone": 7,
            "cobbled_deepslate": 8,
            "bread": 4,
        }
        self.assertFalse(deep_mining_ready(bb))

        # Insufficient edible food (rotten_flesh excluded) -> False
        bb.inventory_counts = {
            "iron_pickaxe": 1,
            "water_bucket": 1,
            "cobbled_deepslate": 16,
            "bread": 3,
            "rotten_flesh": 12,
        }
        self.assertFalse(deep_mining_ready(bb))

        # Low HP (< 14.0) -> False
        bb.inventory_counts = {
            "iron_pickaxe": 1,
            "water_bucket": 1,
            "cobbled_deepslate": 16,
            "bread": 4,
        }
        bb.status = {"pos": [0.5, 64.0, 0.5], "dimension": "overworld", "health": 13.5}
        self.assertFalse(deep_mining_ready(bb))

    def test_mine_resource_diamond_stops_at_y53_avoids_y54_lava_and_uses_deepslate_collect_cap(self) -> None:
        sim = VirtualMcApiServer(spawn_pos=(0.5, -51.0, 0.5))
        # Bedrock base at y=-55, lava ocean at y=-54 outside immediate descent column, deepslate at y=-53..-48
        sim.fill(-4, -55, -4, 8, -55, 4, "bedrock")
        sim.fill(-4, -54, -4, 8, -54, 4, "lava", {"level": "0"})
        sim.fill(-2, -54, -2, 6, -54, 2, "deepslate")
        sim.fill(-2, -53, -2, 6, -48, 2, "deepslate")
        sim.set_block(0, -51, 0, "air")
        sim.set_block(0, -50, 0, "air")
        # Diamond vein at y=-53 along +X tunnel
        sim.set_block(4, -53, 0, "deepslate_diamond_ore")
        sim.give("iron_pickaxe", 1)
        sim.give("cobbled_deepslate", 8)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepDiamondBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeepDiamondBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()

                task = MineResourceTask(ctx, cat, "diamond", 1)
                self.assertEqual(task.target_y, -53)
                self.assertEqual(MineResourceTask(ctx, cat, "redstone", 1).target_y, -53)
                self.assertEqual(MineResourceTask(ctx, cat, "diamond", 1, target_y=-54).target_y, -54)

                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                rt.mount_goal(task)

                min_y = sim.pos[1]
                for _ in range(40):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    min_y = min(min_y, sim.pos[1])
                    if rt.bb.goal_status == "COMPLETED":
                        break

                self.assertEqual(rt.bb.goal_status, "COMPLETED")
                self.assertGreaterEqual(sim.inventory_counts.get("diamond", 0), 1)
                self.assertGreaterEqual(min_y, -53.0)
                self.assertEqual(sim.pos[1], -53.0)
                # Clearing deepslate while holding cobbled_deepslate >= 8 used collect=False
                deepslate_digs = [
                    w for w in sim.write_calls
                    if w[0] == "dig" and (w[1]["x"], w[1]["y"], w[1]["z"]) != (4, -53, 0)
                ]
                self.assertTrue(deepslate_digs)
                self.assertTrue(all(w[1]["collect"] is False for w in deepslate_digs))
            finally:
                client.close()
                db.close()

    def test_enter_nether_deep_descent_falls_through_on_floor_and_uses_cobbled_deepslate(self) -> None:
        # 1) When all 4 stair directions hit lava/void at fy=-52, descent falls through to horizontal tunnel (collect=False with cobbled_deepslate>=16)
        sim_fall = VirtualMcApiServer(spawn_pos=(0.5, -52.0, 0.5))
        sim_fall.fill(-4, -53, -4, 4, -50, 4, "deepslate")
        sim_fall.set_block(0, -52, 0, "air")
        sim_fall.set_block(0, -51, 0, "air")
        # Put lava at y=-54 in all 4 stair floor_after cells, while y=-53 has solid deepslate floor!
        for dx, dz in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            sim_fall.set_block(dx, -54, dz, "lava", {"level": "0"})
        sim_fall.give("iron_pickaxe", 1)
        sim_fall.give("water_bucket", 1)
        sim_fall.give("cobbled_deepslate", 16)
        sim_fall.give("cooked_beef", 4)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim_fall) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "FloorFallBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "FloorFallBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                task = EnterNetherTask(PrimitiveContext(gw, journal), TaskCatalogue())
                bb = Blackboard()
                bb.begin_tick()
                bb.status = client.get_status()["result"]
                bb.inventory_counts = dict(sim_fall.inventory_counts)

                self.assertEqual(task._effective_lava_target_y(bb), -53)
                self.assertEqual(EnterNetherTask(PrimitiveContext(gw, journal), TaskCatalogue(), lava_target_y=11)._effective_lava_target_y(bb), 11)
                res = task._step_underground_lava_descent(bb)
                self.assertEqual(res, "RUNNING")
                digs = [w for w in sim_fall.write_calls if w[0] == "dig"]
                self.assertEqual(len(digs), 1)
                self.assertFalse(digs[0][1]["collect"])
            finally:
                client.close()
                db.close()

        # 2) Full deep-kit descent from Y=20 past Y=11 down to Y=-53, mining adjacent diamond/gold ores and casting with cobbled_deepslate
        sim = VirtualMcApiServer(spawn_pos=(0.5, 20.0, 0.5), loaded_radius=150)
        # Solid deepslate staircase shaft from (0,20,0) down to (73,-53,0), then open cavern to lava pool at x=136..139, y=-54
        # At (72,-52,0) dist to (136,-54,0) is 64.03m (>64m); at (73,-53,0) dist is 63.01m (<=64m)!
        sim.fill(-3, -55, -3, 76, 24, 3, "deepslate")
        sim.set_block(0, 20, 0, "air")
        sim.set_block(0, 21, 0, "air")
        sim.fill(74, -55, -5, 144, -47, 5, "deepslate")
        sim.fill(74, -53, -4, 142, -48, 4, "air")
        sim.fill(136, -54, -1, 139, -54, 1, "lava", {"level": "0"})
        # Adjacent exposed deep ores along the shaft wall (within 4m during descent below y=48)
        sim.set_block(60, -40, 1, "deepslate_diamond_ore")
        sim.set_block(70, -50, 1, "deepslate_gold_ore")
        sim.give("iron_pickaxe", 1)
        sim.give("water_bucket", 1)
        sim.give("flint_and_steel", 1)
        sim.give("cobbled_deepslate", 32)
        sim.give("cooked_beef", 4)

        with tempfile.TemporaryDirectory() as td, VirtualMcHttpServer(sim) as srv:
            db = UnifiedWorldDB.for_scope(td, srv.base_url, "DeepNetherBot", "w1")
            client = MinecraftAgentClient(srv.base_url, "DeepNetherBot", "pass")
            try:
                client.login()
                journal = PendingTransactionJournal(db)
                gw = VirtualWorldGateway(client, db=db)
                ctx = PrimitiveContext(gw, journal)
                cat = TaskCatalogue()
                rt = BTRuntime(gw, journal, enable_auto_sleep=False)
                task = EnterNetherTask(ctx, cat)
                rt.mount_goal(task)

                saw_acquire_cobble = False
                min_y = sim.pos[1]
                for _ in range(520):
                    rt.tick_once()
                    self.assertLessEqual(rt.bb.writes_this_tick, 1)
                    min_y = min(min_y, sim.pos[1])
                    if task._active_child is not None and task._active_child.name.startswith("acquire:cobblestone"):
                        saw_acquire_cobble = True
                    if sim.dimension == "the_nether" or rt.bb.goal_status == "COMPLETED":
                        break

                self.assertFalse(saw_acquire_cobble, "Must use cobbled_deepslate without acquiring cobblestone")
                self.assertLessEqual(min_y, -53.0)
                self.assertGreaterEqual(sim.inventory_counts.get("diamond", 0), 1)
                self.assertEqual(sim.block_name(70, -50, 1), "air")
                placed_items = [w[1]["item"] for w in sim.write_calls if w[0] == "place"]
                self.assertIn("cobbled_deepslate", placed_items)
                self.assertEqual(sim.dimension, "the_nether")
            finally:
                client.close()
                db.close()


if __name__ == "__main__":
    unittest.main()
