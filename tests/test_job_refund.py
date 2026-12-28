"""A job burns what it used; the rest of the burn goes back to the payer."""

from __future__ import annotations

import copy
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from chain import node as chain_node
from gateway import app as gateway_app
from haruhi_wallet.tx import build_signed_transfer
from proto.schemas import memo_priority, priority_memo
from test_block_rate import _reset, tip_time, work
from test_gateway import HI, GatewayEnv
from test_selfpay import _ChainEnv
from wallet.selfpay import SelfPayRefused, check_request, sign_request

INTERVAL = chain_node.BLOCK_INTERVAL_S
TIP = 20_000


def seal() -> dict:
    block = chain_node.seal_block(now=tip_time() + INTERVAL)
    assert block is not None
    return block


class MemoTests(unittest.TestCase):
    def test_only_the_one_spelling_counts(self) -> None:
        self.assertEqual(memo_priority(priority_memo(40_000)), 40_000)
        self.assertEqual((priority_memo(0), priority_memo(-5)), ("", ""))
        for memo in ("", "hello", "priority:", "priority:0", "priority:007", "priority:-5", "priority:1.5",
                     "priority: 5", "priority:5 ", "Priority:5", "priority:٥", "priority:5:5", "priority"):
            self.assertEqual(memo_priority(memo), 0, memo)


class RefundEnv(_ChainEnv):
    FROM = 0

    def setUp(self) -> None:
        super().setUp()
        self.log = Path(self.tmp.name) / "chain.jsonl"
        p = mock.patch.object(chain_node, "JOB_REFUND_FROM_HEIGHT", self.FROM)
        p.start()
        self.addCleanup(p.stop)

    def job(self, units: int, fee: int, memo: str = "", nonce: int = 0) -> dict:
        req = work(self.miner, units=units)
        req.payment = build_signed_transfer(
            keypair=self.store.keypair("payer"), from_address=self.payer, to_address=self.miner,
            atoms=TIP, fee_atoms=fee, nonce=nonce, memo=memo)
        return chain_node.submit_work(req)

    def balance(self, address: str) -> int:
        return chain_node._balances.get(address, 0)

    def floor(self) -> int:
        return chain_node.pending_work()["min_burn_atoms_per_unit"]


class ChainRefundTests(RefundEnv):
    def test_what_the_job_did_not_use_comes_back(self) -> None:
        burn = self.floor() * 200
        self.assertGreater(burn, chain_node.MIN_TX_FEE_ATOMS)
        got = self.job(200, fee=burn + 7_777)
        self.assertEqual(got["returned"]["atoms"], 7_777)
        block = seal()
        self.assertEqual(self.balance(self.payer), self.funded - TIP - burn)
        self.assertEqual(self.balance(self.miner), TIP + block["tx"][0]["value_atoms"])  # the miner's part is whole
        row = chain_node.wallet_history(self.payer)["txs"][0]
        self.assertEqual((row["fee_atoms"], row["returned_atoms"]), (burn + 7_777, 7_777))
        self.assertTrue(chain_node.pending_work()["returns_unused_burn"])

    def test_paying_yourself_still_never_gains(self) -> None:
        for i, units in enumerate((200, 500, 1_000)):
            before = chain_node.supply()["exists_atoms"]
            self.job(units, fee=10**7, nonce=i)
            seal()
            self.assertLessEqual(chain_node.supply()["exists_atoms"], before)

    def test_a_priority_is_burned_in_full(self) -> None:
        burn = self.floor() * 200
        self.job(200, fee=burn + 5_000 + 40_000, memo=priority_memo(40_000))
        seal()
        self.assertEqual(self.balance(self.payer), self.funded - TIP - burn - 40_000)

    def test_a_priority_larger_than_the_fee_burns_the_fee_and_no_more(self) -> None:
        fee = self.floor() * 200 + 10
        self.assertNotIn("returned", self.job(200, fee=fee, memo=priority_memo(10**12)))
        seal()
        self.assertEqual(self.balance(self.payer), self.funded - TIP - fee)

    def test_the_least_transfer_fee_is_always_burned(self) -> None:
        self.assertLess(self.floor(), chain_node.MIN_TX_FEE_ATOMS)
        self.job(1, fee=50_000)
        seal()
        self.assertEqual(self.balance(self.payer), self.funded - TIP - chain_node.MIN_TX_FEE_ATOMS)

    def test_too_small_a_burn_is_still_refused(self) -> None:
        with self.assertRaises(HTTPException):
            self.job(200, fee=self.floor() * 200 - 1)

    def test_a_plain_transfer_gets_nothing_back(self) -> None:
        chain_node.tx_send(build_signed_transfer(
            keypair=self.store.keypair("payer"), from_address=self.payer, to_address=self.miner,
            atoms=TIP, fee_atoms=50_000, nonce=0))
        seal()
        self.assertEqual(self.balance(self.payer), self.funded - TIP - 50_000)
        self.assertNotIn("returned_atoms", chain_node.wallet_history(self.payer)["txs"][0])

    def test_two_jobs_in_a_block_each_get_their_own(self) -> None:
        burn = self.floor()
        self.job(200, fee=burn * 200 + 1_000)
        self.job(300, fee=burn * 300 + 2_000, nonce=1)
        seal()
        self.assertEqual(self.balance(self.payer), self.funded - 2 * TIP - burn * 500)

    def test_a_replay_and_a_sync_reach_the_same_state(self) -> None:
        for i, units in enumerate((200, 700, 50)):
            self.job(units, fee=100_000, memo=priority_memo(i * 1_000), nonce=i)
            seal()
        state = (chain_node.supply(), dict(chain_node._balances), chain_node.wallet_history(self.payer))
        blocks = [copy.deepcopy(chain_node._blocks[i]) for i in range(len(chain_node._blocks))]
        with chain_node._chain_lock:
            chain_node._rebuild_state_locked()
        self.assertEqual((chain_node.supply(), dict(chain_node._balances), chain_node.wallet_history(self.payer)), state)
        _reset()
        chain_node._extend_locked(blocks[1:])
        self.assertEqual((chain_node.supply(), dict(chain_node._balances), chain_node.wallet_history(self.payer)), state)

    def test_with_held_pay_and_a_supply_following_price(self) -> None:
        with mock.patch.object(chain_node, "SPOT_CHECK_FROM_HEIGHT", 0), \
                mock.patch.object(chain_node, "SUPPLY_PRICE_FROM_HEIGHT", 2):
            self.job(200, fee=100_000)
            block = seal()
            self.assertEqual(block["tx"][0]["exists_atoms"], chain_node.supply()["exists_atoms"])
            self.assertEqual(self.balance(self.miner), 0)  # held
            self.assertGreater(self.balance(self.payer), self.funded - TIP - 100_000)  # not held


