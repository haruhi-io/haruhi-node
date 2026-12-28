"""Block rate limit + work-split rewards + miners paid to their own address."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path

from fastapi import HTTPException

from chain import node as chain_node
from chain.burn_floor import WorkWindow
from chain.emission import reward_atoms
from gateway.orchestrator import Orchestrator
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.schemas import InferenceJob, PouwCommitment, ValidatorVote
from validator.judge import JudgeValidator, quorum_from_votes
from haruhi_wallet.store import WalletStore

INTERVAL = chain_node.BLOCK_INTERVAL_S


def _reset() -> None:
    chain_node._blocks[:] = [chain_node._genesis]
    chain_node._work_window = chain_node._new_window()
    chain_node._htlcs.clear()
    chain_node._open_locks.clear()
    chain_node._vwindow = chain_node.ValidatorWindow()
    chain_node._vwindow.push_block(chain_node._genesis)
    chain_node._held.clear()
    chain_node._bonds.clear()
    chain_node._unbonding.clear()
    chain_node._disputed.clear()
    chain_node._dispute_pool.clear()
    chain_node._job_heights.clear()
    chain_node._revealed.clear()
    chain_node._reveal_pool.clear()
    chain_node._held_pay.clear()
    chain_node._drawn = chain_node.drawn.DrawnBook()
    chain_node._batch_pool.clear()
    chain_node._proof_pool.clear()
    chain_node._balances.clear()
    chain_node._nonces.clear()
    chain_node._mempool.clear()
    chain_node._tx_index.clear()
    chain_node._pending_work.clear()
    chain_node.validator.seen_job_ids = set()


def work(addr: str, units: int = 100, miner: str = "m1", job_id: str | None = None):
    job_id = job_id or uuid.uuid4().hex
    votes = [ValidatorVote(job_id=job_id, validator_id=f"v{i}", accept=True, score=1.0) for i in range(3)]
    att = quorum_from_votes(job_id, miner, "ab" * 32, votes, payout_address=addr, work_units=units)
    com = PouwCommitment(
        job_id=job_id,
        job_commitment="cd" * 32,
        output_hash=att.output_hash,
        work_root=att.work_root(),
        miner_id=miner,
        validator_ids=[v.validator_id for v in votes],
        payout_address=addr,
        work_units=units,
    )
    return chain_node.SubmitWorkRequest(commitment=com, attestation=att)


def tip_time() -> int:
    return int(chain_node._blocks[-1]["time"])


class BlockRateTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        chain_node.AUTO_SEAL = False
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        store = WalletStore(Path(self.tmp.name) / "w.json")
        self.alice = store.create("alice").address
        self.bob = store.create("bob").address

    def tearDown(self) -> None:
        _reset()
        self.tmp.cleanup()

    def test_many_jobs_one_block_one_reward(self) -> None:
        for _ in range(100):
            chain_node.submit_work(work(self.alice))
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(len(block["pouw"]["work"]), 100)
        self.assertEqual(sum(chain_node._balances.values()), reward_atoms(1))
        # Immediately again: nothing left and too soon anyway.
        chain_node.submit_work(work(self.alice))
        self.assertIsNone(chain_node.seal_block(now=tip_time()))

    def test_waits_for_the_interval(self) -> None:
        chain_node.submit_work(work(self.alice))
        chain_node.seal_block(now=tip_time() + INTERVAL)
        chain_node.submit_work(work(self.alice))
        self.assertIsNone(chain_node.seal_block(now=tip_time() + INTERVAL - 1))
        self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))
        self.assertEqual(chain_node._blocks[-1]["height"], 2)

    def test_no_work_no_coins(self) -> None:
        # A block without jobs still seals (docs/BLOCKS-WITHOUT-JOBS.md) but mints nothing.
        block = chain_node.seal_block(now=10**9)
        self.assertEqual(block["height"], 1)
        self.assertEqual(block["tx"][0]["value_atoms"], 0)
        self.assertEqual(sum(chain_node._balances.values()), 0)

    def test_no_work_no_block_with_empty_blocks_off(self) -> None:
        old = chain_node.SEAL_EMPTY_BLOCKS
        chain_node.SEAL_EMPTY_BLOCKS = False
        try:
            self.assertIsNone(chain_node.seal_block(now=10**9))
        finally:
            chain_node.SEAL_EMPTY_BLOCKS = old
        self.assertEqual(chain_node._blocks[-1]["height"], 0)
        self.assertEqual(sum(chain_node._balances.values()), 0)

    def test_reward_split_by_work(self) -> None:
        chain_node.submit_work(work(self.alice, units=300))
        chain_node.submit_work(work(self.bob, units=100, miner="m2"))
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        total = reward_atoms(1)
        outs = {o["address"]: o["value_atoms"] for o in block["tx"][0]["outputs"]}
        self.assertEqual(sum(outs.values()), total)
        self.assertEqual(outs[self.bob], total // 4)
        self.assertEqual(outs[self.alice], total - total // 4)

    def test_self_dealing_is_capped_per_hour(self) -> None:
        """A job every second for an hour still yields at most 60 blocks."""
        start = tip_time() + INTERVAL
        for s in range(3600):
            chain_node.submit_work(work(self.alice, units=64))
            chain_node.seal_block(now=start + s)
        height = chain_node._blocks[-1]["height"]
        self.assertLessEqual(height, 3600 // INTERVAL + 1)
        self.assertEqual(sum(chain_node._balances.values()), sum(reward_atoms(h) for h in range(1, height + 1)))

    def test_rejects_replay_and_mismatch(self) -> None:
        req = work(self.alice, job_id="job-1")
        chain_node.submit_work(req)
        with self.assertRaises(HTTPException):
            chain_node.submit_work(req)  # same job queued twice
        chain_node.seal_block(now=tip_time() + INTERVAL)
        with self.assertRaises(HTTPException):
            chain_node.submit_work(work(self.alice, job_id="job-1"))  # already paid
        bad = work(self.alice)
        bad.commitment.payout_address = self.bob  # redirect the payout
        with self.assertRaises(HTTPException):
            chain_node.submit_work(bad)
        inflated = work(self.alice)
        inflated.attestation.work_units = 10**9  # no longer matches the work root
        inflated.commitment.work_units = 10**9
        with self.assertRaises(HTTPException):
            chain_node.submit_work(inflated)


class StoredBlockRuleTests(unittest.TestCase):
    """Load/sync re-checks every rule, so a doctored log or peer chain is refused."""

    def setUp(self) -> None:
        _reset()
        chain_node.AUTO_SEAL = False
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.log = Path(self.tmp.name) / "chain.jsonl"
        self._old = chain_node.CHAIN_DATA
        chain_node.CHAIN_DATA = str(self.log)
        store = WalletStore(Path(self.tmp.name) / "w.json")
        self.alice = store.create("alice").address
        self.bob = store.create("bob").address
        for _ in range(2):
            chain_node.submit_work(work(self.alice, units=300))
            chain_node.submit_work(work(self.bob, units=100, miner="m2"))
            chain_node.seal_block(now=tip_time() + INTERVAL)

    def tearDown(self) -> None:
        chain_node.CHAIN_DATA = self._old
        _reset()
        self.tmp.cleanup()

    def _doctor(self, fn) -> dict:
        lines = self.log.read_text().splitlines()
        b = json.loads(lines[0])
        fn(b)
        lines[0] = json.dumps(b)
        self.log.write_text("\n".join(lines) + "\n")
        _reset()
        return chain_node.load_chain(self.log)

    def test_clean_log_loads(self) -> None:
        _reset()
        self.assertEqual(chain_node.load_chain(self.log), {"height": 2, "dropped": 0})

    def test_moved_coins_rejected(self) -> None:
        def steal(b):
            outs = b["tx"][0]["outputs"]
            outs[0]["value_atoms"] += outs[1]["value_atoms"]
            outs[1]["value_atoms"] = 0
        self.assertEqual(self._doctor(steal)["height"], 0)

    def test_inflated_work_rejected(self) -> None:
        def inflate(b):
            b["pouw"]["work"][0]["work_units"] = 10**6
        self.assertEqual(self._doctor(inflate)["height"], 0)

    def test_early_timestamp_rejected(self) -> None:
        def rush(b):
            b["time"] = INTERVAL - 1
        self.assertEqual(self._doctor(rush)["height"], 0)


class OwnAddressTests(unittest.TestCase):
    def test_paid_to_miner_not_gateway(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        store = WalletStore(Path(tmp.name) / "w.json")
        miner_addr = store.create("miner").address
        gateway_addr = store.create("gateway").address
        old = os.environ.get("MINER_ADDRESS")
        os.environ["MINER_ADDRESS"] = gateway_addr  # the gateway's env must not matter
        try:
            ledger = RewardLedger(Path(tmp.name) / "r.db")
            orch = Orchestrator(
                ledger=ledger,
                miner=MinerWorker(miner_id="ext", payout_address=miner_addr),
                local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(3)],
                chain_client=None,
            )
            orch.chain.base_url = ""
            res, att = orch.execute(InferenceJob(model_id="pouw-mock", prompt="pay me", max_tokens=50))
            self.assertEqual(res.payout_address, miner_addr)
            self.assertEqual(att.payout_address, miner_addr)
            self.assertTrue(1 <= att.work_units <= 50)
            ledger.close()
        finally:
            if old is None:
                os.environ.pop("MINER_ADDRESS", None)
            else:
                os.environ["MINER_ADDRESS"] = old
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
