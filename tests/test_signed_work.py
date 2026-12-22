"""Signed work: the chain checks the work itself.

The miner signs its result, validators the chain draws sign their votes, and
neither a dishonest gateway nor a dishonest miner can get past that.
"""

from __future__ import annotations

import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

import gateway.app as gateway_app
from chain import node as chain_node
from chain.burn_floor import WorkWindow
from chain.committee import ValidatorWindow, committee_size, draw_committee
from gateway.market import CapacityMarket
from gateway.orchestrator import Orchestrator
from gateway.selfpay import PreparedJobs
from gateway.validators import ValidatorPool, collect_signed_votes
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.capacity import CapacityOffer, ModelOffer
from proto.schemas import InferenceJob, JobResult
from proto.signing import release_message
from shard.transport import NodeIdentity
from validator.judge import JudgeValidator
from wallet.selfpay import check_request, sign_request, verify_answer

from test_block_rate import tip_time
from test_selfpay import INTERVAL, REGISTRY, InProcessChain, _ChainEnv, hold
from proto.schemas import prompt_from_messages

HI_PROMPT = prompt_from_messages([{"role": "user", "content": "hi"}])


class CommitteeDrawTests(unittest.TestCase):
    def test_same_inputs_same_committee(self) -> None:
        w = {f"a{i}": 10 + i for i in range(12)}
        one = draw_committee(w, 5, "ff" * 32, "ab" * 32, bootstrap=[])
        two = draw_committee(dict(reversed(list(w.items()))), 5, "ff" * 32, "ab" * 32, bootstrap=[])
        self.assertEqual(one.candidates, two.candidates)
        self.assertEqual((one.k, one.quorum, len(one.candidates)), (5, 4, 5))  # exactly k, no spares
        other = draw_committee(w, 5, "ee" * 32, "ab" * 32, bootstrap=[])
        self.assertNotEqual(one.candidates, other.candidates)  # a new block reshuffles

    def test_miner_never_judges_itself(self) -> None:
        w = {"me": 10**9, "b": 1, "c": 1, "d": 1}
        c = draw_committee(w, 1, "11" * 32, "22" * 32, exclude={"me"}, bootstrap=[])
        self.assertNotIn("me", c.candidates)

    def test_too_few_judges_uses_bootstrap_then_refuses(self) -> None:
        self.assertIsNone(draw_committee({"a": 5}, 1, "11" * 32, "22" * 32, bootstrap=[]))
        c = draw_committee({"a": 5}, 1, "11" * 32, "22" * 32, bootstrap=["v1", "v2"])
        self.assertEqual(sorted(c.candidates), ["a", "v1", "v2"])

    def test_one_whale_cannot_take_every_seat(self) -> None:
        w = {f"a{i}": 1 for i in range(19)}
        w["whale"] = 10**6
        firsts = sum(draw_committee(w, 1, f"{i:064x}", "33" * 32, bootstrap=[]).candidates[0] == "whale"
                     for i in range(200))
        self.assertLess(firsts, 60)  # capped near 10% of the weight, not ~100%

    def test_size_grows_with_the_pool(self) -> None:
        self.assertEqual([committee_size(n) for n in (3, 9, 10, 29, 30)], [3, 3, 5, 5, 7])

    @mock.patch("haruhi_wallet.address.is_valid_address", return_value=True)
    def test_window_reads_recent_heights(self, _valid) -> None:
        vw = ValidatorWindow(size=2, keep=5)
        for h, addr in enumerate(["", "a", "b", "c"]):
            work = [{"payout_address": addr, "work_units": 10}] if addr else []
            vw.push_block({"height": h, "hash": f"h{h}", "pouw": {"work": work}})
        self.assertEqual(vw.weights_at(3), {"b": 10, "c": 10})  # "a" left the 2-block window
        self.assertEqual(vw.weights_at(2), {"a": 10, "b": 10})
        self.assertEqual(vw.hash_at(1), "h1")
        self.assertIsNone(vw.weights_at(7))


