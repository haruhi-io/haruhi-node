"""Wind-down switches and published consensus settings (docs/FULL-NODE.md): GATEWAY_CLOSED / GATEWAY_NOTICE on the gateway,
HTLC_LOCKS_CLOSED and GET /consensus on the chain node, the follower's
consensus check, and scripts/consensus_env.py."""

from __future__ import annotations

import copy
import importlib.util
import shlex
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

import gateway.app as gateway_app
from chain import node as chain_node

from test_block_rate import _reset
from test_follower import FollowTests, _Resp, _Upstream
from test_gateway import GatewayEnv

ROOT = Path(__file__).resolve().parents[1]


def _load_consensus_env():
    spec = importlib.util.spec_from_file_location("consensus_env", ROOT / "scripts" / "consensus_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class GatewayClosedTests(GatewayEnv):
    def set(self, **values) -> None:
        for name, value in values.items():
            p = mock.patch.object(gateway_app, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_open_by_default(self) -> None:
        h = self.client.get("/health").json()
        self.assertFalse(h["closed"])
        self.assertIsNone(h["notice"])
        self.assertEqual(self.ask().status_code, 200)

    def test_notice_alone_changes_nothing_but_health(self) -> None:
        self.set(GATEWAY_NOTICE="closing 2027-02-01")
        self.assertEqual(self.client.get("/health").json()["notice"], "closing 2027-02-01")
        self.assertEqual(self.ask().status_code, 200)

    def test_closed_refuses_new_jobs_and_quotes(self) -> None:
        self.set(GATEWAY_CLOSED=True, GATEWAY_NOTICE="closing 2027-02-01")
        self.assertTrue(self.client.get("/health").json()["closed"])
        r = self.prepare(model="pouw-mock")
        self.assertEqual(r.status_code, 503, r.text)
        self.assertIn("gateway_closed", r.text)
        self.assertIn("closing 2027-02-01", r.text)
        q = self.client.post("/v1/quote", json={"model": "pouw-mock", "max_tokens": 50})
        self.assertEqual(q.status_code, 503, q.text)

    def test_a_job_prepared_before_closing_still_runs(self) -> None:
        r = self.prepare(model="pouw-mock")
        self.assertEqual(r.status_code, 200, r.text)
        self.set(GATEWAY_CLOSED=True)
        self.assertEqual(self.prepare(model="pouw-mock").status_code, 503)


class HtlcLocksClosedTests(unittest.TestCase):
    def test_new_locks_refused_when_closed(self) -> None:
        with mock.patch.object(chain_node, "HTLC_LOCKS_CLOSED", True):
            with self.assertRaises(HTTPException) as cm:
                chain_node.htlc_lock(mock.Mock(txid="ab" * 32))
        self.assertEqual(cm.exception.status_code, 503)
        self.assertIn("refunds", cm.exception.detail)


class ConsensusEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        self.client = TestClient(chain_node.app)

    def test_publishes_the_settings_and_a_hash(self) -> None:
        body = self.client.get("/consensus").json()
        s = body["settings"]
        for name in ("POUW_MAGIC", "SIGNED_WORK_FROM_HEIGHT", "FEE_REQUIRED_FROM_HEIGHT",
                     "BOOTSTRAP_VALIDATORS", "FOUNDER_ADDRESSES", "FOUNDER_CAP_FROM_HEIGHT",
                     "VALIDATOR_CAP_PERCENT", "CHECKPOINTS", "LOGIT_TOLERANCE"):
            self.assertIn(name, s)
        self.assertEqual(s["SIGNED_WORK_FROM_HEIGHT"], str(chain_node.SIGNED_WORK_FROM_HEIGHT))
        self.assertEqual(body["not_compared"], ["CHECKPOINTS"])
        self.assertEqual(len(body["sha256"]), 64)

    def test_hash_ignores_checkpoints(self) -> None:
        a = self.client.get("/consensus").json()["sha256"]
        with mock.patch.dict(chain_node.CHECKPOINTS, {5: "ab" * 32}):
            b = self.client.get("/consensus").json()
        self.assertEqual(a, b["sha256"])
        self.assertEqual(b["settings"]["CHECKPOINTS"], "5:" + "ab" * 32)

    def test_differences(self) -> None:
        mine = {"A": "1", "B": "2", "CHECKPOINTS": "1:x"}
        self.assertEqual(chain_node.consensus_differences(mine, {"A": "1", "B": "3", "CHECKPOINTS": ""}), ["B"])
        self.assertEqual(chain_node.consensus_differences(mine, {"A": "1"}), ["B"])


class _UpstreamWithConsensus(_Upstream):
    def __init__(self, blocks, settings) -> None:
        super().__init__(blocks)
        self.settings = settings

    def get(self, url, params=None, timeout=None):
        if url.endswith("/consensus"):
            return _Resp({"settings": self.settings})
        return super().get(url, params, timeout)


class FollowerConsensusTests(FollowTests):
    """FollowTests' chain, with an upstream that publishes /consensus."""

    def setUp(self) -> None:
        super().setUp()
        chain_node._consensus_checked = False
        self.addCleanup(setattr, chain_node, "_consensus_checked", False)

    def test_follows_when_settings_match(self) -> None:
        up = _UpstreamWithConsensus(self.upstream_blocks, chain_node.consensus_settings())
        self.assertTrue(chain_node.follow_once(http=up)["synced"])

    def test_refuses_to_follow_different_settings(self) -> None:
        theirs = {**chain_node.consensus_settings(), "SIGNED_WORK_FROM_HEIGHT": "7"}
        with self.assertRaises(HTTPException) as cm:
            chain_node.follow_once(http=_UpstreamWithConsensus(self.upstream_blocks, theirs))
        self.assertEqual(cm.exception.status_code, 409)
        self.assertIn("SIGNED_WORK_FROM_HEIGHT", cm.exception.detail)
        self.assertEqual(chain_node._blocks[-1]["height"], 0)

    def test_checkpoints_may_differ(self) -> None:
        theirs = {**chain_node.consensus_settings(), "CHECKPOINTS": "2:" + "cd" * 32}
        self.assertTrue(chain_node.follow_once(http=_UpstreamWithConsensus(self.upstream_blocks, theirs))["synced"])


class ConsensusEnvScriptTests(unittest.TestCase):
    def test_renders_an_env_file_a_shell_can_read(self) -> None:
        mod = _load_consensus_env()
        out = mod.render({"sha256": "f" * 64, "settings": {
            "BOOTSTRAP_VALIDATORS": "0:a,b;10:c", "SIGNED_WORK_FROM_HEIGHT": "55", "FOUNDER_ADDRESSES": ""}})
        lines = [ln for ln in out.splitlines() if not ln.startswith("#")]
        parsed = dict(ln.split("=", 1) for ln in lines)
        self.assertEqual(shlex.split(parsed["BOOTSTRAP_VALIDATORS"]), ["0:a,b;10:c"])
        self.assertEqual(parsed["SIGNED_WORK_FROM_HEIGHT"], "55")
        self.assertEqual(parsed["FOUNDER_ADDRESSES"], "")

    def test_refuses_odd_names_or_values(self) -> None:
        mod = _load_consensus_env()
        with self.assertRaises(ValueError):
            mod.render({"settings": {"A;rm": "1"}})
        with self.assertRaises(ValueError):
            mod.render({"settings": {"A": "1\nB=2"}})


class JudgingShareTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        self.addCleanup(_reset)
        tip = chain_node._blocks[-1]
        for i, voters in enumerate((["f1", "f2", "o1"], ["f1", "o1", "o2"]), start=1):
            chain_node._blocks.append({"height": tip["height"] + i, "hash": f"{i:064x}",
                                       "pouw": {"work": [{"votes": [{"validator_id": v} for v in voters]}]}})

    def test_counts_founder_and_outside_votes(self) -> None:
        with mock.patch.dict("os.environ", {"BOOTSTRAP_VALIDATORS": "f1,f2", "FOUNDER_ADDRESSES": ""}):
            body = TestClient(chain_node.app).get("/work/judging", params={"blocks": 10}).json()
        self.assertEqual((body["votes"], body["founder_votes"], body["outside_votes"]), (6, 3, 3))
        self.assertEqual(body["outside_validators"], 2)
        self.assertAlmostEqual(body["founder_share"], 0.5)

    def test_window_and_empty_chain(self) -> None:
        with mock.patch.dict("os.environ", {"BOOTSTRAP_VALIDATORS": "f1,f2", "FOUNDER_ADDRESSES": ""}):
            last = chain_node.work_judging(blocks=1)
            _reset()
            empty = chain_node.work_judging()
        self.assertEqual((last["blocks"], last["founder_votes"]), (1, 1))
        self.assertIsNone(empty["founder_share"])


del FollowTests  # run its tests once, in test_follower

if __name__ == "__main__":
    unittest.main()
