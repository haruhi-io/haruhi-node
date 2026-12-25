"""Work units by model size: a bigger model's token costs and earns more."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import gateway.app as gateway_app
from gateway.market import CapacityMarket
from gateway.orchestrator import Orchestrator
from haruhi_wallet.store import WalletStore
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.capacity import CapacityOffer, ModelOffer
from proto.schemas import InferenceJob
from validator.judge import JudgeValidator

from test_gateway import GatewayEnv

REGISTRY = Path(__file__).resolve().parents[1] / "config" / "model_registry.json"


class RegistryWeightTests(unittest.TestCase):
    def test_weights_follow_size(self) -> None:
        w = {m["model_id"]: m["work_weight"] for m in json.loads(REGISTRY.read_text("utf-8"))["models"]}
        self.assertEqual(w["tinyllama-1.1b-q4"], 1)
        self.assertEqual(w["pouw-cpu-8b"], 3)  # round(sqrt(8))
        self.assertLess(w["pouw-cpu-8b"], w["pouw-cpu-32b-sharded"])
        self.assertLess(w["pouw-cpu-32b-sharded"], w["pouw-cpu-72b-sharded"])


class MatcherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        reg = Path(self.tmp.name) / "reg.json"
        reg.write_text(json.dumps({"models": [
            {"model_id": "small", "size_class": "1b", "work_weight": 1},
            {"model_id": "big", "size_class": "8b", "work_weight": 4},
        ]}))
        self.m = CapacityMarket(registry_path=reg, miner_urls=[])
        for mid in ("small", "big"):
            self.m.register_offer(CapacityOffer(miner_id=f"m-{mid}", endpoint="", ram_gb=64,
                                                models=[ModelOffer(model_id=mid)],
                                                price_atoms_per_1k_tokens=1), pinned=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_quote_carries_weight(self) -> None:
        self.assertEqual(self.m.match("big", 100).work_weight, 4)
        self.assertEqual(self.m.match("small", 100).work_weight, 1)

    def test_budget_checked_against_weighted_floor(self) -> None:
        # Weight-1 floor 1000 atoms: "big" really costs 4000, over a 2000 budget.
        big = self.m.match("big", 100, max_price_atoms=2000, floor_atoms=1000)
        self.assertFalse(big.matched)
        self.assertEqual(big.error, "over_budget")
        self.assertTrue(self.m.match("small", 100, max_price_atoms=2000, floor_atoms=1000).matched)

    def test_auto_steps_down_when_big_is_over_budget(self) -> None:
        q = self.m.match("pouw-auto", 100, max_price_atoms=2000, floor_atoms=1000)
        self.assertTrue(q.matched)
        self.assertEqual(q.model_id, "small")
        self.assertEqual(self.m.match("pouw-auto", 100, max_price_atoms=5000, floor_atoms=1000).model_id, "big")


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.ledger = RewardLedger(Path(self.tmp.name) / "r.db")
        payout = WalletStore(Path(self.tmp.name) / "w.json").create("miner").address
        self.orch = Orchestrator(
            ledger=self.ledger,
            miner=MinerWorker(miner_id="m", model_id="pouw-mock", model_path="", require_gguf=False,
                              payout_address=payout),
            local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(1, 4)],
            reward_atoms_fixed=1000,
        )

    def tearDown(self) -> None:
        self.ledger.close()
        self.tmp.cleanup()

    def units(self, weight: int) -> tuple[int, int]:
        job = InferenceJob(model_id="pouw-mock", prompt="Explain proof of useful work briefly.",
                           max_tokens=40, work_weight=weight)
        result, att = self.orch.execute(job)
        return min(result.tokens_generated, 40), att.work_units

    def test_work_units_are_tokens_times_weight(self) -> None:
        tokens, units = self.units(1)
        self.assertEqual(units, tokens)
        tokens, units = self.units(3)
        self.assertEqual(units, tokens * 3)


class GatewayChargeTests(GatewayEnv):
    def price(self) -> dict:
        r = self.prepare(model="pouw-mock", max_tokens=500)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["price"]

    def test_heavier_model_pays_weight_times_the_floor(self) -> None:
        light = self.price()
        self.assertEqual(light["work_units_max"], 500)
        self.assertEqual(light["total_atoms"], light["burn_floor_per_unit"] * 500 * 11 // 10)  # floor + 10% tip
        gateway_app.market.models["pouw-mock"].work_weight = 3
        heavy = self.price()
        self.assertEqual(heavy["work_units_max"], 1500)
        self.assertEqual(heavy["total_atoms"], 3 * light["total_atoms"])

    def test_models_list_shows_weight_and_min_price(self) -> None:
        rows = {m["id"]: m["pouw"] for m in self.client.get("/v1/models").json()["data"]}
        self.assertEqual(rows["pouw-cpu-8b"]["work_weight"], 3)
        self.assertEqual(rows["pouw-cpu-8b"]["min_price_atoms_per_1k_tokens"],
                         3 * rows["tinyllama-1.1b-q4"]["min_price_atoms_per_1k_tokens"])


if __name__ == "__main__":
    unittest.main()
