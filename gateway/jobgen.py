"""Testnet job generator.

Blocks only happen when there are requests, so on a quiet testnet an outside
miner sits idle and earns nothing. This service sends a steady trickle of
short prompts through the gateway, each to a chosen miner.

Its coins are a stash, not an income. The frontier's own miners hand what
they earn back (deploy/home/refill-jobgen.sh), so an own job costs the
generator its burn minus the reward its block mints. A payment burns for the
most tokens the job may use (it is signed before the job runs), and the
block mints reward * min(work, median) / median (chain/node.py
`block_reward_atoms`). So an own job breaks even only when its block stays
at or under the median work and the answer uses the tokens it paid for. An
outside miner keeps what it earns, so every outside job spends the stash for
good. Each round therefore:

* keeps the round's most possible work at or under the chain's median
  (times JOBGEN_WORK_HEADROOM), shortening or leaving out jobs that don't fit;
* asks each model for about as many tokens as its answers have been using
  (learned from the replies, between JOBGEN_MIN_TOKENS and JOBGEN_MAX_TOKENS);
* sends a job to own miners (JOBGEN_OWN_ADDRESSES) in turn, as many as fit:
  the chain never stalls while one is live;
* sends outside miners only what a budget allows: the balance above
  JOBGEN_RESERVE_COINS, spread over JOBGEN_RUNWAY_HOURS. The budget shrinks
  with the stash but never reaches zero. Outside miners are served in turn
  (longest waiting first), and a job that doesn't fit waits for the next
  round: it is never moved to a cheaper model, which would hand the work to
  whoever runs the cheapest one. A job is budgeted with a margin; what it
  didn't cost goes back to the budget once it has run.

It pays for its jobs like anyone else: from its own wallet, one self-pay job
at a time per address (`/v1/jobs`). The gateway holds no coins and pays
nobody. On a new chain, before FEE_REQUIRED_FROM_HEIGHT, jobs are free (the
chain takes unpaid work while nobody holds coins), so it needs no funds then.
The chain runs one job per paying address at a time, so the wallet
has a funding account, `jobgen`, plus one paying account per job in a round
(`jobgen-1`, `jobgen-2`, ...). Fund `jobgen` (deploy/home/refill-jobgen.sh
moves the frontier miners' earnings there); the generator tops up the paying
accounts from it. A top-up confirms only in the next block. A sealer that
seals blocks without jobs (SEAL_EMPTY_BLOCKS, docs/BLOCKS-WITHOUT-JOBS.md)
confirms it within a minute anyway; one that doesn't needs a paid job for
that, so when no paying account can afford one the funding account pays that
job itself.

Testnet only: it refuses to start unless NETWORK=testnet.

    python -m gateway.jobgen

Env:
    NETWORK              must be "testnet"
    GATEWAY_URL          default http://gateway:8080
    CHAIN_URL            default http://chain:8332
    JOBGEN_WALLET        the generator's wallet file, default /data/wallet.json (made if missing)
    JOBGEN_INTERVAL_S    seconds per round, default 60 (the chain's block interval)
    JOBGEN_JOBS_PER_MINER  jobs per own miner per round, default 1
    JOBGEN_OWN_ADDRESSES payout addresses of the frontier's own miners, comma-separated
                         (their earnings come back through the refill). Default: none,
                         so every miner is outside and on the budget
    JOBGEN_RUNWAY_HOURS  spread the outside budget over this long, default 336 (14 days)
    JOBGEN_RESERVE_COINS kept back from the outside budget for own jobs and the job
                         that confirms a top-up, default 100
    JOBGEN_WORK_HEADROOM a round's most possible work, as a multiple of the median, default 1.0
    JOBGEN_MIN_TOKENS    shortest job worth sending, default 24
    JOBGEN_STATE         budget, turns and learned answer lengths kept across restarts,
                         default jobgen-state.json next to the wallet
    JOBGEN_MAX_JOBS      cap on jobs per round, default 20
    JOBGEN_MAX_TOKENS    output tokens per job, default 96
    JOBGEN_MODEL         send only this model; default: every live model, by node count
    JOBGEN_MAX_COINS     the most one job may cost, default 100
    JOBGEN_TIMEOUT_S     give up on one job after this long, default 120. A miner
                         that dies mid-job leaves the gateway waiting much longer
                         (PULL_RESULT_TIMEOUT_S); this keeps the rounds going.
    JOBGEN_ACCEPT_TERMS  the gateway's TERMS_VERSION, sent as `accept_terms`; needed
                         once the gateway requires terms (default empty: none sent)
"""

