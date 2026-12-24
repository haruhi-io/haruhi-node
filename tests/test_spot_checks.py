"""Spot checks: a miner commits to its logits, a few positions are recomputed (proto/trace.py)."""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

import chain.committee as committee_mod
import proto.trace as trace_mod
from chain import node as chain_node
from gateway.orchestrator import Orchestrator
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.schemas import Attestation, InferenceJob, JobResult, PouwCommitment
from proto.signing import reveal_signed_ok
from proto.trace import (
    Trace,
    challenge_positions,
    check_reveal,
    compare_logits,
    merkle_proof,
    merkle_root,
    merkle_verify,
    pick_token,
    top_candidates,
    toy_logits,
    toy_trace,
)
from shard.transport import NodeIdentity
from validator.judge import JudgeValidator

from test_selfpay import InProcessChain
from test_validator_econ import BOND, EconEnv, _set

MODEL = Path(__file__).resolve().parents[1] / "models" / "tinyllama-1.1b-chat-v1.0.Q4_K_M.gguf"
PROMPT = "user: explain proof of useful work"


def shifted_logits(prompt, prefix, vocab=512):
    """A different "model": the same shape of output, different numbers."""
    return [x + (3.0 if i % 3 == 0 else -2.0) for i, x in enumerate(toy_logits(prompt + "#other", prefix, vocab))]


class TraceTests(unittest.TestCase):
    def test_temperature_zero_is_argmax(self) -> None:
        self.assertEqual(pick_token([7, 3, 9], [1.0, 5.0, 2.0], 0.0, seed=1, position=0), 3)
        self.assertEqual(pick_token([7, 3], [5.0, 5.0], 0.0, seed=1, position=0), 3)  # tie: lowest id

    def test_sampling_follows_the_softmax(self) -> None:
        # logits 2:1 at temperature 1 -> P(first) = e^2 / (e^2 + e^1) = 0.731
        firsts = sum(pick_token([0, 1], [2.0, 1.0], 1.0, seed=s, position=0) == 0 for s in range(4000))
        self.assertTrue(2800 < firsts < 3050, firsts)

    def test_unlikely_tokens_are_never_picked(self) -> None:
        picks = {pick_token([0, 1], [10.0, 5.0], 1.0, seed=s, position=0) for s in range(500)}
        self.assertEqual(picks, {0})  # 5 logits below the top is under min-p

    def test_same_inputs_same_token(self) -> None:
        a = toy_trace(PROMPT, 12, 0.7, seed=5)
        self.assertEqual(a.tokens, toy_trace(PROMPT, 12, 0.7, seed=5).tokens)
        self.assertNotEqual(a.tokens, toy_trace(PROMPT, 12, 0.7, seed=6).tokens)

    def test_merkle_proofs(self) -> None:
        for n in (1, 2, 3, 7, 8, 13):
            leaves = [f"{i:064x}" for i in range(n)]
            root = merkle_root(leaves)
            for i in range(n):
                proof = merkle_proof(leaves, i)
                self.assertTrue(merkle_verify(leaves[i], i, proof, root), (n, i))
                self.assertFalse(merkle_verify("ff" * 32, i, proof, root))

    def test_an_honest_reveal_checks_out(self) -> None:
        t = toy_trace(PROMPT, 10, 0.7, seed=3)
        for pos in (0, 4, 9):
            self.assertEqual(check_reveal(t.reveal([pos]), t.root(), 10, [pos], 0.7, 3), "")
        self.assertEqual(check_reveal(t.reveal([1, 4, 8]), t.root(), 10, [1, 4, 8], 0.7, 3), "")

    def test_a_reveal_cannot_be_changed_after_the_commitment(self) -> None:
        t = toy_trace(PROMPT, 10, 0.7, seed=3)
        r = t.reveal([2, 4])
        r["leaves"][1]["logits"] = [x + 0.01 for x in r["leaves"][1]["logits"]]
        self.assertIn("position 4 is not in the committed trace", check_reveal(r, t.root(), 10, [2, 4], 0.7, 3))
        r = t.reveal([4])
        r["tokens"] = r["tokens"][:-1] + [1]
        self.assertIn("not the ones committed", check_reveal(r, t.root(), 10, [4], 0.7, 3))
        self.assertIn("not for the positions asked", check_reveal(t.reveal([4]), t.root(), 10, [5], 0.7, 3))
        self.assertIn("not for the positions asked", check_reveal(t.reveal([4]), t.root(), 10, [4, 6], 0.7, 3))
        self.assertIn("malformed", check_reveal({"positions": [4]}, t.root(), 10, [4], 0.7, 3))

    def test_a_token_the_logits_do_not_dictate_is_caught_without_a_model(self) -> None:
        t = Trace()
        for i in range(6):  # real logits, but the miner emits whatever it likes
            ids, logits = top_candidates(toy_logits(PROMPT, t.tokens))
            t.add(ids[-1], ids, logits)
        self.assertIn("dictate", check_reveal(t.reveal([2]), t.root(), 6, [2], 0.7, 3))

    def test_comparing_with_the_checkers_own_logits(self) -> None:
        full = toy_logits(PROMPT, [])
        ids, logits = top_candidates(full)
        self.assertEqual(compare_logits(ids, logits, full), "")
        self.assertEqual(compare_logits(ids, [x + 0.2 for x in logits], full), "")  # honest drift
        self.assertIn("differ", compare_logits(ids, logits, shifted_logits(PROMPT, [])))
        self.assertIn("on average", compare_logits(ids, [x + 0.6 for x in logits], full))
        # Dropping the model's real favourite from the candidates is caught too.
        best = ids[0]
        rest, rest_logits = top_candidates([(-99.0 if i == best else x) for i, x in enumerate(full)])
        self.assertIn("missing from the candidates", compare_logits(rest, rest_logits, full))

    def test_positions_come_from_the_block_after(self) -> None:
        a = challenge_positions("aa" * 32, "job", 100, 8)
        self.assertEqual(a, challenge_positions("aa" * 32, "job", 100, 8))
        self.assertEqual((len(a), len(set(a)), a), (8, 8, sorted(a)))
        self.assertTrue(all(0 <= p < 100 for p in a))
        self.assertNotEqual(a, challenge_positions("bb" * 32, "job", 100, 8))
        self.assertEqual(challenge_positions("aa" * 32, "job", 3, 8), [0, 1, 2])  # a short answer: all of it

    def test_more_positions_catch_more(self) -> None:
        # A miner faking 1 token in 10 survives one position 90% of the time, eight about 43%.
        fake = set(range(0, 200, 10))
        missed = sum(not (set(challenge_positions(f"{i:064x}", "job", 200, 8)) & fake) for i in range(2000))
        self.assertTrue(700 < missed < 1000, missed)


