"""Phase 2: PoUW coinbase eligibility."""

from __future__ import annotations

import time
import unittest

from chain.consensus import BlockTemplate, PouwBlockValidator
from chain.emission import reward_atoms
from proto.schemas import Attestation, PouwCommitment, ValidatorVote
from validator.judge import quorum_from_votes


def _attestation(job_id: str = "job-1", miner: str = "miner-1", ok: bool = True) -> Attestation:
    votes = [
        ValidatorVote(
            job_id=job_id,
            validator_id=f"validator-{i}",
            accept=ok,
            score=1.0 if ok else 0.0,
            reason="ok" if ok else "bad",
        )
        for i in range(1, 4)
    ]
    return quorum_from_votes(job_id, miner, "ab" * 32, votes)


class ConsensusTests(unittest.TestCase):
    def test_valid_block_accepted(self) -> None:
        att = _attestation()
        height = 1
        commitment = PouwCommitment(
            job_id=att.job_id,
            job_commitment="cd" * 32,
            output_hash=att.output_hash,
            work_root=att.work_root(),
            miner_id=att.miner_id,
            validator_ids=["validator-1", "validator-2", "validator-3"],
        )
        block = BlockTemplate(
            height=height,
            prev_hash="00" * 32,
            commitment=commitment,
            coinbase_atoms=reward_atoms(height),
            timestamp=time.time(),
        )
        result = PouwBlockValidator().validate(block, att)
        self.assertTrue(result.valid, result.errors)

    def test_rejected_quorum_cannot_mint(self) -> None:
        att = _attestation(ok=False)
        height = 2
        commitment = PouwCommitment(
            job_id=att.job_id,
            job_commitment="cd" * 32,
            output_hash=att.output_hash,
            work_root=att.work_root(),
            miner_id=att.miner_id,
            validator_ids=["validator-1", "validator-2", "validator-3"],
        )
        block = BlockTemplate(
            height=height,
            prev_hash="00" * 32,
            commitment=commitment,
            coinbase_atoms=reward_atoms(height),
            timestamp=time.time(),
        )
        result = PouwBlockValidator().validate(block, att)
        self.assertFalse(result.valid)
        self.assertTrue(any("quorum" in e for e in result.errors))

    def test_wrong_subsidy_rejected(self) -> None:
        att = _attestation(job_id="job-sub")
        commitment = PouwCommitment(
            job_id=att.job_id,
            job_commitment="cd" * 32,
            output_hash=att.output_hash,
            work_root=att.work_root(),
            miner_id=att.miner_id,
            validator_ids=["validator-1", "validator-2", "validator-3"],
        )
        block = BlockTemplate(
            height=1,
            prev_hash="00" * 32,
            commitment=commitment,
            coinbase_atoms=1,
            timestamp=time.time(),
        )
        result = PouwBlockValidator().validate(block, att)
        self.assertFalse(result.valid)

    def test_job_replay_rejected(self) -> None:
        att = _attestation(job_id="job-replay")
        v = PouwBlockValidator()
        commitment = PouwCommitment(
            job_id=att.job_id,
            job_commitment="cd" * 32,
            output_hash=att.output_hash,
            work_root=att.work_root(),
            miner_id=att.miner_id,
            validator_ids=["validator-1", "validator-2", "validator-3"],
        )
        block = BlockTemplate(
            height=1,
            prev_hash="00" * 32,
            commitment=commitment,
            coinbase_atoms=reward_atoms(1),
            timestamp=time.time(),
        )
        self.assertTrue(v.validate(block, att).valid)
        block2 = BlockTemplate(
            height=2,
            prev_hash="11" * 32,
            commitment=commitment,
            coinbase_atoms=reward_atoms(2),
            timestamp=time.time(),
        )
        result = v.validate(block2, att)
        self.assertFalse(result.valid)
        self.assertTrue(any("replay" in e for e in result.errors))


if __name__ == "__main__":
    unittest.main()