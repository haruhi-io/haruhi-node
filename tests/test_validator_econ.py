"""Validator deposits, pay and penalties; seed binding; wallet-chosen miners; sync safety."""

from __future__ import annotations

import os
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

import chain.committee as committee_mod
import gateway.app as gateway_app
from chain import node as chain_node
from chain.committee import ValidatorWindow, split_validator_reward, verify_proof
from chain.emission import reward_atoms
from gateway.market import CapacityMarket
from gateway.orchestrator import Orchestrator
from ledger.rewards import RewardLedger
from proto.capacity import CapacityOffer, ModelOffer
from proto.draw import weighted_rank
from proto.schemas import Attestation, InferenceJob, JobResult, PouwCommitment, ValidatorVote
from shard.transport import NodeIdentity
from validator.judge import JudgeValidator
from haruhi_wallet.tx import build_signed_transfer
from wallet.bond import build_signed_bond
from wallet.selfpay import SelfPayRefused, check_request, rank_miners

from test_block_rate import tip_time, work
from test_selfpay import INTERVAL, REGISTRY, InProcessChain, _ChainEnv
from proto.schemas import prompt_from_messages

HI_PROMPT = prompt_from_messages([{"role": "user", "content": "hi"}])

BOND = 100_000_000  # 1 HRH in these tests
GOOD = "Proof of useful work pays miners for running the models that people actually ask for."
JUNK = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def _set(name: str, value: int):
    """Patch a consensus setting in both modules that hold it."""
    return [mock.patch.object(committee_mod, name, value), mock.patch.object(chain_node, name, value)]


class EconEnv(_ChainEnv):
    """Eight bonded validators with work on chain; deposits count from height 3, signed work from 4."""

    N = 8

    def setUp(self) -> None:
        super().setUp()  # block 1 funds the payer
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9  # these tests are about votes, not fees
        self._signed = chain_node.SIGNED_WORK_FROM_HEIGHT
        self.identity = NodeIdentity.generate()
        self.judges: dict[str, JudgeValidator] = {}
        for i in range(self.N):
            label = self.store.create(f"v{i}").label
            j = JudgeValidator(keypair=self.store.keypair(label))
            j.label = label
            self.judges[j.validator_id] = j
        for addr in self.judges:  # block 2: every validator earns work (and coins)
            chain_node.submit_work(work(addr, units=100))
        self.seal()
        for addr, j in self.judges.items():  # block 3: they all bond
            chain_node.bond_send(build_signed_bond(
                keypair=j.keypair, from_address=addr, kind="bond", atoms=BOND, nonce=0, fee_atoms=1000))
        chain_node.submit_work(work(self.payer, units=10))
        self.seal()
        self.patches = (_set("VALIDATOR_BOND_FROM_HEIGHT", 3) + _set("VALIDATOR_BOND_ATOMS", BOND)
                        + _set("UNBOND_DELAY_BLOCKS", 3))
        for p in self.patches:
            p.start()
        chain_node.SIGNED_WORK_FROM_HEIGHT = 4

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        chain_node.SIGNED_WORK_FROM_HEIGHT = self._signed
        super().tearDown()

    def seal(self) -> dict:
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertIsNotNone(block)
        return block

    def signed_job(self, text: str = GOOD, accept: bool = True, seed: int | None = None):
        """Queue a signed job whose drawn committee all vote `accept` (whatever the text)."""
        tip = chain_node._blocks[-1]["height"]
        seed = tip if seed is None else seed
        job = InferenceJob(model_id="m", prompt="user: explain proof of useful work", max_tokens=64,
                           seed_height=seed)
        result = JobResult.from_output(
            job_id=job.job_id, miner_id="x", model_id="m", output_text=text, tokens_generated=20,
            latency_ms=1.0, payout_address=self.miner).sign(self.identity, job.commitment())
        c = chain_node.committee_for(job.commitment(), self.miner, seed, tip + 1)
        votes = [ValidatorVote(job_id=job.job_id, validator_id="", accept=accept, score=1.0).sign(
            self.judges[a].keypair, job.commitment(), result.output_hash, seed_height=seed)
            for a in c.candidates]
        att = Attestation(
            job_id=job.job_id, miner_id=result.miner_id, output_hash=result.output_hash, votes=votes,
            quorum_passed=True, accept_ratio=1.0 if accept else 0.0, payout_address=self.miner, work_units=20,
            job_commitment=job.commitment(), job_inner=job.inner_commitment(), model_id="m", tokens_generated=20,
            miner_pubkey=result.miner_pubkey, miner_sig=result.miner_sig, seed_height=seed)
        com = PouwCommitment(
            job_id=job.job_id, job_commitment=job.commitment(), output_hash=result.output_hash,
            work_root=att.work_root(), miner_id=result.miner_id,
            validator_ids=[v.validator_id for v in votes], payout_address=self.miner, work_units=20)
        chain_node.submit_work(chain_node.SubmitWorkRequest(commitment=com, attestation=att))
        return job, result, c


