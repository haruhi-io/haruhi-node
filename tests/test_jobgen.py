"""Testnet job generator."""

from __future__ import annotations

import os
import random
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

import gateway.app as gateway_app
from chain import node as chain_node
from gateway.jobgen import (ATOMS_PER_COIN, CANARIES, FIXED, FUNDING_LABEL,
                            Config, JobGenerator, RoundResult, make_prompt, round_cost_atoms, servable_models)
from wallet.refill import one_job_atoms
from haruhi_wallet.tx import build_signed_transfer

from test_block_rate import tip_time, work
from test_gateway import GatewayEnv
from test_selfpay import INTERVAL, InProcessChain

REGISTRY = Path(__file__).resolve().parents[1] / "config" / "model_registry.json"


def model(mid: str, nodes: int, available: bool = True) -> dict:
    return {"id": mid, "pouw": {"available": available, "nodes": nodes}}


# As the models start their answers, cut off after about 24 tokens.
RIGHT = dict(zip(FIXED, (
    "The capital of France is **Paris**. It is known for the Eiffel Tower, its",
    "**42**\n\nTo add 12 and 30 by hand, first line up the digits:",
    "A spider has **eight** legs. It uses them to walk, to",
    "The three primary colors are red, blue, and yellow. Red is a",
)))
WRONG = dict(zip(FIXED, (
    "The capital of France is Lyon. It is known for its food",
    "The number is 420. To add them by hand,",
    "A spider has 6 legs. It uses them to walk",
    "The primary color is purple. Purple is a",
)))


class CanaryTests(unittest.TestCase):
    def test_every_canary_is_a_job_prompt_with_both_samples(self) -> None:
        self.assertTrue(set(CANARIES) <= set(FIXED))
        self.assertEqual(set(CANARIES), set(RIGHT))
        self.assertEqual(set(CANARIES), set(WRONG))

    def test_checks_accept_right_and_reject_wrong(self) -> None:
        for prompt, check in CANARIES.items():
            with self.subTest(prompt=prompt):
                self.assertTrue(check(RIGHT[prompt]), RIGHT[prompt])
                self.assertFalse(check(WRONG[prompt]), WRONG[prompt])