from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable

import httpx

from gateway.chain_client import ChainClient, ChainSubmitError
from wallet.selfpay import GatewayError, SelfPayRefused, pay_and_run
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer

ATOMS_PER_COIN = 100_000_000
FUNDING_LABEL = "jobgen"
# A paying account is topped up to this many rounds' worth of its jobs, so
# a top-up (which confirms a block later) isn't needed every round.
TOPUP_ROUNDS = 10

log = logging.getLogger("jobgen")

SUBJECTS = [
    "a lighthouse keeper", "a lost umbrella", "the first snow of winter", "a tiny robot",
    "a night train", "an old library", "a cat who hates Mondays", "a desert oasis",
    "a city on the moon", "a forgotten song", "a paper boat", "a thunderstorm",
    "a quiet bakery at dawn", "a migrating bird", "a broken clock", "a summer festival",
    "a deep-sea diver", "a mountain village", "a chess game in the park", "a garden in spring",
]

# Every question here takes more tokens to answer than a job asks for. The burn is
# paid on the tokens asked for and the reward follows the tokens used, so an
# answer that ends early is a loss (haikus, slogans, one-word answers).
TEMPLATES = [
    "Write a five-sentence story about {s}.",
    "Describe {s} in one long paragraph.",
    "Write a poem of three verses about {s}.",
    "Give five creative names for a cafe inspired by {s}, with a sentence on each.",
    "Explain to a child, in five sentences, what makes {s} interesting.",
    "Write a letter to a friend about {s}.",
    "Plan a short film about {s}: the setting, the main character and the ending.",
]

FIXED = [
    "What is the capital of France? Name it first, then say in three sentences what it is known for.",
    "What is 12 plus 30? Give the number first, then explain step by step how to add them by hand.",
    "How many legs does a spider have? Give the number first, then explain in three sentences how it uses them.",
    "Name the three primary colors in one short sentence, then describe each of them in a sentence of its own.",
    "Give five tips for staying focused while studying, with a sentence on each.",
    "Explain the water cycle in five sentences.",
    "What does a CPU do? Explain it in five sentences.",
    "Why is the sky blue? Answer in five sentences.",
    "Explain step by step how to repot a houseplant.",
]


def _has(*parts: str) -> Callable[[str], bool]:
    return lambda a: all(re.search(p, a, re.IGNORECASE) for p in parts)


# Canary jobs: prompts with a known right answer and a lenient check, so a
# miner serving a weaker model than it claims, or fluent nonsense, shows up
# as failed canaries (junk check, model honesty). Validators
# only judge whether an answer looks like filler; these judge if it's right.
# They ask for the answer first: a job is cut off after about 24 tokens.
CANARIES: dict[str, Callable[[str], bool]] = {
    FIXED[0]: _has(r"paris"),
    FIXED[1]: _has(r"\b42\b"),
    FIXED[2]: _has(r"\b8\b|eight"),
    FIXED[3]:
        lambda a: sum(bool(re.search(c, a, re.IGNORECASE)) for c in ("red", "blue", "yellow", "green")) >= 2,
}


def make_prompt(rng: random.Random) -> str:
    if rng.random() < 0.25:
        return rng.choice(FIXED)
    return rng.choice(TEMPLATES).format(s=rng.choice(SUBJECTS))


