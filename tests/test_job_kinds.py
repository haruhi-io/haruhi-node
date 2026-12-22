"""Text-only work: `job_kind` is committed, and every node rejects any other kind."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from chain import node as chain_node
from miner.worker import MinerWorker
from proto.schemas import InferenceJob, JobResult, job_inner_commitment, prompt_from_messages, work_root_of
from proto.signing import result_message
from shard.transport import NodeIdentity
from validator.judge import JudgeValidator
from wallet.selfpay import SelfPayRefused, check_request
from haruhi_wallet.store import WalletStore

from test_block_rate import _reset, tip_time, work
from test_selfpay import INTERVAL
from test_validator_econ import EconEnv


def _rehash(block: dict, prev: dict) -> dict:
    """Recompute work roots and the block hash after a work-entry change."""
    out = copy.deepcopy(block)
    for e in out["pouw"]["work"]:
        e["work_root"] = chain_node._entry_root(e)
    out["pouw"]["work_root"] = chain_node.block_work_root(out["pouw"]["work"])
    out["hash"] = chain_node._block_hash(
        out["height"], prev["hash"], out["pouw"]["work_root"],
        chain_node.tx_root(out["tx"]), int(out["time"]), out.get("salt", ""),
    )
    return out


class CommitmentTests(unittest.TestCase):
    def test_changing_job_kind_changes_commitment_receipt_and_work_root(self) -> None:
        job = InferenceJob(job_id="j", model_id="m", prompt="user: hi", max_tokens=8)
        other = job.model_copy(update={"job_kind": "image"})
        self.assertNotEqual(job.inner_commitment(), other.inner_commitment())
        self.assertNotEqual(job.commitment(), other.commitment())
        self.assertIn("job_kind", job.public_params())
        self.assertEqual(job.public_params()["job_kind"], "text")

        text = job_inner_commitment(
            job_id="j", job_kind="text", model_id="m",
            prompt_sha256=job.public_params()["prompt_sha256"],
            temperature=0.7, max_tokens=8, params={})
        image = job_inner_commitment(
            job_id="j", job_kind="image", model_id="m",
            prompt_sha256=job.public_params()["prompt_sha256"],
            temperature=0.7, max_tokens=8, params={})
        self.assertEqual(text, job.inner_commitment())
        self.assertNotEqual(text, image)
        self.assertEqual(job.public_params()["params"], {})

    def test_params_and_image_hash_change_the_commitment(self) -> None:
        job = InferenceJob(job_id="j", model_id="m", prompt="user: hi", max_tokens=8)
        digest = "ab" * 32
        with_image = job.model_copy(update={"params": {"image_sha256": digest}})
        other_image = job.model_copy(update={"params": {"image_sha256": "cd" * 32}})
        self.assertNotEqual(job.inner_commitment(), with_image.inner_commitment())
        self.assertNotEqual(with_image.inner_commitment(), other_image.inner_commitment())
        self.assertEqual(with_image.public_params()["params"], {"image_sha256": digest})
        with self.assertRaises(ValueError):
            InferenceJob(job_id="j", model_id="m", prompt="user: hi",
                         params={"note": "no free-form data"}).inner_commitment()

        ident = NodeIdentity.generate()
        result = JobResult.from_output(
            job_id="j", miner_id="x", model_id="m", output_text="hello there",
            tokens_generated=2, latency_ms=1.0).sign(ident, job.commitment())
        self.assertTrue(result.receipt_ok())
        image_msg = result_message(
            job_id="j", job_commitment=job.commitment(), job_kind="image", model_id="m",
            output_hash=result.output_hash, tokens_generated=2, payout_address="")
        self.assertNotEqual(result.receipt_message(), image_msg)

        root = dict(job_id="j", miner_id="m1", output_hash="ab" * 32, quorum_passed=True,
                    accept_ratio=1.0, payout_address="a", work_units=10)
        self.assertNotEqual(work_root_of(**root, job_kind="text"),
                            work_root_of(**root, job_kind="image"))


class MinerAndJudgeTests(unittest.TestCase):
    def test_miner_refuses_a_non_text_job(self) -> None:
        miner = MinerWorker(model_id="pouw-mock", model_path="", require_gguf=False)
        job = InferenceJob(model_id="pouw-mock", prompt="user: hi", job_kind="image")
        with self.assertRaisesRegex(ValueError, "doesn't run this job"):
            miner.run_job(job)
        pictured = InferenceJob(model_id="pouw-mock", prompt="user: hi",
                                params={"image_sha256": "ab" * 32})
        with self.assertRaisesRegex(ValueError, "doesn't run this job"):
            miner.run_job(pictured)

    def test_judge_does_not_accept_a_non_text_job(self) -> None:
        job = InferenceJob(job_id="j", model_id="m", prompt="user: Hello.", job_kind="image")
        result = JobResult.from_output(
            job_id="j", miner_id="x", model_id="m", job_kind="image",
            output_text="Hi there, this is a fine answer.", tokens_generated=7, latency_ms=1.0)
        vote = JudgeValidator().evaluate(job, result)
        self.assertFalse(vote.accept)
        self.assertIn("text jobs", vote.reason)
        self.assertEqual(vote.signature, "")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            store = WalletStore(Path(d) / "w.json")
            store.create("v")
            signed = JudgeValidator(keypair=store.keypair("v")).evaluate(job, result)
        self.assertFalse(signed.accept)
        self.assertTrue(signed.signature)

        pictured = InferenceJob(job_id="j", model_id="m", prompt="user: Hello.",
                                params={"image_sha256": "ab" * 32})
        pictured_result = JobResult.from_output(
            job_id="j", miner_id="x", model_id="m",
            output_text="Hi there, this is a fine answer.", tokens_generated=7, latency_ms=1.0)
        pictured_vote = JudgeValidator().evaluate(pictured, pictured_result)
        self.assertFalse(pictured_vote.accept)


class WalletKindTests(unittest.TestCase):
    def test_wallet_refuses_a_non_text_job(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            s = WalletStore(Path(d) / "w.json")
            me, miner = s.create("me").address, s.create("miner").address
        hi = prompt_from_messages([{"role": "user", "content": "hi"}])
        job = InferenceJob(job_id="j1", model_id="pouw-cpu-8b", prompt=hi,
                           temperature=0.7, max_tokens=64, job_kind="image")
        prepared = {
            "job_id": "j1",
            "job": {"job_id": "j1", "job_kind": "image", "model_id": "pouw-cpu-8b",
                    "prompt": hi, "temperature": 0.7, "max_tokens": 64},
            "job_commitment": job.commitment(),
            "payment": {"from_address": me, "to_address": miner, "atoms": 600, "fee_atoms": 400,
                        "nonce": 3, "job_commitment": job.commitment()},
        }
        with self.assertRaisesRegex(SelfPayRefused, "is a 'image' job"):
            check_request(prepared, address=me, messages=[{"role": "user", "content": "hi"}],
                          model="pouw-cpu-8b", max_tokens=64, temperature=0.7, max_atoms=1000)

        pictured = InferenceJob(job_id="j1", model_id="pouw-cpu-8b", prompt=hi,
                                temperature=0.7, max_tokens=64, params={"image_sha256": "ab" * 32})
        prepared["job"]["job_kind"] = "text"
        prepared["job"]["params"] = {"image_sha256": "ab" * 32}
        prepared["job_commitment"] = pictured.commitment()
        prepared["payment"]["job_commitment"] = pictured.commitment()
        with self.assertRaisesRegex(SelfPayRefused, "only accepts text and embed jobs with no params"):
            check_request(prepared, address=me, messages=[{"role": "user", "content": "hi"}],
                          model="pouw-cpu-8b", max_tokens=64, temperature=0.7, max_atoms=1000)


class UnsignedBlockKindTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        chain_node.AUTO_SEAL = False
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        store = WalletStore(Path(self.tmp.name) / "w.json")
        self.alice = store.create("alice").address

    def tearDown(self) -> None:
        _reset()
        self.tmp.cleanup()

    def _sealed(self):
        chain_node.submit_work(work(self.alice))
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(block["pouw"]["work"][0]["job_kind"], "text")
        return chain_node._blocks[-2], block

    def test_submit_work_refuses_a_non_text_entry(self) -> None:
        req = work(self.alice)
        req.attestation.job_kind = "image"
        req.commitment.work_root = req.attestation.work_root()
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_work(req)
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIn("text", str(cm.exception.detail))

    def test_a_block_with_another_kind_is_invalid(self) -> None:
        prev, block = self._sealed()
        self.assertTrue(chain_node._link_ok(prev, block))
        for kind in ("image", "", None, 1):
            forged = copy.deepcopy(block)
            if kind is None:
                forged["pouw"]["work"][0].pop("job_kind")
            else:
                forged["pouw"]["work"][0]["job_kind"] = kind
                if type(kind) is str:
                    forged = _rehash(forged, prev)
            self.assertFalse(chain_node._link_ok(prev, forged), kind)


class SignedBlockKindTests(EconEnv):
    def test_signed_block_with_another_kind_is_invalid(self) -> None:
        self.signed_job()
        block = self.seal()
        prev = chain_node._blocks[-2]
        self.assertEqual(block["pouw"]["work"][0]["job_kind"], "text")
        self.assertTrue(chain_node._link_ok(prev, block))
        self.assertGreaterEqual(len(block["pouw"]["work"][0]["votes"]), 3)
        for kind in ("image", "", None, 1):
            forged = copy.deepcopy(block)
            if kind is None:
                forged["pouw"]["work"][0].pop("job_kind")
            else:
                forged["pouw"]["work"][0]["job_kind"] = kind
                if type(kind) is str:
                    forged = _rehash(forged, prev)
            self.assertFalse(chain_node._link_ok(prev, forged), kind)

    def test_submit_work_refuses_signed_non_text(self) -> None:
        job, result, c = self.signed_job()
        # The honest job is queued; a second one with kind image is refused.
        chain_node._pending_work.clear()
        from proto.schemas import Attestation, PouwCommitment, ValidatorVote
        tip = chain_node._blocks[-1]["height"]
        job = InferenceJob(model_id="m", prompt="user: explain proof of useful work", max_tokens=64,
                           seed_height=tip, job_kind="image")
        result = JobResult.from_output(
            job_id=job.job_id, miner_id="x", model_id="m", job_kind="image",
            output_text="Proof of useful work pays miners for running the models that people actually ask for.",
            tokens_generated=20, latency_ms=1.0, payout_address=self.miner).sign(self.identity, job.commitment())
        drawn = chain_node.committee_for(job.commitment(), self.miner, tip, tip + 1)
        votes = [ValidatorVote(job_id=job.job_id, validator_id="", accept=True, score=1.0).sign(
            self.judges[a].keypair, job.commitment(), result.output_hash, seed_height=tip)
            for a in drawn.candidates]
        att = Attestation(
            job_id=job.job_id, miner_id=result.miner_id, output_hash=result.output_hash, votes=votes,
            quorum_passed=True, accept_ratio=1.0, payout_address=self.miner, work_units=20,
            job_kind="image", job_commitment=job.commitment(), job_inner=job.inner_commitment(),
            model_id="m", tokens_generated=20, miner_pubkey=result.miner_pubkey,
            miner_sig=result.miner_sig, seed_height=tip)
        com = PouwCommitment(
            job_id=job.job_id, job_commitment=job.commitment(), output_hash=result.output_hash,
            work_root=att.work_root(), miner_id=result.miner_id,
            validator_ids=[v.validator_id for v in votes], payout_address=self.miner, work_units=20)
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_work(chain_node.SubmitWorkRequest(commitment=com, attestation=att))
        self.assertEqual(cm.exception.status_code, 400)
        del c


class FailClosedTests(EconEnv):
    """Rules that must hold even if another kind ever reached them."""

    def _signed_image_entry(self) -> tuple[dict, object]:
        """A correctly signed work entry for an `image` job, and its committee."""
        from proto.schemas import ValidatorVote
        from chain.committee import compact_votes

        self.signed_job()
        tip = chain_node._blocks[-1]["height"]
        job = InferenceJob(model_id="m", prompt="user: explain proof of useful work", max_tokens=64,
                           seed_height=tip, job_kind="image")
        result = JobResult.from_output(
            job_id=job.job_id, miner_id="x", model_id="m", job_kind="image",
            output_text="Proof of useful work pays miners for running the models that people actually ask for.",
            tokens_generated=20, latency_ms=1.0, payout_address=self.miner).sign(self.identity, job.commitment())
        drawn = chain_node.committee_for(job.commitment(), self.miner, tip, tip + 1)
        votes = [ValidatorVote(job_id=job.job_id, validator_id="", accept=True, score=1.0).sign(
            self.judges[a].keypair, job.commitment(), result.output_hash, seed_height=tip)
            for a in drawn.candidates]
        entry = {
            "job_id": job.job_id, "miner_id": result.miner_id, "output_hash": result.output_hash,
            "quorum_passed": True, "accept_ratio": 1.0, "payout_address": self.miner, "work_units": 20,
            "job_kind": "image", "job_commitment": job.commitment(), "job_inner": job.inner_commitment(),
            "model_id": "m", "tokens_generated": 20, "miner_pubkey": result.miner_pubkey,
            "miner_sig": result.miner_sig, "seed_height": tip, "trace_root": "", "trace_len": 0,
            "votes": compact_votes(votes),
        }
        return entry, drawn

    def test_proof_rules_refuse_a_kind_they_have_no_rules_for(self) -> None:
        from chain.committee import verify_proof

        entry, drawn = self._signed_image_entry()
        # The receipt is genuinely signed for `image`, so only the kind rule can refuse it.
        self.assertIn("no work rules for job kind 'image'", verify_proof(entry, drawn))
        tip = chain_node._blocks[-1]["height"]
        self.assertIn("no work rules", chain_node._check_signed_entry(entry, tip + 1))


class RevealKindTests(unittest.TestCase):
    """A spot-check reveal opens the job's commitment, so it shows the kind the
    job was really committed as. A job committed as `image` but booked as
    `text` must fail its reveal (and so be slashed as unrevealed)."""

    def _params(self, kind: str, params: dict | None = None) -> dict:
        return {"job_kind": kind, "model_id": "m", "prompt_sha256": "ab" * 32, "temperature": 0.7,
                "max_tokens": 64, "sample_seed": 7, "params": params or {}}

    def _verify(self, committed: dict, booked_kind: str) -> str:
        from unittest import mock

        from chain import committee

        entry = {"job_id": "job-1", "job_kind": booked_kind,
                 "job_inner": job_inner_commitment(job_id="job-1", **committed),
                 "trace_root": "00" * 32, "trace_len": 8, "miner_pubkey": "00"}
        reveal = {"params": committed, "reveal": {"positions": [], "miner_pubkey": "11"}}
        with mock.patch.object(committee, "spot_selected", return_value=True), \
                mock.patch.object(committee, "spot_positions", return_value=[]):
            return committee.verify_reveal(reveal, entry, "ff" * 32)

    def test_a_job_committed_as_another_kind_fails_its_reveal(self) -> None:
        for committed in (self._params("image"), self._params("text", {"image_sha256": "cd" * 32})):
            self.assertIn("another kind of work", self._verify(committed, "text"), committed)

    def test_an_honest_text_job_gets_past_the_kind_check(self) -> None:
        # It fails later, on the deliberately bogus signature, not on its kind.
        why = self._verify(self._params("text"), "text")
        self.assertNotIn("another kind", why)
        self.assertIn("not signed by the job's miner", why)