class RoundCostTests(unittest.TestCase):
    def test_cost_follows_each_models_minimum_price(self) -> None:
        models = [{"id": "small", "pouw": {"min_price_atoms_per_1k_tokens": 100_000_000}},
                  {"id": "big", "pouw": {"min_price_atoms_per_1k_tokens": 1_100_000_000}}]
        # 96 tokens: small 9,600,001 + big 105,600,001 atoms, plus 50% margin.
        self.assertEqual(round_cost_atoms(models, ["small", "big"], 96),
                         (9_600_001 + 105_600_001) * 3 // 2)

    def test_unpriced_models_still_get_a_small_budget(self) -> None:
        self.assertEqual(round_cost_atoms([model("m", 1)], ["m", "m"], 96), 2 * ATOMS_PER_COIN // 10)

    def test_one_job_budget_matches_the_refill_script(self) -> None:
        # Refill decides "can the generator pay?" with the same number.
        price = 100_000_000
        models = [{"id": "small", "pouw": {"min_price_atoms_per_1k_tokens": price}}]
        self.assertEqual(one_job_atoms(price, 96), round_cost_atoms(models, ["small"], 96))


class ServableTests(unittest.TestCase):
    def test_skips_unserved_models_and_auto(self) -> None:
        live = servable_models([model("pouw-auto", 3), model("idle", 1, available=False),
                                model("none", 0), model("live", 2)])
        self.assertEqual(live, {"live"})

    def test_skips_uncatalogued_models(self) -> None:
        ft = model("sha256:" + "ab" * 32, 5)
        ft["pouw"]["catalogued"] = False
        self.assertEqual(servable_models([ft, model("live", 1)]), {"live"})
        embed = model("embedder", 1)
        embed["pouw"]["job_kind"] = "embed"
        self.assertEqual(servable_models([embed, model("live", 1)]), {"live"})
        self.assertEqual(servable_models([ft], only=ft["id"]), set())

    def test_pinned_model_only_when_live(self) -> None:
        models = [model("a", 1), model("b", 1)]
        self.assertEqual(servable_models(models, only="b"), {"b"})
        self.assertEqual(servable_models(models, only="gone"), set())

    def test_prompts_vary(self) -> None:
        rng = random.Random(1)
        self.assertGreater(len({make_prompt(rng) for _ in range(50)}), 20)


OWN, OUT_A, OUT_B = "testhrh1own", "testhrh1outa", "testhrh1outb"
HRH = ATOMS_PER_COIN


def offer(miner_id: str, payout: str, *models: str) -> dict:
    return {"miner_id": miner_id, "payout_address": payout, "models": [{"model_id": m} for m in models]}


class BudgetTests(unittest.TestCase):
    """Own miners every round; outside miners as the stash allows, in turn,
    never moved to a cheaper model."""

    PRICES = {"small": 10 * HRH, "big": 100 * HRH}  # per 1k tokens; 100 tokens a job

    def setUp(self) -> None:
        self.models = [{"id": mid, "pouw": {"available": True, "nodes": 1, "min_price_atoms_per_1k_tokens": p}}
                       for mid, p in self.PRICES.items()]
        self.cost = {mid: round_cost_atoms(self.models, [mid], 100) for mid in self.PRICES}

    def generator(self, offers: list[dict], balance: int, **cfg) -> JobGenerator:
        models = self.models
        conf = dict(gateway_url="http://gw", max_tokens=100, max_coins=1000, own_addresses=(OWN,),
                    runway_hours=1.0, reserve_coins=0.0)
        conf.update(cfg)
        gen = JobGenerator(Config(**conf), client=mock.Mock(), rng=random.Random(1),
                           chain=mock.Mock(), store=mock.Mock())
        gen.chain.in_bootstrap.return_value = False
        gen.chain.median_work.return_value = None  # no work cap unless a test sets one
        gen.offers = lambda: offers
        gen.models = lambda: models
        gen.balance_atoms = lambda: balance
        gen.ready_payers = lambda count, per_job, min_atoms: {f"jobgen-{i}": 10**15 for i in range(1, count + 1)}
        self.sent: list[tuple[str, str]] = []
        self.outcome = "ok"
        self.tokens: list[int] = []
        gen.send_job = lambda mid, payer, addr="", tokens=None: (
            self.sent.append((mid, addr)) or self.tokens.append(tokens) or (self.outcome, addr, None))
        return gen

    def round_after(self, gen: JobGenerator, seconds: float):
        """A round as if `seconds` passed since the last one."""
        import time
        gen._budget_at = time.time() - seconds
        self.sent.clear()
        return gen.run_round()

    def test_own_miners_get_a_job_even_with_no_outside_budget(self) -> None:
        gen = self.generator([offer("m-own", OWN, "small"), offer("m-a", OUT_A, "small")], balance=0)
        for _ in range(5):
            res = self.round_after(gen, 60)
            self.assertEqual(self.sent, [("small", OWN)])
            self.assertEqual(res.outside_waiting, 1)

    def test_the_cap_prices_a_job_at_the_tokens_it_asks_for(self) -> None:
        # At 100 tokens "small" is over the cap; its answers use 20, so its jobs (24) are under it.
        from gateway.jobgen import job_price_atoms
        at = lambda n: job_price_atoms(self.models[[m["id"] for m in self.models].index("small")], n) / HRH  # noqa: E731
        gen = self.generator([offer("m-own", OWN, "small")], balance=0, max_coins=(at(24) + at(100)) / 2)
        self.round_after(gen, 60)
        self.assertEqual(self.sent, [])  # nothing learned yet: priced at the full 100
        gen.used["small"] = 20.0
        self.round_after(gen, 60)
        self.assertEqual((self.sent, self.tokens), ([("small", OWN)], [24]))

    def test_outside_budget_follows_the_balance_over_the_runway(self) -> None:
        # 1 job of "small" costs cost["small"]; a balance of 3,600 of them over 1 h is one per second.
        gen = self.generator([offer("m-a", OUT_A, "small")], balance=0)
        self.assertEqual(gen.outside_rate(3600 * self.cost["small"]), self.cost["small"])
        gen.cfg.reserve_coins = 1.0
        self.assertEqual(gen.outside_rate(HRH), 0.0)  # the reserve is never budgeted
        self.assertGreater(gen.outside_rate(HRH + 1), 0.0)

    def test_a_small_stash_still_serves_outside_miners_now_and_then(self) -> None:
        # Enough for one outside job per 10 minutes.
        balance = int(self.cost["small"] * 6)
        gen = self.generator([offer("m-a", OUT_A, "small")], balance=balance)
        served = 0
        for _ in range(30):
            self.round_after(gen, 60)
            served += len(self.sent)
        self.assertEqual(served, 3)

    def test_outside_miners_take_turns(self) -> None:
        gen = self.generator([offer("m-a", OUT_A, "small"), offer("m-b", OUT_B, "small")],
                             balance=int(self.cost["small"] * 60))  # one job a minute
        got = []
        for _ in range(6):
            self.round_after(gen, 60)
            got += [addr for _, addr in self.sent]
        self.assertEqual(got.count(OUT_A), 3)
        self.assertEqual(got.count(OUT_B), 3)

    def test_a_dear_miner_waiting_is_not_skipped_for_a_cheap_one(self) -> None:
        """The cheap-model spiral: when money ran short, every job went to the
        cheapest model. Now the miner waiting longest is served first."""
        gen = self.generator([offer("m-a", OUT_A, "big"), offer("m-b", OUT_B, "small")],
                             balance=int(self.cost["small"] * 60))
        gen.last_served["m-b"] = 1.0  # m-a has waited longer
        order = []
        for _ in range(30):
            self.round_after(gen, 60)
            order += [addr for _, addr in self.sent]
        self.assertTrue(order)
        self.assertEqual(order[0], OUT_A)  # saved up for the dear job, not spent on the cheap one
        self.assertIn(OUT_B, order)

    def test_a_job_no_account_can_pay_waits_on_its_model(self) -> None:
        gen = self.generator([offer("m-own", OWN, "big")], balance=0)
        gen.ready_payers = lambda count, per_job, min_atoms: {"jobgen-1": self.cost["big"] - 1}
        with self.assertLogs("jobgen", "INFO") as logs:
            res = self.round_after(gen, 60)
        self.assertEqual((res.sent, self.sent), (0, []))
        self.assertTrue(any("no paying account" in line for line in logs.output))

    def test_a_failed_outside_job_gives_its_budget_back(self) -> None:
        gen = self.generator([offer("m-a", OUT_A, "small")], balance=int(self.cost["small"] * 60))
        self.outcome = "failed"
        self.round_after(gen, 60)
        self.assertEqual(len(self.sent), 1)
        self.assertGreaterEqual(gen.budget, self.cost["small"])  # refunded
        self.assertNotIn("m-a", gen.last_served)  # and it stays first in line

    def test_an_outside_job_costs_the_budget_only_what_it_paid(self) -> None:
        # Budgeted at the price plus a 50% margin; the margin it didn't use goes back.
        gen = self.generator([offer("m-a", OUT_A, "small")], balance=0)
        price = self.cost["small"] * 2 // 3
        gen.budget = float(self.cost["small"])
        send = gen.send_job

        def paying(mid, payer, addr="", tokens=None):
            gen._paid[payer] = price
            return send(mid, payer, addr, tokens)

        gen.send_job = paying
        self.round_after(gen, 0)
        self.assertEqual(self.sent, [("small", OUT_A)])
        self.assertEqual(gen.budget, self.cost["small"] - price)
        self.assertIn("m-a", gen.last_served)

    def test_a_failed_job_is_not_refunded_twice(self) -> None:
        # Signed (so a price is noted), then failed: nothing was charged, the budget is whole again.
        gen = self.generator([offer("m-a", OUT_A, "small")], balance=0)
        gen.budget = float(self.cost["small"])
        gen._paid["jobgen-1"] = self.cost["small"] // 2
        self.outcome = "failed"
        self.round_after(gen, 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(gen.budget, self.cost["small"])

    def test_savings_survive_a_round_without_the_outside_miner(self) -> None:
        # After a restart the generator's first round can come before the outside
        # miner is back. What was saved for its job must still be there.
        gen = self.generator([offer("m-own", OWN, "small")], balance=int(self.cost["small"] * 0.5))
        gen.budget = saved = self.cost["small"] * 0.9  # over an hour's worth, under one job
        self.round_after(gen, 60)
        self.assertEqual(gen.budget, saved)  # kept, and not grown past the limit either

    def test_an_own_job_leaves_the_outside_budget_alone(self) -> None:
        gen = self.generator([offer("m-own", OWN, "small")], balance=0)
        gen._paid["jobgen-1"] = 1
        self.round_after(gen, 0)
        self.assertEqual((self.sent, gen.budget), ([("small", OWN)], 0.0))

    def test_miners_serving_several_models_rotate(self) -> None:
        gen = self.generator([offer("m-own", OWN, "big", "small")], balance=0)
        seen = set()
        for _ in range(4):
            self.round_after(gen, 60)
            seen |= {mid for mid, _ in self.sent}
        self.assertEqual(seen, {"big", "small"})

    def test_bootstrap_sends_every_miner_a_job_without_a_budget(self) -> None:
        gen = self.generator([offer("m-own", OWN, "small"), offer("m-a", OUT_A, "small")], balance=0)
        gen.chain.in_bootstrap.return_value = True
        gen._ensure_account = lambda label: label
        res = self.round_after(gen, 60)
        self.assertEqual(res.sent, 2)



class WorkCapTests(BudgetTests):
    """A round's most possible work stays at or under the chain's median, so
    an own job's burn (paid on max_tokens) never exceeds what its block mints."""

    def setUp(self) -> None:
        super().setUp()
        for m, w in zip(self.models, (1, 11)):  # small: weight 1, big: weight 11
            m["pouw"]["work_weight"] = w

    def test_round_work_stays_under_the_median(self) -> None:
        gen = self.generator([offer("m-own", OWN, "small"), offer("m-own2", OWN, "big")], balance=0,
                             max_tokens=96, min_tokens=24)
        gen.chain.median_work.return_value = 400
        for _ in range(6):
            res = self.round_after(gen, 60)
            units = sum(t * (11 if mid == "big" else 1) for (mid, _), t in zip(self.sent, self.tokens))
            self.assertLessEqual(units, 400)
            self.assertGreaterEqual(res.sent, 1)

    def test_a_job_that_does_not_fit_is_shortened_or_left_out(self) -> None:
        gen = self.generator([offer("m-own", OWN, "big")], balance=0, max_tokens=96, min_tokens=24)
        gen.chain.median_work.return_value = 11 * 40  # room for 40 tokens of "big"
        self.round_after(gen, 60)
        self.assertEqual((self.sent, self.tokens), ([("big", OWN)], [40]))
        gen.chain.median_work.return_value = 11 * 20  # under the 24-token minimum
        res = self.round_after(gen, 60)
        self.assertEqual(res.sent, 0)

    def test_own_miners_take_turns_when_only_one_fits(self) -> None:
        gen = self.generator([offer("m-own", OWN, "small"), offer("m-own2", OWN, "small")], balance=0,
                             max_tokens=96, min_tokens=24)
        gen.chain.median_work.return_value = 100  # one 96-token job of weight 1
        got = []
        for _ in range(4):
            self.round_after(gen, 60)
            got += [len(self.sent)]
        self.assertEqual(got, [1, 1, 1, 1])
        self.assertEqual(set(gen.last_served), {"m-own", "m-own2"})

    def test_asks_for_about_as_many_tokens_as_answers_use(self) -> None:
        gen = self.generator([offer("m-own", OWN, "small")], balance=0, max_tokens=96, min_tokens=24)
        self.assertEqual(gen.tokens_for("small"), 96)  # nothing learned yet
        for _ in range(20):
            gen._learn("small", 40)
        self.assertEqual(gen.tokens_for("small"), 44)  # 40 plus 10%
        for _ in range(20):
            gen._learn("small", 5)
        self.assertEqual(gen.tokens_for("small"), 24)  # never under the minimum
        for _ in range(20):
            gen._learn("small", 500)
        self.assertEqual(gen.tokens_for("small"), 96)  # nor over the maximum

    def test_send_job_learns_from_the_reply(self) -> None:
        gen = JobGenerator(Config(gateway_url="http://gw"), client=mock.Mock(), rng=random.Random(1),
                           chain=mock.Mock(), store=mock.Mock())
        reply = {"pouw": {"miner_id": "m"}, "usage": {"completion_tokens": 33},
                 "choices": [{"message": {"content": "hi"}}]}
        with mock.patch("gateway.jobgen.pay_and_run", return_value=reply) as pay:
            gen.send_job("small", "jobgen-1", OWN, 50)
        self.assertEqual(pay.call_args.kwargs["max_tokens"], 50)
        self.assertEqual(gen.used, {"small": 33.0})

    def test_a_round_without_a_finished_job_is_tried_again_soon(self) -> None:
        gen = self.generator([], balance=0, interval_s=600)
        self.assertEqual(gen.next_wait(RoundResult(sent=1, ok=1), 5.0), 595.0)
        self.assertEqual(gen.next_wait(RoundResult(sent=1, busy=1), 5.0), 55.0)
        self.assertEqual(gen.next_wait(RoundResult(), 90.0), 0.0)
        gen.cfg.interval_s = 30
        self.assertEqual(gen.next_wait(RoundResult(sent=1, busy=1), 5.0), 25.0)

    def test_budget_turns_and_lengths_survive_a_restart(self) -> None:
        import tempfile
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "jobgen-state.json")
        gen = self.generator([offer("m-a", OUT_A, "small")], balance=0, state_path=path)
        gen.budget, gen.last_served, gen.used = 123.0, {"m-a": 5.0}, {"small": 40.0}
        gen._budget_at = 1000.0
        gen.save_state()
        again = self.generator([offer("m-a", OUT_A, "small")], balance=0, state_path=path)
        self.assertEqual((again.budget, again.last_served, again.used, again._budget_at),
                         (123.0, {"m-a": 5.0}, {"small": 40.0}, 1000.0))

    def test_state_file_defaults_next_to_the_wallet(self) -> None:
        with mock.patch.dict(os.environ, {"NETWORK": "testnet", "JOBGEN_WALLET": "/x/wallet.json"}):
            self.assertEqual(Config.from_env().state_path, "/x/jobgen-state.json")


class FundingPaysTests(unittest.TestCase):
    """No paying account can afford a job, but the funding account can. It pays
    one itself. A top-up is not spendable until the next block, and without a
    paid job that block never comes."""

    def generator(self, funding_atoms: int):
        import tempfile
        from haruhi_wallet.store import WalletStore
        from haruhi_wallet.tx import TransferTx

        class Chain:
            def __init__(self) -> None:
                self.bal: dict[str, tuple[int, int]] = {}
                self.sent: list[TransferTx] = []

            def burn_rules(self) -> tuple[int, int]:
                return (1, 1000)

            def transfer_fee(self) -> int:
                return 1000

            def account(self, address: str) -> tuple[int, int]:
                return self.bal.get(address, (0, 0))

            def send(self, tx: TransferTx) -> None:
                have, nonce = self.account(tx.from_address)
                self.bal[tx.from_address] = (have - tx.atoms - tx.fee_atoms, nonce + 1)
                self.sent.append(tx)

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        store = WalletStore(Path(tmp.name) / "w.json")
        chain = Chain()
        gen = JobGenerator(Config(gateway_url="http://gw"), client=mock.Mock(),
                           chain=chain, store=store)
        chain.bal[gen.funding_address] = (funding_atoms, 0)
        self.chain = chain
        self.gen = gen
        return gen

    def test_funding_account_pays_and_the_top_up_leaves_the_job_cost(self) -> None:
        gen = self.generator(5_000_000)
        ready = gen.ready_payers(2, per_job_atoms=100_000, min_atoms=100_000)
        self.assertEqual(set(ready), {"jobgen"})
        self.assertGreaterEqual(ready["jobgen"], 100_000)
        self.assertEqual(len(self.chain.sent), 2)  # both paying accounts topped up
        self.assertGreaterEqual(self.chain.account(gen.funding_address)[0], 100_000)

    def test_funding_account_pays_when_a_top_up_would_spend_the_job(self) -> None:
        gen = self.generator(100_000)  # exactly one cheapest job, fee on top of that
        ready = gen.ready_payers(1, per_job_atoms=100_000, min_atoms=100_000)
        self.assertEqual(ready, {"jobgen": 100_000})
        self.assertEqual(self.chain.sent, [])  # topping up would leave nothing to pay with

    def test_a_funded_payer_is_not_joined_by_the_funding_account(self) -> None:
        gen = self.generator(5_000_000)
        payer = gen._ensure_account("jobgen-1")
        gen.chain.bal[payer] = (100_000, 0)
        ready = gen.ready_payers(1, per_job_atoms=100_000, min_atoms=100_000)
        self.assertEqual(set(ready), {"jobgen-1"})
        self.assertEqual(self.chain.sent, [])

    def test_nothing_funded_sends_no_payer(self) -> None:
        gen = self.generator(0)
        self.assertEqual(gen.ready_payers(1, per_job_atoms=100_000, min_atoms=100_000), {})


class ConfigTests(unittest.TestCase):
    def test_refuses_outside_testnet(self) -> None:
        for network in ("mainnet", ""):
            with mock.patch.dict(os.environ, {"NETWORK": network}):
                with self.assertRaises(SystemExit):
                    Config.from_env()

    def test_testnet_defaults(self) -> None:
        with mock.patch.dict(os.environ, {"NETWORK": "testnet"}):
            cfg = Config.from_env()
        self.assertEqual((cfg.interval_s, cfg.jobs_per_miner, cfg.max_jobs), (60.0, 1, 20))
        self.assertEqual((cfg.chain_url, cfg.wallet_path, cfg.max_coins),
                         ("http://chain:8332", "/data/wallet.json", 100.0))
        self.assertFalse(hasattr(cfg, "api_key"))
        self.assertFalse(cfg.log_answers)
        self.assertEqual((cfg.own_addresses, cfg.runway_hours, cfg.reserve_coins), ((), 336.0, 100.0))

    def test_own_addresses_and_budget(self) -> None:
        env = {"NETWORK": "testnet", "JOBGEN_OWN_ADDRESSES": " a , b,", "JOBGEN_RUNWAY_HOURS": "48",
               "JOBGEN_RESERVE_COINS": "5"}
        with mock.patch.dict(os.environ, env):
            cfg = Config.from_env()
        self.assertEqual((cfg.own_addresses, cfg.runway_hours, cfg.reserve_coins), (("a", "b"), 48.0, 5.0))

    def test_log_answers_switch(self) -> None:
        with mock.patch.dict(os.environ, {"NETWORK": "testnet", "JOBGEN_LOG_ANSWERS": "1"}):
            self.assertTrue(Config.from_env().log_answers)


class RoundAgainstGatewayTests(GatewayEnv):
    """Rounds against the real gateway app and an in-process chain: the
    generator pays every job from its own wallet, like any user."""

    def setUp(self) -> None:
        super().setUp()
        # The test miner is the frontier's own: it gets jobs every round, unbudgeted.
        cfg = Config(gateway_url="http://testserver", jobs_per_miner=2, max_tokens=16, max_coins=1,
                     own_addresses=(self.miner,))
        self.gen = JobGenerator(cfg, client=TestClient(gateway_app.app), rng=random.Random(7),
                                chain=InProcessChain(), store=self.store)

    def seal(self) -> dict:
        """Seal the next block. Blocks need work, so add a filler job, let in unpaid."""
        old = chain_node.FEE_REQUIRED_FROM_HEIGHT
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9
        try:
            chain_node.submit_work(work(self.miner, units=10))
            block = chain_node.seal_block(now=tip_time() + INTERVAL)
            self.assertIsNotNone(block)
            return block
        finally:
            chain_node.FEE_REQUIRED_FROM_HEIGHT = old

    def fund(self, atoms: int = 5 * ATOMS_PER_COIN) -> None:
        """The refill: coins into the funding account, confirmed by a block."""
        _, nonce = self.gen.chain.account(self.payer)
        self.gen.chain.send(build_signed_transfer(
            keypair=self.store.keypair("payer"), from_address=self.payer,
            to_address=self.gen.funding_address, atoms=atoms, fee_atoms=1_000, nonce=nonce))
        self.seal()

    def test_unfunded_generator_sends_nothing(self) -> None:
        res = self.gen.run_round()
        self.assertEqual(res.sent, 0)

    def test_bootstrap_jobs_need_no_funds(self) -> None:
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9  # a new chain: nobody holds coins yet
        res = self.gen.run_round()
        self.assertEqual((res.sent, res.ok, res.failed), (2, 2, 0))
        block = self.seal()
        self.assertEqual(len(block["pouw"]["work"]), 3)  # two jobs and the filler, none paid
        self.assertFalse([e for e in block["pouw"]["work"] if e.get("payment_txid")])

    def test_tops_up_its_payers_then_lands_paid_jobs(self) -> None:
        self.fund()
        funded = chain_node._balances[self.gen.funding_address]
        # Nobody can pay yet. The funding account pays one job; that block
        # confirms the top-ups. Without it the top-ups would sit forever.
        first = self.gen.run_round()
        self.assertEqual((first.sent, first.ok, first.failed), (1, 1, 0))
        block = self.seal()
        self.assertEqual(len([e for e in block["pouw"]["work"] if e.get("payment_txid")]), 1)
        payers = [self.store.get(label=f"{FUNDING_LABEL}-{i}").address for i in (1, 2)]
        topped = {a: chain_node._balances[a] for a in payers}
        self.assertTrue(all(v > 0 for v in topped.values()))
        self.assertLess(chain_node._balances[self.gen.funding_address], funded)

        res = self.gen.run_round()
        self.assertEqual((res.sent, res.ok, res.failed), (2, 2, 0))
        self.assertEqual(res.miners, {"miner-gw": 2})
        block = self.seal()
        # Each paying account paid its own job, straight to the miner.
        paid = [e for e in block["pouw"]["work"] if e.get("payment_txid")]
        self.assertEqual(len(paid), 2)
        for a in payers:
            self.assertLess(chain_node._balances[a], topped[a])

    def test_the_price_noted_is_what_left_the_paying_account(self) -> None:
        self.fund()
        self.gen.run_round()
        self.seal()
        accounts = {label: self.store.get(label=label).address for label in (f"{FUNDING_LABEL}-1", f"{FUNDING_LABEL}-2")}
        before = {label: chain_node._balances[a] for label, a in accounts.items()}
        res = self.gen.run_round()
        self.assertEqual(res.ok, 2)
        noted = dict(self.gen._paid)
        self.seal()
        for label, address in accounts.items():
            self.assertGreater(noted[label], 0)
            self.assertEqual(before[label] - chain_node._balances[address], noted[label])

    def test_wrong_canary_answers_are_counted_per_miner(self) -> None:
        self.fund()
        self.gen.run_round()
        self.seal()
        france = FIXED[0]
        with mock.patch("gateway.jobgen.make_prompt", return_value=france):
            res = self.gen.run_round()
        self.assertEqual(res.ok, 2)  # the jobs still count as done...
        self.assertEqual(res.canaries_passed, 0)
        self.assertEqual(res.canaries_failed, {"miner-gw": 2})  # ...but the mock never says Paris

    def test_answers_are_logged_only_when_switched_on(self) -> None:
        self.fund()
        self.gen.run_round()
        self.seal()
        for on, expected in ((False, 0), (True, 2)):
            self.gen.cfg.log_answers = on
            with self.assertLogs("jobgen", level="INFO") as logs:
                self.gen.run_round()
            self.seal()
            self.assertEqual(len([r for r in logs.output if "answer: miner-gw" in r]), expected)

    def test_models_over_the_cap_are_skipped(self) -> None:
        self.fund()
        self.gen.cfg.max_coins = 1e-8  # one atom: every live model costs more
        with self.assertLogs("jobgen", "INFO") as logs:
            res = self.gen.run_round()
        self.assertEqual((res.sent, res.failed), (0, 0))
        self.assertTrue(any("skipping pouw-mock" in line for line in logs.output))

    def test_no_miners_sends_nothing(self) -> None:
        gateway_app.market.offers.clear()
        gateway_app.market.pinned.clear()
        res = self.gen.run_round()
        self.assertEqual(res.sent, 0)


if __name__ == "__main__":
    unittest.main()