class HeightTests(RefundEnv):
    FROM = 3

    def test_it_starts_at_the_height_set(self) -> None:
        self.assertNotIn("returned", self.job(200, fee=50_000))
        self.assertFalse(chain_node.pending_work()["returns_unused_burn"])
        seal()
        self.assertEqual(self.balance(self.payer), self.funded - TIP - 50_000)
        left = self.balance(self.payer)
        self.assertIn("returned", self.job(200, fee=50_000, nonce=1))
        seal()
        self.assertGreater(self.balance(self.payer), left - TIP - 50_000)


class SettingTests(unittest.TestCase):
    def test_published_only_once_set(self) -> None:
        self.assertNotIn("JOB_REFUND_FROM_HEIGHT", chain_node.consensus_settings())
        with mock.patch.object(chain_node, "JOB_REFUND_FROM_HEIGHT", 0):
            self.assertEqual(chain_node.consensus_settings()["JOB_REFUND_FROM_HEIGHT"], "0")


class GatewayRefundTests(GatewayEnv):
    """Through the gateway and the wallet: the quote is the most it can cost."""

    PRIORITY = 40_000

    def turn_on(self) -> None:
        p = mock.patch.object(chain_node, "JOB_REFUND_FROM_HEIGHT", 0)
        p.start()
        self.addCleanup(p.stop)

    def run_one(self, priority: int = 0, memo: str | None = None):
        prepared = self.prepare(model="pouw-mock", max_tokens=2_000, priority_atoms=priority).json()
        pay = check_request(prepared, address=self.payer, messages=HI, model="pouw-mock", max_tokens=2_000,
                            temperature=0.7, max_atoms=10**12, priority_atoms=priority)
        if memo is not None:
            pay = {**pay, "memo": memo}
        tx = sign_request(pay, self.store.keypair("payer"))
        return prepared, self.client.post(f"/v1/jobs/{prepared['job_id']}/run", json={"payment": tx.model_dump()})

    def test_the_answer_says_what_it_really_cost(self) -> None:
        self.turn_on()
        for priority in (0, self.PRIORITY):
            with self.subTest(priority):
                before = chain_node._balances[self.payer]
                prepared, r = self.run_one(priority)
                self.assertEqual(r.status_code, 200, r.text)
                p = r.json()["pouw"]
                self.assertGreater(p["returned_atoms"], 0)
                self.assertGreaterEqual(p["fee_burned_atoms"], priority)
                self.assertEqual(p["charged_atoms"] + p["returned_atoms"], prepared["price"]["total_atoms"])
                seal()
                self.assertEqual(before - chain_node._balances[self.payer], p["charged_atoms"])

    def test_a_payment_without_its_priority_memo_is_refused(self) -> None:
        self.turn_on()
        _, r = self.run_one(self.PRIORITY, memo="")
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (400, "payment_mismatch"))

    def test_the_wallet_signs_no_memo_it_did_not_ask_for(self) -> None:
        self.turn_on()
        prepared = self.prepare(model="pouw-mock", priority_atoms=self.PRIORITY).json()
        ask = dict(address=self.payer, messages=HI, model="pouw-mock", max_tokens=50, temperature=0.7, max_atoms=10**12)
        for wrong in (0, self.PRIORITY - 1):
            with self.assertRaises(SelfPayRefused):
                check_request(prepared, **ask, priority_atoms=wrong)
        check_request(prepared, **ask, priority_atoms=self.PRIORITY)

    def test_switched_off_nothing_changes(self) -> None:
        prepared, r = self.run_one(self.PRIORITY)
        self.assertNotIn("memo", prepared["payment"])
        p = r.json()["pouw"]
        self.assertEqual((p["returned_atoms"], p["charged_atoms"]), (0, prepared["price"]["total_atoms"]))
        self.assertEqual(p["fee_burned_atoms"], prepared["price"]["burn_atoms"])

    def test_another_jobs_refund_is_not_reported(self) -> None:
        self.turn_on()
        tx = build_signed_transfer(keypair=self.store.keypair("payer"), from_address=self.payer,
                                   to_address=self.miner, atoms=1, fee_atoms=1_000, nonce=0)
        with mock.patch.object(gateway_app.orchestrator, "last_chain_submit", {"returned": {"txid": "x", "atoms": 9}}):
            self.assertEqual(gateway_app._returned(tx), 0)


if __name__ == "__main__":
    unittest.main()
