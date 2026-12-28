"""The deposit model for spot checks (scripts/sim_deposit.py)."""

import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import sim_deposit as sim  # noqa: E402
from chain import committee  # noqa: E402

DEPOSITS = (0, 1, 6, 34, 100, 500)


class DepositModelTests(unittest.TestCase):
    def test_uses_the_chains_default_settings(self) -> None:
        self.assertEqual(sim.SLASH, committee.SLASH_PERCENT / 100)
        self.assertEqual(sim.FLOOR, committee.SPOT_CHECK_PERCENT / 100)

    def test_a_flat_five_percent_does_not_stop_a_much_smaller_model(self) -> None:
        for deposit in (0, 6, 34, 100):
            self.assertGreater(sim.best_burst(sim.flat, deposit, 0.9)[0], 0.5)

    def test_checking_by_exposure_makes_every_burst_lose(self) -> None:
        for saves in sim.SAVES.values():
            for deposit in DEPOSITS:
                with self.subTest(saves=saves, deposit=deposit):
                    self.assertLess(sim.best_burst(sim.by_exposure, deposit, saves)[0], 0)

    def test_the_formula_matches_random_draws(self) -> None:
        rng = random.Random(1)
        deposit, burst, runs, total = 6.0, 10, 20_000, 0.0
        for _ in range(runs):
            left = deposit
            for i in range(1, burst + 1):
                if rng.random() < sim.by_exposure(i, deposit):
                    total -= 1 + left * sim.SLASH
                    left *= 1 - sim.SLASH
        self.assertAlmostEqual(0.9 + total / runs / burst, sim.gain(sim.by_exposure, deposit, burst, 0.9), delta=0.01)


if __name__ == "__main__":
    unittest.main()
