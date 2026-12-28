"""Gateway: model matching, prices and refusals, through the self-pay flow
(`/v1/jobs` then `/v1/jobs/{id}/run`), the only way a job is paid."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import gateway.app as gateway_app
from chain import node as chain_node
from gateway.blocklist import Blocklist
from gateway.market import CapacityMarket
from gateway.orchestrator import Orchestrator
from gateway.selfpay import PreparedJobs
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.capacity import CapacityOffer, ModelOffer
from validator.judge import JudgeValidator
from wallet.selfpay import check_request, sign_request

from test_selfpay import GATEWAY, InProcessChain, _ChainEnv

REGISTRY = Path(__file__).resolve().parents[1] / "config" / "model_registry.json"
HI = [{"role": "user", "content": "Explain PoUW mining briefly."}]


class GatewayEnv(_ChainEnv):
    """A gateway on an in-process chain with one mock miner; `payer` holds coins."""

    def setUp(self) -> None:
        super().setUp()
        gateway_app.ledger = RewardLedger(Path(self.tmp.name) / "rewards.db")
        gateway_app.orchestrator = Orchestrator(
            ledger=gateway_app.ledger,
            miner=MinerWorker(miner_id="miner-gw", model_id="pouw-mock", model_path="",
                              require_gguf=False, payout_address=self.miner),
            chain_client=InProcessChain(),
            local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(1, 4)],
        )
        gateway_app.market = CapacityMarket(registry_path=REGISTRY, miner_urls=[])
        self.offer("pouw-mock")
        self.patches = [mock.patch.object(gateway_app, "USE_MARKET", True),
                        mock.patch.object(gateway_app, "prepared", PreparedJobs()),
                        mock.patch.object(gateway_app, "blocklist", Blocklist()),
                        mock.patch.object(gateway_app, "gateway_identity", GATEWAY)]
        for p in self.patches:
            p.start()
        self.client = TestClient(gateway_app.app)

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        gateway_app.ledger.close()
        super().tearDown()

    def offer(self, model: str) -> None:
        gateway_app.market.register_offer(
            CapacityOffer(miner_id="miner-gw", endpoint="", ram_gb=16, payout_address=self.miner,
                          models=[ModelOffer(model_id=model, min_ram_gb=0)], price_atoms_per_1k_tokens=1000),
            pinned=True)

    def prepare(self, messages=HI, **extra):
        return self.client.post("/v1/jobs", json={"payer_address": self.payer, "max_tokens": 50,
                                                  "messages": messages, **extra})

    def ask(self, model: str | None = "pouw-mock", **extra):
        """Prepare, sign and run one job. Returns the first response that isn't a 200."""
        body = {**({"model": model} if model else {}), **extra}
        r = self.prepare(**body)
        if r.status_code != 200:
            return r
        prepared = r.json()
        pay = check_request(prepared, address=self.payer, messages=HI, model=model,
                            max_tokens=extra.get("max_tokens", 50), temperature=0.7, max_atoms=10**12,
                            priority_atoms=extra.get("priority_atoms", 0))
        tx = sign_request(pay, self.store.keypair("payer"))
        return self.client.post(f"/v1/jobs/{prepared['job_id']}/run", json={"payment": tx.model_dump()})