class SignedWorkTests(_ChainEnv):
    """A real self-pay job end to end with signed work active from height 2."""

    def setUp(self) -> None:
        super().setUp()  # block 1 (unsigned bootstrap) funds the payer
        self._signed = chain_node.SIGNED_WORK_FROM_HEIGHT
        chain_node.SIGNED_WORK_FROM_HEIGHT = 2
        self.judges = [JudgeValidator(keypair=self.store.keypair(self.store.create(f"v{i}").label))
                       for i in range(3)]
        self.env = mock.patch.dict(os.environ, {"BOOTSTRAP_VALIDATORS": ",".join(j.validator_id for j in self.judges)})
        self.env.start()
        self.chain = InProcessChain()
        self.identity = NodeIdentity.generate()
        gateway_app.ledger = RewardLedger(Path(self.tmp.name) / "r.db")
        self.worker = MinerWorker(model_id="pouw-mock", model_path="", require_gguf=False,
                                  payout_address=self.miner, identity=self.identity)
        gateway_app.orchestrator = Orchestrator(ledger=gateway_app.ledger, miner=self.worker,
                                                chain_client=self.chain, local_validators=self.judges)
        gateway_app.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])
        gateway_app.market.register_offer(
            CapacityOffer(miner_id=self.worker.miner_id, endpoint="", ram_gb=16, payout_address=self.miner,
                          models=[ModelOffer(model_id="pouw-mock")], price_atoms_per_1k_tokens=1),
            pinned=True)
        self.patches = [mock.patch.object(gateway_app, "USE_MARKET", True),
                        mock.patch.object(gateway_app, "prepared", PreparedJobs()),
                        mock.patch.object(gateway_app, "gateway_identity", NodeIdentity.generate())]
        for p in self.patches:
            p.start()
        self.client = TestClient(gateway_app.app)
        self.messages = [{"role": "user", "content": "Explain proof of useful work briefly."}]

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.env.stop()
        chain_node.SIGNED_WORK_FROM_HEIGHT = self._signed
        gateway_app.ledger.close()
        super().tearDown()

    def ask(self):
        prepared = self.client.post("/v1/jobs", json={"payer_address": self.payer, "model": "pouw-mock",
                                                      "max_tokens": 50, "messages": self.messages}).json()
        pay = check_request(prepared, address=self.payer, messages=self.messages, model="pouw-mock",
                            max_tokens=50, temperature=0.7, max_atoms=10**12)
        r = self.client.post(f"/v1/jobs/{prepared['job_id']}/run",
                             json={"payment": sign_request(pay, self.store.keypair("payer")).model_dump()})
        return prepared, r

    def test_signed_job_is_accepted_sealed_and_replays(self) -> None:
        prepared, r = self.ask()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(prepared["job"]["job_kind"], "text")
        out = r.json()
        proof = out["pouw"]["proof"]
        # Three are drawn; one drawn that this gateway can't reach just doesn't count.
        self.assertGreaterEqual(len(proof["votes"]), 2)
        self.assertLessEqual({v["validator_id"] for v in proof["votes"]}, {j.validator_id for j in self.judges})
        self.assertEqual(proof["seed_height"], prepared["job"]["seed_height"])

        # The wallet checks the answer itself, against the chain's committee.
        self.assertEqual(verify_answer(out, prepared["job_commitment"], "http://chain", self.chain.http), [])

        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        entry = block["pouw"]["work"][0]
        self.assertEqual(entry["job_kind"], "text")
        self.assertEqual(entry["miner_pubkey"], self.identity.node_id)
        # A node replaying from scratch checks every signature again.
        vw, ww = ValidatorWindow(), WorkWindow(chain_node.BURN_FLOOR_WINDOW_BLOCKS)
        for b in chain_node._blocks[:-1]:
            vw.push_block(b)
            if b["height"]:
                ww.push_block(b)
        self.assertTrue(chain_node._link_ok(chain_node._blocks[-2], block, set(), ww, vw))

        forged = {**block, "pouw": {**block["pouw"], "work": [dict(e) for e in block["pouw"]["work"]]}}
        forged["pouw"]["work"][0]["votes"] = [dict(v, accept=not v["accept"]) for v in entry["votes"]]
        self.assertFalse(chain_node._link_ok(chain_node._blocks[-2], forged, set(), ww, vw))

    def test_gateway_altering_the_answer_is_caught_by_the_wallet(self) -> None:
        prepared, r = self.ask()
        out = r.json()
        out["choices"][0]["message"]["content"] = "Something the miner never said."
        problems = verify_answer(out, prepared["job_commitment"])
        self.assertTrue(any("not what the miner signed" in p for p in problems))

    def test_wallet_checks_the_kind_it_signed_for_not_the_proofs(self) -> None:
        prepared, r = self.ask()
        out = r.json()
        self.assertEqual(out["pouw"]["proof"]["job_kind"], "text")
        out["pouw"]["proof"]["job_kind"] = "image"
        problems = verify_answer(out, prepared["job_commitment"])
        self.assertTrue(any("signed for a 'image' job" in p for p in problems), problems)

    def test_prepare_refuses_a_non_text_job(self) -> None:
        r = self.client.post("/v1/jobs", json={
            "payer_address": self.payer, "model": "pouw-mock", "max_tokens": 50,
            "messages": self.messages, "job_kind": "image"})
        self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(r.json()["detail"]["error"], "job_kind_refused")
        pictured = self.client.post("/v1/jobs", json={
            "payer_address": self.payer, "model": "pouw-mock", "max_tokens": 50,
            "messages": self.messages, "params": {"image_sha256": "ab" * 32}})
        self.assertEqual(pictured.status_code, 400, pictured.text)
        self.assertEqual(pictured.json()["detail"]["error"], "job_kind_refused")

    def test_unsigned_work_is_refused_after_activation(self) -> None:
        from test_block_rate import work
        req = work(self.miner, units=50)
        req.commitment.job_commitment = ""  # an old-style job: no receipt, no votes
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_work(req)
        self.assertIn("work proof", str(cm.exception.detail))

    def test_votes_from_outside_the_committee_are_refused(self) -> None:
        outsider = JudgeValidator(keypair=self.store.keypair(self.store.create("outsider").label))
        gateway_app.orchestrator.local_validators = [outsider, self.judges[0]]
        with mock.patch.object(self.worker, "run_job") as ran:
            _, r = self.ask()  # at most 1 of the drawn judges can be reached; 2 are needed
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (503, "validators_unavailable"))
        ran.assert_not_called()  # refused before the miner did any work
        self.assertEqual(self.chain.submitted, [])
        self.assertEqual(chain_node._held, {})  # the payer's coins were freed

    def test_forged_miner_receipt_is_refused(self) -> None:
        real = self.worker.run_job

        def forge(job):
            res = real(job)
            res.output_text, res.output_hash = "x", JobResult.hash_output("x")  # not what it signed
            return res

        with mock.patch.object(self.worker, "run_job", side_effect=forge):
            _, r = self.ask()
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (502, "bad_receipt"))

    def test_stale_committee_seed_is_dropped_before_sealing(self) -> None:
        _, r = self.ask()
        self.assertEqual(r.status_code, 200)
        entry = chain_node._pending_work[0]
        entry["seed_height"] = -100  # as if it waited far too long
        self.assertEqual(chain_node.seal_block(now=tip_time() + INTERVAL)["pouw"]["work"], [])
        self.assertEqual(chain_node._pending_work, [])
        self.assertEqual(chain_node._mempool, {})  # its payment went with it


