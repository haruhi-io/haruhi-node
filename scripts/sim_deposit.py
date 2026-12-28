"""Does running a cheaper model pay, given how often jobs are checked and what
a caught miner loses? (docs/spot-checks.md "Deposits")

    python scripts/sim_deposit.py

Amounts are in job pays: 1 is what one job earns its miner. Worst case for us:
an honest miner's costs are as high as its pay, so a cheat keeps everything it
saves, and new addresses are free. A burst is a number of cheated jobs sent
before the first of them can be judged; their pay is held that long
(PAY_HOLD_BLOCKS), and the same deposit stands behind all of them.
"""

from __future__ import annotations

from typing import Callable

SLASH = 0.5  # SLASH_PERCENT: of what is locked, for each conviction
FLOOR = 0.05  # SPOT_CHECK_PERCENT
# Share of the honest cost a cheat saves (assumed, not measured).
SAVES = {"a smaller build of the model": 0.2, "a much smaller model": 0.9}

Rate = Callable[[int, float], float]  # (this address's held pay with this job, deposit) -> chance of a check


def flat(held: int, deposit: float) -> float:
    return FLOOR


def by_exposure(held: int, deposit: float) -> float:
    """Checked more the more unjudged pay stands against the deposit."""
    at_risk = SLASH * deposit
    return max(FLOOR, held / (held + at_risk))


def gain(rate: Rate, deposit: float, burst: int, saves: float) -> float:
    """Extra per job from cheating on `burst` jobs at once, against doing them
    honestly. Above 0, cheating pays. A caught job loses its own pay, and each
    conviction takes SLASH of what is still locked."""
    pay_lost, left = 0.0, deposit
    for i in range(1, burst + 1):
        p = rate(i, deposit)
        pay_lost += p
        left *= 1 - SLASH * p
    return saves - (pay_lost + deposit - left) / burst


def best_burst(rate: Rate, deposit: float, saves: float, most: int = 500) -> tuple[float, int]:
    return max((gain(rate, deposit, k, saves), k) for k in range(1, most + 1))


def checked_share(rate: Rate, deposit: float, jobs_held: int) -> float:
    """Share of an honest miner's jobs that get recomputed, with a steady
    `jobs_held` jobs' pay held at any time."""
    return rate(jobs_held, deposit)


def main() -> None:
    for name, saves in SAVES.items():
        print(f"\ncheating with {name} (saves {saves:.0%}): best gain per job, and the burst it takes")
        print(f"{'deposit (job pays)':<22}{'5% checked':>18}{'by exposure':>18}")
        for d in (0, 6, 34, 100, 500):
            cells = [best_burst(r, d, saves) for r in (flat, by_exposure)]
            print(f"{d:<22}" + "".join(f"{f'{g:+.2f} (x{k})':>18}" for g, k in cells))
    print("\nshare of an honest miner's jobs recomputed, by exposure")
    print(f"{'deposit (job pays)':<22}" + "".join(f"{f'{h} held':>10}" for h in (1, 5, 20, 60)))
    for d in (0, 6, 34, 100, 500, 2000):
        print(f"{d:<22}" + "".join(f"{checked_share(by_exposure, d, h):>10.0%}" for h in (1, 5, 20, 60)))


if __name__ == "__main__":
    main()