class PerModelToleranceTests(unittest.TestCase):
    """Limits differ per model (docs/spot-checks.md): honest batched Qwen3-8B
    drifts past TinyLlama's 0.4 / 1.5."""

    def test_a_model_without_its_own_limits_gets_the_global_ones(self) -> None:
        from proto.trace import LOGIT_MEAN_TOLERANCE, LOGIT_TOLERANCE, model_tolerances

        self.assertEqual(model_tolerances({}), (LOGIT_TOLERANCE, LOGIT_MEAN_TOLERANCE))
        for bad in (0, -1, "x", None, float("nan"), float("inf")):
            self.assertEqual(model_tolerances({"logit_tolerance": bad, "logit_mean_tolerance": bad}),
                             (LOGIT_TOLERANCE, LOGIT_MEAN_TOLERANCE), bad)

    def test_the_registry_sets_the_measured_limits(self) -> None:
        from miner.worker import registry_flags
        from proto.trace import model_tolerances

        self.assertEqual(model_tolerances(registry_flags("pouw-cpu-8b")), (3.0, 1.0))
        self.assertEqual(model_tolerances(registry_flags("tinyllama-1.1b-q4")), (1.5, 0.4))

    def test_the_8b_limits_pass_honest_batched_drift_the_global_ones_refuse(self) -> None:
        from proto.trace import model_tolerances

        full = toy_logits(PROMPT, [])
        ids, logits = top_candidates(full)
        drifted = [x + (0.6 if i % 2 else -0.6) for i, x in enumerate(logits)]  # mean 0.6, like batched 8B
        self.assertIn("on average", compare_logits(ids, drifted, full))
        self.assertEqual(compare_logits(ids, drifted, full, *model_tolerances({"logit_tolerance": 3.0,
                                                                                "logit_mean_tolerance": 1.0})), "")
        # A cheaper build's typical position (mean 1.1) still fails at the 8B limits.
        cheap = [x + (1.1 if i % 2 else -1.1) for i, x in enumerate(logits)]
        self.assertIn("differ", compare_logits(ids, cheap, full, 3.0, 1.0))


