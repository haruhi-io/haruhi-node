"""What a transfer has to pay, asked of the chain (chain/space.py)."""

from __future__ import annotations

from typing import Any

OLD_FEE_ATOMS = 1000  # the least fee of a chain that doesn't state one


def transfer_fee(pending: dict[str, Any]) -> int:
    """From a node's /work/pending: a fee that is enough for any transfer,
    deposit or swap transaction. Not for a job's payment, which burns for its job."""
    return int(pending.get("transfer_fee_atoms") or pending.get("min_tx_fee_atoms") or OLD_FEE_ATOMS)


def fetch_transfer_fee(client: Any, chain: str) -> int:
    """The same through an httpx client. The old fee if the node can't say: the
    chain refuses a transfer that pays too little, so nothing is lost."""
    try:
        r = client.get(f"{chain}/work/pending")
        r.raise_for_status()
        return transfer_fee(r.json())
    except Exception:  # noqa: BLE001
        return OLD_FEE_ATOMS
