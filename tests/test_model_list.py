"""The chain's model list (MODEL_LIST) and check rates by pay at risk (SPOT_RISK_FROM_HEIGHT)."""

import copy
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

import chain.committee as committee_mod
import chain.node as chain_node
import test_spot_checks
from test_validator_econ import BOND, _set

ROOT = Path(__file__).resolve().parent.parent


def model_list(raw: str):
    return mock.patch.dict(os.environ, {"MODEL_LIST": raw})


class ModelListFormatTests(unittest.TestCase):
    def test_lists_replace_each_other_by_height(self) -> None:
        digest = "sha256:" + "ab" * 32
        with model_list(f"0|a=1,e=1/embed; 10|a=3,{digest}=2"):
            self.assertEqual(committee_mod.listed_models(9), {"a": ("text", 1), "e": ("embed", 1)})
            self.assertEqual(committee_mod.listed_models(10), {"a": ("text", 3), digest: ("text", 2)})
        with model_list("5|a=1"):
            self.assertIsNone(committee_mod.listed_models(4))
        with model_list(""):
            self.assertIsNone(committee_mod.listed_models(10**9))

    def test_a_malformed_list_is_refused(self) -> None:
        for raw in ("a=1", "0|", "0|a", "0|a=0", "0|a=33", "0|a=1/image", "0|a=1,a=2", "5|a=1;5|b=1", "x|a=1"):
            with self.subTest(raw), self.assertRaises(ValueError):
                committee_mod.parse_model_list(raw)

    def test_the_catalog_fits_the_format(self) -> None:
        import json
        models = json.loads((ROOT / "config/model_registry.json").read_text("utf-8"))["models"]
        raw = "0|" + ",".join(f"{m['model_id']}={m['work_weight']}" + ("/embed" if m.get("job_kind") == "embed" else "")
                              for m in models)
        self.assertEqual(len(committee_mod.parse_model_list(raw)[0][1]), len(models))


class SettingsTests(unittest.TestCase):
    def test_nothing_is_published_until_they_are_set(self) -> None:
        # So a node running this code still agrees with one from before it.
        with model_list(""):
            before = chain_node.consensus_settings()
        self.assertFalse({"MODEL_LIST", "SPOT_RISK_FROM_HEIGHT"} & set(before))
        with model_list("0|a=1"), mock.patch.object(committee_mod, "SPOT_RISK_FROM_HEIGHT", 7):
            after = chain_node.consensus_settings()
        self.assertEqual(chain_node.consensus_differences(before, after), ["MODEL_LIST", "SPOT_RISK_FROM_HEIGHT"])

    def test_a_bad_setting_stops_the_node(self) -> None:
        for env in ({"MODEL_LIST": "nonsense"}, {"SPOT_RISK_FROM_HEIGHT": "5"}):
            with self.subTest(env):
                r = subprocess.run([sys.executable, "-c", "import chain.node"], cwd=ROOT, capture_output=True,
                                   env={**os.environ, **env})
                self.assertNotEqual(r.returncode, 0)


class RiskRateTests(unittest.TestCase):
    def test_the_rate_follows_pay_against_deposit(self) -> None:
        self.assertEqual(committee_mod.risk_bps(5, 0), 10_000)  # no deposit: every job
        self.assertEqual(committee_mod.risk_bps(0, 0), 10_000)
        self.assertEqual(committee_mod.risk_bps(100, 200), 5_000)  # half the deposit is what a conviction takes
        self.assertEqual(committee_mod.risk_bps(1, 10**9), 500)  # never under SPOT_CHECK_PERCENT
        self.assertEqual(committee_mod.risk_bps(1, 5), 3_334)  # rounded up


class _RiskEnv(test_spot_checks.ChainSpotTests):
    """The spot-check chain with rates by risk from block 4."""

    PERCENT = 5  # the default floor; at the parent's 100 every rate would be 100%

    def setUp(self) -> None:
        super().setUp()
        self.risk = _set("SPOT_RISK_FROM_HEIGHT", 4)
        for p in self.risk:
            p.start()

    def tearDown(self) -> None:
        for p in self.risk:
            p.stop()
        super().tearDown()


# Only the new tests here: the inherited ones run in test_spot_checks at the flat rate.
for _name in [n for n in dir(test_spot_checks.ChainSpotTests) if n.startswith("test_")]:
    setattr(_RiskEnv, _name, None)


