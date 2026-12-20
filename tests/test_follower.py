"""Other people's gateways: the public /work/relay, and follower nodes."""

from __future__ import annotations

import copy
import json
import unittest
from unittest import mock

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

from chain import node as chain_node

from test_block_rate import _reset, tip_time, work
from test_selfpay import COMMIT, INTERVAL, _ChainEnv
from test_validator_econ import EconEnv


class RelayTests(EconEnv):
    """Signed work is active from height 4; the tip here is 3."""

    def test_relay_needs_a_payment(self) -> None:
        with self.assertRaises(HTTPException) as cm:
            chain_node.relay_work(work(self.miner))
        self.assertEqual(cm.exception.status_code, 402)

    def test_made_up_work_is_refused_even_with_a_payment(self) -> None:
        req = work(self.miner)  # unsigned votes and no miner signature
        req.attestation.job_commitment = req.commitment.job_commitment
        req.payment = self.bound(to=self.miner, commitment=req.commitment.job_commitment)
        with self.assertRaises(HTTPException) as cm:
            chain_node.relay_work(req)
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIn("work proof", json.dumps(cm.exception.detail))
        self.assertEqual(chain_node._pending_work, [])

    def test_relay_is_closed_until_signed_work_is_active(self) -> None:
        chain_node.SIGNED_WORK_FROM_HEIGHT = 10**9
        req = work(self.miner)
        req.payment = self.bound(to=self.miner)
        with self.assertRaises(HTTPException) as cm:
            chain_node.relay_work(req)
        self.assertEqual(cm.exception.status_code, 403)
        self.assertEqual(chain_node._pending_work, [])


class _Resp:
    def __init__(self, body: dict, status: int = 200) -> None:
        self.body, self.status_code = body, status

    def json(self) -> dict:
        return self.body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=None, response=None)  # type: ignore[arg-type]


class _Upstream:
    """A sealing node, seen from a follower: /health and /blocks."""

    def __init__(self, blocks: list[dict]) -> None:
        self.blocks = blocks

    def get(self, url: str, params=None, timeout=None) -> _Resp:
        if url.endswith("/health"):
            return _Resp({"height": self.blocks[-1]["height"]})
        if url.endswith("/blocks"):
            return _Resp({"blocks": list(reversed(self.blocks))})
        return _Resp({}, 404)


class FollowTests(_ChainEnv):
    def setUp(self) -> None:
        super().setUp()  # block 1
        for _ in range(2):  # blocks 2 and 3, paid
            req = work(self.miner, units=100)
            req.commitment.job_commitment = COMMIT
            req.payment = self.bound(to=self.miner, nonce=chain_node._nonces.get(self.payer, 0))
            chain_node.submit_work(req)
            self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))
        self.upstream_blocks = copy.deepcopy(chain_node._blocks)
        self.upstream_balances = dict(chain_node._balances)
        _reset()  # the follower starts at genesis
        self._url = chain_node.UPSTREAM_URL
        chain_node.UPSTREAM_URL = "http://upstream"

    def tearDown(self) -> None:
        chain_node.UPSTREAM_URL = self._url
        super().tearDown()

    def test_follower_adopts_and_rebuilds_the_same_state(self) -> None:
        done = chain_node.follow_once(http=_Upstream(self.upstream_blocks))
        self.assertTrue(done["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], self.upstream_blocks[-1]["hash"])
        self.assertEqual(dict(chain_node._balances), self.upstream_balances)
        again = chain_node.follow_once(http=_Upstream(self.upstream_blocks))
        self.assertFalse(again["synced"])  # nothing new

    def test_follower_refuses_a_doctored_chain(self) -> None:
        bad = copy.deepcopy(self.upstream_blocks)
        bad[2]["pouw"]["work"][0]["payout_address"] = self.payer  # pay someone else
        with self.assertRaises(HTTPException):
            chain_node.follow_once(http=_Upstream(bad))
        self.assertEqual(chain_node._blocks[-1]["height"], 0)


class ForwardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._url = chain_node.UPSTREAM_URL
        chain_node.UPSTREAM_URL = "http://upstream/chain"
        self.seen: list[httpx.Request] = []
        real = httpx.AsyncClient

        self.down = False

        def handler(req: httpx.Request) -> httpx.Response:
            if self.down:
                raise httpx.ConnectError("down", request=req)
            self.seen.append(req)
            return httpx.Response(202, json={"from": "upstream", "path": req.url.path})

        def client(*a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real(*a, **kw)

        self.patch = mock.patch("httpx.AsyncClient", client)
        self.patch.start()
        self.client = TestClient(chain_node.app)

    def tearDown(self) -> None:
        self.patch.stop()
        chain_node.UPSTREAM_URL = self._url

    def test_work_goes_to_the_upstream_relay(self) -> None:
        r = self.client.post("/work/submit", json={"x": 1})
        self.assertEqual(r.status_code, 202)
        self.assertEqual(self.seen[-1].url.path, "/chain/work/relay")
        self.assertEqual(json.loads(self.seen[-1].content), {"x": 1})

    def test_holds_transfers_and_mempool_reads_are_forwarded(self) -> None:
        for method, path in (("POST", "/work/hold"), ("POST", "/work/release"), ("POST", "/tx/send"),
                             ("GET", "/wallet/nonce/addr"), ("GET", "/wallet/balance/addr")):
            r = self.client.request(method, path, json={} if method == "POST" else None)
            self.assertEqual(r.json()["path"], "/chain" + path, path)

    def test_chain_reads_stay_local(self) -> None:
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["follows"], "http://upstream/chain")
        self.client.get("/blocks")
        self.assertEqual(self.seen, [])

    def test_hash_locks_are_refused(self) -> None:
        r = self.client.post("/htlc/lock", json={})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.seen, [])

    def test_upstream_down_is_a_502(self) -> None:
        self.down = True
        r = self.client.post("/tx/send", json={})
        self.assertEqual(r.status_code, 502)


if __name__ == "__main__":
    unittest.main()