class SealedPromptTests(SignedWorkTests):
    """Sealed prompts: the gateway relays ciphertext; miner and judges read it."""

    def setUp(self) -> None:
        super().setUp()
        from proto.sealing import publish_enc_key
        offer = gateway_app.market.offers[self.worker.miner_id]
        offer.node_pubkey = self.identity.node_id
        offer.enc_pubkey, offer.enc_sig = publish_enc_key(self.identity)

    def ask_sealed(self, tamper=None):
        from proto.sealing import prompt_sha256
        from wallet.selfpay import sealed_fields
        prepared = self.client.post("/v1/jobs", json={
            "payer_address": self.payer, "model": "pouw-mock", "max_tokens": 50,
            "prompt_sha256": prompt_sha256(prompt_from_messages(self.messages))}).json()
        if tamper:
            tamper(prepared)
        pay = check_request(prepared, address=self.payer, messages=self.messages, model="pouw-mock",
                            max_tokens=50, temperature=0.7, max_atoms=10**12)
        body = {"payment": sign_request(pay, self.store.keypair("payer")).model_dump(),
                **sealed_fields(prepared, self.messages)}
        return prepared, self.client.post(f"/v1/jobs/{prepared['job_id']}/run", json=body)

    def test_gateway_never_sees_the_prompt(self) -> None:
        seen = []
        real = self.worker.run_job

        def spy(job):
            seen.append(job.model_copy())
            return real(job)

        with mock.patch.object(self.worker, "run_job", side_effect=spy):
            prepared, r = self.ask_sealed()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertNotIn("prompt", prepared["job"])
        job = seen[0]
        self.assertEqual(job.prompt, "")  # what the gateway handed the miner
        self.assertNotIn(b"useful work", bytes.fromhex(job.sealed_prompt))
        self.assertGreaterEqual(len(job.committee), 2)
        proof = r.json()["pouw"]["proof"]
        self.assertTrue(all(v["accept"] for v in proof["votes"]))  # the judges could read it
        self.assertEqual(verify_answer(r.json(), prepared["job_commitment"], "http://chain", self.chain.http), [])
        self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))

    def test_wallet_refuses_a_swapped_miner_key(self) -> None:
        from proto.sealing import publish_enc_key
        from wallet.selfpay import SelfPayRefused
        evil = NodeIdentity.generate()

        def swap(prepared):
            prepared["miner_keys"]["enc_pubkey"], prepared["miner_keys"]["enc_sig"] = publish_enc_key(evil)

        with self.assertRaisesRegex(SelfPayRefused, "encryption key"):
            self.ask_sealed(tamper=swap)

    def test_miner_seals_only_to_keys_their_owners_signed(self) -> None:
        from proto.sealing import encrypt_prompt, publish_enc_key, seal
        from proto.signing import validator_address
        ct, k = encrypt_prompt("user: hi")
        job = InferenceJob(model_id="pouw-mock", prompt="", prompt_sha256=__import__("hashlib").sha256(b"user: hi").hexdigest(),
                           sealed_prompt=ct, prompt_key=seal(publish_enc_key(self.identity)[0], k))
        honest = self.judges[0].enc_key()
        fake_pub, fake_sig = publish_enc_key(NodeIdentity.generate())
        forged = dict(self.judges[1].enc_key(), enc_pubkey=fake_pub)  # gateway swapped the key
        job.committee = [honest, forged]
        res = self.worker.run_job(job)
        self.assertEqual(set(res.sealed_keys), {honest["validator_id"]})
        self.assertEqual(validator_address(honest["validator_pubkey"]), honest["validator_id"])


