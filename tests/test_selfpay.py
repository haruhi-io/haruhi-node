"""Self-pay: users pay miners from their own wallets, bound to one job, no custody."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

import gateway.app as gateway_app
from chain import node as chain_node
from chain.emission import reward_atoms
from gateway.chain_client import ChainClient, ChainSubmitError
from gateway.market import CapacityMarket
from gateway.orchestrator import Orchestrator
from gateway.selfpay import OutsideValidators, PreparedJobs
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.capacity import CapacityOffer, ModelOffer
from validator.judge import JudgeValidator
from wallet.selfpay import SelfPayRefused, check_request, sign_request
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import TransferTx, build_signed_transfer
from proto.schemas import prompt_from_messages

HI_PROMPT = prompt_from_messages([{"role": "user", "content": "hi"}])

from test_block_rate import _reset, tip_time, work

INTERVAL = chain_node.BLOCK_INTERVAL_S
REGISTRY = Path(__file__).resolve().parents[1] / "config" / "model_registry.json"
COMMIT = "ab" * 32


from shard.transport import NodeIdentity  # noqa: E402

GATEWAY = NodeIdentity.generate()


def hold(tx, gateway_pubkey: str = GATEWAY.node_id):
    return chain_node.hold_payment(chain_node.HoldRequest(payment=tx, gateway_pubkey=gateway_pubkey))


class _ChainEnv(unittest.TestCase):
    """A fresh chain: block 1 (bootstrap, unpaid) funds `payer`; paid work from height 2."""

    def setUp(self) -> None:
        _reset()
        chain_node._held.clear()
        chain_node.AUTO_SEAL = False
        self.keep(chain_node, "FEE_REQUIRED_FROM_HEIGHT", 2)
        self.keep(chain_node, "BURN_FLOOR_WORK_TARGET", 500_000_000)  # floor = 10 atoms/unit near height 1
        # Not changed here, but a subclass may set it: register the restore so
        # it unwinds with the rest, in order.
        self.keep(chain_node, "MAX_WORK_PER_BLOCK", chain_node.MAX_WORK_PER_BLOCK)
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.payer = self.store.create("payer").address
        self.miner = self.store.create("miner").address
        chain_node.submit_work(work(self.payer, units=100))
        self.assertIsNotNone(chain_node.seal_block(now=tip_time() + INTERVAL))
        self.funded = chain_node._balances[self.payer]

    def keep(self, target, name: str, value) -> None:
        """Set a module constant for this test and put the old value back after.

        The restore is a cleanup, not part of tearDown, because a subclass may
        patch the same constant on top (SpaceEnv.set, which uses mock.patch and
        addCleanup). Cleanups run after tearDown and unwind last-in-first-out,
        so the patch's stop restores the value set here and this restore then
        puts the real one back. Restoring in tearDown instead ran *before* that
        stop, which then re-applied the test's value to the module for the rest
        of the process -- every later test that mined unpaid work got 402.
        """
        self.addCleanup(setattr, target, name, getattr(target, name))
        setattr(target, name, value)

    def tearDown(self) -> None:
        _reset()
        chain_node._held.clear()
        self.tmp.cleanup()

    def bound(self, to: str, commitment: str = COMMIT, atoms: int = 20_000, burn: int = 5_000,
              nonce: int = 0) -> TransferTx:
        return build_signed_transfer(
            keypair=self.store.keypair("payer"), from_address=self.payer, to_address=to,
            atoms=atoms, fee_atoms=burn, nonce=nonce, job_commitment=commitment,
        )


class ConstantRestoreTests(unittest.TestCase):
    """_ChainEnv must leave the chain module's constants as it found them.

    The restores used to run in tearDown, which unittest calls *before* the
    cleanups a subclass registers through mock.patch. The patch's stop then put
    the test's value back after the restore, and it stayed in the module for
    the rest of the process: 66 later tests failed with 402 payment required,
    and each passed on its own. This is cheap insurance that the ordering
    stays right -- it fails if anyone moves the restores back into tearDown.
    """

    WATCHED = ("FEE_REQUIRED_FROM_HEIGHT", "BURN_FLOOR_WORK_TARGET", "MAX_WORK_PER_BLOCK")

    def test_a_subclass_patching_on_top_of_the_env_leaks_nothing(self) -> None:
        class Env(_ChainEnv):
            def setUp(self) -> None:
                super().setUp()
                # What SpaceEnv.set does: patch a constant the env already set.
                patch = mock.patch.object(chain_node, "FEE_REQUIRED_FROM_HEIGHT", 10**12)
                patch.start()
                self.addCleanup(patch.stop)

            def runTest(self) -> None:
                """The env's setUp and tearDown are what this exercises."""

        before = {n: getattr(chain_node, n) for n in self.WATCHED}
        result = Env().run()
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertEqual({n: getattr(chain_node, n) for n in self.WATCHED}, before)


