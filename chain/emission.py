"""Decaying emission with permanent tail (see docs/tokenomics.md).

The block reward is a consensus rule: `_link_ok` rejects any block whose
coinbase is not this value to the atom. So every node, on every platform and in
every language, has to arrive at the same integer.

It used to be `R0_COINS * 0.5 ** ((height - 1) / HALF_LIFE_BLOCKS)` in floating
point. Multiplication and division are correctly rounded under IEEE-754, but
`pow` is not, and glibc, musl, MSVC and Apple's libm all differ in the last
places. At height 1,163,182 the scaled value is 107541913.49999991, which sits
8.9e-8 below a .5 rounding boundary -- five ulps. Two nodes built against
different libms could mint coinbases one atom apart there and fork for good
(docs/reviews/2026-12-28-codebase.md, finding B).

So the schedule is computed in integers only:

* each whole halving is an exact shift;
* the part of the way through a halving is `2 ** (-blocks / HALF_LIFE_BLOCKS)`,
  held as a 64-bit fixed-point fraction and built from `_DECAY_BY_BIT`, one
  constant per bit of `blocks`.

The constants are read, never squared at run time. Squaring doubles a relative
error each time, and 18 squarings of a 64-bit fraction overshoot that 8.9e-8
margin and give the wrong atom at seven heights; reading each factor instead
keeps the error additive, about 2e-10 atoms, which is some 470 times inside the
margin. Every multiplication fits in 128 bits, so a C++ node does this in
`unsigned __int128` with no bignum (`chain/src/pouw_consensus.cpp`).

This gives the same atom as the old floating-point schedule at every height of
the decay, checked exhaustively in `tests/test_emission.py`, so no block
already sealed changes value and no reset is needed. What changes is that the
answer no longer depends on whose libm computed it.
"""

from __future__ import annotations

ATOMS_PER_COIN = 100_000_000
HALF_LIFE_BLOCKS = 210_000
R0_ATOMS = 50 * ATOMS_PER_COIN  # the first block's reward
TAIL_ATOMS = ATOMS_PER_COIN // 2  # the reward never falls below this
# Kept as coins for the docs and the supply simulator; the chain works in atoms.
R0_COINS = R0_ATOMS / ATOMS_PER_COIN
TAIL_COINS = TAIL_ATOMS / ATOMS_PER_COIN

_FP = 64  # fractional bits in the fixed-point decay
_FP_ONE = 1 << _FP
_FP_HALF = 1 << (_FP - 1)
# Once this many whole halvings have passed, even an undecayed R0_ATOMS is
# already under the tail, so the tail is the answer: R0 >> 7 is 39,062,500.
_TAIL_FROM_HALVING = 7
# 2 ** (-(2 ** bit) / HALF_LIFE_BLOCKS) * 2 ** _FP, rounded to nearest, for
# bit 0 .. 17 (HALF_LIFE_BLOCKS - 1 needs 18 bits). test_emission.py works
# these out again to 150 decimal digits, so a typo here cannot pass quietly.
_DECAY_BY_BIT = (
    18446683186626011921,
    18446622299743441944,
    18446500526581208487,
    18446256982668348996,
    18445769904488911112,
    18444795786713971087,
    18442847705490325268,
    18438952160271908122,
    18431163538142192853,
    18415596162246134116,
    18384500845017485430,
    18322467638186325007,
    18199028457864593307,
    17954639338342685418,
    17475662506176668191,
    16555701039135995334,
    14858515725161803293,
    11968263270347616354,
)


def _decay_fp(blocks: int) -> int:
    """`2 ** (-blocks / HALF_LIFE_BLOCKS)` as a fraction of `_FP_ONE`.

    One factor per set bit, each read from the table rather than squared, so
    the errors add instead of doubling. Every product fits in 128 bits.
    """
    decay, bit = _FP_ONE, 0
    while blocks:
        if blocks & 1:
            decay = (decay * _DECAY_BY_BIT[bit] + _FP_HALF) >> _FP
        blocks >>= 1
        bit += 1
    return decay


def reward_atoms(height: int) -> int:
    """What a block at `height` may mint, in atoms. A consensus rule.

    Rounds to the nearest atom, ties away from zero -- no tie can occur, since
    the decayed value is irrational except where the whole halvings divide
    exactly, and by then the tail has taken over.
    """
    if height < 1:
        return 0
    halvings, blocks = divmod(height - 1, HALF_LIFE_BLOCKS)
    if halvings >= _TAIL_FROM_HALVING:
        return TAIL_ATOMS
    shift = _FP + halvings
    decayed = (R0_ATOMS * _decay_fp(blocks) + (1 << (shift - 1))) >> shift
    return max(decayed, TAIL_ATOMS)


def reward_coins(height: int) -> float:
    """The same reward in coins, for the docs and the supply simulator.

    Not for consensus: a block states its coinbase in atoms.
    """
    return reward_atoms(height) / ATOMS_PER_COIN


def tail_start_height(limit: int = 2_000_000) -> int:
    """The first height paying the tail and nothing more."""
    lo, hi = 1, limit
    while lo < hi:  # the reward only falls, so binary search finds the step
        mid = (lo + hi) // 2
        if reward_atoms(mid) <= TAIL_ATOMS:
            hi = mid
        else:
            lo = mid + 1
    return lo


def cumulative_supply_atoms(max_height: int) -> int:
    return sum(reward_atoms(h) for h in range(1, max_height + 1))


def cumulative_supply_coins(max_height: int) -> float:
    return cumulative_supply_atoms(max_height) / ATOMS_PER_COIN


def soft_cap_estimate(heights: int = 2_000_000) -> dict[str, float]:
    """Rough supply stats for docs / explorers."""
    return {
        "heights": float(heights),
        "total_coins": cumulative_supply_coins(heights),
        "tail_start_height": float(tail_start_height(heights)),
        "tail_coins_per_block": TAIL_COINS,
    }


if __name__ == "__main__":
    print(soft_cap_estimate())
