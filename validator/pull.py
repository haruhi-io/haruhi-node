"""A validator on its own, no miner and no model: judge by pulling from gateways.

    VALIDATOR_WALLET=/data/v2.json,/data/v3.json GATEWAY_URL=http://gateway:8080,https://gateway.haruhi.io \\
        python -m validator.pull

Each wallet file holds one validator key (label VALIDATOR_LABEL, default
"validator", or the one after a `#`: `/data/payout.json#miner`); every key
judges in this one process. It connects out to every
gateway in GATEWAY_URL and long-polls for the jobs the chain drew it for
(validator/pull_client.py), so it needs no open port, and it keeps voting
through whichever gateway is up. Spot checks that need a model to recompute
logits are left to validators that run one: this process does no inference.

A key must judge from one place only. Before moving a key here, stop every
other validator that holds it: two copies can sign two different votes for
one job, and that loses the whole deposit (docs/validators.md "Penalties").
Unlike validator.service, this never creates a key: a missing wallet or label
is an error, so a typo can't start judging as a new, unknown address.
"""

from __future__ import annotations

import os
import signal
import threading
from pathlib import Path
from typing import Any


def _split(value: str) -> list[str]:
    return [v.strip() for v in value.split(",") if v.strip()]


def load_keypairs(paths: list[str], label: str) -> list[Any]:
    """One keypair per wallet file. Refuses a missing file or label, and the
    same address twice (that key would judge each job twice)."""
    from haruhi_wallet.store import WalletStore
    from proto.signing import validator_address

    if not paths:
        raise SystemExit("set VALIDATOR_WALLET: one or more wallet files, comma-separated")
    out, seen = [], set()
    for entry in paths:
        path, _, own = entry.partition("#")
        want = own or label
        if not Path(path).is_file():
            raise SystemExit(f"no wallet file at {path}")
        store = WalletStore(path)
        if want not in {a.label for a in store.accounts}:
            raise SystemExit(f"{path} has no key labelled {want!r}")
        kp = store.keypair(want)
        addr = validator_address(kp.public_key_hex)
        if addr in seen:
            raise SystemExit(f"{addr} is in VALIDATOR_WALLET twice")
        seen.add(addr)
        out.append(kp)
    return out


def main() -> None:
    from validator.pull_client import ValidatorClient

    gateways = _split(os.getenv("GATEWAY_URL", ""))
    if not gateways:
        raise SystemExit("set GATEWAY_URL: one or more gateways, comma-separated")
    keypairs = load_keypairs(_split(os.getenv("VALIDATOR_WALLET", "")), os.getenv("VALIDATOR_LABEL", "validator"))
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    chains = _split(os.getenv("CHAIN_URL", ""))  # besides each gateway's own, to look spot checks up
    clients = [ValidatorClient(kp, gateways, chains=chains) for kp in keypairs]
    for c in clients:
        c.start(stop)
    while not stop.wait(600):
        for c in clients:
            note = f", last error: {c.last_error}" if c.last_error else ""
            print(f"[validator] {c.address}: {c.votes_sent} vote(s) sent{note}", flush=True)


if __name__ == "__main__":
    main()
