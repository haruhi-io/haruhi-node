"""Check the chain's own jobs (docs/DRAWN-JOBS.md) and do nothing else: no
gateway, no paid jobs, no mining. For the start checkers of a network, next to
a chain node of their own, because a checker believes what its node shows it.

    CHAIN_URL=http://chain:8332 python -m miner.checker
    python -m miner.checker --prepare-only     fetch the model, make the keys, print the address
    python -m miner.checker --time 5           how long this machine takes per answer

Keys are in DATA_DIR/wallet.json (label "checker") and DATA_DIR/node.json,
encrypted when HARUHI_PASSPHRASE_FILE is set. The address goes in the network's
DRAWN_START_CHECKERS. It holds no coins to begin with and never locks any.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import time
from pathlib import Path

LABEL = "checker"


def time_checks(runner, model_id: str, n: int, log=print) -> float:
    """Seconds per answer, worst of `n`: made here, then checked like someone else's."""
    from miner.drawn import check_pick
    from proto import drawn as rules

    worst = 0.0
    for job in range(n):
        seed, pick_seed, who = "ab" * 32, "cd" * 32, "timing"
        j = rules.job(seed, who, job)
        prompt, sample_seed = j["prompt"], j["sample_seed"]
        trace = runner.run(prompt, sample_seed)
        reveal = rules.make_reveal(0, who, job, trace, ["00" * 32] * job + [trace.root()], pick_seed)
        t = time.time()
        verdict, _ = check_pick(runner, seed, pick_seed, who, job, reveal, model_id)
        took = time.time() - t
        worst = max(worst, took)
        log(f"[checker] answer {job}: {took:.1f} s, {'match' if verdict == rules.MATCH else 'NO MATCH'}")
    return worst


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model-id", default=os.getenv("MODEL_ID", "tinyllama-1.1b-q4"))
    ap.add_argument("--data-dir", default=os.getenv("DATA_DIR", "data/checker"))
    ap.add_argument("--models-dir", default=os.getenv("MODELS_DIR", "models"))
    ap.add_argument("--prepare-only", action="store_true")
    ap.add_argument("--time", type=int, default=0, metavar="N")
    args = ap.parse_args(argv)
    chains = [c.strip() for c in os.getenv("CHAIN_URL", "").split(",") if c.strip()]
    if not chains and not args.prepare_only and not args.time:
        ap.error("set CHAIN_URL to a chain node of your own")

    from haruhi_wallet.store import WalletStore
    from miner.launch import ensure_model
    from shard.transport import NodeIdentity

    data = Path(args.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    model = ensure_model(args.model_id, Path(args.models_dir))
    identity = NodeIdentity.load_or_create(data / "node.json")
    store = WalletStore(data / "wallet.json")
    account = next((a for a in store.accounts if a.label == LABEL), None) or store.create(LABEL)
    print(f"[checker] address {account.address}", flush=True)
    if args.prepare_only:
        return 0

    from miner.drawn import DrawnWork, ModelRunner
    from miner.worker import MinerWorker

    worker = MinerWorker(miner_id=f"c-{identity.node_id[:16]}", model_path=str(model), model_id=args.model_id,
                         require_gguf=True, payout_address=account.address, identity=identity)
    if args.time:
        print(f"[checker] worst {time_checks(ModelRunner(worker), args.model_id, args.time):.1f} s an answer")
        return 0
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    work = DrawnWork(ModelRunner(worker), account.address, identity, chains, data / "drawn",
                     address_key=store.keypair(LABEL), mine=False, log=lambda s: print(s, flush=True))
    work.start(stop)
    print(f"[checker] checking the chain's own jobs through {', '.join(chains)}", flush=True)
    stop.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
