"""Job pricing: how a job's price splits into the miner's share and the burn.

The gateway holds no wallet and pays nobody. Each job is paid by whoever
asked for it, from their own wallet (self-pay, `/v1/jobs`): `burn` atoms are
destroyed (`fee_atoms`) and the rest go to the miner's own payout address.
"""

from __future__ import annotations

import math
import os

# Quotes burn this much over the chain's floor (basis points). A job's
# payment is signed when it is quoted, and a block sealed while it runs can
# raise the floor: without a margin the chain then refuses the finished work.
FLOOR_MARGIN_BPS = int(os.getenv("FLOOR_MARGIN_BPS", "300"))
# The least a job pays its miner on top of the burn, in basis points of the
# burn (1000 = 10%). The burn is the floor: about what the work mints, so the
# payer gives back the coins their job creates. The miner earns that mint
# from the block reward plus this tip. A miner that asks more keeps the rest.
MINER_TIP_BPS = int(os.getenv("MINER_TIP_BPS", "1000"))
# 0: never raise the tip to what the chain's own jobs pay.
MATCH_DRAWN_PAY = os.getenv("MATCH_DRAWN_PAY", "1").strip().lower() not in ("0", "false", "no", "off")


class PaymentError(RuntimeError):
    """The job cannot be paid (price too low for the burn, wallet empty, ...)."""


def quoted_floor(floor_per_unit: int, margin_bps: int | None = None) -> int:
    """The floor per unit a quote burns at: the chain's, plus FLOOR_MARGIN_BPS, rounded up."""
    bps = FLOOR_MARGIN_BPS if margin_bps is None else margin_bps
    return -(-int(floor_per_unit) * (10_000 + max(0, bps)) // 10_000)


def min_charge_for(floor_per_unit: int, work_units: int, tip_bps: int | None = None, match_per_unit: int = 0) -> int:
    """Smallest price: the burn floor for the work, plus the miner's tip
    (`tip_bps` of the burn, default MINER_TIP_BPS; at least 1 atom).
    `match_per_unit`: the tip per unit at which answering earns a miner as
    much as the chain's own jobs (docs/DRAWN-JOBS.md); the larger counts."""
    units = max(1, work_units)
    floor = floor_per_unit * units
    bps = MINER_TIP_BPS if tip_bps is None else tip_bps
    return floor + max(1, math.ceil(floor * max(0, bps) / 10_000), int(match_per_unit) * units)


def split_charge(charge_atoms: int, work_units: int, floor_per_unit: int,
                 extra_burn: int = 0) -> tuple[int, int]:
    """(to_miner, burn). The burn is the chain's floor for the work, plus
    `extra_burn` (a queue-jump priority) burned in full; the miner gets the
    rest, so whatever a miner asks above the least price goes to it."""
    floor = floor_per_unit * max(1, work_units)
    extra = max(0, int(extra_burn))
    burn = floor + extra
    to_miner = charge_atoms - burn
    if to_miner < 1:
        raise PaymentError(
            f"price {charge_atoms} atoms cannot cover the {burn}-atom burn for {work_units} work units"
        )
    return to_miner, burn