class RiskChainTests(_RiskEnv):
    def rates(self, block: dict) -> dict:
        return block["tx"][0]["check_bps"]

    def expected(self, block: dict, pay: int) -> int:
        share = sum(o["value_atoms"] for o in block["tx"][0]["outputs"]
                    if o["address"] == self.miner_addr and not o.get("validator"))
        return committee_mod.risk_bps(share + pay, BOND)

    def test_a_block_records_each_miners_rate(self) -> None:
        self.record(pay=5_000)
        block = self.seal()
        rate = self.expected(block, 5_000)
        self.assertTrue(500 < rate < 10_000, rate)  # neither the floor nor every job
        self.assertEqual(self.rates(block), {self.miner_addr: rate})
        self.assertTrue(self.valid(block))

    def test_a_miner_without_a_deposit_has_every_job_checked(self) -> None:
        chain_node._bonds.pop(self.miner_addr)
        job, _ = self.record()
        block = self.seal()
        self.assertEqual(self.rates(block), {self.miner_addr: 10_000})
        self.record(worker=self.other)
        self.seal()
        self.assertTrue(chain_node.work_job(job.job_id)["spot"]["selected"])

    def test_the_recorded_rate_decides_who_is_selected(self) -> None:
        job, _ = self.record()
        block = self.seal()
        entry, seed = block["pouw"]["work"][0], "00" * 32
        n = next(b for b in range(1, 10_001) if committee_mod.selected_bps(seed, job.job_id, b))
        self.assertFalse(committee_mod.spot_selected(entry, seed, {self.miner_addr: n - 1}))
        self.assertTrue(committee_mod.spot_selected(entry, seed, {self.miner_addr: n}))

    def test_blocks_replay_to_the_same_state(self) -> None:
        for _ in range(3):
            self.record(pay=5_000)
            self.seal()
            self.worker.post_due_reveals("http://chain", self.http)
        self.filler()
        before = (dict(chain_node._balances), [dict(e) for e in chain_node._held_pay], dict(chain_node._bonds))
        for b in chain_node._blocks[4:]:
            self.assertTrue(self.valid(b), b["height"])
        # A deposit in this test chain comes from its own blocks, so a rebuild finds it again.
        chain_node._rebuild_state_locked()
        after = (dict(chain_node._balances), [dict(e) for e in chain_node._held_pay], dict(chain_node._bonds))
        self.assertEqual(before[0], after[0])
        self.assertEqual(sorted(map(str, before[1])), sorted(map(str, after[1])))
        self.assertEqual(before[2], after[2])

    def test_a_block_with_a_wrong_rate_is_refused(self) -> None:
        self.record(pay=5_000)
        block = self.seal()
        right = self.rates(block)[self.miner_addr]
        # Malformed: refused on sight. A lower but well-formed one: refused when applied.
        for bad in (None, {}, {self.miner_addr: 499}, {self.miner_addr: 10_001}, {self.miner_addr: float(right)},
                    {self.miner_addr: right, self.other_addr: 500}):
            fake = copy.deepcopy(block)
            fake["tx"][0]["check_bps"] = bad
            work = fake["pouw"]["work"]
            self.assertFalse(committee_mod.check_rates_well_formed(fake, work), bad)
        fake = copy.deepcopy(block)
        del fake["tx"][0]["check_bps"]
        self.assertFalse(committee_mod.check_rates_well_formed(fake, fake["pouw"]["work"]))
        fake["tx"][0]["check_bps"] = {self.miner_addr: right - 1}
        self.assertTrue(committee_mod.check_rates_well_formed(fake, fake["pouw"]["work"]))
        chain_node._blocks[4] = fake
        try:
            with self.assertRaisesRegex(ValueError, "check rates"):
                chain_node._rebuild_state_locked()
        finally:
            chain_node._blocks[4] = block
            chain_node._rebuild_state_locked()

    def test_a_silent_miner_without_a_deposit_loses_the_job(self) -> None:
        chain_node._bonds.pop(self.miner_addr)
        payer = chain_node._balances[self.payer]
        self.record(cheat=True, pay=5_000)
        self.seal()
        blocks = [self.filler() for _ in range(4)]
        self.assertTrue(any(t.get("noreveal") for b in blocks for t in b["tx"]))
        self.assertEqual(chain_node._balances[self.payer], payer - 5_000)  # refunded; the burn stays burned


class ModelListChainTests(_RiskEnv):
    def test_unlisted_models_and_wrong_kinds_are_refused(self) -> None:
        for raw, why in (("0|other=1", "not on this network's model list"),
                         ("0|pouw-mock=1/embed", "listed for embed jobs")):
            with self.subTest(raw), model_list(raw), self.assertRaises(HTTPException) as cm:
                self.record()
            self.assertIn(why, str(cm.exception.detail))

    def test_a_listed_model_counts_at_its_own_weight_only(self) -> None:
        with model_list("0|pouw-mock=1"):
            self.record()
            self.assertEqual(len(self.seal()["pouw"]["work"]), 1)
            self.assertEqual(chain_node.pending_work()["models"], {"pouw-mock": {"job_kind": "text", "work_weight": 1}})

            def triple(att) -> None:
                att.work_units *= 3
            with self.assertRaises(HTTPException) as cm:
                self.record(tweak=triple)
            self.assertIn("work units from", str(cm.exception.detail))
        self.record(tweak=triple)  # without a list the chain believes any weight up to 32

    def test_a_job_started_before_a_list_still_counts(self) -> None:
        tip = chain_node._blocks[-1]["height"]
        with model_list(f"{tip + 1}|other=1"):
            self.record()
            self.assertEqual(len(self.seal()["pouw"]["work"]), 1)


class MarketListTests(unittest.TestCase):
    def test_the_gateway_offers_only_listed_models_at_the_chains_weight(self) -> None:
        from gateway.market import CapacityMarket
        m = CapacityMarket(ROOT / "config/model_registry.json", miner_urls=[])
        self.assertEqual(m.spec("pouw-cpu-8b").work_weight, 3)
        self.assertIsNotNone(m.spec("sha256:" + "ab" * 32))
        m.listed = {"pouw-cpu-8b": 4}
        self.assertEqual(m.spec("pouw-cpu-8b").work_weight, 4)
        self.assertIsNone(m.spec("tinyllama-1.1b-q4"))
        self.assertIsNone(m.spec("sha256:" + "ab" * 32))
        q = m.match("tinyllama-1.1b-q4", 32)
        self.assertEqual((q.matched, q.error), (False, "unknown_model"))
        self.assertIn("model list", q.reason)


if __name__ == "__main__":
    unittest.main()