class BondTests(EconEnv):
    def test_only_bonded_validators_are_drawn(self) -> None:
        pool = chain_node._vwindow.pool_at(3)
        self.assertEqual(set(pool), set(self.judges))  # the payer has work but no deposit
        self.assertNotIn(self.payer, pool)
        _, _, c = self.signed_job()
        self.assertEqual(len(c.candidates), 3)
        self.assertLessEqual(set(c.candidates), set(self.judges))

    def test_unbonding_leaves_the_pool_at_once_and_pays_back_after_the_wait(self) -> None:
        addr, j = next(iter(self.judges.items()))
        before = chain_node._balances[addr]
        chain_node.bond_send(build_signed_bond(keypair=j.keypair, from_address=addr, kind="unbond",
                                               atoms=BOND, nonce=1, fee_atoms=1000))
        self.signed_job()
        self.seal()  # block 4: unbond applied, release at 4 + 3 = 7
        self.assertNotIn(addr, chain_node._vwindow.pool_at(4))
        self.assertIn(addr, chain_node._vwindow.pool_at(3))  # an older seed still sees the deposit
        locked = [{"address": addr, "atoms": BOND, "release_height": 7}]
        self.assertEqual(chain_node.bond_status(addr)["unbonding"], locked)
        # (Its balance may still rise: it can be drawn for jobs seeded before it left, and is paid for those.)
        self.assertLess(chain_node._balances[addr], before - 1000 + BOND)
        for _ in range(2):
            self.signed_job()
            self.seal()
        self.assertEqual(chain_node.bond_status(addr)["unbonding"], locked)  # block 6: still locked
        mid = chain_node._balances[addr]
        self.signed_job()
        self.seal()  # block 7
        self.assertEqual(chain_node.bond_status(addr)["unbonding"], [])
        self.assertGreaterEqual(chain_node._balances[addr], mid + BOND)

    def test_cannot_unbond_more_than_is_bonded(self) -> None:
        addr, j = next(iter(self.judges.items()))
        with self.assertRaises(HTTPException):
            chain_node.bond_send(build_signed_bond(keypair=j.keypair, from_address=addr, kind="unbond",
                                                   atoms=BOND + 1, nonce=1, fee_atoms=1000))

    def test_replay_reaches_the_same_state(self) -> None:
        addr, j = next(iter(self.judges.items()))
        chain_node.bond_send(build_signed_bond(keypair=j.keypair, from_address=addr, kind="unbond",
                                               atoms=BOND, nonce=1, fee_atoms=1000))
        for _ in range(4):
            self.signed_job()
            self.seal()
        live = (dict(chain_node._balances), dict(chain_node._bonds), list(chain_node._unbonding))
        blocks = list(chain_node._blocks)
        # Every block passes the checks a syncing node runs, and re-applying gives the same balances.
        vw, seen, disputed = ValidatorWindow(), set(), set()
        vw.push_block(blocks[0])
        from chain.burn_floor import WorkWindow
        ww = WorkWindow(chain_node.BURN_FLOOR_WINDOW_BLOCKS)
        for i in range(1, len(blocks)):
            self.assertTrue(chain_node._link_ok(blocks[i - 1], blocks[i], seen, ww, vw, blocks[:i], disputed), i)
            ww.push_block(blocks[i])
            vw.push_block(blocks[i])
        with chain_node._chain_lock:
            chain_node._rebuild_state_locked()
        self.assertEqual((dict(chain_node._balances), dict(chain_node._bonds), list(chain_node._unbonding)), live)


