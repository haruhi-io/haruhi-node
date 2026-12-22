"""Requests paid in on-chain coins: burn floor, bootstrap height, and a gateway that never pays."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from chain import node as chain_node
from chain.burn_floor import WorkWindow
from chain.emission import reward_atoms
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer

from test_block_rate import _reset, tip_time, work

INTERVAL = chain_node.BLOCK_INTERVAL_S


class ChainPaymentTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        chain_node.AUTO_SEAL = False
        self._old = (chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.BURN_FLOOR_WORK_TARGET)
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 2
        chain_node.BURN_FLOOR_WORK_TARGET = 500_000_000  # floor = 10 atoms/unit near height 1
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.payer = self.store.create("payer").address
        self.miner = self.store.create("miner").address
        # Bootstrap block 1: unpaid work is allowed, and it funds the payer.
        chain_node.submit_work(work(self.payer, units=100))
        self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))
        self.funded = chain_node._balances[self.payer]

    def tearDown(self) -> None:
        chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.BURN_FLOOR_WORK_TARGET = self._old
        _reset()
        self.tmp.cleanup()

    def _pay(self, to: str, atoms: int, burn: int, nonce: int = 0):
        return build_signed_transfer(
            keypair=self.store.keypair("payer"),
            from_address=self.payer,
            to_address=to,
            atoms=atoms,
            fee_atoms=burn,
            nonce=nonce,
        )

    def test_payout_must_be_a_valid_address(self) -> None:
        # Rewards credit the string as given, so a miner id or a mangled address
        # would be an account no key can spend from.
        for bad in ("m-0123456789abcdef", " " + self.miner, self.miner.upper(), self.miner[:-1]):
            with self.subTest(bad), self.assertRaises(HTTPException) as cm:
                chain_node.submit_work(work(bad, units=10))
            self.assertEqual(cm.exception.status_code, 400)
            self.assertIn("valid haruhi address", cm.exception.detail)

    def test_miner_refuses_a_payout_that_is_not_an_address(self) -> None:
        from miner.worker import MinerWorker
        self.assertEqual(MinerWorker(miner_id="m", payout_address=self.miner).payout_address, self.miner)
        with self.assertRaises(ValueError):
            _ = MinerWorker(miner_id="m", payout_address="m-0123456789abcdef").payout_address

    def test_unpaid_work_refused_after_bootstrap(self) -> None:
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_work(work(self.miner, units=50))
        self.assertEqual(cm.exception.status_code, 402)

    def test_paid_work_pays_miner_and_burns(self) -> None:
        req = work(self.miner, units=50)
        req.payment = self._pay(self.miner, atoms=20_000, burn=5_000)
        chain_node.submit_work(req)
        # A paid block with less than the median work mints only its share.
        reward = chain_node.block_reward_atoms(2, 50)
        self.assertLess(reward, reward_atoms(2))
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(block["pouw"]["work"][0]["payment_txid"], req.payment.txid)
        self.assertEqual(block["tx"][0]["value_atoms"], reward)
        self.assertEqual(chain_node._balances[self.miner], reward + 20_000)
        self.assertEqual(chain_node._balances[self.payer], self.funded - 25_000)
        burned = reward_atoms(1) + reward - sum(chain_node._balances.values())
        self.assertEqual(burned, 5_000)

    def test_burn_below_floor_refused(self) -> None:
        req = work(self.miner, units=50)  # floor = 500 atoms
        req.payment = self._pay(self.miner, atoms=20_000, burn=499)
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_work(req)
        self.assertEqual(cm.exception.status_code, 402)

    def test_payment_to_someone_else_refused(self) -> None:
        other = self.store.create("other").address
        req = work(self.miner, units=50)
        req.payment = self._pay(other, atoms=20_000, burn=5_000)
        with self.assertRaises(HTTPException):
            chain_node.submit_work(req)

    def test_many_payments_in_one_interval(self) -> None:
        for n in range(5):
            req = work(self.miner, units=10)
            req.payment = self._pay(self.miner, atoms=1_000, burn=1_000, nonce=n)
            chain_node.submit_work(req)
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(len(block["pouw"]["work"]), 5)
        self.assertEqual(chain_node._nonces[self.payer], 5)

    def test_cannot_overspend_through_the_mempool(self) -> None:
        req = work(self.miner, units=10)
        req.payment = self._pay(self.miner, atoms=self.funded - 1_000, burn=1_000)
        chain_node.submit_work(req)
        req2 = work(self.miner, units=10)
        req2.payment = self._pay(self.miner, atoms=1_000, burn=1_000, nonce=1)
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_work(req2)
        self.assertEqual(cm.exception.status_code, 402)

    def test_failed_payment_drops_work_and_mints_nothing(self) -> None:
        req = work(self.miner, units=10)
        req.payment = self._pay(self.miner, atoms=1_000, burn=1_000)
        chain_node.submit_work(req)
        chain_node._balances[self.payer] = 0  # funds gone before the block
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        # The block still seals (docs/BLOCKS-WITHOUT-JOBS.md), without the job and minting nothing.
        self.assertEqual((block["height"], block["pouw"]["work"]), (2, []))
        self.assertEqual(block["tx"][0]["value_atoms"], 0)
        self.assertEqual(chain_node._pending_work, [])
        self.assertEqual(chain_node._mempool, {})
        self.assertNotIn(self.miner, chain_node._balances)

    def test_stored_unpaid_block_after_bootstrap_is_rejected(self) -> None:
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9  # seal an unpaid block 2...
        chain_node.submit_work(work(self.miner, units=10))
        b2 = chain_node.seal_block(now=tip_time() + INTERVAL)
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 2  # ...that the real rule forbids
        self.assertFalse(chain_node._link_ok(chain_node._blocks[1], b2))


class GatewayNeverPaysTests(unittest.TestCase):
    """Orchestrator + live chain node over HTTP: the gateway has no wallet, so
    once the chain requires payment, work nobody paid for is refused."""

    def setUp(self) -> None:
        from gateway.chain_client import ChainClient
        from gateway.orchestrator import Orchestrator
        from ledger.rewards import RewardLedger
        from miner.worker import MinerWorker
        from validator.judge import JudgeValidator

        from test_transfers import _Server

        _reset()
        chain_node.AUTO_SEAL = False
        self._old = (chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.BURN_FLOOR_WORK_TARGET)
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 2
        chain_node.BURN_FLOOR_WORK_TARGET = 500_000_000  # floor = 10 atoms/unit near height 1
        self.base = "http://127.0.0.1:18335"
        self.srv = _Server(chain_node.app, 18335)
        self.srv.start()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        wpath = Path(self.tmp.name) / "w.json"
        store = WalletStore(wpath)
        self.gw = store.create("gateway").address
        self.miner = store.create("miner").address
        self.ledger = RewardLedger(Path(self.tmp.name) / "r.db")
        self.worker = MinerWorker(miner_id="m-e2e", payout_address=self.gw)
        self.orch = Orchestrator(
            ledger=self.ledger,
            miner=self.worker,
            local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(3)],
            chain_client=ChainClient(self.base),
        )

    def tearDown(self) -> None:
        self.srv.stop()
        self.ledger.close()
        chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.BURN_FLOOR_WORK_TARGET = self._old
        _reset()
        self.tmp.cleanup()

    def _job(self, charge: int):
        from proto.schemas import InferenceJob

        return InferenceJob(
            model_id="pouw-mock",
            prompt="Explain why paid requests burn part of their fee on chain.",
            max_tokens=64,
            escrow_atoms=charge,
        )

    def test_unpaid_work_lands_only_during_bootstrap(self) -> None:
        from gateway.chain_client import ChainSubmitError

        self.orch.execute(self._job(0))  # height 1 takes unpaid work
        chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(chain_node._balances[self.gw], reward_atoms(1))

        # From height 2 the chain wants a payment, and the gateway adds none of its own.
        self.worker._payout_address = self.miner
        with self.assertRaises(ChainSubmitError):
            self.orch.execute(self._job(25_000))
        self.assertEqual(chain_node.seal_block(now=tip_time() + INTERVAL)["pouw"]["work"], [])
        self.assertNotIn(self.miner, chain_node._balances)
        self.assertEqual(chain_node._balances[self.gw], reward_atoms(1))


class BurnFloorTests(unittest.TestCase):
    """The floor is ceil(reward(work height) / median work per block); an empty
    window counts as BURN_FLOOR_WORK_TARGET (the bootstrap) per block."""

    def setUp(self) -> None:
        self.empty = WorkWindow(chain_node.BURN_FLOOR_WINDOW_BLOCKS)

    def floor_at(self, work_height: int) -> int:
        """The floor for the `work_height`-th block with work, the window still at bootstrap."""
        w = WorkWindow(chain_node.BURN_FLOOR_WINDOW_BLOCKS)
        w.work_height = work_height - 1
        return chain_node.burn_floor_per_unit(work_height, w)

    def test_default_floor_at_launch_and_tail(self) -> None:
        self.assertEqual(chain_node.BURN_FLOOR_WORK_TARGET, 1_000)
        self.assertEqual(chain_node.burn_floor_per_unit(1, self.empty), 5_000_000)  # 50 coins / 1,000
        late = 10_000_000  # deep in the tail: 0.5 coin reward
        self.assertEqual(reward_atoms(late), 50_000_000)
        self.assertEqual(self.floor_at(late), 50_000)

    def test_floor_never_rises_as_emission_decays(self) -> None:
        heights = [1, 1_000, 100_000, 210_000, 500_000, 2_000_000]
        floors = [self.floor_at(h) for h in heights]
        self.assertEqual(floors, sorted(floors, reverse=True))
        self.assertAlmostEqual(self.floor_at(210_000) / self.floor_at(1), 0.5, delta=0.02)

    def test_floor_follows_the_work_height_not_the_height(self) -> None:
        # A million blocks without jobs leave the schedule where it was.
        self.assertEqual(chain_node.burn_floor_per_unit(1_000_000, self.empty), self.floor_at(1))

    def test_floor_follows_real_work(self) -> None:
        w = WorkWindow(chain_node.BURN_FLOOR_WINDOW_BLOCKS)
        for _ in range(chain_node.BURN_FLOOR_WINDOW_BLOCKS):
            w.push(5_000)  # a full day of busier blocks
        self.assertEqual(chain_node.burn_floor_per_unit(1, w), 1_000_000)  # 50 coins / 5,000

    def test_gateway_min_charge_covers_floor(self) -> None:
        from gateway.payer import min_charge_for, split_charge

        charge = min_charge_for(5_000, 256, 1000)
        self.assertEqual(charge, 5_000 * 256 * 11 // 10)  # the floor, plus a 10% tip
        to_miner, burn = split_charge(charge, 256, 5_000)
        self.assertEqual((to_miner, burn), (5_000 * 256 // 10, 5_000 * 256))
        self.assertEqual(min_charge_for(5_000, 256, 0), 5_000 * 256 + 1)  # no tip: still 1 atom
        # A miner that asks more keeps all of it; the burn stays at the floor.
        self.assertEqual(split_charge(2 * charge, 256, 5_000), (2 * charge - 5_000 * 256, 5_000 * 256))


if __name__ == "__main__":
    unittest.main()