class TransferBindingTests(unittest.TestCase):
    def test_unbound_transfer_signs_what_it_always_signed(self) -> None:
        tx = TransferTx(from_address="a", to_address="b", atoms=1, nonce=0, public_key_hex="00",
                        created_at=1.0)
        self.assertNotIn(b"job_commitment", tx.signing_payload())  # old txids stay valid
        tx.job_commitment = COMMIT
        self.assertIn(COMMIT.encode(), tx.signing_payload())

    def test_commitment_is_signed(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            s = WalletStore(Path(d) / "w.json")
            a, b = s.create("a").address, s.create("b").address
            tx = build_signed_transfer(keypair=s.keypair("a"), from_address=a, to_address=b,
                                       atoms=5, fee_atoms=1000, nonce=0, job_commitment=COMMIT)
            from haruhi_wallet.tx import verify_transfer
            self.assertTrue(verify_transfer(tx).ok)
            tx.job_commitment = "cd" * 32  # the gateway can't re-point it at another job
            self.assertEqual(verify_transfer(tx).error, "bad signature")
            with self.assertRaises(ValueError):
                build_signed_transfer(keypair=s.keypair("a"), from_address=a, to_address=b,
                                      atoms=5, nonce=0, job_commitment="not-hex")


class ChainBindingTests(_ChainEnv):
    def submit(self, pay: TransferTx, commitment: str = COMMIT, units: int = 50):
        req = work(self.miner, units=units)
        req.commitment.job_commitment = commitment
        req.payment = pay
        return chain_node.submit_work(req)

    def test_bound_payment_pays_its_job(self) -> None:
        pay = self.bound(self.miner)
        self.submit(pay)
        reward = chain_node.block_reward_atoms(2, 50)
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        entry = block["pouw"]["work"][0]
        self.assertEqual((entry["payment_txid"], entry["job_commitment"]), (pay.txid, COMMIT))
        self.assertEqual(chain_node._balances[self.miner], reward + 20_000)
        self.assertEqual(chain_node._balances[self.payer], self.funded - 25_000)
        self.assertTrue(chain_node._link_ok(chain_node._blocks[-2], block))

    def test_bound_payment_cannot_be_sent_alone(self) -> None:
        with self.assertRaises(HTTPException) as cm:
            chain_node.tx_send(self.bound(self.miner))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(chain_node._mempool, {})

    def test_bound_payment_cannot_pay_another_job(self) -> None:
        with self.assertRaises(HTTPException) as cm:
            self.submit(self.bound(self.miner), commitment="cd" * 32)
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIn("different job", str(cm.exception.detail))

    def test_block_with_a_loose_bound_payment_is_invalid(self) -> None:
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9  # unpaid work allowed, so only the new rule bites
        self.submit(self.bound(self.miner))
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        prev = chain_node._blocks[-2]
        self.assertTrue(chain_node._link_ok(prev, block))

        forged = {**block, "pouw": {**block["pouw"], "work": [dict(e) for e in block["pouw"]["work"]]}}
        forged["pouw"]["work"][0]["job_commitment"] = "cd" * 32
        self.assertFalse(chain_node._link_ok(prev, forged))

        # The same transfer included, but no job claims it as its payment.
        loose = {**block, "pouw": {**block["pouw"], "work": [dict(e) for e in block["pouw"]["work"]]}}
        for e in loose["pouw"]["work"]:
            e.pop("payment_txid")
            e.pop("job_commitment")
        loose["pouw"]["work_root"] = chain_node.block_work_root(loose["pouw"]["work"])
        loose["hash"] = chain_node._block_hash(loose["height"], prev["hash"], loose["pouw"]["work_root"],
                                               chain_node.tx_root(loose["tx"]), int(loose["time"]))
        self.assertFalse(chain_node._link_ok(prev, loose))

    def test_paid_jobs_are_never_deferred_past_their_payment(self) -> None:
        chain_node.MAX_WORK_PER_BLOCK = 1
        a, b = self.bound(self.miner, nonce=0), self.bound(self.miner, commitment="cd" * 32, nonce=1)
        self.submit(a)
        self.submit(b, commitment="cd" * 32)
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(len(block["pouw"]["work"]), 2)  # both payments applied, both jobs credited
        self.assertEqual(chain_node._pending_work, [])
        self.assertTrue(chain_node._link_ok(chain_node._blocks[-2], block))


class PaymentHoldTests(_ChainEnv):
    """/work/hold: a running job's payment can't be spent from under the miner."""

    def submit(self, pay: TransferTx):
        req = work(self.miner, units=50)
        req.commitment.job_commitment = pay.job_commitment
        req.payment = pay
        return chain_node.submit_work(req)

    def plain(self, nonce: int = 0) -> TransferTx:
        return build_signed_transfer(keypair=self.store.keypair("payer"), from_address=self.payer,
                                     to_address=self.miner, atoms=1, fee_atoms=1000, nonce=nonce)

    def test_held_nonce_cannot_be_spent_otherwise(self) -> None:
        pay = self.bound(self.miner)
        hold(pay)
        self.assertEqual(chain_node._mempool, {})  # held, not queued for a block
        with self.assertRaises(HTTPException) as cm:
            chain_node.tx_send(self.plain())
        self.assertIn("held", cm.exception.detail)
        n = chain_node.wallet_nonce(self.payer)
        self.assertEqual((n["next_nonce"], n["pending_spend_atoms"]), (1, 25_000))

    def test_held_payment_pays_when_its_job_arrives(self) -> None:
        pay = self.bound(self.miner)
        hold(pay)
        self.submit(pay)
        self.assertEqual(chain_node._held, {})
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(block["pouw"]["work"][0]["payment_txid"], pay.txid)
        self.assertEqual(chain_node._balances[self.payer], self.funded - 25_000)

    def test_unclaimed_hold_is_never_applied_and_lapses(self) -> None:
        pay = self.bound(self.miner)
        hold(pay)
        chain_node._purge_holds_locked(now=time.time() + chain_node.PAYMENT_HOLD_S + 1)
        self.assertEqual(chain_node._held, {})
        chain_node.tx_send(self.plain())  # free again, same nonce
        self.assertEqual(chain_node._balances[self.payer], self.funded)

    def test_release_frees_the_coins_at_once(self) -> None:
        pay = self.bound(self.miner)
        hold(pay)
        from proto.signing import release_message
        sig = GATEWAY.sign(release_message(pay.txid)).hex()
        self.assertTrue(chain_node.release_payment(
            chain_node.ReleaseHoldRequest(txid=pay.txid, signature=sig))["released"])
        chain_node.tx_send(self.plain())

    def test_hold_checks_like_a_real_spend(self) -> None:
        with self.assertRaises(HTTPException) as cm:
            hold(self.bound(self.miner, nonce=5))
        self.assertEqual(cm.exception.status_code, 409)
        with self.assertRaises(HTTPException) as cm:
            hold(self.bound(self.miner, atoms=self.funded))
        self.assertEqual(cm.exception.status_code, 402)
        with self.assertRaises(HTTPException) as cm:
            hold(self.plain())
        self.assertEqual(cm.exception.status_code, 400)  # only job-bound payments

    def test_one_hold_per_payer(self) -> None:
        hold(self.bound(self.miner))
        with self.assertRaises(HTTPException) as cm:
            hold(self.bound(self.miner, commitment="cd" * 32, nonce=1))
        self.assertEqual(cm.exception.status_code, 409)


class InProcessChain(ChainClient):
    """The real chain node app, called in-process (no startup hooks, no sockets)."""

    def __init__(self) -> None:
        super().__init__("http://chain")
        self.http = TestClient(chain_node.app)
        self.submitted: list[dict] = []

    def _get(self, path: str) -> dict:
        r = self.http.get(path)
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, payload: dict) -> dict:
        if path == "/work/submit":
            self.submitted.append(payload)
        r = self.http.post(path, json=payload)
        if r.status_code >= 400:
            raise ChainSubmitError(r.status_code, r.text)
        return r.json()


