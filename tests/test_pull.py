"""Pull-mode miners: signed polls, no open ports on the miner."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import gateway.app as gateway_app
from gateway.market import CapacityMarket
from gateway.orchestrator import Orchestrator
from gateway.pull import PullMiners
from ledger.rewards import RewardLedger
from miner.pull_client import PullClient
from miner.worker import MinerBusyError, MinerWorker
from proto.capacity import CapacityOffer, ModelOffer
from proto.pull_auth import miner_id_for, sign_headers
from proto.schemas import InferenceJob, JobResult
from shard.transport import NodeIdentity
from validator.judge import JudgeValidator
from haruhi_wallet.store import WalletStore

REGISTRY = Path(__file__).resolve().parents[1] / "config" / "model_registry.json"


class _Http:
    """PullClient's http, routed into the TestClient."""

    def __init__(self, client: TestClient, base: str) -> None:
        self.client, self.base = client, base

    def post(self, url, content=b"", headers=None, timeout=None):
        return self.client.post(url[len(self.base):], content=content, headers=headers)


class _Answer:
    def __init__(self, status_code: int, body: dict) -> None:
        self.status_code, self._body = status_code, body
        self.text = json.dumps(body)

    def json(self) -> dict:
        return self._body


def mock_worker() -> MinerWorker:
    return MinerWorker(miner_id="whatever-i-claim", model_id="pouw-mock", model_path="", require_gguf=False)


class PullGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        gateway_app.ledger = RewardLedger(Path(self.tmp.name) / "rewards.db")
        gateway_app.orchestrator = Orchestrator(
            ledger=gateway_app.ledger,
            miner_url="",
            local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(1, 4)],
            reward_atoms_fixed=1000,
        )
        gateway_app.orchestrator.miner = None  # public gateway: no miner of its own
        gateway_app.USE_MARKET = True
        gateway_app.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])
        gateway_app.pull = PullMiners(gateway_app.market)
        gateway_app.pull.pickup_timeout_s = 3
        gateway_app.orchestrator.pull = gateway_app.pull
        self.client = TestClient(gateway_app.app)
        self.addr = WalletStore(Path(self.tmp.name) / "w.json").create("miner").address
        self.stop = threading.Event()
        # These tests are about pulling jobs, not DoS guards: no probation.
        self._probation = mock.patch("gateway.pull.PROBATION_JOBS", 0)
        self._probation.start()

    def tearDown(self) -> None:
        self._probation.stop()
        self.stop.set()
        time.sleep(0.3)
        gateway_app.ledger.close()
        self.tmp.cleanup()

    def start_miner(self, ident=None, worker=None) -> PullClient:
        ident = ident or NodeIdentity.generate()
        w = worker or mock_worker()
        w._payout_address = self.addr
        pc = PullClient(w, "http://gw", ident, wait_s=1, http=_Http(self.client, "http://gw"), log=lambda *_: None)
        for _ in range(pc.slots):
            threading.Thread(target=pc.run_slot, args=(self.stop,), daemon=True).start()
        deadline = time.time() + 5
        while pc.miner_id is None and time.time() < deadline:
            time.sleep(0.05)
        return pc

    def chat(self) -> "_Answer":
        """Match a job and run it on whichever miner the market picks, as the
        gateway does for a paid job (payment is tested in test_selfpay)."""
        q = gateway_app.market.match("pouw-mock", 256, None, assign=True)
        if not q.matched:
            return _Answer(503, {"detail": {"error": q.error}})
        job = InferenceJob(model_id=q.model_id, prompt="user: Explain PoUW mining briefly.", max_tokens=256)
        try:
            result, att = gateway_app.orchestrator.execute(job, miner_url_override=q.endpoint or None)
        except MinerBusyError as exc:
            return _Answer(503, {"detail": {"error": "miner_busy", "message": str(exc)}})
        return _Answer(200, {"choices": [{"message": {"content": result.output_text}}],
                             "pouw": {"miner_id": result.miner_id, "quorum_passed": att.quorum_passed}})

    # ------------------------------------------------------------ auth

    def signed_poll(self, ident, payload: dict, path="/v1/miner/poll", **hdr_kw):
        body = json.dumps(payload).encode()
        headers = sign_headers(ident, path, body, **hdr_kw)
        return body, headers

    def offer(self) -> dict:
        return CapacityOffer(
            miner_id="x", endpoint="", ram_gb=8, models=[ModelOffer(model_id="pouw-mock")]
        ).model_dump()

    def test_unsigned_tampered_and_stale_polls_refused(self) -> None:
        ident = NodeIdentity.generate()
        body, h = self.signed_poll(ident, {"offer": self.offer(), "wait_s": 0})
        self.assertEqual(self.client.post("/v1/miner/poll", content=body).status_code, 401)
        self.assertEqual(self.client.post("/v1/miner/poll", content=body + b" ", headers=h).status_code, 401)
        _, old = self.signed_poll(ident, {"offer": self.offer(), "wait_s": 0}, now=time.time() - 600)
        r = self.client.post("/v1/miner/poll", content=body, headers=old)
        self.assertEqual(r.status_code, 401)
        self.assertIn("clock", r.text)
        r = self.client.post("/v1/miner/poll", content=body, headers=h)
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.headers["X-Miner-Id"], miner_id_for(ident.node_id))

    def test_polls_are_limited_per_miner_key(self) -> None:
        a, b = NodeIdentity.generate(), NodeIdentity.generate()

        def poll(ident):
            body, h = self.signed_poll(ident, {"offer": self.offer(), "wait_s": 0})
            return self.client.post("/v1/miner/poll", content=body, headers=h)

        with mock.patch.object(gateway_app, "miner_poll_limit", gateway_app.KeyedLimiter(2)):
            self.assertEqual(poll(a).status_code, 204)
            self.assertEqual(poll(a).status_code, 204)
            r = poll(a)
            self.assertEqual(r.status_code, 429)
            self.assertGreaterEqual(int(r.headers["Retry-After"]), 1)
            self.assertEqual(r.json()["detail"]["error"], "rate_limited")
            self.assertEqual(poll(b).status_code, 204)  # another key is not affected
            # A forged poll naming a's key is refused before it counts against a.
            body, h = self.signed_poll(b, {"offer": self.offer(), "wait_s": 0})
            h["X-Node-Id"] = a.node_id
            self.assertEqual(self.client.post("/v1/miner/poll", content=body, headers=h).status_code, 401)

    def test_bad_payout_address_refused(self) -> None:
        o = self.offer()
        o["payout_address"] = "haruhi1notreal"
        body, h = self.signed_poll(NodeIdentity.generate(), {"offer": o, "wait_s": 0})
        self.assertEqual(self.client.post("/v1/miner/poll", content=body, headers=h).status_code, 403)

    def test_sanctioned_payout_address_refused(self) -> None:
        o = self.offer()
        o["payout_address"] = self.addr
        listed = gateway_app.SanctionsList()
        listed.replace({o["payout_address"]: "HRH"})
        body, h = self.signed_poll(NodeIdentity.generate(), {"offer": o, "wait_s": 0})
        with mock.patch.object(gateway_app, "sanctions", listed):
            r = self.client.post("/v1/miner/poll", content=body, headers=h)
        self.assertEqual(r.status_code, 403)
        self.assertIn("OFAC", r.text)

    # ------------------------------------------------------- end to end

    def test_job_runs_on_pull_miner(self) -> None:
        pc = self.start_miner()
        self.assertTrue(pc.miner_id.startswith("m-"))
        offer = gateway_app.market.offers[pc.miner_id]
        self.assertEqual(offer.endpoint, f"pull:{pc.miner_id}")
        r = self.chat()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        # Named after its key, not after what the miner wrote in MINER_ID.
        self.assertEqual(body["pouw"]["miner_id"], pc.miner_id)
        self.assertTrue(body["pouw"]["quorum_passed"])
        self.assertIn("mock completion", body["choices"][0]["message"]["content"])
        deadline = time.time() + 2  # the miner counts the job once its delivery returns
        while pc.jobs_done < 1 and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(pc.jobs_done, 1)
        self.assertEqual(gateway_app.pull.stats()["pull_jobs_outstanding"], 0)

    def test_stop_mid_job_still_delivers(self) -> None:
        """A stop (Ctrl+C, dashboard restart) finishes the job in hand before
        run() returns, so the request is answered instead of timing out."""
        w = mock_worker()
        w._payout_address = self.addr
        stop = threading.Event()
        real_run_job = w.run_job

        def slow_run_job(job):
            stop.set()  # the restart lands while this job is running
            time.sleep(0.5)
            return real_run_job(job)

        w.run_job = slow_run_job
        pc = PullClient(w, "http://gw", NodeIdentity.generate(), wait_s=1,
                        http=_Http(self.client, "http://gw"), log=lambda *_: None)
        runner = threading.Thread(target=pc.run, args=(stop,), daemon=True)
        runner.start()
        deadline = time.time() + 5
        while pc.miner_id is None and time.time() < deadline:
            time.sleep(0.05)
        r = self.chat()
        self.assertEqual(r.status_code, 200, r.text)
        runner.join(10)
        self.assertFalse(runner.is_alive())
        self.assertEqual(pc.jobs_done, 1)
        self.assertIsNotNone(pc.last_job_at)

    def test_several_requests_at_once(self) -> None:
        self.start_miner()
        self.start_miner()
        out: list[int] = []
        ts = [threading.Thread(target=lambda: out.append(self.chat().status_code)) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(sorted(out), [200] * 4)

    def test_other_key_cannot_answer_my_job(self) -> None:
        pull = gateway_app.pull
        owner, thief = NodeIdentity.generate(), NodeIdentity.generate()
        pull.heartbeat(owner.node_id, CapacityOffer.model_validate(self.offer()))
        job = InferenceJob(model_id="pouw-mock", prompt="hi")
        mid = miner_id_for(owner.node_id)
        threading.Thread(target=lambda: self.assertRaises(MinerBusyError, pull.dispatch, mid, job), daemon=True).start()
        time.sleep(0.2)
        self.assertIsNotNone(pull._take(mid))
        payload = {"job_id": job.job_id, "error": "x"}
        body = json.dumps(payload).encode()
        r = self.client.post("/v1/miner/result", content=body, headers=sign_headers(thief, "/v1/miner/result", body))
        self.assertEqual(r.status_code, 409)
        r = self.client.post("/v1/miner/result", content=body, headers=sign_headers(owner, "/v1/miner/result", body))
        self.assertEqual(r.status_code, 200)

    def test_offline_miner_drops_out(self) -> None:
        pc = self.start_miner()
        self.stop.set()
        time.sleep(1.5)  # last long-poll returns
        gateway_app.pull._last_poll[pc.miner_id] -= 3600
        gateway_app.market.offers[pc.miner_id].updated_at -= 3600
        r = self.chat()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["detail"]["error"], "no_capacity")

    def test_busy_bound_and_no_pickup_refund(self) -> None:
        pull = gateway_app.pull
        ident = NodeIdentity.generate()
        o = CapacityOffer.model_validate({**self.offer(), "parallel": 1, "max_queue": 0})
        mid = pull.heartbeat(ident.node_id, o)
        pull.pickup_timeout_s = 0.3
        r = self.chat()  # nobody polls: the job is never picked up
        self.assertEqual(r.status_code, 503)
        self.assertEqual(pull.stats()["pull_jobs_outstanding"], 0)
        # with one slot taken, a second dispatch is refused at once
        pull.pickup_timeout_s = 2
        job = InferenceJob(model_id="pouw-mock", prompt="hi")
        threading.Thread(target=lambda: self.assertRaises(MinerBusyError, pull.dispatch, mid, job), daemon=True).start()
        time.sleep(0.2)
        with self.assertRaises(MinerBusyError) as cm:
            pull.dispatch(mid, InferenceJob(model_id="pouw-mock", prompt="again"))
        self.assertIn("busy", str(cm.exception))

    def test_push_register_locked_down(self) -> None:
        o = self.offer()
        o["miner_id"] = "m-0123456789abcdef"
        self.assertEqual(self.client.post("/v1/capacity/register", json=o).status_code, 400)
        with mock.patch.object(gateway_app, "ADMIN_KEY", "secret"):
            o["miner_id"] = "ops-1"
            self.assertEqual(self.client.post("/v1/capacity/register", json=o).status_code, 401)
            r = self.client.post("/v1/capacity/register", json=o, headers={"X-Admin-Key": "secret"})
            self.assertEqual(r.status_code, 200)

    # ------------------------------------------------------------ streaming

    def signed_post(self, ident, path: str, payload: dict):
        body = json.dumps(payload).encode()
        return self.client.post(path, content=body, headers=sign_headers(ident, path, body))

    def test_streamed_job_arrives_in_pieces(self) -> None:
        class SlowWords(MinerWorker):
            """Writes the mock answer a word at a time, slowly enough to be sent in pieces."""

            def run_job(self, job, on_partial=None):
                slow = None if on_partial is None else (lambda t: (time.sleep(0.02), on_partial(t)))
                return super().run_job(job, on_partial=slow)

        w = SlowWords(miner_id="w", model_id="pouw-mock", model_path="", require_gguf=False)
        pc = self.start_miner(worker=w)
        seen: list[str] = []
        job = InferenceJob(model_id="pouw-mock", prompt="user: Explain PoUW mining briefly.", max_tokens=256)
        with mock.patch("miner.pull_client.CHUNK_INTERVAL_S", 0.01):
            result, att = gateway_app.orchestrator.execute(job, miner_url_override=f"pull:{pc.miner_id}",
                                                           on_text=seen.append)
        self.assertTrue(att.quorum_passed)
        self.assertGreater(len(seen), 2)
        for a, b in zip(seen, seen[1:]):
            self.assertTrue(b.startswith(a) and len(b) > len(a))
        self.assertTrue(result.output_text.startswith(seen[-1]))
        self.assertFalse(job.stream)  # the miner got a streamed copy; the caller's job is unchanged

    def test_unstreamed_job_sends_no_chunks(self) -> None:
        pc = self.start_miner()
        with mock.patch.object(gateway_app.pull, "chunk", side_effect=AssertionError("chunk sent")):
            r = self.chat()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(pc.jobs_failed, 0)

    def _taken(self, on_text=None):
        """A job handed to `owner` and still open; dispatch's outcome lands in `out`."""
        pull = gateway_app.pull
        owner = NodeIdentity.generate()
        pull.heartbeat(owner.node_id, CapacityOffer.model_validate(self.offer()))
        job = InferenceJob(model_id="pouw-mock", prompt="hi")
        mid = miner_id_for(owner.node_id)
        out: dict = {}

        def go():
            try:
                out["result"] = pull.dispatch(mid, job, on_text=on_text)
            except MinerBusyError as exc:
                out["error"] = str(exc)

        t = threading.Thread(target=go, daemon=True)
        t.start()
        deadline = time.time() + 2
        while pull._take(mid) is None and time.time() < deadline:
            time.sleep(0.02)
        return owner, job, mid, t, out

    def test_chunks_in_order_only(self) -> None:
        seen: list[str] = []
        owner, job, mid, t, out = self._taken(on_text=seen.append)
        ok = self.signed_post(owner, "/v1/miner/chunk", {"job_id": job.job_id, "offset": 0, "text": "Hel"})
        self.assertEqual(ok.status_code, 200, ok.text)
        again = self.signed_post(owner, "/v1/miner/chunk", {"job_id": job.job_id, "offset": 0, "text": "Hel"})
        self.assertEqual(again.status_code, 200)  # a resend changes nothing
        gap = self.signed_post(owner, "/v1/miner/chunk", {"job_id": job.job_id, "offset": 9, "text": "x"})
        self.assertEqual(gap.status_code, 409)
        thief = NodeIdentity.generate()
        r = self.signed_post(thief, "/v1/miner/chunk", {"job_id": job.job_id, "offset": 3, "text": "lo"})
        self.assertEqual(r.status_code, 409)
        self.signed_post(owner, "/v1/miner/chunk", {"job_id": job.job_id, "offset": 3, "text": "lo"})
        self.assertEqual(seen, ["Hel", "Hello"])
        result = JobResult.from_output(job_id=job.job_id, miner_id=mid, model_id="pouw-mock",
                                       output_text="Hello there", tokens_generated=2, latency_ms=1.0)
        self.signed_post(owner, "/v1/miner/result", {"job_id": job.job_id, "result": result.model_dump()})
        t.join(5)
        self.assertEqual(out["result"].output_text, "Hello there")

    def test_answer_must_start_with_what_was_streamed(self) -> None:
        owner, job, mid, t, out = self._taken(on_text=lambda _t: None)
        self.signed_post(owner, "/v1/miner/chunk", {"job_id": job.job_id, "offset": 0, "text": "Yes, it is"})
        result = JobResult.from_output(job_id=job.job_id, miner_id=mid, model_id="pouw-mock",
                                       output_text="No, it isn't", tokens_generated=3, latency_ms=1.0)
        self.signed_post(owner, "/v1/miner/result", {"job_id": job.job_id, "result": result.model_dump()})
        t.join(5)
        self.assertIn("streamed", out.get("error", ""))

    def test_unstreamed_job_refuses_chunks(self) -> None:
        owner, job, mid, t, out = self._taken()
        r = self.signed_post(owner, "/v1/miner/chunk", {"job_id": job.job_id, "offset": 0, "text": "x"})
        self.assertEqual(r.status_code, 409)
        self.assertIn("streamed", r.text)
        self.signed_post(owner, "/v1/miner/result", {"job_id": job.job_id, "error": "x"})
        t.join(5)