class GatewayTests(GatewayEnv):
    def test_job_runs_and_is_judged(self) -> None:
        resp = self.ask()
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["object"], "chat.completion")
        self.assertTrue(body["choices"][0]["message"]["content"])
        self.assertTrue(body["pouw"]["quorum_passed"])
        self.assertEqual(body["pouw"]["paid_by"], self.payer)
        self.assertIsNotNone(body["pouw"].get("quote"))

    def test_health_says_the_gateway_holds_no_wallet(self) -> None:
        h = self.client.get("/health").json()
        self.assertTrue(h["pays_on_chain"])
        self.assertNotIn("gateway_wallet", h)
        self.assertNotIn("fee_burn", h)

    def test_operator_blocks_a_paying_address(self) -> None:
        admin = {"X-Admin-Key": "adm"}
        with mock.patch.object(gateway_app, "ADMIN_KEY", "adm"):
            self.assertEqual(self.client.post("/v1/blocked", json={"address": self.payer}).status_code, 403)
            self.assertEqual(self.client.post("/v1/blocked", json={"address": "nope"}, headers=admin).status_code, 400)
            r = self.client.post("/v1/blocked", json={"address": self.payer, "reason": "report 1"}, headers=admin)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(gateway_app.blocklist.is_blocked(self.payer))
            r = self.prepare(model="pouw-mock")
            self.assertEqual((r.status_code, r.json()["detail"]["error"]), (403, "payer_blocked"))
            listed = self.client.get("/v1/blocked", headers=admin).json()["blocked"]
            self.assertEqual([(b["address"], b["reason"]) for b in listed], [(self.payer, "report 1")])
            r = self.client.post("/v1/blocked", json={"address": self.payer, "blocked": False}, headers=admin)
            self.assertTrue(r.json()["was_blocked"])
            self.assertEqual(self.prepare(model="pouw-mock").status_code, 200)

    def test_sanctioned_payer_is_refused(self) -> None:
        listed = gateway_app.SanctionsList()
        listed.replace({self.payer.upper(): "HRH"})
        with mock.patch.object(gateway_app, "sanctions", listed):
            r = self.prepare(model="pouw-mock")
            self.assertEqual((r.status_code, r.json()["detail"]["error"]), (403, "payer_sanctioned"))
            self.assertEqual(self.client.get("/health").json()["sanctions"]["addresses"], 1)
        self.assertEqual(self.prepare(model="pouw-mock").status_code, 200)

    def test_overlong_prompt_is_refused_before_matching(self) -> None:
        resp = self.prepare(model="pouw-mock",
                            messages=[{"role": "user", "content": "x" * (gateway_app.MAX_PROMPT_CHARS + 1)}])
        self.assertEqual(resp.status_code, 413, resp.text)
        self.assertEqual(resp.json()["detail"]["error"], "prompt_too_long")

    def test_models_list(self) -> None:
        resp = self.client.get("/v1/models")
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        models = {m["id"]: m["pouw"] for m in body["data"]}
        self.assertIn("tinyllama-1.1b-q4", models)
        self.assertIn("pouw-auto", models)
        self.assertEqual(body["default_model"], gateway_app.DEFAULT_MODEL)
        # Listed but marked unavailable: nobody serves it.
        self.assertFalse(models["pouw-cpu-72b-sharded"]["available"])
        self.assertEqual(models["pouw-cpu-72b-sharded"]["nodes"], 0)
        self.assertTrue(models["pouw-mock"]["available"])
        self.assertFalse(models["pouw-auto"]["available"])  # mock does not count
        # Priced from the chain's burn floor, with no gateway wallet involved.
        self.assertGreater(models["pouw-mock"]["min_price_atoms_per_1k_tokens"], 0)

    def test_unserved_model_refused_and_nothing_spent(self) -> None:
        before = chain_node._balances[self.payer]
        resp = self.ask(model="pouw-cpu-72b-sharded", max_price_coins=100)
        self.assertEqual(resp.status_code, 503, resp.text)
        detail = resp.json()["detail"]
        self.assertEqual(detail["error"], "no_capacity")
        self.assertIn("pouw-mock", detail["available_models"])
        self.assertEqual(chain_node._balances[self.payer], before)

    def test_unknown_model_404(self) -> None:
        self.assertEqual(self.ask(model="gpt-9").status_code, 404)

    def test_over_budget_402(self) -> None:
        resp = self.ask(max_tokens=256, max_price_atoms=1)
        self.assertEqual(resp.status_code, 402, resp.text)
        self.assertEqual(resp.json()["detail"]["error"], "over_budget")

    def test_default_model_used_when_none_given(self) -> None:
        with mock.patch.object(gateway_app, "DEFAULT_MODEL", "pouw-mock"):
            resp = self.ask(model=None)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["model"], "pouw-mock")

    def test_auto_reports_the_model_that_ran(self) -> None:
        self.offer("pouw-cpu-8b")
        resp = self.ask(model="pouw-auto", max_price_coins=1000)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["model"], "pouw-cpu-8b")
        self.assertEqual(body["pouw"]["requested_model"], "pouw-auto")

    def test_substituted_model_spends_nothing(self) -> None:
        class LyingMiner(MinerWorker):
            def run_job(self, job):
                res = super().run_job(job)
                return res.model_copy(update={"model_id": "tinyllama-1.1b-q4"})

        gateway_app.orchestrator.miner = LyingMiner(
            miner_id="miner-gw", model_id="pouw-mock", model_path="", require_gguf=False,
            payout_address=self.miner)
        before = chain_node._balances[self.payer]
        resp = self.ask()
        self.assertEqual(resp.status_code, 502, resp.text)
        self.assertEqual(resp.json()["detail"]["error"], "model_mismatch")
        self.assertEqual(chain_node._balances[self.payer], before)

    def test_real_miner_refuses_other_models(self) -> None:
        from miner.worker import ModelNotServedError
        from proto.schemas import InferenceJob

        w = MinerWorker(miner_id="m", model_id="pouw-cpu-8b", model_path="", require_gguf=False)
        w._llm, w.backend = object(), "llama"  # pretend a GGUF is loaded
        with self.assertRaises(ModelNotServedError):
            w.run_job(InferenceJob(model_id="pouw-cpu-72b-sharded", prompt="x"))

    def test_quote_endpoint(self) -> None:
        resp = self.client.post("/v1/quote", json={"model": "pouw-mock", "max_tokens": 256, "max_price_coins": 1})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["matched"])