class HoldReleaseTests(_ChainEnv):
    def test_sealing_is_hybrid_post_quantum(self) -> None:
        from proto import sealing

        me = NodeIdentity.generate()
        priv = sealing.enc_private_for(me)
        pub = sealing.enc_public_hex(priv)
        self.assertEqual(len(bytes.fromhex(pub)), 32 + 1184)  # X25519 key | ML-KEM-768 key
        self.assertEqual(pub, sealing.enc_public_hex(sealing.enc_private_for(me)))  # from the seed
        sealed = sealing.seal(pub, b"K" * 32)
        self.assertEqual(len(bytes.fromhex(sealed)), 32 + 1088 + 32 + 16)
        self.assertEqual(sealing.open_sealed(priv, sealed), b"K" * 32)
        other = sealing.enc_private_for(NodeIdentity.generate())
        with self.assertRaises(Exception):
            sealing.open_sealed(other, sealed)
        # Swapping in the other party's ML-KEM half alone is enough to lock the owner out.
        mixed = pub[:64] + sealing.enc_public_hex(other)[64:]
        with self.assertRaises(Exception):
            sealing.open_sealed(priv, sealing.seal(mixed, b"K" * 32))
        # A bare X25519 key, as published before ML-KEM, is not an encryption key any more.
        self.assertFalse(sealing.enc_key_ok(me.node_id, pub[:64], "00"))
        with self.assertRaises(ValueError):
            sealing.seal(pub[:64], b"K" * 32)

    def test_only_the_holding_gateway_can_release(self) -> None:
        gw = NodeIdentity.generate()
        pay = self.bound(self.miner)
        hold(pay, gateway_pubkey=gw.node_id)
        with self.assertRaises(HTTPException) as cm:
            chain_node.release_payment(chain_node.ReleaseHoldRequest(txid=pay.txid))
        self.assertEqual(cm.exception.status_code, 403)
        other = NodeIdentity.generate().sign(release_message(pay.txid)).hex()
        with self.assertRaises(HTTPException):
            chain_node.release_payment(chain_node.ReleaseHoldRequest(txid=pay.txid, signature=other))
        sig = gw.sign(release_message(pay.txid)).hex()
        self.assertTrue(chain_node.release_payment(chain_node.ReleaseHoldRequest(txid=pay.txid, signature=sig))["released"])