class GatewaySelfPayTests(_ChainEnv):
    def setUp(self) -> None:
        super().setUp()
        self.chain = InProcessChain()
        gateway_app.ledger = RewardLedger(Path(self.tmp.name) / "r.db")
        self.worker = MinerWorker(miner_id="m", model_id="pouw-mock", model_path="", require_gguf=False,
                                  payout_address=self.miner)
        gateway_app.orchestrator = Orchestrator(
            ledger=gateway_app.ledger, miner=self.worker, chain_client=self.chain,
            local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(1, 4)],
        )
        gateway_app.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])
        gateway_app.market.register_offer(
            CapacityOffer(miner_id="m", endpoint="", ram_gb=16, payout_address=self.miner,
                          models=[ModelOffer(model_id="pouw-mock")], price_atoms_per_1k_tokens=1),
            pinned=True)
        self.patches = [mock.patch.object(gateway_app, "USE_MARKET", True),
                        mock.patch.object(gateway_app, "prepared", PreparedJobs()),
                        mock.patch.object(gateway_app, "gateway_identity", GATEWAY)]
        for p in self.patches:
            p.start()
        self.client = TestClient(gateway_app.app)
        self.messages = [{"role": "user", "content": "Explain proof of useful work briefly."}]

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        gateway_app.ledger.close()
        super().tearDown()

    def prepare(self, **extra):
        return self.client.post("/v1/jobs", json={
            "payer_address": self.payer, "model": "pouw-mock", "max_tokens": 50,
            "messages": self.messages, **extra})

    def signed(self, prepared: dict, max_atoms: int = 10**12) -> TransferTx:
        pay = check_request(prepared, address=self.payer, messages=self.messages, model="pouw-mock",
                            max_tokens=50, temperature=0.7, max_atoms=max_atoms)
        return sign_request(pay, self.store.keypair("payer"))

    def run_job(self, job_id: str, tx: TransferTx):
        return self.client.post(f"/v1/jobs/{job_id}/run", json={"payment": tx.model_dump()})

    def test_quote_burns_a_margin_over_the_floor(self) -> None:
        """A block sealed while the job runs may raise the floor a little; the
        quote's margin keeps the finished work acceptable."""
        from gateway.payer import FLOOR_MARGIN_BPS, quoted_floor
        self.assertEqual(quoted_floor(1_000, 300), 1_030)
        self.assertEqual(quoted_floor(1_001, 300), 1_032)  # rounded up
        self.assertEqual(quoted_floor(1_000, 0), 1_000)
        chain_floor = self.chain.burn_rules()[0]
        r = self.prepare()
        self.assertEqual(r.status_code, 200, r.text)
        price = r.json()["price"]
        self.assertEqual(price["burn_floor_per_unit"], quoted_floor(chain_floor))
        self.assertGreater(FLOOR_MARGIN_BPS, 0)
        self.assertGreaterEqual(price["burn_atoms"], quoted_floor(chain_floor) * price["work_units_max"])

    def test_pays_the_miner_from_the_users_own_wallet(self) -> None:
        r = self.prepare()
        self.assertEqual(r.status_code, 200, r.text)
        prepared = r.json()
        price = prepared["price"]
        # The burn covers the chain floor for the most work the job can be.
        self.assertGreaterEqual(price["burn_atoms"], price["burn_floor_per_unit"] * price["work_units_max"])
        self.assertEqual(prepared["payment"]["to_address"], self.miner)

        tx = self.signed(prepared)
        r = self.run_job(prepared["job_id"], tx)
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body["choices"][0]["message"]["content"])
        self.assertEqual((body["pouw"]["paid_by"], body["pouw"]["payment_txid"]), (self.payer, tx.txid))

        # The chain got the user's own signed transfer, bound to this job.
        self.assertEqual(self.chain.submitted[-1]["payment"]["txid"], tx.txid)
        before_miner = chain_node._balances.get(self.miner, 0)
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(block["pouw"]["work"][0]["payment_txid"], tx.txid)
        self.assertEqual(chain_node._balances[self.payer], self.funded - price["total_atoms"])
        self.assertEqual(chain_node._balances[self.miner],
                         before_miner + price["to_miner_atoms"] + block["tx"][0]["value_atoms"])

    def test_a_job_runs_once(self) -> None:
        prepared = self.prepare().json()
        tx = self.signed(prepared)
        self.assertEqual(self.run_job(prepared["job_id"], tx).status_code, 200)
        r = self.run_job(prepared["job_id"], tx)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.json()["detail"]["error"], "unknown_job")

    def test_payment_must_be_exactly_the_one_asked_for(self) -> None:
        prepared = self.prepare().json()
        pay = dict(prepared["payment"], atoms=prepared["payment"]["atoms"] - 1)
        r = self.run_job(prepared["job_id"], sign_request(pay, self.store.keypair("payer")))
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["detail"]["error"], "payment_mismatch")
        self.assertEqual(self.chain.submitted, [])
        # The job is still there and can be paid properly.
        self.assertEqual(self.run_job(prepared["job_id"], self.signed(prepared)).status_code, 200)

    def test_bad_signature_refused(self) -> None:
        prepared = self.prepare().json()
        tx = self.signed(prepared)
        tx.signature_hex = "00" * 64
        r = self.run_job(prepared["job_id"], tx)
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (400, "bad_payment"))

    def test_cannot_pay_more_than_the_wallet_holds(self) -> None:
        chain_node._balances[self.payer] = 10
        r = self.prepare()
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (402, "insufficient_funds"))

    def test_miner_switching_payout_address_spends_nothing(self) -> None:
        prepared = self.prepare().json()
        self.worker._payout_address = self.store.create("elsewhere").address
        r = self.run_job(prepared["job_id"], self.signed(prepared))
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (402, "payment_failed"))
        self.assertEqual(self.chain.submitted, [])
        self.assertEqual(chain_node._mempool, {})

    def test_payer_cannot_spend_the_nonce_while_the_miner_works(self) -> None:
        prepared = self.prepare().json()
        other = self.store.create("other").address
        sneaky = build_signed_transfer(keypair=self.store.keypair("payer"), from_address=self.payer,
                                       to_address=other, atoms=1, fee_atoms=1000, nonce=0)
        refused = []
        real_run = self.worker.run_job

        def run_and_grief(job):
            try:
                chain_node.tx_send(sneaky)  # the payer tries to spend the nonce mid-job
            except HTTPException as exc:
                refused.append(exc.detail)
            return real_run(job)

        with mock.patch.object(self.worker, "run_job", side_effect=run_and_grief):
            r = self.run_job(prepared["job_id"], self.signed(prepared))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(refused and "held" in refused[0])
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(block["pouw"]["work"][0]["payment_txid"], r.json()["pouw"]["payment_txid"])

    def test_failed_job_releases_the_hold(self) -> None:
        prepared = self.prepare().json()
        with mock.patch.object(self.worker, "run_job", side_effect=RuntimeError("miner crashed")):
            r = self.run_job(prepared["job_id"], self.signed(prepared))
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (502, "miner_error"))
        self.assertEqual(chain_node._held, {})
        self.assertEqual(chain_node.wallet_nonce(self.payer)["next_nonce"], 0)

    def test_stale_nonce_is_caught_before_the_miner_works(self) -> None:
        prepared = self.prepare().json()
        other = self.store.create("other").address
        chain_node.tx_send(build_signed_transfer(
            keypair=self.store.keypair("payer"), from_address=self.payer, to_address=other,
            atoms=1, fee_atoms=1000, nonce=0))
        with mock.patch.object(self.worker, "run_job") as ran:
            r = self.run_job(prepared["job_id"], self.signed(prepared))
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (409, "stale_nonce"))
        ran.assert_not_called()

    def test_over_budget_refused(self) -> None:
        r = self.prepare(max_price_atoms=1)
        self.assertEqual(r.status_code, 402)

    def test_miners_without_a_payout_address_are_skipped(self) -> None:
        gateway_app.market.offers["m"].payout_address = ""
        r = self.prepare()
        self.assertEqual(r.status_code, 503)
        self.assertIn("payout address", r.json()["detail"]["message"])

    def test_one_payer_cannot_fill_the_table(self) -> None:
        jobs = [self.prepare().json() for _ in range(5)]
        waiting = [j for j, p in gateway_app.prepared._jobs.items() if p.payer_address == self.payer]
        self.assertEqual(waiting, [j["job_id"] for j in jobs[-3:]])  # the oldest two were dropped
        r = self.run_job(jobs[0]["job_id"], self.signed(jobs[0]))
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (404, "unknown_job"))
        self.assertEqual(self.run_job(jobs[-1]["job_id"], self.signed(jobs[-1])).status_code, 200)

    def test_bootstrap_jobs_are_free_until_the_chain_wants_payment(self) -> None:
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9  # still in bootstrap
        broke = self.store.create("broke").address  # holds nothing
        r = self.client.post("/v1/jobs", json={"payer_address": broke, "model": "pouw-mock", "max_tokens": 50,
                                               "messages": self.messages})
        self.assertEqual(r.status_code, 200, r.text)
        prepared = r.json()
        self.assertTrue(prepared["bootstrap"])
        self.assertIsNone(prepared["payment"])
        self.assertEqual(prepared["price"]["total_atoms"], 0)
        r = self.run_job_raw(prepared["job_id"], {"payment": self.bound(self.miner).model_dump()})
        self.assertEqual(r.json()["detail"]["error"], "payment_mismatch")  # no payment on a free job
        r = self.client.post("/v1/jobs", json={"payer_address": broke, "model": "pouw-mock", "max_tokens": 50,
                                               "messages": self.messages})
        r = self.run_job_raw(r.json()["job_id"], {})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["pouw"]["bootstrap"])
        self.assertIsNone(r.json()["pouw"]["paid_by"])

    def test_after_bootstrap_a_run_without_payment_is_refused(self) -> None:
        prepared = self.prepare().json()
        self.assertFalse(prepared["bootstrap"])
        r = self.run_job_raw(prepared["job_id"], {})
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (400, "payment_mismatch"))

    def run_job_raw(self, job_id: str, body: dict):
        return self.client.post(f"/v1/jobs/{job_id}/run", json=body)

    def test_no_key_or_account_needed(self) -> None:
        self.assertEqual(self.prepare().status_code, 200)  # no Authorization header at all

    def test_gateway_has_no_key_or_allowance_routes(self) -> None:
        paths = set(gateway_app.app.openapi()["paths"])
        for gone in ("/v1/chat/completions", "/v1/fund", "/v1/keys", "/v1/balance"):
            self.assertNotIn(gone, paths)
        self.assertEqual(self.client.post("/v1/chat/completions", json={}).status_code, 404)

    def test_chain_reports_outside_validators(self) -> None:
        pool = self.chain._get("/work/pool")
        self.assertEqual(pool["validators"], {self.payer: 100})  # block 1's work
        self.assertEqual((pool["founder"], pool["outside_validators"]), ([], 1))
        with mock.patch.dict("os.environ", {"FOUNDER_ADDRESSES": self.payer}):
            pool = self.chain._get("/work/pool")
        self.assertEqual((pool["founder"], pool["outside_validators"]), ([self.payer], 0))

    def test_paid_jobs_wait_for_outside_validators(self) -> None:
        with mock.patch.object(gateway_app, "outside_validators", OutsideValidators(minimum=2, ttl_s=0)):
            r = self.prepare()
            self.assertEqual((r.status_code, r.json()["detail"]["error"]), (503, "outside_validators_needed"))
            self.assertIn("1 more needed", r.json()["detail"]["message"])
        with mock.patch.object(gateway_app, "outside_validators", OutsideValidators(minimum=1, ttl_s=0)):
            self.assertEqual(self.prepare().status_code, 200)
            # The founder's own addresses don't count, bootstrap validators included.
            with mock.patch.dict("os.environ", {"BOOTSTRAP_VALIDATORS": self.payer}):
                self.assertEqual(self.prepare().status_code, 503)

    def test_free_bootstrap_jobs_need_no_outside_validators(self) -> None:
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9
        with mock.patch.object(gateway_app, "outside_validators", OutsideValidators(minimum=50, ttl_s=0)):
            r = self.prepare()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["bootstrap"])


