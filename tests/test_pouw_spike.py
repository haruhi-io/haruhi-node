"""Phase 0: AI work → verify → reward."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gateway.orchestrator import Orchestrator
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.schemas import InferenceJob, JobResult
from validator.judge import JudgeValidator, quorum_from_votes
from haruhi_wallet.store import WalletStore


class PouwSpikeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.ledger = RewardLedger(Path(self.tmp.name) / "rewards.db")
        self.payout = WalletStore(Path(self.tmp.name) / "w.json").create("miner").address
        self.orch = Orchestrator(
            ledger=self.ledger,
            miner=MinerWorker(miner_id="miner-test", payout_address=self.payout),
            local_validators=[
                JudgeValidator(validator_id=f"v{i}") for i in range(1, 4)
            ],
            reward_atoms_fixed=1_000_000_000,
        )

    def tearDown(self) -> None:
        self.ledger.close()
        self.tmp.cleanup()

    def test_happy_path_settles_reward(self) -> None:
        job = InferenceJob(
            model_id="pouw-cpu-8b",
            prompt="What is useful proof of work for AI mining?",
        )
        result, attestation = self.orch.execute(job)
        self.assertTrue(attestation.quorum_passed)
        self.assertEqual(len(attestation.votes), 3)
        self.assertEqual(self.ledger.balance("miner-test"), 1_000_000_000)
        recent = self.ledger.recent(1)
        self.assertEqual(recent[0].job_id, job.job_id)
        self.assertEqual(recent[0].work_root, attestation.work_root())
        self.assertEqual(result.output_hash, JobResult.hash_output(result.output_text))

    def test_a_miner_without_a_payout_address_is_not_credited(self) -> None:
        # The gateway used to credit the miner id, an account no key can spend from.
        from gateway.orchestrator import ReceiptError
        self.orch.miner = MinerWorker(miner_id="miner-test", payout_address="")
        with self.assertRaisesRegex(ReceiptError, "not a valid haruhi address"):
            self.orch.execute(InferenceJob(model_id="pouw-cpu-8b", prompt="Who gets paid?"))
        self.assertEqual(self.ledger.balance("miner-test"), 0)

    def test_garbage_output_rejected(self) -> None:
        job = InferenceJob(model_id="pouw-cpu-8b", prompt="Explain decentralization.")
        garbage = JobResult.from_output(
            job_id=job.job_id,
            miner_id="evil",
            model_id=job.model_id,
            output_text="aaaa",
            tokens_generated=1,
            latency_ms=1.0,
        )
        votes = [JudgeValidator(validator_id=f"v{i}").evaluate(job, garbage) for i in range(3)]
        att = quorum_from_votes(job.job_id, "evil", garbage.output_hash, votes)
        self.assertFalse(att.quorum_passed)
        self.assertEqual(self.ledger.balance("evil"), 0)

    def test_hash_tamper_rejected(self) -> None:
        job = InferenceJob(model_id="pouw-cpu-8b", prompt="Hello world from PoUW.")
        result = MinerWorker(miner_id="miner-test").run_job(job)
        result.output_hash = "0" * 64
        vote = JudgeValidator().evaluate(job, result)
        self.assertFalse(vote.accept)
        self.assertIn("output_hash", vote.reason)


if __name__ == "__main__":
    unittest.main()