class LaunchTests(unittest.TestCase):
    def test_wrong_model_file_is_deleted(self) -> None:
        from miner import launch

        with tempfile.TemporaryDirectory() as d:
            reg = Path(d) / "reg.json"
            reg.write_text(json.dumps({"models": [{
                "model_id": "m", "gguf_sha256": "00" * 32, "download": {"repo": "r", "file": "m.gguf"}}]}))
            (Path(d) / "m.gguf").write_bytes(b"not the model")
            with mock.patch.object(launch, "REGISTRY", reg), self.assertRaises(SystemExit) as cm:
                launch.ensure_model("m", Path(d))
            self.assertIn("mismatch", str(cm.exception))
            self.assertFalse((Path(d) / "m.gguf").exists())

    def test_prepare_creates_key_and_wallet_once(self) -> None:
        from miner import launch

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"MINER_ADDRESS": ""}):
            gguf = Path(d) / "x.gguf"
            gguf.write_bytes(b"x")
            args = ["--prepare-only", "--model-path", str(gguf), "--data-dir", d]
            self.assertEqual(launch.main(args), 0)
            key = (Path(d) / "node.json").read_text()
            addr = WalletStore(Path(d) / "wallet.json").get(label="miner").address
            self.assertEqual(launch.main(args), 0)
            self.assertEqual((Path(d) / "node.json").read_text(), key)
            self.assertEqual(launch.payout_address(Path(d)), addr)


if __name__ == "__main__":
    unittest.main()