class ReviewThreeTests(unittest.TestCase):
    """Findings from the third review (2026-11-28)."""

    def test_a_leaf_must_list_all_forty_candidates(self) -> None:
        t = Trace()
        full = toy_logits(PROMPT, [])
        ids, logits = top_candidates(full)
        t.add(ids[7], [ids[7]], [logits[7]])  # "the only candidate": any token the miner likes
        self.assertIn("exactly 40", check_reveal(t.reveal([0]), t.root(), 1, [0], 0.7, 3))

    def test_miner_refuses_jobs_it_could_not_reveal(self) -> None:
        w = mock_miner("")
        for bad in ({"temperature": 1e31}, {"job_id": "x" * 129}, {"max_tokens": 9000}):
            job = InferenceJob(model_id="pouw-mock", prompt=PROMPT, sample_seed=1).model_copy(update=bad)
            with self.assertRaisesRegex(ValueError, "refusing the job"):
                w.run_job(job)
        from fastapi.testclient import TestClient
        import gateway.app as gateway_app
        r = TestClient(gateway_app.app).post("/v1/jobs", json={
            "payer_address": "x", "messages": [{"role": "user", "content": "hi"}], "temperature": 1e31})
        self.assertEqual(r.status_code, 422)  # and the gateway never forwards one

    def test_traces_survive_a_restart(self) -> None:
        import tempfile
        ident = NodeIdentity.generate()
        job = InferenceJob(model_id="pouw-mock", prompt=PROMPT, max_tokens=32, sample_seed=5)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, \
                mock.patch.dict(os.environ, {"TRACE_DIR": d}):
            first = MinerWorker(model_id="pouw-mock", model_path="", require_gguf=False, identity=ident)
            res = first.run_job(job)
            again = MinerWorker(model_id="pouw-mock", model_path="", require_gguf=False, identity=ident)
            reveal = again.reveal(job.job_id, [3])
            self.assertEqual(check_reveal(reveal, res.trace_root, res.trace_len, [3], 0.7, 5), "")
            self.assertTrue(reveal_signed_ok(reveal, job.job_id, res.trace_root, [3], res.miner_pubkey))
            again._settle(job.job_id)
            self.assertEqual(list(Path(d).glob("*.json")), [])

    def test_unsettled_traces_are_kept_over_settled_ones(self) -> None:
        w = mock_miner("")
        w._trace_keep = 3
        ids = []
        for i in range(5):
            job = InferenceJob(model_id="pouw-mock", prompt=PROMPT, max_tokens=8, sample_seed=i)
            w.run_job(job)
            ids.append(job.job_id)
            if i == 3:
                w._settle(ids[1])
        self.assertNotIn(ids[1], w._traces)  # the settled one went
        self.assertIn(ids[0], w._traces)  # the oldest, still owed, stayed

    def test_settling_drops_the_answer_tokens(self) -> None:
        w = mock_miner("")
        job = InferenceJob(model_id="pouw-mock", prompt=PROMPT, max_tokens=8, sample_seed=1)
        w.run_job(job)
        self.assertIsNotNone(w._traces[job.job_id]["trace"])
        w._settle(job.job_id)
        self.assertIsNone(w._traces[job.job_id]["trace"])  # the answer is gone
        self.assertIsNone(w.reveal(job.job_id, [0]))
        with self.assertRaisesRegex(ValueError, "already run"):  # but the id still can't run twice
            w.run_job(job)

    def test_job_ids_must_be_lookable(self) -> None:
        from proto.trace import revealable, valid_job_id
        self.assertTrue(valid_job_id("5b0c1f8e-4a7d-4c1e-9f0a-2d3b4c5d6e7f") and valid_job_id("ab" * 16))
        for bad in ("evil/job?x#y", "a b", "", "x" * 129, "café", ".", "..", "-x", "_x"):
            self.assertFalse(valid_job_id(bad), bad)
        self.assertIn("job id", revealable("evil/job?x#y", "m", 0.7, 64, 1))
        with self.assertRaisesRegex(ValueError, "refusing the job"):
            mock_miner("").run_job(InferenceJob(job_id="evil/job", model_id="pouw-mock", prompt=PROMPT, sample_seed=1))

    def test_a_damaged_trace_file_does_not_stop_the_miner(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d,                 mock.patch.dict(os.environ, {"TRACE_DIR": d}):
            for name, body in (("a.json", "[1, 2]"), ("b.json", "null"), ("c.json", '{"job_id": 5}'),
                               ("d.json", "{not json")):
                (Path(d) / name).write_text(body)
            w = mock_miner("")
            self.assertEqual(len(w._traces), 0)
            self.assertEqual(list(Path(d).glob("*.json")), [])

    def test_a_checker_with_another_build_abstains(self) -> None:
        w = mock_miner("")
        w._llm = object()  # pretend a real model is loaded
        w.model_path = "/nowhere/model.gguf"
        with mock.patch("miner.worker.registry_flags", return_value={"gguf_sha256": "ab" * 32}):
            self.assertFalse(w._holds_exact_model("pouw-cpu-8b"))
        with mock.patch("miner.worker.registry_flags", return_value={}):
            self.assertTrue(w._holds_exact_model("unpinned"))

    def test_a_copy_without_a_stamp_is_hashed(self) -> None:
        # A file placed by hand (no .sha256 stamp, maybe a read-only mount)
        # counts when its hash is the pin, and only then.
        import hashlib
        import tempfile

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            gguf = Path(d) / "model.gguf"
            gguf.write_bytes(b"weights")
            w = mock_miner("")
            w._llm = object()
            w.model_path = str(gguf)
            pin = hashlib.sha256(b"weights").hexdigest()
            with mock.patch("miner.worker.registry_flags", return_value={"gguf_sha256": pin}):
                self.assertTrue(w._holds_exact_model("m"))
            with mock.patch("miner.worker.registry_flags", return_value={"gguf_sha256": "ab" * 32}):
                self.assertFalse(w._holds_exact_model("m"))


def mock_miner(payout: str) -> MinerWorker:
    return MinerWorker(model_id="pouw-mock", model_path="", require_gguf=False, payout_address=payout,
                       identity=NodeIdentity.generate())


def cheater_run(worker: MinerWorker, job: InferenceJob) -> JobResult:
    """Run the job on a different "model" and commit to that trace as if it were the real one."""
    with mock.patch.object(trace_mod, "toy_logits", shifted_logits):
        return worker.run_job(job)


class WorkerTraceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.job = InferenceJob(model_id="pouw-mock", prompt=PROMPT, max_tokens=32, sample_seed=77)
        self.miner, self.checker = mock_miner(""), mock_miner("")

    def test_receipt_commits_to_the_trace_and_reveals_are_signed(self) -> None:
        res = self.miner.run_job(self.job)
        self.assertEqual((len(res.trace_root), res.trace_len), (64, res.tokens_generated))
        self.assertTrue(res.receipt_ok())
        reveal = self.miner.reveal(self.job.job_id, [1, 3, 6])
        self.assertTrue(reveal_signed_ok(reveal, self.job.job_id, res.trace_root, [1, 3, 6], res.miner_pubkey))
        self.assertFalse(reveal_signed_ok(reveal, self.job.job_id, res.trace_root, [1, 3], res.miner_pubkey))
        self.assertFalse(reveal_signed_ok(reveal, self.job.job_id, res.trace_root, [1, 3, 6],
                                          self.checker.identity.node_id))
        self.assertEqual(self.checker.spot_check(self.job, res.output_text, reveal, res.trace_root,
                                                 res.trace_len, [1, 3, 6]), (True, "ok"))
        self.assertIsNone(self.miner.reveal("some other job", [0]))
        self.assertIsNone(self.miner.reveal(self.job.job_id, [res.trace_len]))
        tampered = dict(res.model_dump(), trace_root="ab" * 32)
        self.assertFalse(JobResult.model_validate(tampered).receipt_ok())  # the root is in the signature

    def test_untraced_job_has_no_commitment(self) -> None:
        res = self.miner.run_job(InferenceJob(model_id="pouw-mock", prompt=PROMPT))
        self.assertEqual((res.trace_root, res.trace_len), ("", 0))

    def test_a_different_model_is_a_mismatch(self) -> None:
        res = cheater_run(self.miner, self.job)
        reveal = self.miner.reveal(self.job.job_id, [2, 5])
        self.assertEqual(check_reveal(reveal, res.trace_root, res.trace_len, [2, 5], 0.7, 77), "")  # well-formed
        ok, why = self.checker.spot_check(self.job, res.output_text, reveal, res.trace_root, res.trace_len, [2, 5])
        self.assertIs(ok, False)
        self.assertIn("position 2", why)

    def test_a_machine_without_the_model_abstains(self) -> None:
        res = self.miner.run_job(self.job)
        other = self.job.model_copy(update={"model_id": "pouw-cpu-8b"})
        ok, _ = self.checker.spot_check(other, res.output_text, self.miner.reveal(self.job.job_id, [1]),
                                        res.trace_root, res.trace_len, [1])
        self.assertIsNone(ok)

    def test_reveal_request_travels_as_a_job(self) -> None:
        res = self.miner.run_job(self.job)
        ask = InferenceJob(model_id="pouw-mock", prompt="", reveal_job_id=self.job.job_id, reveal_positions=[2, 4])
        reveal = self.miner.run_job(ask).metrics["reveal"]
        self.assertEqual(check_reveal(reveal, res.trace_root, res.trace_len, [2, 4], 0.7, 77), "")

    def test_two_deliveries_of_one_job_at_once_run_once(self) -> None:
        import threading
        gate, results, errors = threading.Event(), [], []
        real = self.miner._run_mock

        def slow(job):
            gate.wait(2)
            return real(job)

        def deliver():
            try:
                results.append(self.miner.run_job(self.job))
            except ValueError as exc:
                errors.append(str(exc))

        with mock.patch.object(self.miner, "_run_mock", side_effect=slow):
            threads = [threading.Thread(target=deliver) for _ in range(2)]
            for t in threads:
                t.start()
            gate.set()
            for t in threads:
                t.join()
        self.assertEqual((len(results), len(errors)), (1, 1))
        self.assertIn("already run", errors[0])
        self.assertEqual(self.miner._traces[self.job.job_id]["trace"].root(), results[0].trace_root)

    def test_the_same_job_is_not_run_twice(self) -> None:
        first = self.miner.run_job(self.job)
        with self.assertRaisesRegex(ValueError, "already run"):
            self.miner.run_job(self.job)  # a second run would replace the committed trace
        reveal = self.miner.reveal(self.job.job_id, [0])
        self.assertEqual(check_reveal(reveal, first.trace_root, first.trace_len, [0], 0.7, 77), "")


class JudgeSpotTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        from haruhi_wallet.store import WalletStore
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        s = WalletStore(Path(self.tmp.name) / "w.json")
        self.me = s.create("me").address
        self.miner, checker = mock_miner(""), mock_miner("")
        self.judge = JudgeValidator(keypair=s.keypair(s.create("v").label), checker=checker.spot_check)
        self.no_model = JudgeValidator(keypair=s.keypair(s.create("v2").label))
        self.job = InferenceJob(model_id="pouw-mock", prompt=PROMPT, max_tokens=32, sample_seed=9, seed_height=1)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def spot(self, res: JobResult, pos: int, reveal=None) -> dict:
        return {"positions": [pos], "trace_root": res.trace_root, "trace_len": res.trace_len,
                "reveal": reveal if reveal is not None else self.miner.reveal(self.job.job_id, [pos])}

    def test_match_and_mismatch_are_signed_about_this_miner(self) -> None:
        res = self.miner.run_job(self.job)
        v = self.judge.spot(self.job, res, self.me, self.spot(res, 4))
        self.assertTrue(v.accept and v.signature_ok())
        self.assertEqual((v.spot_positions, v.miner_pubkey), ([4], res.miner_pubkey))
        bad = cheater_run(self.miner, self.job.model_copy(update={"job_id": "cheat"}))
        job2 = self.job.model_copy(update={"job_id": "cheat"})
        v = self.judge.spot(job2, bad, self.me, {"positions": [4], "trace_root": bad.trace_root,
                                                 "trace_len": bad.trace_len,
                                                 "reveal": self.miner.reveal("cheat", [4])})
        self.assertTrue(not v.accept and v.signature_ok())

    def test_abstains_on_a_reveal_the_miner_did_not_sign(self) -> None:
        res = self.miner.run_job(self.job)
        forged = dict(self.miner.reveal(self.job.job_id, [4]))
        forged["leaves"] = [dict(forged["leaves"][0], logits=[x + 5 for x in forged["leaves"][0]["logits"]])]
        # (a gateway framing an honest miner)
        self.assertIsNone(self.judge.spot(self.job, res, self.me, self.spot(res, 4, forged)))
        unsigned = {k: v for k, v in self.miner.reveal(self.job.job_id, [4]).items() if k != "signature"}
        self.assertIsNone(self.judge.spot(self.job, res, self.me, self.spot(res, 4, unsigned)))
        other_text = res.model_copy(update={"output_text": "something else"})
        self.assertIsNone(self.judge.spot(self.job, other_text, self.me, self.spot(res, 4)))

    def test_without_the_model_only_provable_faults_get_a_vote(self) -> None:
        res = self.miner.run_job(self.job)
        self.assertIsNone(self.no_model.spot(self.job, res, self.me, self.spot(res, 4)))  # looks fine: abstain

    def test_one_verdict_per_position(self) -> None:
        res = self.miner.run_job(self.job)
        first = self.judge.spot(self.job, res, self.me, self.spot(res, 4))
        with mock.patch.object(self.judge, "checker", return_value=(False, "flip")):
            self.assertEqual(self.judge.spot(self.job, res, self.me, self.spot(res, 4)).accept, first.accept)


class ChainHttp:
    """The chain node's API, called in-process the way a miner's HTTP client would."""

    def __init__(self) -> None:
        from fastapi.testclient import TestClient
        self.c = TestClient(chain_node.app)

    def get(self, url: str, timeout: float = 0):
        return self.c.get(url.split("http://chain", 1)[1])

    def post(self, url: str, json=None, timeout: float = 0):
        return self.c.post(url.split("http://chain", 1)[1], json=json)


class ChainSpotTests(EconEnv):
    """The chain selects jobs; miners reveal on chain or are slashed; a panel checks the logits."""

    PERCENT = 100  # every job is selected, unless a test says otherwise

    def setUp(self) -> None:
        super().setUp()
        self.spot_patches = (_set("SPOT_CHECK_FROM_HEIGHT", 4) + _set("SPOT_REVEAL_BLOCKS", 2)
                             + _set("PAY_HOLD_BLOCKS", 6)
                             + [mock.patch.object(committee_mod, "SPOT_CHECK_PERCENT", self.PERCENT)])
        for p in self.spot_patches:
            p.start()
        self.miner_addr = next(iter(self.judges))  # a bonded address mines
        self.worker = mock_miner(self.miner_addr)
        self.worker.authorize_payout(self.judges[self.miner_addr].keypair)
        self.other_addr = list(self.judges)[1]
        self.other = mock_miner(self.other_addr)  # a second miner, to keep blocks coming
        self.other.authorize_payout(self.judges[self.other_addr].keypair)
        honest = mock_miner("")
        for j in self.judges.values():
            j.checker = honest.spot_check
        self.http = ChainHttp()

    def tearDown(self) -> None:
        for p in self.spot_patches:
            p.stop()
        super().tearDown()

    def record(self, cheat: bool = False, traced: bool = True, worker: MinerWorker | None = None,
               tweak=None, pay: int = 0):
        """Run a job on a miner and queue it, signed by its drawn committee."""
        worker = worker or self.worker
        payout = worker.payout_address
        tip = chain_node._blocks[-1]["height"]
        job = InferenceJob(model_id="pouw-mock", prompt=PROMPT, max_tokens=32, seed_height=tip,
                           sample_seed=11 if traced else -1)
        result = cheater_run(worker, job) if cheat else worker.run_job(job)
        c = chain_node.committee_for(job.commitment(), payout, tip, tip + 1)
        votes = [self.judges[a].evaluate(job, result) for a in c.candidates]
        self.assertTrue(all(v.accept for v in votes))  # reading the text, nobody can tell
        att = Attestation(
            job_id=job.job_id, miner_id=result.miner_id, output_hash=result.output_hash, votes=votes,
            quorum_passed=True, accept_ratio=1.0, payout_address=payout,
            work_units=result.tokens_generated, job_commitment=job.commitment(),
            job_inner=job.inner_commitment(), model_id=result.model_id,
            tokens_generated=result.tokens_generated, miner_pubkey=result.miner_pubkey,
            miner_sig=result.miner_sig, seed_height=tip, trace_root=result.trace_root,
            trace_len=result.trace_len, payout_pubkey=result.payout_pubkey, payout_sig=result.payout_sig)
        if tweak is not None:
            tweak(att)
        com = PouwCommitment(
            job_id=job.job_id, job_commitment=job.commitment(), output_hash=result.output_hash,
            work_root=att.work_root(), miner_id=result.miner_id,
            validator_ids=[v.validator_id for v in votes], payout_address=payout,
            work_units=att.work_units)
        req = chain_node.SubmitWorkRequest(commitment=com, attestation=att)
        if pay:  # the payer pays this miner `pay` atoms for the job (and burns as much)
            from haruhi_wallet.tx import build_signed_transfer
            nonce = chain_node.wallet_nonce(self.payer)["next_nonce"]
            req.payment = build_signed_transfer(
                keypair=self.store.keypair("payer"), from_address=self.payer, to_address=payout,
                atoms=pay, fee_atoms=pay, nonce=nonce)
        chain_node.submit_work(req)
        return job, result

    def held(self, address: str) -> int:
        return chain_node.wallet_balance(address)["held_atoms"]

    def filler(self) -> None:
        """A block of someone else's work; that miner reveals as asked."""
        self.record(worker=self.other)
        block = self.seal()
        self.other.post_due_reveals("http://chain", self.http)
        return block

    def valid(self, block: dict) -> bool:
        """What a node syncing this block would decide."""
        h = block["height"]
        revealed = {t["reveal"]["job_id"] for b in chain_node._blocks[:h] for t in b.get("tx") or []
                    if t.get("reveal")}
        disputed = {committee_mod.dispute_id(t["dispute"]) for b in chain_node._blocks[:h]
                    for t in b.get("tx") or [] if t.get("dispute")}
        return chain_node._link_ok(chain_node._blocks[h - 1], block, set(), None, None,
                                   chain_node._blocks[:h], disputed, revealed)

    def evidence(self, job: InferenceJob, result: JobResult, height: int) -> tuple[dict, list]:
        info = chain_node.audit_committee(height, job.job_id, self.payer, kind="spot")
        spot = {"positions": info["positions"], "trace_root": info["trace_root"], "trace_len": info["trace_len"],
                "reveal": chain_node.work_job(job.job_id)["reveal"]}
        votes = [self.judges[a].spot(job, result, self.payer, spot) for a in info["panel"]["candidates"]]
        d = {"kind": "spot", "job_height": height, "job_id": job.job_id, "beneficiary": self.payer,
             "pool_height": info["pool_height"],
             "votes": committee_mod.compact_votes([v for v in votes if v is not None])}
        return d, votes

    def reveal_on_chain(self, cheat: bool = False):
        """Job in block 4; block 5 selects it; the miner reveals; block 6 carries the reveal."""
        job, result = self.record(cheat=cheat)
        self.seal()
        self.assertFalse(chain_node.work_job(job.job_id)["spot"]["known"])
        self.filler()  # block 5
        spot = chain_node.work_job(job.job_id)["spot"]
        self.assertEqual((spot["selected"], spot["deadline"], spot["revealed"]), (True, 7, False))
        self.assertEqual(self.worker.post_due_reveals("http://chain", self.http), 1)
        self.assertEqual(self.worker.post_due_reveals("http://chain", self.http), 0)  # once is enough
        block = self.filler()  # block 6
        self.assertEqual([t["reveal"]["job_id"] for t in block["tx"] if t.get("reveal")][0], job.job_id)
        self.assertTrue(self.valid(block))
        return job, result

    def test_work_without_a_trace_is_refused(self) -> None:
        with self.assertRaises(HTTPException) as cm:
            self.record(traced=False)
        self.assertIn("commits to no logit trace", str(cm.exception.detail))

    def test_miner_that_reveals_keeps_its_deposit(self) -> None:
        job, result = self.reveal_on_chain()
        self.assertEqual(chain_node.work_job(job.job_id)["reveal"]["positions"],
                         challenge_positions(chain_node._blocks[5]["hash"], job.job_id, result.trace_len, 8))
        d, votes = self.evidence(job, result, 4)
        self.assertTrue(all(v is not None and v.accept for v in votes))  # and the logits check out
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_dispute(dict(d))
        self.assertIn("found a mismatch", cm.exception.detail)
        for _ in range(3):  # well past the deadline
            block = self.filler()
            self.assertFalse(any(t.get("noreveal") for t in block["tx"]))
        self.assertEqual(chain_node._bonds[self.miner_addr], BOND)

    def test_silent_miner_is_slashed_by_the_chain(self) -> None:
        job, _ = self.record(cheat=True)
        self.seal()  # block 4
        supply = None
        for height in (5, 6, 7):  # deadline 7: still time
            block = self.filler()
            self.assertFalse(any(t.get("noreveal") for t in block["tx"]), height)
            supply = sum(chain_node._balances.values())
        self.assertEqual(chain_node._bonds[self.miner_addr], BOND)
        block = self.filler()  # block 8: the deadline has passed
        slash = next(t["noreveal"] for t in block["tx"] if t.get("noreveal"))
        self.assertEqual(slash, {"job_height": 4, "jobs": [[job.job_id, self.miner_addr]],
                                 "slashed": [self.miner_addr]})
        self.assertNotIn(self.miner_addr, chain_node._bonds)
        self.assertEqual(sum(u["atoms"] for u in chain_node.bond_status(self.miner_addr)["unbonding"]), BOND // 2)
        self.assertNotIn(self.miner_addr, chain_node._vwindow.pool_at(8))  # and out of the validator pool
        self.assertTrue(self.valid(block))
        # A block that lets the miner off is not valid; nor is one that slashes someone else.
        prev = chain_node._blocks[7]

        def rebuilt(txs: list, salt: str | None = None) -> dict:
            b = {**block, "tx": txs}
            if salt is not None:
                b["salt"] = salt
            b["hash"] = chain_node._block_hash(8, prev["hash"], b["pouw"]["work_root"],
                                               chain_node.tx_root(txs), int(b["time"]), b.get("salt", ""))
            return b

        self.assertTrue(self.valid(rebuilt(list(block["tx"]))))  # the helper itself builds valid blocks
        self.assertFalse(self.valid(rebuilt(list(block["tx"]), salt="")))  # the sealer's salt is required

        self.assertFalse(self.valid(rebuilt([t for t in block["tx"] if not t.get("noreveal")])))
        self.assertFalse(self.valid(rebuilt([
            ({"coinbase": False, "noreveal": {"job_height": 4, "jobs": [[job.job_id, self.other_addr]],
                                              "slashed": [self.other_addr]}}
             if t.get("noreveal") else t) for t in block["tx"]])))
        # A late reveal is refused.
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_reveal({"job_height": 4, "job_id": job.job_id, "params": job.public_params(),
                                      "reveal": self.worker.reveal(job.job_id, [0])})
        self.assertIn("outside the reveal window", cm.exception.detail)

    def test_a_reveal_must_be_the_committed_one(self) -> None:
        job, result = self.record()
        self.seal()
        self.filler()
        info = chain_node.work_job(job.job_id)
        good = {"job_height": 4, "job_id": job.job_id, "params": job.public_params(),
                "reveal": self.worker.reveal(job.job_id, info["spot"]["positions"])}

        def refused(body: dict) -> str:
            with self.assertRaises(HTTPException) as cm:
                chain_node.submit_reveal(body)
            return cm.exception.detail

        leaf = good["reveal"]["leaves"][0]
        bent = {**good, "reveal": {**good["reveal"], "leaves": [
            dict(leaf, logits=[x + 1 for x in leaf["logits"]]), *good["reveal"]["leaves"][1:]]}}
        fewer = {**good, "reveal": self.worker.reveal(job.job_id, info["spot"]["positions"][:1])}
        self.assertIn("not the positions the chain drew", refused(fewer))
        self.assertIn("not signed by the job's miner", refused(bent))
        self.assertIn("not the job's parameters", refused({**good, "params": {**good["params"], "sample_seed": 12}}))
        self.assertIn("malformed", refused({**good, "job_height": "4"}))
        self.other.run_job(job.model_copy(update={"job_id": "elsewhere"}))
        stolen = {**good, "reveal": self.other.reveal("elsewhere", info["spot"]["positions"])}
        self.assertNotEqual(refused(stolen), "")
        self.assertTrue(chain_node.submit_reveal(dict(good))["accepted"])

    def test_cheating_miner_that_reveals_is_convicted_by_the_panel(self) -> None:
        job, result = self.reveal_on_chain(cheat=True)  # its reveal is well-formed: the chain accepts it
        d, votes = self.evidence(job, result, 4)
        self.assertTrue(all(v is not None and not v.accept for v in votes))
        self.assertEqual(chain_node.submit_dispute(dict(d))["would_slash"], [self.miner_addr])
        payer_before = chain_node._balances[self.payer]
        block = self.filler()
        self.assertEqual(next(t["dispute"] for t in block["tx"] if t.get("dispute"))["slashed"], [self.miner_addr])
        self.assertNotIn(self.miner_addr, chain_node._bonds)
        self.assertEqual(chain_node._balances[self.payer], payer_before + BOND // 4)
        self.assertTrue(self.valid(block))

    def test_mismatch_votes_cannot_be_moved_to_another_position_or_miner(self) -> None:
        job, result = self.reveal_on_chain(cheat=True)
        d, _ = self.evidence(job, result, 4)
        positions = chain_node.work_job(job.job_id)["spot"]["positions"]
        entry = chain_node._blocks[4]["pouw"]["work"][0]
        panel = chain_node.audit_committee(4, job.job_id, self.payer, kind="spot")["panel"]
        fake = [self.judges[a]._vote(job, False, 0.0, "x").sign(
            self.judges[a].keypair, job.commitment(), result.output_hash, audit_beneficiary=self.payer,
            spot_positions=positions, trace_root=entry["trace_root"], miner_pubkey="11" * 32)
            for a in panel["candidates"]]
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_dispute({**d, "votes": committee_mod.compact_votes(fake)})
        self.assertIn("bad vote signature", cm.exception.detail)
        elsewhere = [self.judges[a]._vote(job, False, 0.0, "x").sign(
            self.judges[a].keypair, job.commitment(), result.output_hash, audit_beneficiary=self.payer,
            spot_positions=[0], trace_root=entry["trace_root"], miner_pubkey=entry["miner_pubkey"])
            for a in panel["candidates"]]
        with self.assertRaises(HTTPException) as cm:  # verdicts about positions the chain didn't draw
            chain_node.submit_dispute({**d, "votes": committee_mod.compact_votes(elsewhere)})
        self.assertIn("bad vote signature", cm.exception.detail)

    def test_miner_deposit_can_be_required(self) -> None:
        patches = _set("MINER_BOND_ATOMS", BOND * 2)
        for p in patches:
            p.start()
        try:
            with self.assertRaises(HTTPException) as cm:
                self.record()
            self.assertIn("deposit mining needs", str(cm.exception.detail))
        finally:
            for p in patches:
                p.stop()

    def test_earnings_are_held_then_released(self) -> None:
        spendable = chain_node._balances[self.miner_addr]
        self.record(pay=5_000)
        block = self.seal()  # block 4
        share = next(o["value_atoms"] for o in block["tx"][0]["outputs"]
                     if o["address"] == self.miner_addr and not o.get("validator"))
        self.assertEqual(self.held(self.miner_addr), share + 5_000)  # reward share + the user's payment
        self.worker.post_due_reveals("http://chain", self.http)
        for height in range(5, 10):  # held through block 9 (4 + 6 = 10)
            self.filler()
            self.worker.post_due_reveals("http://chain", self.http)
            self.assertGreaterEqual(self.held(self.miner_addr), share + 5_000, height)
        before = chain_node._balances[self.miner_addr]
        self.filler()  # block 10: block 4's earnings are released
        self.assertGreaterEqual(chain_node._balances[self.miner_addr], before + share + 5_000)
        self.assertGreater(chain_node._balances[self.miner_addr], spendable)
        self.assertFalse(any(e["height"] == 4 for e in chain_node._held_pay))

    def test_silent_miner_forfeits_the_job_and_the_payer_is_refunded(self) -> None:
        payer_start = chain_node._balances[self.payer]
        job, _ = self.record(cheat=True, pay=5_000)
        block = self.seal()  # block 4
        share = next(o["value_atoms"] for o in block["tx"][0]["outputs"]
                     if o["address"] == self.miner_addr and not o.get("validator"))
        self.assertEqual(chain_node._balances[self.payer], payer_start - 10_000)

        def spendable() -> int:
            """The miner's balance, less what it was paid for judging other jobs (never held)."""
            judged = sum(o["value_atoms"] for b in chain_node._blocks[5:] for o in b["tx"][0]["outputs"]
                         if o["address"] == self.miner_addr and o.get("validator"))
            return chain_node._balances[self.miner_addr] - judged

        start = spendable()
        for _ in range(3):
            self.filler()  # blocks 5-7; the miner says nothing
        supply = sum(chain_node._balances.values()) + sum(e["atoms"] for e in chain_node._held_pay)
        block = self.filler()  # block 8 convicts it
        self.assertTrue(any(t.get("noreveal") for t in block["tx"]))
        self.assertEqual(chain_node._balances[self.payer], payer_start - 5_000)  # payment back; the burn stays burned
        self.assertEqual(self.held(self.miner_addr), 0)
        self.assertEqual(spendable(), start)  # it never got to spend any of it
        # The reward share is gone for good (half the deposit too; and block 8 minted a new reward).
        after = sum(chain_node._balances.values()) + sum(e["atoms"] for e in chain_node._held_pay)
        self.assertEqual(after, supply + chain_node.reward_atoms(8) - share)
        self.assertTrue(self.valid(block))
        for _ in range(4):
            self.filler()
        # Later it gets back the half of its deposit that wasn't slashed, and nothing from that job.
        self.assertEqual(spendable(), start + BOND // 2)

    def test_panel_conviction_forfeits_too_and_must_come_in_time(self) -> None:
        payer_start = chain_node._balances[self.payer]
        job, result = self.record(cheat=True, pay=5_000)
        self.seal()
        self.filler()
        self.worker.post_due_reveals("http://chain", self.http)
        self.filler()  # block 6 carries the (well-formed) reveal
        d, _ = self.evidence(job, result, 4)
        chain_node.submit_dispute(dict(d))
        self.filler()  # block 7 settles it
        self.assertEqual(self.held(self.miner_addr), 0)
        self.assertEqual(chain_node._balances[self.payer], payer_start - 5_000 + BOND // 4)  # refund + checker's share

    def test_a_logit_check_after_the_hold_is_refused(self) -> None:
        job, result = self.reveal_on_chain(cheat=True)
        for _ in range(4):
            self.filler()  # tip 10: block 4's pay has been released
        info = chain_node.audit_committee
        with self.assertRaises(HTTPException) as cm:
            info(4, job.job_id, self.payer, kind="spot")
        self.assertIn("too late", cm.exception.detail)

    def test_panels_are_drawn_from_the_models_own_miners(self) -> None:
        vw = chain_node._vwindow
        # So far only two addresses have mined this model: not enough, so everyone is drawn from.
        job, result = self.record()
        self.seal()
        self.other.post_due_reveals("http://chain", self.http)
        self.filler()
        self.worker.post_due_reveals("http://chain", self.http)
        info = chain_node.audit_committee(4, job.job_id, self.payer, kind="spot")
        self.assertFalse(info["model_panel"])
        self.assertEqual(info["panel"]["k"], 7)
        # Three more validators mine it (each with its own machine).
        holders = list(self.judges)[2:5]
        for addr in holders:
            w = mock_miner(addr)
            w.authorize_payout(self.judges[addr].keypair)
            self.record(worker=w)
        self.seal()
        self.other.post_due_reveals("http://chain", self.http)
        self.assertEqual(set(vw.model_weights_at(6, "pouw-mock")), {self.miner_addr, self.other_addr, *holders})
        self.assertEqual(vw.model_weights_at(4, "pouw-mock").keys(), {self.miner_addr})  # as of block 4
        job2, result2 = self.record()
        self.seal()
        self.other.post_due_reveals("http://chain", self.http)
        self.filler()
        self.worker.post_due_reveals("http://chain", self.http)
        self.filler()
        info = chain_node.audit_committee(7, job2.job_id, self.payer, kind="spot")
        self.assertTrue(info["model_panel"])
        self.assertEqual(set(info["panel"]["candidates"]), {self.other_addr, *holders})  # never the miner itself
        # Each counts for its work on the model; two thirds of ALL of it (the miner's too) must say mismatch.
        everyone = vw.model_weights_at(info["pool_height"], "pouw-mock")
        self.assertEqual(info["weights"], {a: everyone[a] for a in info["panel"]["candidates"]})
        self.assertEqual(info["needed_weight"], -(-2 * sum(everyone.values()) // 3))

        # Three addresses that each mined a little of the model can't convict a miner that did far more:
        # they all sign "mismatch" on a correct reveal, and it isn't enough.
        spot = {"positions": info["positions"], "trace_root": info["trace_root"], "trace_len": info["trace_len"],
                "reveal": chain_node.work_job(job2.job_id)["reveal"]}
        entry = chain_node._blocks[7]["pouw"]["work"][0]
        lies = [self.judges[a]._vote(job2, False, 0.0, "x").sign(
            self.judges[a].keypair, job2.commitment(), result2.output_hash, audit_beneficiary=self.payer,
            spot_positions=spot["positions"], trace_root=entry["trace_root"], miner_pubkey=entry["miner_pubkey"])
            for a in holders]
        self.assertLess(sum(info["weights"][a] for a in holders), info["needed_weight"])
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_dispute({"kind": "spot", "job_height": 7, "job_id": job2.job_id,
                                       "beneficiary": self.payer, "pool_height": info["pool_height"],
                                       "votes": committee_mod.compact_votes(lies)})
        self.assertIn("work units on this model", cm.exception.detail)
        self.assertEqual(chain_node._bonds[self.miner_addr], BOND)

    def test_nobody_can_mine_in_someone_elses_name(self) -> None:
        victim = list(self.judges)[2]
        attacker = mock_miner(victim)  # names the victim's address; never asked its owner
        with self.assertRaises(HTTPException) as cm:
            self.record(worker=attacker)
        self.assertIn("has not authorised this miner key", str(cm.exception.detail))
        attacker.payout_auth = self.worker.payout_auth  # someone else's authorisation doesn't fit
        with self.assertRaises(HTTPException):
            self.record(worker=attacker)
        self.assertEqual(chain_node._bonds[victim], BOND)

    def test_billed_tokens_cannot_exceed_the_trace(self) -> None:
        def inflate(att: Attestation) -> None:
            att.tokens_generated = att.trace_len + 5

        with self.assertRaises(HTTPException):  # (the receipt no longer verifies either)
            self.record(tweak=inflate)

    def test_a_reveal_lost_before_its_block_is_posted_again(self) -> None:
        job, _ = self.record()
        self.seal()
        self.filler()
        self.assertEqual(self.worker.post_due_reveals("http://chain", self.http), 1)
        self.assertEqual(self.worker.post_due_reveals("http://chain", self.http), 0)  # pending: wait
        chain_node._reveal_pool.clear()  # the node restarted before sealing
        self.assertEqual(self.worker.post_due_reveals("http://chain", self.http), 1)
        self.filler()
        self.assertIsNotNone(chain_node.work_job(job.job_id)["reveal"])
        self.assertEqual(self.worker.post_due_reveals("http://chain", self.http), 0)
        self.assertTrue(self.worker._traces[job.job_id]["settled"])

    def test_a_job_from_before_spot_checks_cannot_be_disputed_on_logits(self) -> None:
        job, _ = self.reveal_on_chain()
        with mock.patch.object(chain_node, "SPOT_CHECK_FROM_HEIGHT", 5):  # as if block 4 predated them
            with self.assertRaises(HTTPException) as cm:
                chain_node.audit_committee(4, job.job_id, self.payer, kind="spot")
        self.assertIn("recorded before spot checks", cm.exception.detail)

    def test_one_bad_chain_node_cannot_silence_a_miner(self) -> None:
        job, _ = self.record()
        self.seal()
        self.filler()
        real = self.http

        class Resp:
            def __init__(self, status: int, body) -> None:
                self.status_code, self._body, self.text = status, body, ""

            def json(self):
                if self._body is None:
                    raise ValueError("not json")
                return self._body

        class Routed:
            def __init__(self, liar_answer) -> None:
                self.liar_answer = liar_answer

            def get(self, url: str, timeout: float = 0):
                return self.liar_answer if url.startswith("http://liar") else real.get(url)

            def post(self, url: str, json=None, timeout: float = 0):
                return Resp(200, {}) if url.startswith("http://liar") else real.post(url, json=json)

        urls = ["http://liar", "http://chain"]
        not_selected = Resp(200, {"height": 4, "tip": 5, "spot": {"known": True, "selected": False}})
        stuck = Resp(200, {"height": 4, "tip": 4, "spot": {"known": False, "selected": False}})
        wants_it = Resp(200, {"height": 4, "tip": 5, "spot": {
            "known": True, "selected": True, "revealed": False, "pending": False, "deadline": 7,
            "positions": chain_node.work_job(job.job_id)["spot"]["positions"]}})  # and "accepts" the post
        for answer in (Resp(404, {}), Resp(200, None), Resp(200, {"spot": {"known": True, "selected": True}}),
                       Resp(500, {}), not_selected, stuck, wants_it):
            chain_node._reveal_pool.clear()
            self.assertEqual(self.worker.post_due_reveals(urls, Routed(answer)), 1, answer._body)
            self.assertIn(job.job_id, chain_node._reveal_pool, answer._body)  # it reached the honest node
            self.assertFalse(self.worker._traces[job.job_id]["settled"])  # it keeps the trace until it is in a block

    def test_replay_reaches_the_same_state(self) -> None:
        self.reveal_on_chain()
        self.record(cheat=True)  # this one stays silent
        self.seal()
        for _ in range(5):
            self.filler()
        self.record(pay=5_000)
        self.seal()
        live = (dict(chain_node._balances), dict(chain_node._bonds), list(chain_node._unbonding),
                set(chain_node._revealed), sorted(chain_node._held_pay, key=str))
        self.assertTrue(live[4])
        self.assertTrue(any(t.get("noreveal") for b in chain_node._blocks for t in b.get("tx") or []))
        for b in chain_node._blocks[1:]:
            self.assertTrue(self.valid(b), b["height"])
        with chain_node._chain_lock:
            chain_node._rebuild_state_locked()
        self.assertEqual((dict(chain_node._balances), dict(chain_node._bonds), list(chain_node._unbonding),
                          set(chain_node._revealed), sorted(chain_node._held_pay, key=str)), live)

    def test_gateway_takes_the_chains_reveals_to_the_panel(self) -> None:
        ledger = RewardLedger(Path(self.tmp.name) / "r.db")
        try:
            orch = Orchestrator(ledger=ledger, chain_client=InProcessChain(), miner=self.worker,
                                local_validators=list(self.judges.values()))
            with mock.patch.dict(os.environ, {"SPOT_CHECK_THREAD": "0"}):
                job, result = self.record(cheat=True)
                self.assertTrue(orch.queue_spot_check(job, result, None, self.payer))
                self.seal()  # block 4
                self.assertEqual(orch.process_spot_queue(), [])  # the next block decides
                good_job, good_result = self.record(worker=self.other)
                self.assertTrue(orch.queue_spot_check(good_job, good_result, None, self.payer))
                self.seal()  # block 5 selects the first job
                self.assertEqual(orch.process_spot_queue(), [])  # selected, not revealed yet
                self.worker.post_due_reveals("http://chain", self.http)
                self.filler()  # block 6 carries that reveal and selects the second job
                self.other.post_due_reveals("http://chain", self.http)
                done = {d["job_id"]: d for d in orch.process_spot_queue()}
                self.assertTrue(done[job.job_id]["upheld"])
                self.assertEqual(done[job.job_id]["chain"]["would_slash"], [self.miner_addr])
                self.filler()  # block 7 carries the second reveal
                done = {d["job_id"]: d for d in orch.process_spot_queue()}
                self.assertFalse(done[good_job.job_id]["upheld"])
                self.assertEqual(done[good_job.job_id]["mismatches"], 0)
                self.assertEqual((orch.spot_stats["mismatched"], orch.spot_stats["matched"]), (1, 1))
        finally:
            ledger.close()


class UnselectedTests(ChainSpotTests):
    PERCENT = 0

    def test_work_without_a_trace_is_refused(self) -> None: ...
    def test_miner_that_reveals_keeps_its_deposit(self) -> None: ...
    def test_silent_miner_is_slashed_by_the_chain(self) -> None: ...
    def test_a_reveal_must_be_the_committed_one(self) -> None: ...
    def test_cheating_miner_that_reveals_is_convicted_by_the_panel(self) -> None: ...
    def test_mismatch_votes_cannot_be_moved_to_another_position_or_miner(self) -> None: ...
    def test_miner_deposit_can_be_required(self) -> None: ...
    def test_replay_reaches_the_same_state(self) -> None: ...
    def test_nobody_can_mine_in_someone_elses_name(self) -> None: ...
    def test_earnings_are_held_then_released(self) -> None: ...
    def test_silent_miner_forfeits_the_job_and_the_payer_is_refunded(self) -> None: ...
    def test_panel_conviction_forfeits_too_and_must_come_in_time(self) -> None: ...
    def test_a_logit_check_after_the_hold_is_refused(self) -> None: ...
    def test_panels_are_drawn_from_the_models_own_miners(self) -> None: ...
    def test_a_job_from_before_spot_checks_cannot_be_disputed_on_logits(self) -> None: ...
    def test_one_bad_chain_node_cannot_silence_a_miner(self) -> None: ...
    def test_billed_tokens_cannot_exceed_the_trace(self) -> None: ...
    def test_a_reveal_lost_before_its_block_is_posted_again(self) -> None: ...
    def test_gateway_takes_the_chains_reveals_to_the_panel(self) -> None: ...

    def test_jobs_the_chain_does_not_select_owe_nothing(self) -> None:
        job, _ = self.record()
        self.seal()
        for _ in range(5):
            block = self.filler()
            self.assertFalse(any(t.get("noreveal") for t in block["tx"]))
        self.assertFalse(chain_node.work_job(job.job_id)["spot"]["selected"])
        self.assertEqual(self.worker.post_due_reveals("http://chain", self.http), 0)
        self.assertEqual(chain_node._bonds[self.miner_addr], BOND)

    def test_selection_is_about_the_stated_share(self) -> None:
        from proto.trace import selected
        picked = sum(selected("ab" * 32, f"job-{i}", 5) for i in range(4000))
        self.assertTrue(140 < picked < 260, picked)  # about 5%


@unittest.skipUnless(MODEL.is_file(), "needs the TinyLlama GGUF under models/")
class RealModelTests(unittest.TestCase):
    """The same checks against a real model (llama.cpp, TinyLlama Q4)."""

    @classmethod
    def setUpClass(cls) -> None:
        try:
            import llama_cpp  # noqa: F401
        except ImportError as exc:
            raise unittest.SkipTest("llama-cpp-python is not installed") from exc
        with mock.patch.dict(os.environ, {"N_PARALLEL": "2", "N_CTX": "1024", "N_THREADS": "4"}):
            cls.w = MinerWorker(model_path=str(MODEL), model_id="tinyllama-1.1b-q4", require_gguf=True,
                                identity=NodeIdentity.generate())
        cls.job = InferenceJob(model_id="tinyllama-1.1b-q4", prompt="user: Name three colours.",
                               max_tokens=24, temperature=0.7, sample_seed=4242)
        cls.res = cls.w.run_job(cls.job)

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls.w, "_engine", None) is not None:
            cls.w._engine.close()

    def test_traced_generation_commits_and_replays_exactly(self) -> None:
        res = self.res
        self.assertTrue(res.output_text.strip())
        self.assertEqual(len(res.trace_root), 64)
        self.assertGreater(res.trace_len, 3)
        for pos in (0, res.trace_len // 2, res.trace_len - 1):
            reveal = self.w.reveal(self.job.job_id, [pos])
            self.assertEqual(check_reveal(reveal, res.trace_root, res.trace_len, [pos], 0.7, 4242), "")
            self.assertEqual(self.w.spot_check(self.job, res.output_text, reveal, res.trace_root,
                                               res.trace_len, [pos], res.tokens_generated), (True, "ok"))
        several = sorted({0, 1, res.trace_len // 2, res.trace_len - 1})
        reveal = self.w.reveal(self.job.job_id, several)  # one replay covers all of them
        self.assertEqual(self.w.spot_check(self.job, res.output_text, reveal, res.trace_root, res.trace_len,
                                           several, res.tokens_generated), (True, "ok"))
        ok, why = self.w.spot_check(self.job, res.output_text, reveal, res.trace_root, res.trace_len,
                                    several, res.tokens_generated + 3)
        self.assertEqual(ok, False)
        self.assertIn("billed", why)

    def test_same_seed_same_answer(self) -> None:
        again = self.w.run_job(self.job.model_copy(update={"job_id": "again"}))
        self.assertEqual(again.output_text, self.res.output_text)

    def test_text_must_be_what_the_tokens_spell(self) -> None:
        reveal = self.w.reveal(self.job.job_id, [1])
        ok, why = self.w.spot_check(self.job, "A different answer.", reveal, self.res.trace_root,
                                    self.res.trace_len, [1])
        self.assertEqual((ok, why), (False, "the answer is not what the committed tokens spell"))

    def test_logits_for_another_prompt_do_not_match(self) -> None:
        other = self.job.model_copy(update={"prompt": "user: Write a limerick about the sea."})
        reveal = self.w.reveal(self.job.job_id, [2])
        # Same tokens and text, but the checker replays a different prompt: not this model's logits for it.
        with mock.patch.object(self.w, "_final_answer", return_value=(self.res.output_text, 1)):
            ok, why = self.w.spot_check(other, self.res.output_text, reveal, self.res.trace_root,
                                        self.res.trace_len, [2])
        self.assertIs(ok, False)


if __name__ == "__main__":
    unittest.main()