def servable_models(models: list[dict[str, Any]], only: str = "") -> set[str]:
    """Models the generator sends: live and catalogued (`catalogued: false` ones
    never; the generator only spends on the default catalog), not pouw-auto,
    served by a node, text jobs only. `only` narrows it to one model, if that one is live."""
    live = {
        m["id"] for m in models
        if m.get("pouw", {}).get("available") and m["id"] != "pouw-auto"
        and m.get("pouw", {}).get("catalogued", True) is not False
        and int(m.get("pouw", {}).get("nodes") or 0) > 0
        # Its prompts are chat questions: embedding models take another kind of job.
        and (m.get("pouw", {}).get("job_kind") or "text") == "text"
    }
    if only:
        return {only} & live
    return live


@dataclass(frozen=True)
class Target:
    """One job to send: to this miner (by payout address), on this model."""
    miner_id: str
    payout_address: str
    model: str
    own: bool
    tokens: int = 0  # max_tokens for this job


def job_price_atoms(model: dict[str, Any], max_tokens: int) -> int:
    """The least one job on `model` costs right now (its minimum price per 1k tokens)."""
    return int((model.get("pouw") or {}).get("min_price_atoms_per_1k_tokens") or 0) * max_tokens // 1000


def round_cost_atoms(models: list[dict[str, Any]], plan: list[str], max_tokens: int) -> int:
    """What a round will cost: each job pays at least its model's minimum
    price (the chain's adaptive burn floor times the model's weight), with a
    50% margin for the floor moving between rounds."""
    price_1k = {m["id"]: int((m.get("pouw") or {}).get("min_price_atoms_per_1k_tokens") or 0)
                for m in models}
    total = sum(price_1k.get(mid, 0) * max_tokens // 1000 + 1 for mid in plan)
    return max(total * 3 // 2, len(plan) * ATOMS_PER_COIN // 10)


@dataclass
class Config:
    gateway_url: str
    chain_url: str = "http://chain:8332"
    wallet_path: str = "/data/wallet.json"
    interval_s: float = 60.0
    jobs_per_miner: int = 1
    max_jobs: int = 20
    max_tokens: int = 96
    model: str = ""
    max_coins: float = 100.0
    job_timeout_s: float = 120.0
    accept_terms: str = ""
    log_answers: bool = False
    own_addresses: tuple[str, ...] = ()
    runway_hours: float = 336.0
    reserve_coins: float = 100.0
    work_headroom: float = 1.0
    min_tokens: int = 24
    state_path: str = ""  # "" keeps nothing across restarts

    @classmethod
    def from_env(cls) -> "Config":
        network = os.getenv("NETWORK", "").strip().lower()
        if network != "testnet":
            raise SystemExit(f"jobgen runs on testnet only (NETWORK={network or 'unset'})")
        return cls(
            gateway_url=os.getenv("GATEWAY_URL", "http://gateway:8080").rstrip("/"),
            chain_url=os.getenv("CHAIN_URL", "http://chain:8332").rstrip("/"),
            wallet_path=os.getenv("JOBGEN_WALLET", "/data/wallet.json"),
            interval_s=float(os.getenv("JOBGEN_INTERVAL_S", "60")),
            jobs_per_miner=max(0, int(os.getenv("JOBGEN_JOBS_PER_MINER", "1"))),
            max_jobs=max(0, int(os.getenv("JOBGEN_MAX_JOBS", "20"))),
            max_tokens=max(1, int(os.getenv("JOBGEN_MAX_TOKENS", "96"))),
            model=os.getenv("JOBGEN_MODEL", "").strip(),
            max_coins=float(os.getenv("JOBGEN_MAX_COINS", "100")),
            job_timeout_s=float(os.getenv("JOBGEN_TIMEOUT_S", "120")),
            accept_terms=os.getenv("JOBGEN_ACCEPT_TERMS", "").strip(),
            log_answers=os.getenv("JOBGEN_LOG_ANSWERS", "").strip().lower() in ("1", "true", "yes"),
            own_addresses=tuple(a.strip() for a in os.getenv("JOBGEN_OWN_ADDRESSES", "").split(",") if a.strip()),
            runway_hours=max(1.0, float(os.getenv("JOBGEN_RUNWAY_HOURS", "336"))),
            reserve_coins=max(0.0, float(os.getenv("JOBGEN_RESERVE_COINS", "100"))),
            work_headroom=max(0.1, float(os.getenv("JOBGEN_WORK_HEADROOM", "1.0"))),
            min_tokens=max(1, int(os.getenv("JOBGEN_MIN_TOKENS", "24"))),
            state_path=os.getenv("JOBGEN_STATE") or os.path.join(
                os.path.dirname(os.getenv("JOBGEN_WALLET", "/data/wallet.json")) or ".", "jobgen-state.json"),
        )


@dataclass
class RoundResult:
    sent: int = 0
    ok: int = 0
    busy: int = 0
    failed: int = 0
    miners: dict[str, int] = field(default_factory=dict)
    canaries_passed: int = 0
    canaries_failed: dict[str, int] = field(default_factory=dict)  # miner -> wrong answers
    outside_waiting: int = 0  # outside miners left for a later round by the budget


class JobGenerator:
    def __init__(self, cfg: Config, client: httpx.Client | None = None,
                 rng: random.Random | None = None, chain: ChainClient | None = None,
                 store: WalletStore | None = None) -> None:
        self.cfg = cfg
        self.client = client or httpx.Client(base_url=cfg.gateway_url, timeout=300.0)
        self.rng = rng or random.Random()
        self.chain = chain or ChainClient(cfg.chain_url)
        self.store = store or WalletStore(cfg.wallet_path)
        self._ensure_account(FUNDING_LABEL)
        # Outside budget, in atoms: grows with time at the rate the balance allows.
        self.budget = 0.0
        self._budget_at: float | None = None
        self.last_served: dict[str, float] = {}  # miner id -> when its last job ran (wall clock)
        self.used: dict[str, float] = {}  # model -> tokens its answers use (moving average)
        self._paid: dict[str, int] = {}  # paying account -> atoms its last job was signed for
        self._lock = threading.Lock()
        self.rounds = 0
        self.load_state()

    # ------------------------------------------------------------ state

    def load_state(self) -> None:
        if not self.cfg.state_path:
            return
        try:
            with open(self.cfg.state_path, encoding="utf-8") as f:
                st = json.load(f)
        except (OSError, ValueError):
            return
        self.budget = float(st.get("budget") or 0.0)
        self._budget_at = st.get("budget_at")
        self.last_served = {str(k): float(v) for k, v in (st.get("last_served") or {}).items()}
        self.used = {str(k): float(v) for k, v in (st.get("used") or {}).items()}

    def save_state(self) -> None:
        if not self.cfg.state_path:
            return
        tmp = self.cfg.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"budget": self.budget, "budget_at": self._budget_at,
                           "last_served": self.last_served, "used": self.used}, f)
            os.replace(tmp, self.cfg.state_path)
        except OSError as exc:
            log.warning("could not save %s: %s", self.cfg.state_path, exc)

    def tokens_for(self, model: str) -> int:
        """max_tokens to ask `model` for: a little over what its answers have
        been using, so the burn (paid on max_tokens) matches the work done."""
        seen = self.used.get(model)
        if seen is None:
            return self.cfg.max_tokens
        return min(self.cfg.max_tokens, max(self.cfg.min_tokens, math.ceil(seen * 1.1)))

    def _learn(self, model: str, tokens: int) -> None:
        with self._lock:
            old = self.used.get(model)
            self.used[model] = float(tokens) if old is None else 0.8 * old + 0.2 * tokens

    # ------------------------------------------------------------ wallet

    def _ensure_account(self, label: str) -> str:
        try:
            return self.store.get(label=label).address
        except KeyError:
            acct = self.store.create(label)
            if label == FUNDING_LABEL:
                log.info("created funding account %s; send it coins to pay for jobs", acct.address)
            return acct.address

    @property
    def funding_address(self) -> str:
        return self.store.get(label=FUNDING_LABEL).address

    def ready_payers(self, count: int, per_job_atoms: int, min_atoms: int) -> dict[str, int]:
        """Paying accounts that can cover at least the cheapest job now
        (`min_atoms`), with what each can spend. Accounts under `per_job_atoms`
        (the dearest job, with margin) are topped up from the funding account
        to TOPUP_ROUNDS of it; a top-up confirms with the next block. An
        account that can already afford a cheap job keeps working meanwhile:
        if every account waited for its top-up, no job would make the block
        that confirms it.

        When none of them can, the funding account pays one job itself and
        the top-ups leave that job's cost untouched. The job is the block
        that confirms the top-ups. Funding the funding account alone would
        otherwise sit in the mempool forever."""
        min_fee = self.chain.transfer_fee()
        target = per_job_atoms * TOPUP_ROUNDS
        rows: list[tuple[str, str, int]] = []
        ready: dict[str, int] = {}
        for i in range(1, count + 1):
            label = f"{FUNDING_LABEL}-{i}"
            address = self._ensure_account(label)
            spendable, _ = self.chain.account(address)
            rows.append((label, address, spendable))
            if spendable >= min_atoms:
                ready[label] = spendable
        # Always keep enough confirmed coins on the funding account to pay one
        # job: when nobody else can, that job is the block that confirms the
        # top-ups. A top-up is not spendable until the next block.
        have, _ = self.chain.account(self.funding_address)
        reserve = min_atoms if have >= min_atoms else 0
        broke = False
        for label, address, spendable in rows:
            if spendable >= per_job_atoms or broke:
                continue
            have, nonce = self.chain.account(self.funding_address)
            amount = min(target - spendable, have - min_fee - reserve)
            if amount < per_job_atoms:
                # Short on purpose when `reserve` is set: those coins pay the
                # job that confirms a later top-up. Warn only when nothing can pay.
                if not reserve and not ready:
                    log.warning("funding account %s holds %d atoms, too little to top up %s; fund it",
                                self.funding_address, have, label)
                broke = True
                continue
            tx = build_signed_transfer(keypair=self.store.keypair(FUNDING_LABEL),
                                       from_address=self.funding_address, to_address=address,
                                       atoms=amount, fee_atoms=min_fee, nonce=nonce)
            try:
                self.chain.send(tx)
                log.info("topped up %s with %d atoms", label, amount)
            except ChainSubmitError as exc:
                log.warning("top-up of %s refused: %s", label, exc.detail)
                broke = True
        if reserve and not ready:
            left, _ = self.chain.account(self.funding_address)
            if left >= min_atoms:
                ready[FUNDING_LABEL] = left
                log.info("no paying account can afford a job; %s pays one so the top-up can confirm",
                         FUNDING_LABEL)
        return ready

    # ------------------------------------------------------------ gateway

    def offers(self) -> list[dict[str, Any]]:
        """Live miners and what they serve (/v1/capacity)."""
        r = self.client.get("/v1/capacity", timeout=15.0)
        r.raise_for_status()
        return [o for o in r.json().get("offers", []) if o.get("live") is not False]

    def balance_atoms(self) -> int:
        """Everything the generator holds: the funding account and its paying accounts."""
        total = 0
        for acct in self.store.accounts:
            label = acct.label
            if label == FUNDING_LABEL or (label.startswith(f"{FUNDING_LABEL}-") and label[len(FUNDING_LABEL) + 1:].isdigit()):
                total += self.chain.account(acct.address)[0]
        return total

    def models(self) -> list[dict[str, Any]]:
        r = self.client.get("/v1/models", timeout=30.0)
        r.raise_for_status()
        return list(r.json().get("data", []))

    def send_job(self, model: str, payer: str, miner_address: str = "",
                 max_tokens: int | None = None) -> tuple[str, str, bool | None]:
        """One self-pay job from account `payer`, to the miner paid at
        `miner_address` ("" lets the gateway choose). Returns (outcome,
        miner_id, canary); outcome is ok, busy or failed; canary is None (not
        a canary), True (right) or False."""
        prompt = make_prompt(self.rng)
        acct = self.store.get(label=payer)
        self._paid.pop(payer, None)

        def note_price(prepared: dict[str, Any]) -> bool:
            pay = prepared["payment"]
            self._paid[payer] = int(pay.get("atoms", 0)) + int(pay.get("fee_atoms", 0))
            return True

        try:
            body = pay_and_run(
                self.cfg.gateway_url,
                keypair=self.store.keypair(payer), address=acct.address,
                messages=[{"role": "user", "content": prompt}],
                max_atoms=int(self.cfg.max_coins * ATOMS_PER_COIN),
                model=model, max_tokens=max_tokens or self.cfg.max_tokens, temperature=0.7,
                client=self.client, accept_terms=self.cfg.accept_terms, miner_address=miner_address,
                confirm=note_price,
            )
        except GatewayError as exc:
            if exc.status == 503:
                return "busy", "", None
            log.warning("job refused %s: %s", exc.status, str(exc.body)[:300])
            return "failed", "", None
        except (httpx.HTTPError, SelfPayRefused) as exc:
            log.warning("job error: %s", exc)
            return "failed", "", None
        miner = str(body.get("pouw", {}).get("miner_id") or "")
        back = int(body.get("pouw", {}).get("returned_atoms") or 0)
        if payer in self._paid:
            self._paid[payer] = max(0, self._paid[payer] - back)  # the chain gives this back
        used = (body.get("usage") or {}).get("completion_tokens")
        if isinstance(used, int) and used > 0:
            self._learn(model, used)
        answer = str(((body.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        if self.cfg.log_answers:
            # Junk check. Only our own generated prompts, never a user's.
            log.info("answer: %s (%s) to %r: %r", miner, body.get("model"), prompt, answer[:800])
        check = CANARIES.get(prompt)
        if check is None:
            return "ok", miner, None
        right = bool(check(answer))
        if not right:
            log.warning("canary failed: %s (%s) answered %r to %r",
                        miner, body.get("model"), answer[:160], prompt)
        return "ok", miner, right

    # -------------------------------------------------------------- rounds

    def targets(self, offers: list[dict[str, Any]], live: set[str]) -> list[Target]:
        """One target per live miner, on a model it serves (rotating when it
        serves several). Own miners get JOBGEN_JOBS_PER_MINER of them."""
        own = set(self.cfg.own_addresses)
        out: list[Target] = []
        for o in sorted(offers, key=lambda o: str(o.get("miner_id", ""))):
            served = sorted({str(m.get("model_id")) for m in o.get("models") or []
                             if isinstance(m, dict) and m.get("model_id") in live})
            payout = str(o.get("payout_address") or "")
            if not served or not payout:
                continue
            mid = served[self.rounds % len(served)]
            mine = payout in own
            for _ in range(self.cfg.jobs_per_miner if mine else 1):
                out.append(Target(str(o.get("miner_id", "")), payout, mid, mine, self.tokens_for(mid)))
        return out

    def outside_rate(self, balance: int) -> float:
        """Outside budget in atoms per second: the balance above the reserve,
        spread over the runway. Shrinks with the stash, never reaches zero."""
        spare = balance - int(self.cfg.reserve_coins * ATOMS_PER_COIN)
        return max(0, spare) / (self.cfg.runway_hours * 3600.0)

    def _in_turn(self, targets: list[Target]) -> list[Target]:
        """Longest-waiting miner first."""
        return sorted(targets, key=lambda t: (self.last_served.get(t.miner_id, 0.0), t.miner_id))

    def pick_outside(self, outside: list[Target], cost: Callable[[Target], int], rate: float) -> list[Target]:
        """Outside jobs the budget covers this round, longest-waiting miner
        first. The first one that doesn't fit stops the list: skipping to a
        cheaper one would let cheap models take every job."""
        now = time.time()
        dt = self.cfg.interval_s if self._budget_at is None else now - float(self._budget_at)
        self._budget_at = now
        dearest = max((cost(t) for t in outside), default=0)
        # Saved up for at most an hour (or the dearest job, if that is more). The
        # limit stops the saving, it takes nothing away: in a round where the
        # outside miner is missing (a restart, a dropped poll) no job sets it.
        limit = max(rate * 3600.0, float(dearest))
        self.budget = max(self.budget, min(self.budget + rate * min(3600.0, max(0.0, dt)), limit))
        picked: list[Target] = []
        for t in self._in_turn(outside):
            if cost(t) > self.budget:
                break
            self.budget -= cost(t)
            picked.append(t)
        return picked

    def fit(self, jobs: list[Target], weight: dict[str, int], cap: int | None) -> list[Target]:
        """Jobs, in order, whose most possible work fits `cap` together. A job
        that doesn't fit is shortened to what's left, or left out when that is
        under JOBGEN_MIN_TOKENS. No cap (the chain doesn't publish a median): all."""
        if cap is None:
            return list(jobs)
        least = min(self.cfg.min_tokens, self.cfg.max_tokens)
        left, out = cap, []
        for t in jobs:
            w = max(1, weight.get(t.model, 1))
            tokens = min(t.tokens, left // w)
            if tokens < least:
                continue
            out.append(replace(t, tokens=tokens))
            left -= tokens * w
        return out

    def run_round(self) -> RoundResult:
        res = RoundResult()
        self.rounds += 1
        offers = self.offers()
        models = self.models()
        cap_coins = int(self.cfg.max_coins * ATOMS_PER_COIN)
        bootstrap = self.chain.in_bootstrap()
        dear = [m["id"] for m in models if (m.get("pouw") or {}).get("available")
                and job_price_atoms(m, self.tokens_for(m["id"])) > cap_coins]
        if dear and not bootstrap:
            # Every job on these would be refused as over budget: leave them out.
            # Priced at the tokens the job would ask for, not at JOBGEN_MAX_TOKENS:
            # leaving out a model whose real jobs fit lowers the median work, which
            # raises the floor until the next model is left out too (2026-12-25).
            log.info("skipping %s: a job costs more than JOBGEN_MAX_COINS (%g)", ", ".join(dear), self.cfg.max_coins)
            models = [m for m in models if m["id"] not in dear]
        targets = self.targets(offers, servable_models(models, self.cfg.model))
        if not targets:
            log.info("no live miners for %s; waiting", self.cfg.model or "any model")
            return res
        own = [t for t in targets if t.own]
        outside = [t for t in targets if not t.own]
        if bootstrap:
            # Before FEE_REQUIRED_FROM_HEIGHT jobs are free: nobody holds coins
            # yet, so every miner gets a job and nothing is budgeted or capped.
            plan = (own + outside)[: self.cfg.max_jobs]
            payers = [f"{FUNDING_LABEL}-{i}" for i in range(1, len(plan) + 1)]
            for label in payers:
                self._ensure_account(label)
            return self._send(res, list(zip(plan, payers)), {}, len(offers))
        weight = {m["id"]: int((m.get("pouw") or {}).get("work_weight") or 1) for m in models}
        cost = lambda t: round_cost_atoms(models, [t.model], t.tokens)  # noqa: E731
        balance = self.balance_atoms()
        rate = self.outside_rate(balance)
        picked = self.pick_outside(outside, cost, rate)
        median = self.chain.median_work()
        cap = None if median is None else int(median * self.cfg.work_headroom)
        plan = self.fit(picked + self._in_turn(own), weight, cap)[: self.cfg.max_jobs]
        for t in picked:  # an outside job the cap left out or shortened gives the difference back
            got = next((p for p in plan if (p.miner_id, p.model) == (t.miner_id, t.model)), None)
            self.budget += cost(t) - (cost(got) if got else 0)
        picked_ids = {t.miner_id for t in plan if not t.own}
        res.outside_waiting = len({t.miner_id for t in outside}) - len(picked_ids)
        if not plan:
            log.info("outside budget %.2f HRH/h, saved %.2f HRH: %d outside miner(s) wait for it",
                     rate * 3600 / ATOMS_PER_COIN, self.budget / ATOMS_PER_COIN, res.outside_waiting)
            return res
        ready = self.ready_payers(len(plan), max(cost(t) for t in plan), min(cost(t) for t in plan))
        # Each job to an account that can cover it. A job no account covers
        # waits (its budget goes back); its model never changes.
        left = dict(ready)
        assigned: list[tuple[Target, str]] = []
        for t in plan:
            label = next((lab for lab in sorted(left, key=lambda lab: -left[lab]) if left[lab] >= cost(t)), None)
            if label is None:
                if not t.own:
                    self.budget += cost(t)
                continue
            assigned.append((t, label))
            del left[label]  # one job per paying address at a time
        if balance <= int(self.cfg.reserve_coins * ATOMS_PER_COIN):
            log.warning("generator holds %.2f HRH, at or under its %g HRH reserve: only own miners get jobs",
                        balance / ATOMS_PER_COIN, self.cfg.reserve_coins)
        if not assigned:
            log.info("no paying account is funded yet; waiting")
            return res
        units = sum(t.tokens * max(1, weight.get(t.model, 1)) for t, _ in assigned)
        info = {"rate": rate, "balance": balance, "units": units, "cap": cap, "cost": cost}
        return self._send(res, assigned, info, len(offers))

    def _send(self, res: RoundResult, assigned: list[tuple[Target, str]], info: dict[str, Any],
              miners: int) -> RoundResult:
        with ThreadPoolExecutor(max_workers=len(assigned)) as pool:
            outcomes = list(pool.map(lambda a: self.send_job(a[0].model, a[1], a[0].payout_address, a[0].tokens),
                                     assigned))
        res.sent = len(assigned)
        done = time.time()
        for (t, payer), (outcome, miner, canary) in zip(assigned, outcomes):
            setattr(res, outcome, getattr(res, outcome) + 1)
            if miner:
                res.miners[miner] = res.miners.get(miner, 0) + 1
            if outcome == "ok":
                self.last_served[t.miner_id] = done
                paid = self._paid.get(payer)
                if not t.own and "cost" in info and paid is not None:
                    # Budgeted with a margin for the price moving: the unspent part goes back.
                    self.budget += max(0, info["cost"](t) - paid)
            elif not t.own and "cost" in info:
                # Not charged (only a job that passes validation is): its budget goes back.
                self.budget += info["cost"](t)
            if canary is True:
                res.canaries_passed += 1
            elif canary is False:
                res.canaries_failed[miner] = res.canaries_failed.get(miner, 0) + 1
        extra = ""
        if info:
            cap = "none" if info["cap"] is None else str(info["cap"])
            extra = (f", work {info['units']}/{cap} units, outside budget {info['rate'] * 3600 / ATOMS_PER_COIN:.2f} HRH/h"
                     f" (holds {info['balance'] / ATOMS_PER_COIN:.2f} HRH, {res.outside_waiting} outside waiting)")
        log.info("round: %d live miners, sent %d, ok %d, busy %d, failed %d, by miner %s, "
                 "canaries passed %d, failed %s%s",
                 miners, res.sent, res.ok, res.busy, res.failed, res.miners,
                 res.canaries_passed, res.canaries_failed or "none", extra)
        return res

    def next_wait(self, res: RoundResult, took: float) -> float:
        """Seconds until the next round. A round that got no job done is tried
        again within a minute: with long intervals one busy round would
        otherwise leave the chain without a job for twice as long."""
        interval = self.cfg.interval_s if res.ok else min(60.0, self.cfg.interval_s)
        return max(0.0, interval - took)

    def run_forever(self) -> None:
        log.info("jobgen started: %s every %.0fs, %d job(s) per miner, cap %d, %d tokens, "
                 "funding account %s",
                 self.cfg.gateway_url, self.cfg.interval_s, self.cfg.jobs_per_miner,
                 self.cfg.max_jobs, self.cfg.max_tokens, self.funding_address)
        backoff = 0.0
        while True:
            started = time.monotonic()
            try:
                res = self.run_round()
                self.save_state()
                backoff = 0.0 if res.failed < max(1, res.sent) else min(600.0, backoff * 2 or 60.0)
                wait = max(backoff, self.next_wait(res, time.monotonic() - started))
            except httpx.HTTPError as exc:
                backoff = min(600.0, backoff * 2 or 30.0)
                log.warning("gateway or chain unreachable (%s); next try in %.0fs", exc, backoff)
                wait = backoff
            time.sleep(wait)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    # httpx logs every request URL at INFO; the round summary says enough.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    JobGenerator(Config.from_env()).run_forever()


if __name__ == "__main__":
    main()
