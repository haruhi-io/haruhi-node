"""Tokenomics: decay + permanent tail (never zero), worked out in integers.

The reward is a consensus rule to the atom, so these check not just that the
curve is right but that it cannot drift between platforms or languages
(docs/reviews/2026-12-28-codebase.md, finding B).
"""

from __future__ import annotations

import unittest
from decimal import Decimal, localcontext

from chain.emission import (
    ATOMS_PER_COIN,
    HALF_LIFE_BLOCKS,
    R0_ATOMS,
    TAIL_ATOMS,
    TAIL_COINS,
    _DECAY_BY_BIT,
    _FP,
    _TAIL_FROM_HALVING,
    reward_atoms,
    reward_coins,
    tail_start_height,
)

# The old floating-point schedule, kept here as the thing to match: every block
# already sealed was paid by it, so the integer form has to agree with it.
def _float_schedule(height: int) -> int:
    if height < 1:
        return 0
    decay = 50.0 * (0.5 ** ((height - 1) / HALF_LIFE_BLOCKS))
    return int(round(max(decay, 0.5) * ATOMS_PER_COIN))


class EmissionTests(unittest.TestCase):
    def test_never_zero(self) -> None:
        for h in (1, 100, 210_000, 1_000_000, 10_000_000):
            self.assertGreaterEqual(reward_coins(h), TAIL_COINS)

    def test_decays_then_floors(self) -> None:
        self.assertAlmostEqual(reward_coins(1), 50.0)
        mid = reward_coins(210_000)
        self.assertLess(mid, 50.0)
        self.assertGreater(mid, TAIL_COINS)
        late = reward_coins(5_000_000)
        self.assertEqual(late, TAIL_COINS)

    def test_atoms_positive(self) -> None:
        self.assertGreater(reward_atoms(1), 0)
        self.assertEqual(reward_atoms(5_000_000), int(round(TAIL_COINS * 100_000_000)))


class IntegerScheduleTests(unittest.TestCase):
    def test_the_decay_constants_are_the_values_they_claim_to_be(self) -> None:
        """Each is 2**(-(2**bit)/HALF_LIFE_BLOCKS) scaled by 2**_FP.

        Worked out again to 150 decimal digits, so a mistyped digit in the
        table cannot pass quietly -- and a wrong digit there is a fork.
        """
        # localcontext, not getcontext().prec: the decimal context is global to
        # the thread, and raising it here would leave every later test in the
        # process running at 150 digits. proto/chat.py and miner/ask.py use
        # Decimal too.
        with localcontext() as ctx:
            ctx.prec = 150
            for bit, got in enumerate(_DECAY_BY_BIT):
                exact = Decimal(2) ** (Decimal(-(2**bit)) / HALF_LIFE_BLOCKS) * (Decimal(2) ** _FP)
                want = int(exact.to_integral_value(rounding="ROUND_HALF_EVEN"))
                self.assertEqual(got, want, f"_DECAY_BY_BIT[{bit}]")

    def test_the_table_covers_every_bit_of_a_halving(self) -> None:
        self.assertEqual(len(_DECAY_BY_BIT), (HALF_LIFE_BLOCKS - 1).bit_length())

    def test_the_tail_shortcut_is_where_it_says(self) -> None:
        """Past _TAIL_FROM_HALVING halvings even an undecayed R0 is under the tail."""
        self.assertLessEqual(R0_ATOMS >> _TAIL_FROM_HALVING, TAIL_ATOMS)
        self.assertGreater(R0_ATOMS >> (_TAIL_FROM_HALVING - 1), TAIL_ATOMS)

    def test_whole_halvings_are_exact(self) -> None:
        """One block past a halving the reward is R0 shifted, to the atom."""
        for halvings in range(1, _TAIL_FROM_HALVING):
            height = halvings * HALF_LIFE_BLOCKS + 1
            self.assertEqual(reward_atoms(height), R0_ATOMS >> halvings)

    def test_the_tightest_height_in_the_whole_schedule(self) -> None:
        """Height 1,163,182 is where a float implementation goes wrong.

        The true reward there is 107541913.4999999110..., worked out to 120
        digits: 8.9e-8 of an atom below a .5 boundary, five ulps for a double.
        It must round down, on every platform.
        """
        self.assertEqual(reward_atoms(1_163_182), 107_541_913)

    def test_it_matches_the_old_float_schedule_where_it_is_tightest(self) -> None:
        """The heights nearest a rounding boundary, nearest first.

        If the integer form were going to part company with the schedule the
        chain was paid by, it would happen here and nowhere else.
        """
        for height in (1_163_182, 789_678, 1_020_809, 327_811, 141_792, 273_121, 4_676):
            self.assertEqual(reward_atoms(height), _float_schedule(height), f"height {height}")

    def test_it_matches_the_old_float_schedule_across_the_range(self) -> None:
        """A stride over the decay and past the tail.

        The full sweep of all 1,400,000 heights also passes -- it is left out
        of the suite only because it takes about six seconds.
        """
        for height in range(0, 1_400_000, 997):
            self.assertEqual(reward_atoms(height), _float_schedule(height), f"height {height}")

    def test_the_reward_only_ever_falls(self) -> None:
        previous = reward_atoms(1)
        for height in range(2, 400_000, 331):
            current = reward_atoms(height)
            self.assertLessEqual(current, previous, f"height {height}")
            previous = current

    def test_the_tail_starts_once_and_stays(self) -> None:
        start = tail_start_height()
        self.assertEqual(start, 1_395_211)
        self.assertGreater(reward_atoms(start - 1), TAIL_ATOMS)
        for height in (start, start + 1, 2_000_000, 10_000_000, 10**9):
            self.assertEqual(reward_atoms(height), TAIL_ATOMS)

    def test_before_the_first_block_there_is_nothing(self) -> None:
        for height in (0, -1, -210_000):
            self.assertEqual(reward_atoms(height), 0)

    def test_the_consensus_answer_is_an_integer(self) -> None:
        """Not a float that happens to look whole: a block states atoms."""
        for height in (1, 2, 210_000, 1_163_182, 5_000_000):
            self.assertIsInstance(reward_atoms(height), int)


if __name__ == "__main__":
    unittest.main()
