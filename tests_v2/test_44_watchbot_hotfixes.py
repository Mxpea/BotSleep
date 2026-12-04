"""Regression tests for hotfixes discovered during WatchBot10 8h live monitoring."""

from __future__ import annotations

import tempfile
import unittest

from tests_v2.sim.virtual_mc_api import VirtualMcApiServer, VirtualMcHttpServer
from v2.bt import Status
from v2.bt.blackboard import Blackboard
from v2.bt.branches.hard_safety import HardSafetyBranch
from v2.gateway import VirtualWorldGateway
from v2.kernel import MinecraftAgentClient, PendingTransactionJournal, UnifiedWorldDB


class TestWatchBotHotfixes(unittest.TestCase):
    def test_underwater_swim_retreat_yields_when_bot_stalled_despite_mob_jitter(self) -> None:
        # Open cavern ceiling over water: silverfish is visible (not occluded) at ~4.2m,
        # while the bot is pinned in place bobbing 0.1m vertically and silverfish jitters >= 0.5m.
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


if __name__ == "__main__":
    unittest.main()
