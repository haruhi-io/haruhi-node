"""Job pricing: how a job's price splits into the miner's share and the burn.

The gateway holds no wallet and pays nobody. Each job is paid by whoever
asked for it, from their own wallet (self-pay, `/v1/jobs`): `burn` atoms are
destroyed (`fee_atoms`) and the rest go to the miner's own payout address.
"""

from __future__ import annotations

import math


class PaymentError(RuntimeError):
    """The job cannot be paid (price too low for the burn, wallet empty, ...)."""


def min_charge_for(floor_per_unit: int, work_units: int, burn_ratio: float) -> int:
    """Smallest price that covers the burn floor at `burn_ratio` and leaves the miner >= 1 atom."""
    floor = floor_per_unit * max(1, work_units)
    if burn_ratio <= 0:
        return floor + 1
    return max(floor + 1, math.ceil(floor / burn_ratio))


def split_charge(charge_atoms: int, work_units: int, floor_per_unit: int, burn_ratio: float,
                 extra_burn: int = 0) -> tuple[int, int]:
    """(to_miner, burn). Burn is the larger of the ratio and the chain's floor,
    plus `extra_burn` (a queue-jump priority) burned in full."""
    floor = floor_per_unit * max(1, work_units)
    extra = max(0, int(extra_burn))
    burn = max(int((charge_atoms - extra) * burn_ratio), floor) + extra
    to_miner = charge_atoms - burn
    if to_miner < 1:
        raise PaymentError(
            f"price {charge_atoms} atoms cannot cover the {burn}-atom burn for {work_units} work units"
        )
    return to_miner, burn
