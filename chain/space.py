"""What a place in the chain costs, and how much a block may hold
(docs/pouw.md "Block space"). Consensus from BLOCK_SPACE_FROM_HEIGHT, off by default.

Every node stores every block, and a transfer is about 11 KB, nearly all of it
its post-quantum signature. So a fee goes by size, and a block has room for so
many bytes of each of three things. Each has its own room: flooding one can't
squeeze out the others.

    spends       transfers, swap locks, deposits
    settlements  swap claims, releases, refunds (a claim has a deadline)
    jobs         recorded jobs, with the transfers that pay for them

Records that prove themselves and are limited by their own rules (reveals,
disputes, the chain's own jobs) aren't counted."""

from __future__ import annotations

import json
import os
from typing import Any

BLOCK_SPACE_FROM_HEIGHT = int(os.getenv("BLOCK_SPACE_FROM_HEIGHT", str(10**12)))
FEE_ATOMS_PER_KB = int(os.getenv("FEE_ATOMS_PER_KB", "100000"))  # 0.001 HRH per 1,000 bytes
MAX_SPEND_BYTES = int(os.getenv("MAX_SPEND_BYTES", "1000000"))  # a block, about 90 transfers
MAX_SETTLE_BYTES = int(os.getenv("MAX_SETTLE_BYTES", "1000000"))
MAX_JOB_BYTES = int(os.getenv("MAX_JOB_BYTES", "4000000"))  # about 70 jobs
SETTINGS = ("FEE_ATOMS_PER_KB", "MAX_SPEND_BYTES", "MAX_SETTLE_BYTES", "MAX_JOB_BYTES")

# No spend or settlement is larger (tests/test_block_space.py), so a wallet
# that pays for this many bytes never has to know its transaction's size.
USUAL_BYTES = 12_000
SPENDS = ("transfer", "htlc_lock", "bond")
SETTLEMENTS = ("htlc_claim", "htlc_release", "htlc_refund")


def on(height: int) -> bool:
    return height >= BLOCK_SPACE_FROM_HEIGHT


def size(body: Any) -> int:
    return len(json.dumps(body, sort_keys=True, separators=(",", ":")))


def fee_for(n_bytes: int) -> int:
    return -(-n_bytes * FEE_ATOMS_PER_KB // 1000)


def too_large(block: dict[str, Any]) -> str:
    """Which room a block overfills, '' if none."""
    work = (block.get("pouw") or {}).get("work") or []
    pays = {e["payment_txid"] for e in work if e.get("payment_txid")}
    spends = settles = 0
    jobs = sum(size(e) for e in work)
    for t in block.get("tx") or []:
        kind = next((k for k in SPENDS + SETTLEMENTS if k in t), None)
        if kind is None:
            continue
        n = size(t[kind])
        if kind in SETTLEMENTS:
            settles += n
        elif kind == "transfer" and t[kind].get("txid") in pays:
            jobs += n
        else:
            spends += n
    for name, used, room in (("spends", spends, MAX_SPEND_BYTES), ("settlements", settles, MAX_SETTLE_BYTES),
                             ("jobs", jobs, MAX_JOB_BYTES)):
        if used > room:
            return name
    return ""
