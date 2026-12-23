"""When the refill timer moves miner earnings to the job generator."""

from __future__ import annotations

import unittest

from wallet.refill import (ATOMS_PER_COIN, atoms_to_move, cheapest_job_atoms,
                           confirming_payee, faucet_topup_atoms, generator_can_pay, is_generator_account)


def atoms(coins: float) -> int:
    return int(round(coins * ATOMS_PER_COIN))


class MoveTests(unittest.TestCase):
    def move(self, coins: float, *, can_pay: bool, low: float = 500, keep: float = 100) -> int:
        return atoms_to_move(atoms(coins), low_atoms=atoms(low), keep_atoms=atoms(keep), can_pay=can_pay)

    def test_above_the_cutoff_moves_the_surplus_either_way(self) -> None:
        self.assertEqual(self.move(600, can_pay=True), atoms(500))
        self.assertEqual(self.move(600, can_pay=False), atoms(500))

    def test_under_the_cutoff_waits_while_the_generator_can_pay(self) -> None:
        self.assertEqual(self.move(497.76, can_pay=True), 0)
        self.assertEqual(self.move(500, can_pay=True), 0)

    def test_under_the_cutoff_moves_when_the_generator_cannot_pay(self) -> None:
        # The stall: 497 sits under 500 forever once jobs stop.
        self.assertEqual(self.move(497.76, can_pay=False), atoms(397.76))
        self.assertEqual(self.move(500, can_pay=False), atoms(400))

    def test_the_reserve_stays_even_when_the_generator_is_empty(self) -> None:
        self.assertEqual(self.move(90, can_pay=False), 0)
        self.assertEqual(self.move(100, can_pay=False), 0)


class CanPayTests(unittest.TestCase):
    def test_any_generator_account_over_the_job_cost_counts(self) -> None:
        self.assertTrue(generator_can_pay({"jobgen": 0, "jobgen-1": 50}, 50))
        self.assertFalse(generator_can_pay({"jobgen": 0, "jobgen-1": 49}, 50))

    def test_unknown_price_does_not_sweep(self) -> None:
        self.assertTrue(generator_can_pay({"jobgen": 0}, None))

    def test_cheapest_job_skips_what_the_generator_will_not_send(self) -> None:
        models = [
            {"id": "pouw-auto", "pouw": {"available": True, "nodes": 1, "min_price_atoms_per_1k_tokens": 1}},
            {"id": "idle", "pouw": {"available": False, "nodes": 0, "min_price_atoms_per_1k_tokens": 1}},
            {"id": "tiny", "pouw": {"available": True, "nodes": 1, "min_price_atoms_per_1k_tokens": 1_000_000}},
            {"id": "huge", "pouw": {"available": True, "nodes": 2, "min_price_atoms_per_1k_tokens": 10**12}},
            {"id": "unserved", "pouw": {"available": True, "nodes": 0, "min_price_atoms_per_1k_tokens": 1}},
        ]
        # huge's raw price for 96 tokens exceeds the 100 HRH cap, so it is not the cheapest.
        cap = atoms(100)
        self.assertEqual(cheapest_job_atoms(models, 96, max_atoms=cap),
                         cheapest_job_atoms([models[2]], 96))
        self.assertIsNone(cheapest_job_atoms(models, 96, only="huge", max_atoms=cap))
        self.assertIsNone(cheapest_job_atoms([], 96))

    def test_confirming_job_pays_someone_else(self) -> None:
        own = "testhrh1own"
        other = "testhrh1other"
        models = [
            {"id": "tiny", "pouw": {"available": True, "min_price_atoms_per_1k_tokens": 1_000_000}},
            {"id": "big", "pouw": {"available": True, "min_price_atoms_per_1k_tokens": 50_000_000}},
        ]
        offers = [
            {"payout_address": own, "models": [{"model_id": "tiny"}]},
            {"payout_address": other, "models": [{"model_id": "tiny"}, {"model_id": "big"}]},
        ]
        model_id, payout, budget = confirming_payee(offers, models, own, affordable=atoms(100))
        self.assertEqual((model_id, payout), ("tiny", other))
        self.assertLessEqual(budget, atoms(100))

    def test_confirming_job_refuses_to_pay_this_wallet(self) -> None:
        own = "testhrh1own"
        models = [{"id": "tiny", "pouw": {"available": True, "min_price_atoms_per_1k_tokens": 1_000_000}}]
        offers = [{"payout_address": own, "models": [{"model_id": "tiny"}]}]
        self.assertIsNone(confirming_payee(offers, models, own, affordable=atoms(100)))

    def test_confirming_job_skips_what_the_reserve_cannot_cover(self) -> None:
        models = [{"id": "huge", "pouw": {"available": True, "min_price_atoms_per_1k_tokens": 10**12}}]
        offers = [{"payout_address": "testhrh1other", "models": [{"model_id": "huge"}]}]
        self.assertIsNone(confirming_payee(offers, models, "testhrh1own", affordable=atoms(100)))
        self.assertIsNotNone(confirming_payee(offers, models, "testhrh1own", affordable=10**18))

    def test_account_labels(self) -> None:
        self.assertTrue(is_generator_account("jobgen"))
        self.assertTrue(is_generator_account("jobgen-12"))
        self.assertFalse(is_generator_account("jobgen-miner"))
        self.assertFalse(is_generator_account("miner"))



class FaucetTopUpTests(unittest.TestCase):
    def top(self, miner: float, faucet: float, *, can_pay: bool = True, target: float = 500) -> int:
        return faucet_topup_atoms(atoms(miner), atoms(faucet), keep_atoms=atoms(100), target_atoms=atoms(target),
                                  can_pay=can_pay)

    def test_fills_up_to_the_target_from_the_surplus(self) -> None:
        self.assertEqual(self.top(300, 0), atoms(200))      # all over the reserve
        self.assertEqual(self.top(900, 300), atoms(200))    # only what the target lacks

    def test_never_spends_the_reserve_or_overfills(self) -> None:
        self.assertEqual(self.top(100, 0), 0)
        self.assertEqual(self.top(80, 0), 0)
        self.assertEqual(self.top(900, 500), 0)
        self.assertEqual(self.top(900, 700), 0)

    def test_waits_while_a_transfer_is_unconfirmed(self) -> None:
        # The last top-up may still be in the mempool: the faucet's balance doesn't show it.
        self.assertEqual(faucet_topup_atoms(atoms(900), atoms(436), keep_atoms=atoms(100), target_atoms=atoms(500),
                                            can_pay=True, waiting=True), 0)

    def test_the_generator_comes_first_when_it_cannot_pay(self) -> None:
        self.assertEqual(self.top(900, 0, can_pay=False), 0)

    def test_no_dust_and_no_target(self) -> None:
        self.assertEqual(self.top(100.5, 0), 0)            # under one coin waits for the next run
        self.assertEqual(self.top(900, 0, target=0), 0)


if __name__ == "__main__":
    unittest.main()