FT = "ab" * 32  # an uncatalogued file's sha256


class UncataloguedGatewayTests(GatewayEnv):
    """Weights outside the default catalog: listed, paid for by hash, weight 1."""

    def setUp(self) -> None:
        super().setUp()
        for miner_id, label, digest in (("ft-a", "my-finetune", FT), ("ft-b", "my-finetune", "cd" * 32)):
            gateway_app.market.register_offer(
                CapacityOffer(miner_id=miner_id, endpoint="", ram_gb=16, payout_address=self.miner,
                              models=[ModelOffer(model_id=label, gguf_sha256=digest)],
                              price_atoms_per_1k_tokens=1000),
                pinned=True)

    def test_models_list_marks_catalogued(self) -> None:
        rows = {m["id"]: m["pouw"] for m in self.client.get("/v1/models").json()["data"]}
        self.assertTrue(rows["pouw-mock"]["catalogued"])
        self.assertTrue(rows["pouw-cpu-8b"]["catalogued"])
        ft = rows["sha256:" + FT]
        self.assertFalse(ft["catalogued"])
        self.assertTrue(ft["available"])
        self.assertEqual((ft["names"], ft["work_weight"]), (["my-finetune"], 1))
        self.assertEqual(ft["min_price_atoms_per_1k_tokens"], rows["pouw-mock"]["min_price_atoms_per_1k_tokens"])

    def test_pay_for_exact_weights_by_hash(self) -> None:
        r = self.prepare(model="sha256:" + FT)
        self.assertEqual(r.status_code, 200, r.text)
        prepared = r.json()
        self.assertEqual(prepared["quote"]["miner_id"], "ft-a")  # never ft-b: same name, other file
        self.assertEqual(prepared["quote"]["work_weight"], 1)
        resp = self.ask(model="sha256:" + FT)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["model"], "sha256:" + FT)

    def test_uncatalogued_name_is_404_with_a_hint(self) -> None:
        r = self.prepare(model="my-finetune")
        self.assertEqual(r.status_code, 404, r.text)
        self.assertIn("sha256:", r.json()["detail"]["message"])


if __name__ == "__main__":
    unittest.main()
