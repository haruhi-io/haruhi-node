"""DoS guards on the miner side of the gateway."""

from __future__ import annotations

import secrets
import time
import unittest
from pathlib import Path
from unittest import mock

from gateway import pull as pull_mod
from gateway.market import CapacityMarket
from gateway.pull import AuthError, PullMiners, client_ip
from proto.capacity import CapacityOffer, ModelOffer
from proto.pull_auth import miner_id_for

REGISTRY = Path(__file__).resolve().parents[1] / "config" / "model_registry.json"


def offer() -> CapacityOffer:
    return CapacityOffer(miner_id="x", endpoint="", ram_gb=8, models=[ModelOffer(model_id="pouw-mock")],
                         parallel=4, max_queue=4)


class MinerGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pm = PullMiners(CapacityMarket(registry_path=REGISTRY, miner_urls=[]))

    def join(self, ip: str = "203.0.113.7") -> str:
        node = secrets.token_hex(32)
        self.pm._ip_of[node] = ip  # what authenticate() records from X-Forwarded-For
        return self.pm.heartbeat(node, offer())

    def test_client_ip_is_leftmost_forwarded_for(self) -> None:
        self.assertEqual(client_ip({"x-forwarded-for": "198.51.100.4, 10.8.0.1"}), "198.51.100.4")
        self.assertEqual(client_ip({}), "direct")

    def test_stale_slots_are_freed_when_full(self) -> None:
        with mock.patch.object(pull_mod, "MAX_MINERS", 3):
            ids = [self.join(ip=f"198.51.100.{i}") for i in range(3)]
            with self.assertRaises(AuthError):
                self.join(ip="198.51.100.9")  # all three are live: really full
            for mid in ids:
                self.pm._last_poll[mid] = time.time() - pull_mod.STALE_S - 1  # gone quiet
            self.join(ip="198.51.100.9")  # takes a freed slot
            self.assertEqual(len(self.pm._last_poll), 1)
            self.assertTrue(all(mid not in self.pm.market.offers for mid in ids))

    def test_new_identities_per_ip_are_limited(self) -> None:
        with mock.patch.object(pull_mod, "NEW_PER_IP_PER_HOUR", 2):
            self.join()
            node = secrets.token_hex(32)
            self.pm._ip_of[node] = "203.0.113.7"
            self.pm.heartbeat(node, offer())
            with self.assertRaises(AuthError) as cm:
                self.join()
            self.assertIn("too many new miner identities", str(cm.exception))
            self.pm.heartbeat(node, offer())  # a known miner keeps polling fine
            self.join(ip="198.51.100.20")  # another address isn't affected

    def test_new_miners_get_one_job_until_proven(self) -> None:
        node = secrets.token_hex(32)
        self.pm._ip_of[node] = "203.0.113.7"
        o = offer()
        self.pm.heartbeat(node, o)
        self.assertEqual((o.parallel, o.max_queue), (1, 0))
        self.pm._delivered[miner_id_for(node)] = pull_mod.PROBATION_JOBS
        o2 = offer()
        self.pm.heartbeat(node, o2)
        self.assertEqual((o2.parallel, o2.max_queue), (4, 4))

    def test_unanswered_jobs_bench_the_miner(self) -> None:
        mid = self.join()
        now = time.time()
        with self.pm._lock:
            for _ in range(pull_mod.STRIKES):
                self.pm._strike_locked(mid, now)
        self.assertNotIn(mid, self.pm.market.offers)  # out of matching at once
        node = [n for n in self.pm._ip_of if miner_id_for(n) == mid][0]
        with self.assertRaises(AuthError) as cm:
            self.pm.heartbeat(node, offer())
        self.assertIn("benched", str(cm.exception))

    def test_strikes_expire(self) -> None:
        mid = self.join()
        old = time.time() - pull_mod.STRIKE_WINDOW_S - 1
        with self.pm._lock:
            for _ in range(pull_mod.STRIKES - 1):
                self.pm._strike_locked(mid, old)
            self.pm._strike_locked(mid, time.time())
        self.assertIn(mid, self.pm.market.offers)  # old strikes don't count


class ChainBlocksCapTests(unittest.TestCase):
    def test_blocks_limit_is_capped(self) -> None:
        from chain import node as chain_node

        old = list(chain_node._blocks)
        try:
            fake = [{"height": h} for h in range(chain_node.MAX_BLOCKS_PER_REQUEST + 50)]
            chain_node._blocks[:] = fake
            self.assertEqual(len(chain_node.list_blocks(10**9)["blocks"]), chain_node.MAX_BLOCKS_PER_REQUEST)
            self.assertEqual(len(chain_node.list_blocks(0)["blocks"]), 1)
            self.assertEqual(chain_node.list_blocks(5)["blocks"][0]["height"], len(fake) - 1)
        finally:
            chain_node._blocks[:] = old


if __name__ == "__main__":
    unittest.main()