class ValidatorPoolTests(unittest.TestCase):
    """Pull validators: the gateway hands tasks only to drawn candidates."""

    def setUp(self) -> None:
        import tempfile
        from haruhi_wallet.store import WalletStore
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        s = WalletStore(Path(self.tmp.name) / "w.json")
        self.judges = [JudgeValidator(keypair=s.keypair(s.create(f"v{i}").label)) for i in range(4)]
        self.pool = ValidatorPool()
        self.job = InferenceJob(job_id="j", model_id="m", prompt="user: name a colour")
        ident = NodeIdentity.generate()
        self.result = JobResult.from_output(job_id="j", miner_id="x", model_id="m", output_text="Blue.",
                                            tokens_generated=2, latency_ms=1).sign(ident, self.job.commitment())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def serve(self, judge: JudgeValidator, stop: threading.Event) -> None:
        while not stop.is_set():
            t = self.pool.poll(judge.validator_id, 0.2)
            if t is not None:
                self.pool.deliver(judge.validator_id, t.task_id, judge.evaluate(t.job, t.result))

    def test_votes_come_from_connected_candidates(self) -> None:
        stop = threading.Event()
        threads = [threading.Thread(target=self.serve, args=(j, stop), daemon=True) for j in self.judges[:3]]
        for t in threads:
            t.start()
        try:
            time.sleep(0.3)
            sources = {a: (lambda a: lambda job, res, ben="", spot=None: self.pool.ask(a, job, res, 5, ben))(a)
                       for a in self.pool.live()}
            candidates = [self.judges[3].validator_id] + [j.validator_id for j in self.judges[:3]]
            votes = collect_signed_votes(candidates, sources, self.job, self.result)
        finally:
            stop.set()
        self.assertEqual(sorted(v.validator_id for v in votes), sorted(j.validator_id for j in self.judges[:3]))
        self.assertTrue(all(v.signature_ok() and v.accept for v in votes))

    def source(self, judge: JudgeValidator, delay: float, accept: bool = True):
        """A vote source that answers after `delay` seconds, accepting or not."""
        if not accept:
            judge._verdicts[(self.job.job_id, self.job.commitment(), self.result.output_hash)] = False

        def ask(job, res, ben="", spot=None):
            time.sleep(delay)
            return judge.evaluate(job, res)
        return ask

    def collect(self, delays_accepts, quorum, grace_s=0.0):
        sources = {j.validator_id: self.source(j, d, a) for j, (d, a) in zip(self.judges, delays_accepts)}
        started = time.monotonic()
        votes = collect_signed_votes(list(sources), sources, self.job, self.result, quorum=quorum, grace_s=grace_s)
        return votes, time.monotonic() - started

    def test_stops_once_a_quorum_accepts(self) -> None:
        votes, took = self.collect([(0.0, True), (0.05, True), (3.0, True)], quorum=2)
        self.assertLess(took, 1.5)
        self.assertEqual(len(votes), 2)
        self.assertTrue(all(v.accept for v in votes))

    def test_stops_once_a_quorum_is_out_of_reach(self) -> None:
        votes, took = self.collect([(0.0, False), (0.05, False), (3.0, True)], quorum=2)
        self.assertLess(took, 1.5)
        self.assertEqual([v.accept for v in votes], [False, False])

    def test_votes_within_the_grace_still_count(self) -> None:
        votes, took = self.collect([(0.0, True), (0.0, True), (0.2, True), (3.0, True)], quorum=2, grace_s=0.6)
        self.assertLess(took, 1.5)
        self.assertEqual(len(votes), 3)  # the 0.2 s vote is in, the 3 s one is not

    def test_without_a_quorum_everyone_is_waited_for(self) -> None:
        votes, took = self.collect([(0.0, True), (0.0, True), (0.4, True)], quorum=None)
        self.assertGreaterEqual(took, 0.35)
        self.assertEqual(len(votes), 3)  # audits and spot checks: every answer counts

    def test_a_foreign_vote_does_not_count(self) -> None:
        t_ready = threading.Event()

        def impostor() -> None:
            t = self.pool.poll(self.judges[0].validator_id, 2)
            t_ready.set()
            vote = self.judges[1].evaluate(t.job, t.result)  # signed by someone else
            self.pool.deliver(self.judges[0].validator_id, t.task_id, vote)

        th = threading.Thread(target=impostor, daemon=True)
        th.start()
        time.sleep(0.1)
        self.assertIsNone(self.pool.ask(self.judges[0].validator_id, self.job, self.result, 1))