class ValidatorPayTests(EconEnv):
    def test_validators_get_their_share_of_the_block_reward(self) -> None:
        _, _, c = self.signed_job()
        block = self.seal()
        outs = block["tx"][0]["outputs"]
        self.assertEqual(sum(o["value_atoms"] for o in outs), reward_atoms(4))
        paid = {o["address"]: o["value_atoms"] for o in outs if o.get("validator")}
        self.assertEqual(set(paid), set(c.candidates))
        self.assertEqual(sum(paid.values()), reward_atoms(4) * 5 // 100)
        miner = next(o for o in outs if not o.get("validator"))
        self.assertEqual((miner["address"], miner["value_atoms"]), (self.miner, reward_atoms(4) - sum(paid.values())))

    def test_pay_is_for_voting_not_for_agreeing(self) -> None:
        w = [{"work_units": 30, "votes": [{"validator_id": "a", "accept": True},
                                           {"validator_id": "b", "accept": False},
                                           {"validator_id": "c", "accept": True}]}]
        self.assertEqual(split_validator_reward(900, w), {"a": 300, "b": 300, "c": 300})
        self.assertEqual(split_validator_reward(900, [{"work_units": 5, "votes": []}]), {})


class QuorumTests(EconEnv):
    def test_leaving_votes_out_gains_nothing(self) -> None:
        self.signed_job()
        entry = dict(chain_node._pending_work[0])
        committee = chain_node.committee_for(entry["job_commitment"], self.miner, entry["seed_height"], 4)
        two = dict(entry, votes=entry["votes"][:2], accept_ratio=1.0)
        self.assertEqual(verify_proof(two, committee), "")  # 2 accepts of the 3 drawn: enough
        one = dict(entry, votes=entry["votes"][:1], accept_ratio=1.0)
        self.assertIn("1 of the 3", verify_proof(one, committee))  # hiding two rejects doesn't help

    def test_votes_cannot_be_moved_to_another_seed_block(self) -> None:
        self.signed_job(seed=3)
        entry = dict(chain_node._pending_work[0], seed_height=2)  # a gateway re-rolling the draw
        self.assertNotEqual(chain_node._check_signed_entry(entry, 4), "")

    def test_wallet_refuses_a_seed_that_is_not_the_tip(self) -> None:
        job = InferenceJob(job_id="f" * 32, model_id="m", prompt=HI_PROMPT, max_tokens=8, seed_height=3)
        prepared = {"job_id": job.job_id, "job_commitment": job.commitment(),
                    "job": {"job_id": job.job_id, "model_id": "m", "prompt": HI_PROMPT,
                            "temperature": 0.7, "max_tokens": 8, "seed_height": 3},
                    "payment": {"from_address": self.payer, "to_address": self.miner, "atoms": 5,
                                "fee_atoms": 5, "nonce": 0, "job_commitment": job.commitment()}}
        args = dict(address=self.payer, messages=[{"role": "user", "content": "hi"}], model="m",
                    max_tokens=8, temperature=0.7, max_atoms=100)
        check_request(prepared, **args, tip_height=3)
        with self.assertRaisesRegex(SelfPayRefused, "not the block this wallet named"):
            check_request(prepared, **args, tip_height=4)
        with self.assertRaisesRegex(SelfPayRefused, "not the miner this wallet chose"):
            check_request(prepared, **args, miner_address=self.payer)


class DisputeTests(EconEnv):
    def junk_on_chain(self):
        """Block 4 records junk that its (colluding) committee approved; block 5 follows."""
        job, result, c = self.signed_job(text=JUNK)
        self.seal()
        self.signed_job()
        self.seal()
        return job, result, c

    def auditors(self, job_height: int, job_id: str, beneficiary: str) -> dict:
        return chain_node.audit_committee(job_height, job_id, beneficiary)

    def test_audit_slashes_the_validators_that_approved_junk(self) -> None:
        job, result, c = self.junk_on_chain()
        info = self.auditors(4, job.job_id, self.payer)
        panel = info["panel"]
        self.assertEqual((panel["k"], panel["quorum"]), (5, 4))  # everyone else: 8 - the 3 who voted
        self.assertFalse(set(panel["candidates"]) & set(c.candidates))
        votes = [self.judges[a].audit(job, result, self.payer) for a in panel["candidates"]]
        self.assertTrue(all(not v.accept for v in votes))  # honest judges reject character garbage
        evidence = {"kind": "audit", "job_height": 4, "job_id": job.job_id, "beneficiary": self.payer,
                    "pool_height": info["pool_height"], "votes": committee_mod.compact_votes(votes)}
        self.assertEqual(chain_node.submit_dispute(dict(evidence))["would_slash"], sorted(c.candidates))

        payer_before = chain_node._balances[self.payer]
        supply_before = sum(chain_node._balances.values())
        self.signed_job()
        block = self.seal()  # block 6 settles it
        settled = next(t["dispute"] for t in block["tx"] if t.get("dispute"))
        self.assertEqual(settled["slashed"], sorted(c.candidates))
        penalty = 3 * (BOND // 2)
        self.assertEqual(chain_node._balances[self.payer], payer_before + penalty // 2)
        for a in c.candidates:
            self.assertNotIn(a, chain_node._bonds)  # out of the pool
            self.assertEqual(chain_node.bond_status(a)["unbonding"],
                             [{"address": a, "atoms": BOND // 2, "release_height": 9}])
            self.assertNotIn(a, chain_node._vwindow.pool_at(6))
        # Half of what was taken is gone for good.
        self.assertEqual(sum(chain_node._balances.values()), supply_before + reward_atoms(6) + penalty // 2)
        self.assertTrue(chain_node._link_ok(chain_node._blocks[-2], block, set(), None, None, None, set()))
        # The same job can't be disputed twice.
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_dispute(dict(evidence))
        self.assertIn("already disputed", cm.exception.detail)

    def test_a_dispute_the_panel_does_not_back_changes_nothing(self) -> None:
        job, result, _ = self.signed_job(text=GOOD)
        self.seal()
        self.signed_job()
        self.seal()
        info = self.auditors(4, job.job_id, self.payer)
        votes = [self.judges[a].audit(job, result, self.payer) for a in info["panel"]["candidates"]]
        self.assertTrue(all(v.accept for v in votes))
        with self.assertRaises(HTTPException) as cm:
            chain_node.submit_dispute({"kind": "audit", "job_height": 4, "job_id": job.job_id,
                                       "beneficiary": self.payer, "pool_height": info["pool_height"],
                                       "votes": committee_mod.compact_votes(votes)})
        self.assertIn("auditors reject", cm.exception.detail)

    def test_audit_votes_cannot_pay_someone_else(self) -> None:
        job, result, _ = self.junk_on_chain()
        info = self.auditors(4, job.job_id, self.payer)
        votes = [self.judges[a].audit(job, result, self.payer) for a in info["panel"]["candidates"]]
        thief = self.store.create("thief").address
        with self.assertRaises(HTTPException):
            chain_node.submit_dispute({"kind": "audit", "job_height": 4, "job_id": job.job_id,
                                       "beneficiary": thief, "pool_height": info["pool_height"],
                                       "votes": committee_mod.compact_votes(votes)})

    def test_a_forged_slash_list_makes_the_block_invalid(self) -> None:
        job, result, c = self.junk_on_chain()
        info = self.auditors(4, job.job_id, self.payer)
        votes = [self.judges[a].audit(job, result, self.payer) for a in info["panel"]["candidates"]]
        chain_node.submit_dispute({"kind": "audit", "job_height": 4, "job_id": job.job_id,
                                   "beneficiary": self.payer, "pool_height": info["pool_height"],
                                   "votes": committee_mod.compact_votes(votes)})
        self.signed_job()
        block = self.seal()
        prev = chain_node._blocks[-2]
        innocent = next(a for a in self.judges if a not in c.candidates)
        forged = {**block, "tx": [dict(t) for t in block["tx"]]}
        for t in forged["tx"]:
            if t.get("dispute"):
                t["dispute"] = dict(t["dispute"], slashed=[innocent])
        forged["hash"] = chain_node._block_hash(forged["height"], prev["hash"], forged["pouw"]["work_root"],
                                                chain_node.tx_root(forged["tx"]), int(forged["time"]))
        self.assertFalse(chain_node._link_ok(prev, forged, set(), None, None, None, set()))

    def test_double_vote_burns_the_whole_deposit(self) -> None:
        job, result, c = self.junk_on_chain()
        cheat = self.judges[c.candidates[0]]
        other = ValidatorVote(job_id=job.job_id, validator_id="", accept=False, score=0.0).sign(
            cheat.keypair, job.commitment(), result.output_hash, seed_height=job.seed_height)
        mine = next(v for v in chain_node._blocks[4]["pouw"]["work"][0]["votes"]
                    if v["validator_id"] == cheat.validator_id)
        chain_node.submit_dispute({"kind": "double_vote", "job_height": 4, "job_id": job.job_id,
                                   "validator_pubkey": cheat.keypair.public_key_hex,
                                   "sig_accept": mine["signature"], "sig_reject": other.signature})
        supply = sum(chain_node._balances.values())
        self.signed_job()
        self.seal()
        self.assertNotIn(cheat.validator_id, chain_node._bonds)
        self.assertEqual(chain_node.bond_status(cheat.validator_id)["unbonding"], [])
        self.assertEqual(sum(chain_node._balances.values()), supply + reward_atoms(6))  # all burned

    def test_gateway_runs_an_audit_and_files_it(self) -> None:
        job, result, c = self.junk_on_chain()
        chain = InProcessChain()
        ledger = RewardLedger(Path(self.tmp.name) / "r.db")
        try:
            orch = Orchestrator(ledger=ledger, chain_client=chain, local_validators=list(self.judges.values()))
            out = orch.audit(job, JUNK, 4, self.payer)
        finally:
            ledger.close()
        self.assertTrue(out["upheld"])
        self.assertEqual((out["rejects"], out["panel_size"]), (5, 5))
        self.assertEqual(out["chain"]["would_slash"], sorted(c.candidates))
        with self.assertRaisesRegex(ValueError, "not the job and answer"):
            orch.audit(job, "some other text", 4, self.payer)


class ReviewTwoTests(EconEnv):
    """Findings from the second review (2026-11-28)."""

    def test_validator_signs_nothing_about_text_that_is_not_the_hash(self) -> None:
        job, result, c = self.signed_job()
        judge = self.judges[c.candidates[0]]
        self.assertTrue(judge.evaluate(job, result).signature)
        tampered = result.model_copy(update={"output_text": "something else entirely"})
        vote = judge.evaluate(job, tampered)  # same output_hash, different text
        self.assertEqual((vote.accept, vote.signature), (False, ""))  # no second, opposite signature
        audit = judge.audit(job, tampered, self.payer)
        self.assertEqual((audit.accept, audit.signature), (False, ""))

    def test_one_verdict_per_job_and_answer(self) -> None:
        job, result, c = self.signed_job()
        judge = self.judges[c.candidates[0]]
        first = judge.evaluate(job, result)
        judge._seen.clear()
        with mock.patch.object(judge, "_judge", return_value=judge._vote(job, not first.accept, 0.0, "flip")):
            self.assertEqual(judge.evaluate(job, result).accept, first.accept)

    def test_a_dispute_has_one_spelling(self) -> None:
        job, result, c = self.signed_job(text=JUNK)
        self.seal()
        self.signed_job()
        self.seal()
        info = chain_node.audit_committee(4, job.job_id, self.payer)
        votes = committee_mod.compact_votes(
            [self.judges[a].audit(job, result, self.payer) for a in info["panel"]["candidates"]])
        base = {"kind": "audit", "job_id": job.job_id, "beneficiary": self.payer,
                "pool_height": info["pool_height"], "votes": votes}
        for height in ("4", 4.0, " 4", True, float("inf")):
            with self.assertRaises(HTTPException) as cm:
                chain_node.submit_dispute({**base, "job_height": height})
            self.assertEqual(cm.exception.status_code, 400)
        chain_node.submit_dispute({**base, "job_height": 4, "extra": "ignored"})
        self.signed_job()
        block = self.seal()
        disputes = [t["dispute"] for t in block["tx"] if t.get("dispute")]
        self.assertEqual(len(disputes), 1)
        self.assertNotIn("extra", disputes[0])
        for a in c.candidates:  # slashed once: half is left, not a sixteenth
            self.assertEqual(sum(u["atoms"] for u in chain_node.bond_status(a)["unbonding"]), BOND // 2)

    def test_the_chain_checks_the_seed_inside_the_commitment(self) -> None:
        self.signed_job(seed=3)
        entry = dict(chain_node._pending_work[0], seed_height=2)
        self.assertIn("does not name this seed block", chain_node._check_signed_entry(entry, 4))

    def test_leaving_someone_out_does_not_reshuffle_the_draw(self) -> None:
        pool = {a: 100 for a in self.judges}
        full = committee_mod.draw_committee(pool, 3, "aa" * 32, "bb" * 32, bootstrap=[])
        for left_out in list(pool):
            c = committee_mod.draw_committee(pool, 3, "aa" * 32, "bb" * 32, exclude={left_out}, bootstrap=[])
            self.assertLessEqual(len(set(c.candidates) - set(full.candidates)), 1)
            if left_out not in full.candidates:
                self.assertEqual(c.candidates, full.candidates)  # a miner the draw missed changes nothing

    def test_draw_is_proportional_to_weight(self) -> None:
        firsts = sum(weighted_rank({"heavy": 3, "light": 1}, f"s{i}", 1) == ["heavy"] for i in range(2000))
        self.assertTrue(1400 < firsts < 1600, firsts)  # 3/4 of the time

    def test_a_block_cannot_smuggle_a_deposit_change(self) -> None:
        self.signed_job()
        block = self.seal()
        prev = chain_node._blocks[-2]
        victim = next(iter(self.judges))
        self.assertTrue(chain_node._link_ok(prev, block, set(), None, None, None, set()))

        def rehash(b: dict) -> dict:
            b["hash"] = chain_node._block_hash(b["height"], prev["hash"], b["pouw"]["work_root"],
                                               chain_node.tx_root(b["tx"]), int(b["time"]))
            return b

        fake = {"kind": "unbond", "from_address": victim, "atoms": BOND, "fee_atoms": 1000, "nonce": 0,
                "public_key_hex": "00" * 32, "signature_hex": "00" * 64, "txid": "ab" * 32, "created_at": 1.0}
        on_coinbase = rehash({**block, "tx": [{**block["tx"][0], "bond": fake}, *block["tx"][1:]]})
        self.assertFalse(chain_node._link_ok(prev, on_coinbase, set(), None, None, None, set()))
        unsigned = rehash({**block, "tx": [*block["tx"], {"coinbase": False, "bond": fake}]})
        self.assertFalse(chain_node._link_ok(prev, unsigned, set(), None, None, None, set()))


class MinerChoiceTests(_ChainEnv):
    """The wallet draws the miner from work on chain; the gateway must honour it."""

    def setUp(self) -> None:
        super().setUp()
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9
        self.m2 = self.store.create("miner2").address
        self.ghost = self.store.create("ghost").address  # lists an offer, has no work on chain
        chain_node.submit_work(work(self.miner, units=300))
        chain_node.submit_work(work(self.m2, units=100))
        self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))
        self.chain = InProcessChain()
        gateway_app.ledger = RewardLedger(Path(self.tmp.name) / "r.db")
        gateway_app.orchestrator = Orchestrator(ledger=gateway_app.ledger, chain_client=self.chain,
                                                local_validators=[JudgeValidator(validator_id="v1")])
        gateway_app.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])
        for mid, addr in (("a", self.miner), ("b", self.m2), ("g", self.ghost)):
            gateway_app.market.register_offer(
                CapacityOffer(miner_id=mid, endpoint="", ram_gb=16, payout_address=addr,
                              models=[ModelOffer(model_id="pouw-mock")], price_atoms_per_1k_tokens=1),
                pinned=True)
        self.patch = mock.patch.object(gateway_app, "USE_MARKET", True)
        self.patch.start()
        self.gw = TestClient(gateway_app.app)

        def route(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            target = self.chain.http if req.url.host == "chain" else self.gw
            r = target.request(req.method, path, params=dict(req.url.params), content=req.content,
                               headers={"content-type": "application/json"})
            return httpx.Response(r.status_code, content=r.content, headers={"content-type": "application/json"})

        self.http = httpx.Client(transport=httpx.MockTransport(route))

    def tearDown(self) -> None:
        self.patch.stop()
        gateway_app.ledger.close()
        super().tearDown()

    def test_rank_follows_chain_work_and_ignores_offers_without_any(self) -> None:
        first = {"a": 0, "b": 0}
        for i in range(200):
            ranked = rank_miners("http://chain", ["http://gw"], "pouw-mock", f"{i:032x}", self.http)
            self.assertEqual(set(ranked), {self.miner, self.m2})  # never the ghost
            first["a" if ranked[0] == self.miner else "b"] += 1
        self.assertGreater(first["a"], first["b"])  # 3x the work, so first more often
        self.assertGreater(first["b"], 20)  # but not always

    def test_gateway_uses_the_miner_the_wallet_names(self) -> None:
        for addr in (self.miner, self.m2):
            r = self.gw.post("/v1/jobs", json={"payer_address": self.payer, "model": "pouw-mock",
                                               "max_tokens": 20, "miner_address": addr,
                                               "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["quote"]["payout_address"], addr)  # a bootstrap job: no payment yet
        nobody = self.store.create("nobody").address
        r = self.gw.post("/v1/jobs", json={"payer_address": self.payer, "model": "pouw-mock",
                                           "max_tokens": 20, "miner_address": nobody,
                                           "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(r.status_code, 503)
        self.assertIn("the miner you chose", r.json()["detail"]["message"])

    def test_same_draw_everywhere(self) -> None:
        pool = {"x": 5, "y": 1, "z": 3}
        self.assertEqual(weighted_rank(pool, "seed", 3), weighted_rank(dict(reversed(pool.items())), "seed", 3))
        self.assertEqual(weighted_rank({"x": 0, "y": 2}, "s", 5), ["y"])


class SyncSafetyTests(_ChainEnv):
    def setUp(self) -> None:
        super().setUp()
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9
        self.patches: list = []
        # The forks here carry unsigned work: let fork choice weigh it from height 0.
        self.patch("_fork_work_from", lambda: 0)
        self.patch("CHAIN_ADMIN_KEY", "op")  # the operator asks for these syncs

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        super().tearDown()

    def patch(self, name: str, value) -> None:
        p = mock.patch.object(chain_node, name, value)
        p.start()
        self.patches.append(p)

    def grow(self, n: int) -> None:
        for _ in range(n):
            chain_node.submit_work(work(self.miner, units=10))
            self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))

    def peer_serving(self, blocks: list[dict]):
        class Resp:
            def raise_for_status(self) -> None: ...
            def json(self) -> dict:
                return {"blocks": list(reversed(blocks))}

        class Client:
            def __init__(self, **_): ...
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def get(self, *_a, **_k): return Resp()

        return mock.patch("httpx.Client", Client)

    def fork(self, keep: int, extra: int) -> list[dict]:
        """A valid chain sharing our first `keep` blocks, then `extra` of its own."""
        saved = (list(chain_node._blocks), time.time())
        with chain_node._chain_lock:
            chain_node._blocks[:] = chain_node._blocks[: keep + 1]
            chain_node._rebuild_state_locked()
        for _ in range(extra):
            chain_node.submit_work(work(self.payer, units=7))
            self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))
        other = list(chain_node._blocks)
        with chain_node._chain_lock:
            chain_node._blocks[:] = saved[0]
            chain_node._rebuild_state_locked()
        return other

    def sync(self, blocks: list[dict]):
        with self.peer_serving(blocks):
            return chain_node.sync_from_peer(chain_node.SyncRequest(peer_url="http://peer"), "op")

    def test_a_longer_valid_fork_within_the_limit_is_adopted(self) -> None:
        self.grow(3)  # tip 4
        other = self.fork(keep=3, extra=3)  # forks 1 block back, tip 6
        self.assertTrue(self.sync(other)["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], other[-1]["hash"])

    def test_a_deep_reorg_is_refused(self) -> None:
        self.grow(5)  # tip 6
        self.patch("MAX_REORG_BLOCKS", 2)
        other = self.fork(keep=1, extra=8)
        tip = chain_node._blocks[-1]["hash"]
        with self.assertRaises(HTTPException) as cm:
            self.sync(other)
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(chain_node._blocks[-1]["hash"], tip)

    def send(self, to: str, atoms: int, nonce: int = 0) -> str:
        tx = build_signed_transfer(keypair=self.store.keypair("payer"), from_address=self.payer,
                                   to_address=to, atoms=atoms, fee_atoms=1000, nonce=nonce)
        chain_node.tx_send(tx)
        return tx.txid

    def limit(self, blocks: int) -> None:
        self.patch("MAX_REORG_BLOCKS", blocks)
        self.patch("FINALITY_BLOCKS", blocks + 1)

    def test_a_reorg_of_exactly_the_limit_is_adopted_one_more_is_refused(self) -> None:
        self.grow(4)  # tip 5
        self.limit(2)
        refused = self.fork(keep=2, extra=5)  # would replace 3 blocks
        adopted = self.fork(keep=3, extra=4)  # replaces 2
        with self.assertRaises(HTTPException) as cm:
            self.sync(refused)
        self.assertEqual(cm.exception.status_code, 409)
        self.assertEqual(self.sync(adopted)["replaced"], 2)
        self.assertEqual(chain_node._blocks[-1]["hash"], adopted[-1]["hash"])

    def test_final_means_no_sync_can_replace_it(self) -> None:
        self.grow(4)  # tip 5
        self.limit(2)
        with chain_node._chain_lock:
            self.assertEqual([chain_node._final_locked(h) for h in range(6)], [True] * 4 + [False] * 2)
        b3 = chain_node.get_block("3")
        self.assertEqual((b3["confirmations"], b3["final"]), (3, True))
        other = self.fork(keep=2, extra=5)  # replaces block 3: refused
        with self.assertRaises(HTTPException):
            self.sync(other)
        self.assertEqual(chain_node._blocks[3]["hash"], b3["block"]["hash"])
        self.assertFalse(chain_node.get_block("4")["final"])
        self.assertTrue(self.sync(self.fork(keep=3, extra=4))["synced"])  # block 4 was not final

    def test_a_checkpointed_block_is_final_at_any_depth(self) -> None:
        self.grow(2)  # tip 3
        self.assertFalse(chain_node.get_block("3")["final"])
        self.patch("CHECKPOINTS", {3: chain_node._blocks[3]["hash"]})
        self.assertTrue(chain_node.get_block("3")["final"])
        self.assertEqual(chain_node.consensus()["finality"]["checkpoint_height"], 3)

    def test_balances_roll_back_and_the_orphaned_transfer_returns_to_the_mempool(self) -> None:
        dest = self.store.create("dest").address
        self.grow(1)  # tip 2
        other = self.fork(keep=2, extra=3)  # forks below the block that will hold the transfer
        txid = self.send(dest, 5_000)
        self.grow(1)  # tip 3: the transfer is confirmed
        self.assertEqual(chain_node._balances.get(dest), 5_000)
        self.assertEqual(chain_node.get_tx(txid)["confirmations"], 1)
        out = self.sync(other)
        self.assertEqual((out["replaced"], out["requeued"]["spends"]), (1, 1))
        self.assertEqual(chain_node._balances.get(dest, 0), 0)  # rolled back
        self.assertEqual(chain_node._nonces.get(self.payer, 0), 0)  # the spend is undone too
        status = chain_node.get_tx(txid)
        self.assertEqual((status["status"], status["confirmations"], status["final"]), ("pending", 0, False))
        self.grow(1)  # confirmed again on the new chain
        self.assertEqual(chain_node._balances.get(dest), 5_000)
        self.assertEqual(chain_node.get_tx(txid)["height"], 6)

    def test_a_transfer_the_new_chain_already_holds_is_not_queued_twice(self) -> None:
        dest = self.store.create("dest").address
        txid = self.send(dest, 5_000)
        self.grow(1)  # tip 2 holds the transfer
        other = self.fork(keep=2, extra=2)  # the peer has it too
        self.grow(1)
        out = self.sync(other)
        self.assertEqual(out["requeued"]["spends"], 0)
        self.assertNotIn(txid, chain_node._mempool)
        self.assertEqual(chain_node._balances.get(dest), 5_000)

    def test_waiting_transfers_and_work_survive_a_sync(self) -> None:
        dest = self.store.create("dest").address
        self.grow(1)
        other = self.fork(keep=2, extra=2)  # simply extends our chain
        txid = self.send(dest, 5_000)
        chain_node.submit_work(work(self.miner, units=10))
        queued = [e["job_id"] for e in chain_node._pending_work]
        out = self.sync(other)
        self.assertEqual(out["replaced"], 0)
        self.assertIn(txid, chain_node._mempool)
        self.assertEqual([e["job_id"] for e in chain_node._pending_work], queued)

    def test_work_from_orphaned_blocks_is_queued_again(self) -> None:
        self.grow(2)  # tip 3: blocks 2 and 3 hold our miner's work
        orphaned = [e["job_id"] for b in chain_node._blocks[2:] for e in b["pouw"]["work"]]
        other = self.fork(keep=1, extra=3)
        self.sync(other)
        self.assertEqual([e["job_id"] for e in chain_node._pending_work], orphaned)
        before = chain_node._balances.get(self.miner, 0)
        self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))
        self.assertGreater(chain_node._balances.get(self.miner, 0), before)  # the work is paid on the new chain

    def test_consensus_publishes_the_finality_rule(self) -> None:
        c = chain_node.consensus()
        self.assertEqual(c["settings"]["MAX_REORG_BLOCKS"], str(chain_node.MAX_REORG_BLOCKS))
        self.assertEqual(c["finality"]["blocks"], chain_node.MAX_REORG_BLOCKS + 1)
        self.assertNotIn("MAX_REORG_BLOCKS", c["not_compared"])

    def test_a_chain_that_misses_a_checkpoint_is_refused(self) -> None:
        self.grow(2)  # tip 3
        other = self.fork(keep=1, extra=5)
        self.patch("CHECKPOINTS", {2: chain_node._blocks[2]["hash"]})
        with self.assertRaises(HTTPException) as cm:
            self.sync(other)
        self.assertIn("broken at height 2", cm.exception.detail)

    def test_blocks_from_the_future_are_refused(self) -> None:
        self.grow(1)
        other = self.fork(keep=2, extra=2)
        # tip_time() in these tests is far in the past; pretend "now" is even earlier.
        with mock.patch.object(chain_node.time, "time", return_value=0.0):
            with self.assertRaises(HTTPException) as cm:
                self.sync(other)
        # Refused by the date check, or first by the height cap derived from it.
        self.assertRegex(cm.exception.detail, "future|no valid chain is past")

    def test_admin_key_guards_sync_and_connect(self) -> None:
        self.patch("CHAIN_ADMIN_KEY", "s3cret")
        client = TestClient(chain_node.app)
        self.assertEqual(client.post("/sync", json={"peer_url": "http://x"}).status_code, 401)
        self.assertEqual(client.post("/connect", json={"peer_url": "http://x"}).status_code, 401)
        self.assertEqual(client.post("/sync", json={"peer_url": "http://x"},
                                     headers={"X-Admin-Key": "wrong"}).status_code, 401)

    def test_no_admin_key_means_closed(self) -> None:
        # /sync is public for known peers: unset must not mean "anyone may point it anywhere".
        self.patch("CHAIN_ADMIN_KEY", "")
        client = TestClient(chain_node.app)
        with mock.patch.object(chain_node, "_sync_from") as s:
            self.assertEqual(client.post("/sync", json={"peer_url": "http://x"}).status_code, 403)
            self.assertEqual(client.post("/connect", json={"peer_url": "http://x"}).status_code, 403)
        s.assert_not_called()


if __name__ == "__main__":
    unittest.main()
