"""Move the frontier miners' earnings into the job generator's funding account.

Run by deploy/home/refill-jobgen.sh (the miner image has this package). Two
rules, or the testnet stalls:

* Above REFILL_MIN_COINS (default 500), move everything over the reserve.
* At or under that, still move everything over the reserve when no generator
  account can pay for a job. With no jobs the miner wallet never grows, so a
  cutoff it sits under is never crossed. The move confirms only in the next
  block, so this wallet then pays one short job to a miner that pays out
  somewhere else. That job is the block. Paying a miner that pays out here
  is refused by the chain.

Then the testnet faucet (FAUCET_ADDRESS, faucet/): on a run where the
generator can pay, the faucet is first topped up to FAUCET_TARGET_COINS
(default 500) from the surplus over the reserve, and the generator gets what
is left. A generator that can't pay always comes first: without its jobs the
miner wallet never grows, for the faucet either.

`python -m wallet.refill` does the send. The functions below are the decision,
so tests can check it without a chain.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

from haruhi_wallet.keys import Keypair
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer
from wallet.fees import transfer_fee

ATOMS_PER_COIN = 100_000_000
FUNDING_LABEL = "jobgen"
# Long enough to be real work, short enough to leave the reserve able to pay it.
CONFIRM_TOKENS = 16


def one_job_atoms(price_per_1k: int, max_tokens: int) -> int:
    """What gateway.jobgen.round_cost_atoms budgets for a single job of this price."""
    total = int(price_per_1k) * max_tokens // 1000 + 1
    return max(total * 3 // 2, ATOMS_PER_COIN // 10)


def cheapest_job_atoms(models: list[dict[str, Any]], max_tokens: int, *,
                       only: str = "", max_atoms: int | None = None) -> int | None:
    """The least the generator would budget for one job it is willing to send.

    None when no live, priced model qualifies (the gateway was unreadable, or
    every live model costs more than the cap). Callers then keep the normal
    cutoff instead of sweeping the miner wallet."""
    costs: list[int] = []
    for model in models:
        pouw = model.get("pouw") or {}
        mid = model.get("id")
        # Same models jobgen will actually send: live, with a node, not pouw-auto.
        if mid == "pouw-auto" or not pouw.get("available") or int(pouw.get("nodes") or 0) <= 0:
            continue
        if only and mid != only:
            continue
        price = pouw.get("min_price_atoms_per_1k_tokens")
        if price is None:
            continue
        raw = int(price) * max_tokens // 1000
        if max_atoms is not None and raw > max_atoms:
            continue
        costs.append(one_job_atoms(int(price), max_tokens))
    return min(costs) if costs else None


def generator_can_pay(balances: dict[str, int], need: int | None) -> bool:
    """True when some generator account can already cover `need` atoms.

    Unknown `need` counts as able to pay, so a gateway this script cannot
    read does not empty the miner wallet down to the reserve."""
    if need is None:
        return True
    return any(atoms >= need for atoms in balances.values())


def is_generator_account(label: str) -> bool:
    if label == FUNDING_LABEL:
        return True
    rest = label.removeprefix(f"{FUNDING_LABEL}-")
    return rest != label and rest.isdigit()


def confirming_payee(offers: list[dict[str, Any]], models: list[dict[str, Any]],
                     own_address: str, *, affordable: int) -> tuple[str, str, int] | None:
    """The cheapest short job this wallet can pay to someone else.

    Returns (model id, that miner's payout address, atoms to budget). None
    when every live miner pays out here, or the cheapest such job costs more
    than `affordable`. A transfer into an empty generator confirms only in
    the block this job makes."""
    prices: dict[str, int] = {}
    for model in models:
        pouw = model.get("pouw") or {}
        mid = model.get("id")
        if not isinstance(mid, str) or mid == "pouw-auto" or not pouw.get("available"):
            continue
        price = pouw.get("min_price_atoms_per_1k_tokens")
        if price is None:
            continue
        prices[mid] = int(price)
    best: tuple[int, str, str] | None = None
    for offer in offers:
        payout = offer.get("payout_address") or ""
        if not payout or payout == own_address:
            continue
        for served in offer.get("models") or []:
            mid = served.get("model_id") if isinstance(served, dict) else None
            if mid not in prices:
                continue
            budget = one_job_atoms(prices[mid], CONFIRM_TOKENS)
            if budget > affordable:
                continue
            if best is None or budget < best[0]:
                best = (budget, mid, payout)
    if best is None:
        return None
    return best[1], best[2], best[0]


def atoms_to_move(miner_atoms: int, *, low_atoms: int, keep_atoms: int,
                  can_pay: bool) -> int:
    """Atoms to send to the funding account. Never spends the reserve.

    Above `low_atoms`, move the surplus over `keep_atoms`. At or under it,
    do that only when the generator cannot pay for a job."""
    if miner_atoms <= keep_atoms:
        return 0
    if miner_atoms <= low_atoms and can_pay:
        return 0
    return miner_atoms - keep_atoms


# Smaller top-ups wait for the next run: each transfer costs a fee and a nonce.
FAUCET_MIN_TOPUP_ATOMS = ATOMS_PER_COIN


def faucet_topup_atoms(miner_atoms: int, faucet_atoms: int, *, keep_atoms: int, target_atoms: int,
                       can_pay: bool, waiting: bool = False) -> int:
    """Atoms to send the faucet before the generator's share. Never spends the
    reserve, never fills the faucet past its target, and nothing while the
    generator can't pay for a job (it would stall the chain's own jobs).
    `waiting`: this wallet has a transfer not yet in a block. It may be the
    last top-up, which the faucet's balance doesn't show yet, so wait."""
    if not can_pay or waiting or target_atoms <= 0:
        return 0
    amount = min(miner_atoms - keep_atoms, target_atoms - faucet_atoms)
    return amount if amount >= FAUCET_MIN_TOPUP_ATOMS else 0


def _coins(atoms: int) -> float:
    return atoms / ATOMS_PER_COIN


# A named client: the public gateway's edge refuses Python's default user agent.
_UA = {"User-Agent": "haruhi-wallet"}


def _get(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=20) as resp:
        return json.load(resp)


def _post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **_UA})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        raise SystemExit(exc.read().decode()[:500]) from exc


def _account(chain: str, address: str) -> tuple[int, int]:
    """(spendable atoms, atoms already promised to a pending transfer or job)."""
    bal = _get(f"{chain}/wallet/balance/{address}")
    nonce = _get(f"{chain}/wallet/nonce/{address}")
    pending = int(nonce.get("pending_spend_atoms") or 0)
    return int(bal["atoms"]) - pending, pending


def main() -> None:
    chain = os.environ.get("CHAIN_URL", "http://chain:8332").rstrip("/")
    gateway = os.environ.get("GATEWAY_URL", "http://gateway:8080").rstrip("/")
    low = float(os.environ.get("REFILL_MIN_COINS", "500"))
    keep = float(os.environ.get("REFILL_RESERVE_COINS", "100"))
    max_tokens = int(os.environ.get("JOBGEN_MAX_TOKENS") or "96")
    only = os.environ.get("JOBGEN_MODEL") or ""
    cap = float(os.environ.get("JOBGEN_MAX_COINS") or "100")
    try:
        jobgen = WalletStore("/jobgen/wallet.json")
        jobgen.get(label=FUNDING_LABEL)
    except (FileNotFoundError, KeyError):
        print("refill-jobgen: the job generator has no wallet yet; start it once (profile jobgen)")
        return
    miner = WalletStore("/data/wallet.json").get(label="miner")
    spendable, pending = _account(chain, miner.address)
    balances = {
        acct.label: _account(chain, acct.address)[0]
        for acct in jobgen.accounts if is_generator_account(acct.label)
    }
    models: list[dict[str, Any]] = []
    try:
        models = _get(f"{gateway}/v1/models").get("data") or []
        need = cheapest_job_atoms(models, max_tokens, only=only,
                                  max_atoms=int(round(cap * ATOMS_PER_COIN)))
    except (OSError, urllib.error.URLError, json.JSONDecodeError, KeyError):
        need = None
    can_pay = generator_can_pay(balances, need)
    keep_atoms = int(round(keep * ATOMS_PER_COIN))
    nonce = int(_get(f"{chain}/wallet/nonce/{miner.address}")["next_nonce"])
    kp = Keypair(miner.private_key_hex, miner.public_key_hex)
    fee = transfer_fee(_get(f"{chain}/work/pending"))
    faucet = os.environ.get("FAUCET_ADDRESS", "").strip()
    if faucet and faucet != miner.address:
        target = int(round(float(os.environ.get("FAUCET_TARGET_COINS") or "500") * ATOMS_PER_COIN))
        have, _ = _account(chain, faucet)
        top = faucet_topup_atoms(spendable - fee, have, keep_atoms=keep_atoms, target_atoms=target,
                                 can_pay=can_pay, waiting=pending > 0)
        if top > 0:
            tx = build_signed_transfer(keypair=kp, from_address=miner.address, to_address=faucet,
                                       atoms=top, fee_atoms=fee, nonce=nonce, memo="faucet top-up")
            _post(f"{chain}/tx/send", tx.model_dump())
            print(f"refill-jobgen: topped up the faucet with {_coins(top):.2f} HRH "
                  f"(it held {_coins(have):.2f}, target {_coins(target):.0f})")
            spendable -= top + fee
            nonce += 1
    amount = atoms_to_move(spendable, low_atoms=int(round(low * ATOMS_PER_COIN)),
                           keep_atoms=keep_atoms, can_pay=can_pay)
    coins = _coins(spendable)
    sent = False
    if amount > 0 and amount + fee > spendable:
        amount = max(0, spendable - fee)
    if amount > 0:
        tx = build_signed_transfer(
            keypair=kp, from_address=miner.address,
            to_address=jobgen.get(label=FUNDING_LABEL).address,
            atoms=amount, fee_atoms=fee, nonce=nonce)
        _post(f"{chain}/tx/send", tx.model_dump())
        sent = True
        moved = _coins(amount)
        if can_pay:
            print(f"refill-jobgen: moved {moved:.2f} HRH to the job generator")
        else:
            print(f"refill-jobgen: generator cannot pay for a job; moved {moved:.2f} HRH to the job generator")
    # A transfer into an empty generator sits in the mempool until some account
    # that already holds coins pays for a job. This wallet is that account.
    # The transfer goes out first, so the job's block confirms it. A later run
    # still pays the job if an earlier transfer is waiting.
    if not can_pay and (sent or pending > 0):
        _confirm_transfer(chain, gateway, miner, models)
        return
    if not sent:
        if spendable <= keep_atoms:
            print(f"refill-jobgen: miner wallet {coins:.2f} HRH, at or under the {keep:g} reserve; nothing to move")
        else:
            print(f"refill-jobgen: miner wallet {coins:.2f} HRH, at or under {low:g}; nothing to move")


def _confirm_transfer(chain: str, gateway: str, miner: Any, models: list[dict[str, Any]]) -> None:
    """Pay one short job so the refill transfer has a block to confirm in."""
    try:
        offers = _get(f"{gateway}/v1/capacity").get("offers") or []
    except (OSError, urllib.error.URLError, json.JSONDecodeError, KeyError) as exc:
        print(f"refill-jobgen: the transfer waits for a job; miners could not be listed ({exc})")
        return
    left, _pending = _account(chain, miner.address)
    choice = confirming_payee(offers, models, miner.address, affordable=left)
    if choice is None:
        if confirming_payee(offers, models, miner.address, affordable=10**18) is None:
            print("refill-jobgen: the transfer waits for a job; every live miner pays out to this wallet")
        else:
            print("refill-jobgen: the transfer waits for a job; the miner wallet has too little left to pay one")
        return
    model_id, payout, budget = choice
    from wallet.selfpay import GatewayError, SelfPayRefused, pay_and_run

    import httpx

    client = httpx.Client(timeout=90.0)
    try:
        pay_and_run(
            gateway, keypair=Keypair(miner.private_key_hex, miner.public_key_hex),
            address=miner.address, messages=[{"role": "user", "content": "Reply with the single word ok."}],
            max_atoms=budget, model=model_id, max_tokens=CONFIRM_TOKENS, temperature=0.0,
            client=client, chain_url=chain, miner_address=payout,
            accept_terms=os.environ.get("JOBGEN_ACCEPT_TERMS", "").strip(),  # the gateway's TERMS_VERSION
        )
    except (GatewayError, SelfPayRefused, httpx.HTTPError, OSError) as exc:
        print(f"refill-jobgen: the transfer waits for a job; paying one failed ({exc})")
        return
    finally:
        client.close()
    print("refill-jobgen: paid one job from the miner wallet so the transfer can confirm")


if __name__ == "__main__":
    try:
        main()
    except BrokenPipeError:
        sys.exit(0)