class OutsideValidatorsTests(unittest.TestCase):
    def test_off_by_default_and_never_asks(self) -> None:
        chain = mock.Mock()
        self.assertEqual(OutsideValidators(minimum=0).shortfall(chain), 0)
        chain.outside_validators.assert_not_called()

    def test_cached_and_fails_closed(self) -> None:
        chain = mock.Mock()
        chain.outside_validators.side_effect = OSError("down")
        gate = OutsideValidators(minimum=3, ttl_s=60)
        self.assertEqual(gate.shortfall(chain), 3)  # nothing read yet: counts as none
        chain.outside_validators.side_effect = None
        chain.outside_validators.return_value = 5
        self.assertEqual(gate.shortfall(chain), 0)
        chain.outside_validators.return_value = 1
        self.assertEqual(gate.shortfall(chain), 0)  # cached
        self.assertEqual(chain.outside_validators.call_count, 2)
        gate._at -= 61
        chain.outside_validators.side_effect = OSError("down")
        self.assertEqual(gate.shortfall(chain), 0)  # chain down: keeps the last good count
        chain.outside_validators.side_effect = None
        self.assertEqual(gate.shortfall(chain), 2)


class WalletCheckTests(unittest.TestCase):
    """The wallet signs only what the user asked for."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        s = WalletStore(Path(self.tmp.name) / "w.json")
        self.me, self.miner = s.create("me").address, s.create("miner").address
        from proto.schemas import InferenceJob
        self.messages = [{"role": "user", "content": "hi"}]
        job = InferenceJob(job_id="j1", model_id="pouw-cpu-8b", prompt=HI_PROMPT, temperature=0.7, max_tokens=64)
        self.prepared = {
            "job_id": "j1",
            "job": {"job_id": "j1", "model_id": "pouw-cpu-8b", "prompt": HI_PROMPT, "temperature": 0.7,
                    "max_tokens": 64},
            "job_commitment": job.commitment(),
            "payment": {"from_address": self.me, "to_address": self.miner, "atoms": 600, "fee_atoms": 400,
                        "nonce": 3, "job_commitment": job.commitment()},
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def check(self, prepared=None, **kw):
        args = dict(address=self.me, messages=self.messages, model="pouw-cpu-8b", max_tokens=64,
                    temperature=0.7, max_atoms=1000)
        args.update(kw)
        return check_request(prepared or self.prepared, **args)

    def tamper(self, section: str, **changes) -> dict:
        p = {k: (dict(v) if isinstance(v, dict) else v) for k, v in self.prepared.items()}
        p[section].update(changes)
        return p

    def test_accepts_the_honest_request(self) -> None:
        self.assertEqual(self.check()["nonce"], 3)
        self.check(model="pouw-auto")  # auto: any model may be chosen

    def test_refuses_over_the_limit(self) -> None:
        with self.assertRaisesRegex(SelfPayRefused, "limit"):
            self.check(max_atoms=999)

    def test_refuses_a_swapped_prompt(self) -> None:
        with self.assertRaisesRegex(SelfPayRefused, "prompt"):
            self.check(self.tamper("job", prompt="user: something else"))

    def test_refuses_a_commitment_to_another_job(self) -> None:
        with self.assertRaisesRegex(SelfPayRefused, "job_commitment"):
            self.check(self.tamper("payment", job_commitment="cd" * 32))

    def test_refuses_paying_from_someone_else(self) -> None:
        with self.assertRaisesRegex(SelfPayRefused, "your address"):
            self.check(self.tamper("payment", from_address=self.miner, to_address=self.me))

    def test_refuses_a_different_model(self) -> None:
        with self.assertRaisesRegex(SelfPayRefused, "runs"):
            self.check(model="gpt-oss-120b")

    def test_refuses_more_tokens_than_asked(self) -> None:
        with self.assertRaisesRegex(SelfPayRefused, "tokens"):
            self.check(max_tokens=32)


if __name__ == "__main__":
    unittest.main()