if __name__ == "__main__":
    unittest.main()


class GatewayFailoverTests(unittest.TestCase):
    def test_wallet_moves_past_a_down_gateway(self) -> None:
        import httpx
        from haruhi_wallet.keys import generate_keypair
        from wallet.selfpay import GatewayError, pay_and_run
        hit = []

        def handler(req: httpx.Request) -> httpx.Response:
            hit.append(req.url.host)
            if req.url.host == "down.example":
                return httpx.Response(503, json={"detail": {"message": "busy"}})
            return httpx.Response(400, json={"detail": {"error": "bad_address", "message": "nope"}})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with self.assertRaises(GatewayError) as cm:
            pay_and_run(["https://down.example", "https://up.example", "https://never.example"],
                        keypair=generate_keypair(), address="x", messages=[{"role": "user", "content": "hi"}],
                        max_atoms=1, client=client)
        self.assertEqual(cm.exception.status, 400)  # a bad request isn't retried elsewhere
        self.assertEqual(hit, ["down.example", "up.example"])


class ReviewRegressionTests(_ChainEnv):
    """Findings from the 2026-11-28 review of the signed-work code."""

    def test_unsigned_work_queued_before_activation_is_not_sealed_after_it(self) -> None:
        from test_block_rate import work
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9
        chain_node.submit_work(work(self.miner, units=50))  # accepted: signed work not active yet
        old = chain_node.SIGNED_WORK_FROM_HEIGHT
        chain_node.SIGNED_WORK_FROM_HEIGHT = 2  # the next block is past activation
        try:
            block = chain_node.seal_block(now=tip_time() + INTERVAL)
            self.assertEqual(block["pouw"]["work"], [])  # not in a block every peer rejects
            self.assertTrue(chain_node._link_ok(chain_node._blocks[-2], block))
            self.assertEqual(chain_node._pending_work, [])
        finally:
            chain_node.SIGNED_WORK_FROM_HEIGHT = old

    def test_bootstrap_list_is_a_height_schedule(self) -> None:
        from chain.committee import bootstrap_validators
        with mock.patch.dict(os.environ, {"BOOTSTRAP_VALIDATORS": "a,b,c"}):
            self.assertEqual(bootstrap_validators(0), ["a", "b", "c"])
        with mock.patch.dict(os.environ, {"BOOTSTRAP_VALIDATORS": "0:a,b,c;500:d,e,f"}):
            self.assertEqual(bootstrap_validators(499), ["a", "b", "c"])  # old blocks keep their judges
            self.assertEqual(bootstrap_validators(500), ["d", "e", "f"])

    def test_seed_must_be_a_recent_block(self) -> None:
        h = chain_node._blocks[-1]["height"] + 1
        with mock.patch.dict(os.environ, {"BOOTSTRAP_VALIDATORS": "x,y,z"}):
            self.assertIsNotNone(chain_node.committee_for("ab" * 32, self.miner, h - 1, h))
            self.assertIsNone(chain_node.committee_for("ab" * 32, self.miner, h, h))  # not sealed yet
            self.assertIsNone(chain_node.committee_for("ab" * 32, self.miner, h - 40, h))

    def test_a_hold_placed_by_someone_else_is_refused(self) -> None:
        pay = self.bound(self.miner)
        hold(pay, gateway_pubkey=NodeIdentity.generate().node_id)  # e.g. the payer, with a key of its own
        with self.assertRaises(HTTPException) as cm:
            hold(pay)
        self.assertEqual(cm.exception.status_code, 409)
        with self.assertRaises(HTTPException) as cm:
            hold(self.bound(self.miner, nonce=0), gateway_pubkey="")
        self.assertEqual(cm.exception.status_code, 400)

    def test_non_addresses_never_enter_the_pool(self) -> None:
        from chain.committee import _work_by_address
        block = {"height": 5, "pouw": {"work": [
            {"payout_address": "m-0123456789abcdef", "work_units": 9},
            {"payout_address": self.miner, "work_units": 4}]}}
        self.assertEqual(_work_by_address(block), {self.miner: 4})


class WalletJobIdTests(unittest.TestCase):
    def test_wallet_refuses_a_replaced_job_id(self) -> None:
        import tempfile
        from proto.schemas import InferenceJob
        from wallet.selfpay import SelfPayRefused
        from haruhi_wallet.store import WalletStore
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            s = WalletStore(Path(d) / "w.json")
            me, miner = s.create("me").address, s.create("m").address
        job = InferenceJob(job_id="f" * 32, model_id="m", prompt=HI_PROMPT, max_tokens=8)
        prepared = {"job_id": job.job_id, "job_commitment": job.commitment(),
                    "job": {"job_id": job.job_id, "model_id": "m", "prompt": HI_PROMPT,
                            "temperature": 0.7, "max_tokens": 8},
                    "payment": {"from_address": me, "to_address": miner, "atoms": 5, "fee_atoms": 5,
                                "nonce": 0, "job_commitment": job.commitment()}}
        args = dict(address=me, messages=[{"role": "user", "content": "hi"}], model="m", max_tokens=8,
                    temperature=0.7, max_atoms=100)
        check_request(prepared, **args, job_id="f" * 32)
        with self.assertRaisesRegex(SelfPayRefused, "replaced the job id"):
            check_request(prepared, **args, job_id="0" * 32)
