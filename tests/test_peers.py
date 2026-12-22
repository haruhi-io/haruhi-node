"""Peers (docs/FULL-NODE.md "Peers"): block announcements, polling, keyless
sync from known peers, and writes passed on to sealing peers."""

from __future__ import annotations

import unittest
from unittest import mock

from fastapi.testclient import TestClient

from chain import node as chain_node
from chain.p2p import PeerInfo

from test_block_rate import _reset
from test_follower import _Resp

SEED = "http://seed.example:8332"
OTHER = "http://other.example:8332"


class _Http:
    def __init__(self, bodies: dict[str, dict]) -> None:
        self.bodies = bodies

    def get(self, url: str, timeout: float = 0) -> _Resp:
        for prefix, body in self.bodies.items():
            if url.startswith(prefix):
                return _Resp(body)
        return _Resp({}, 503)


class _Env(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        chain_node.AUTO_SEAL = False
        self._saved = (chain_node.SEED_PEERS, chain_node.PUBLIC_URL, chain_node.UPSTREAM_URL,
                       chain_node.CHAIN_ADMIN_KEY, chain_node.GOSSIP, dict(chain_node.peers.peers))
        chain_node.SEED_PEERS = [SEED]
        chain_node.PUBLIC_URL = "http://me.example:8332"
        chain_node.UPSTREAM_URL = ""
        chain_node.CHAIN_ADMIN_KEY = "k"
        chain_node.GOSSIP = True
        chain_node._peer_sealing.clear()
        chain_node._syncing.clear()
        self.client = TestClient(chain_node.app)

    def tearDown(self) -> None:
        (chain_node.SEED_PEERS, chain_node.PUBLIC_URL, chain_node.UPSTREAM_URL,
         chain_node.CHAIN_ADMIN_KEY, chain_node.GOSSIP, saved_peers) = self._saved
        chain_node.peers.peers.clear()
        chain_node.peers.peers.update(saved_peers)
        chain_node._peer_sealing.clear()
        _reset()


class KnownPeerTests(_Env):
    def test_seeds_and_reached_peers_count_claimed_ones_do_not(self) -> None:
        chain_node.peers.peers["a"] = PeerInfo(url="http://a.example:8332", peer_id="a", reachable=True)
        chain_node.peers.peers["b"] = PeerInfo(url="http://b.example:8332", peer_id="b", reachable=None)
        chain_node.peers.peers["me"] = PeerInfo(url=chain_node.PUBLIC_URL, peer_id="me", reachable=True)
        self.assertEqual(chain_node._known_peer_urls(), [SEED, "http://a.example:8332"])


class AnnounceTests(_Env):
    def test_an_unknown_peer_is_refused(self) -> None:
        r = self.client.post("/blocks/announce", json={"height": 1, "hash": "ab", "peer_url": OTHER})
        self.assertEqual(r.status_code, 403)

    def test_a_held_block_is_not_fetched(self) -> None:
        tip = chain_node._blocks[-1]
        with mock.patch.object(chain_node, "_queue_sync") as q:
            r = self.client.post("/blocks/announce",
                                 json={"height": tip["height"], "hash": tip["hash"], "peer_url": SEED})
        self.assertEqual(r.json(), {"queued": False, "reason": "already held"})
        q.assert_not_called()

    def test_a_new_block_from_a_known_peer_is_fetched(self) -> None:
        with mock.patch.object(chain_node, "_queue_sync", return_value=True) as q:
            r = self.client.post("/blocks/announce", json={"height": 5, "hash": "ab", "peer_url": SEED + "/"})
        self.assertEqual(r.json(), {"queued": True})
        q.assert_called_once_with(SEED)

    def test_a_sealed_block_is_announced_to_known_peers(self) -> None:
        with mock.patch.object(chain_node, "_submit_gossip") as g:
            chain_node._announce_block({"height": 3, "hash": "cd"})
        path, body, urls = g.call_args.args
        self.assertEqual((path, urls), ("/blocks/announce", [SEED]))
        self.assertIn(b'"peer_url": "http://me.example:8332"', body)

    def test_no_public_url_no_announcement(self) -> None:
        chain_node.PUBLIC_URL = ""
        with mock.patch.object(chain_node, "_submit_gossip") as g:
            chain_node._announce_block({"height": 3, "hash": "cd"})
        g.assert_not_called()


class KeylessSyncTests(_Env):
    def test_a_known_peer_needs_no_key(self) -> None:
        with mock.patch.object(chain_node, "_sync_from", return_value={"synced": False}) as s:
            r = self.client.post("/sync", json={"peer_url": SEED})
        self.assertEqual(r.status_code, 200)
        s.assert_called_once_with(SEED, upstream=False)

    def test_any_other_url_needs_the_key(self) -> None:
        with mock.patch.object(chain_node, "_sync_from", return_value={"synced": False}) as s:
            r = self.client.post("/sync", json={"peer_url": OTHER})
            self.assertEqual(r.status_code, 401)
            r = self.client.post("/sync", json={"peer_url": OTHER}, headers={"x-admin-key": "k"})
        self.assertEqual(r.status_code, 200)
        s.assert_called_once_with(OTHER, upstream=False)


class PollTests(_Env):
    def test_a_peer_ahead_is_synced_and_sealers_are_recorded(self) -> None:
        chain_node.peers.peers["a"] = PeerInfo(url=OTHER, peer_id="a", reachable=True)
        http = _Http({
            SEED: {"height": 9, "bestblockhash": "ff", "chain_work": 0, "sealing": True, "follows": None},
            OTHER: {"height": 0, "bestblockhash": chain_node._blocks[-1]["hash"], "chain_work": 0,
                    "sealing": True, "follows": SEED},
        })
        with mock.patch.object(chain_node, "_queue_sync", return_value=True) as q:
            done = chain_node.poll_peers_once(http)
        self.assertEqual(done, {"queued": [SEED]})
        q.assert_called_once_with(SEED)
        self.assertEqual(chain_node._sealing_peer_urls(), [SEED])  # a follower seals nothing

    def test_more_work_on_a_shorter_chain_is_fetched_too(self) -> None:
        http = _Http({SEED: {"height": 0, "bestblockhash": "ff", "chain_work": 10**6, "sealing": True}})
        with mock.patch.object(chain_node, "_queue_sync", return_value=True) as q:
            chain_node.poll_peers_once(http)
        q.assert_called_once_with(SEED)

    def test_a_peer_that_is_down_is_skipped(self) -> None:
        with mock.patch.object(chain_node, "_queue_sync") as q:
            self.assertEqual(chain_node.poll_peers_once(_Http({})), {"queued": []})
        q.assert_not_called()

    def test_one_sync_per_peer_at_a_time(self) -> None:
        chain_node._syncing.add(SEED)
        self.assertFalse(chain_node._queue_sync(SEED))


class GossipTests(_Env):
    def setUp(self) -> None:
        super().setUp()
        chain_node._peer_sealing[SEED] = True

    def post(self, path: str, status: int = 200, headers: dict | None = None) -> mock.MagicMock:
        from fastapi.responses import JSONResponse

        route = next(r for r in chain_node.app.routes if getattr(r, "path", "") == path)
        with mock.patch.object(chain_node, "_submit_gossip") as g, \
                mock.patch.object(route, "endpoint"), \
                mock.patch.object(route, "app", new=JSONResponse({"ok": True}, status_code=status)):
            self.client.post(path, content=b'{"x": 1}', headers=headers or {})
        return g

    def test_an_accepted_transaction_goes_to_sealing_peers(self) -> None:
        g = self.post("/tx/send")
        g.assert_called_once_with("/tx/send", b'{"x": 1}', [SEED])

    def test_private_work_goes_to_the_public_relay(self) -> None:
        g = self.post("/work/submit")
        self.assertEqual(g.call_args.args[0], "/work/relay")

    def test_holds_go_to_every_sealer(self) -> None:
        self.assertEqual(self.post("/work/hold").call_args.args[0], "/work/hold")

    def test_a_refused_write_is_not_passed_on(self) -> None:
        self.post("/tx/send", status=402).assert_not_called()

    def test_a_relayed_write_is_not_passed_on_again(self) -> None:
        self.post("/tx/send", headers={chain_node.RELAYED_HEADER: "1"}).assert_not_called()

    def test_a_real_transfer_still_reaches_its_handler(self) -> None:
        import tempfile
        from pathlib import Path

        from haruhi_wallet.store import WalletStore
        from haruhi_wallet.tx import build_signed_transfer

        from test_block_rate import tip_time, work

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = WalletStore(Path(tmp) / "w.json")
            alice, bob = store.create("a").address, store.create("b").address
            chain_node.submit_work(work(alice, units=100))
            chain_node.seal_block(now=tip_time() + chain_node.BLOCK_INTERVAL_S)
            tx = build_signed_transfer(keypair=store.keypair("a"), from_address=alice, to_address=bob,
                                       atoms=5_000, nonce=0, fee_atoms=1000)
        with mock.patch.object(chain_node, "_submit_gossip") as g:
            r = self.client.post("/tx/send", content=tx.model_dump_json(),
                                 headers={"content-type": "application/json"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(tx.txid, chain_node._mempool)
        self.assertEqual(g.call_args.args[0], "/tx/send")
        self.assertEqual(g.call_args.args[1], tx.model_dump_json().encode())

    def test_a_follower_passes_nothing_on(self) -> None:
        chain_node.UPSTREAM_URL = SEED
        with mock.patch.object(chain_node, "_submit_gossip") as g:
            with mock.patch("httpx.AsyncClient.request", side_effect=RuntimeError):
                try:
                    self.client.post("/tx/send", json={})
                except RuntimeError:
                    pass
        g.assert_not_called()


class PlausibleHeightTests(_Env):
    def test_a_peer_claiming_an_impossible_height_is_refused_before_paging(self) -> None:
        from fastapi import HTTPException

        from test_blocks_without_jobs import empty

        chain_node.SEAL_EMPTY_BLOCKS, saved = True, chain_node.SEAL_EMPTY_BLOCKS
        try:
            empty()
        finally:
            chain_node.SEAL_EMPTY_BLOCKS = saved
        first = int(chain_node._blocks[1]["time"])
        limit = chain_node._max_plausible_height(now=first + 600)
        self.assertEqual(limit, 1 + (600 + chain_node.MAX_FUTURE_S) // chain_node.BLOCK_INTERVAL_S)

        class Liar:
            calls = 0

            def get(self, url, params=None, timeout=0):
                Liar.calls += 1
                top = params.get("before", 10**9 + 1) - 1
                return _Resp({"blocks": [{"height": h} for h in range(top, top - 3, -1)]})

        with mock.patch.object(chain_node, "_max_plausible_height", return_value=limit), \
                self.assertRaises(HTTPException) as cm:
            chain_node._fetch_chain(SEED, Liar())
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(Liar.calls, 1)


if __name__ == "__main__":
    unittest.main()


class CatchUpBeforeSealingTests(_Env):
    """A sealer that starts behind waits for its first round of peer polls, and
    the syncs it queued, before it seals: else it could fill a height its peers
    already filled (a double seal, if the address has just moved here)."""

    def setUp(self) -> None:
        super().setUp()
        chain_node.AUTO_SEAL = True
        chain_node._peers_checked.clear()

    def tearDown(self) -> None:
        chain_node.AUTO_SEAL = False
        chain_node._peers_checked.clear()
        super().tearDown()

    def test_no_seal_before_the_first_round_with_seeds(self) -> None:
        self.assertFalse(chain_node._may_seal())
        chain_node._finish_first_round(0)
        self.assertTrue(chain_node._may_seal())

    def test_a_node_without_seeds_seals_at_once(self) -> None:
        chain_node.SEED_PEERS = []
        self.assertTrue(chain_node._may_seal())

    def test_the_round_waits_for_the_syncs_it_queued(self) -> None:
        import threading

        chain_node._syncing.add(SEED)
        t = threading.Thread(target=chain_node._finish_first_round, args=(5,))
        t.start()
        t.join(0.5)
        self.assertTrue(t.is_alive())  # still syncing: no seal yet
        self.assertFalse(chain_node._may_seal())
        with chain_node._chain_lock:
            chain_node._syncing.discard(SEED)
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertTrue(chain_node._may_seal())

    def test_a_sync_that_hangs_does_not_stop_sealing_for_good(self) -> None:
        chain_node._syncing.add(SEED)
        chain_node._finish_first_round(0.3)
        self.assertTrue(chain_node._may_seal())


class WaitingJobInAPeerBlockTests(_Env):
    """A job gossiped to this node waits in its pool; the peer that sealed it
    sends the block. Found in the D1 rehearsal (2026-12-22): taking a job into
    the pool marked it seen, so the peer's block looked like a replay and the
    node stopped following at the first block with a gossiped job."""

    def test_the_peer_block_is_taken_and_the_waiting_copy_dropped(self) -> None:
        import tempfile
        from pathlib import Path

        from haruhi_wallet.store import WalletStore
        from test_block_rate import INTERVAL, tip_time, work

        with tempfile.TemporaryDirectory() as d:
            alice = WalletStore(Path(d) / "w.json").create("alice").address
        chain_node.submit_work(work(alice, job_id="job-1"))
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        with chain_node._chain_lock:  # back to before the block: we never sealed it
            chain_node._blocks[:] = chain_node._blocks[:-1]
            chain_node._rebuild_state_locked()
        chain_node.submit_work(work(alice, job_id="job-1"))  # the same job, gossiped here
        with chain_node._chain_lock:
            done = chain_node._extend_locked([block])
        self.assertTrue(done["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], block["hash"])
        self.assertFalse(any(e["job_id"] == "job-1" for e in chain_node._pending_work))
        with self.assertRaises(Exception):
            chain_node.submit_work(work(alice, job_id="job-1"))  # now it is in a block
