"""Validator committees drawn by the chain, and the signed proof each job carries.

Before this, the gateway ran the validators and the chain took its word for
the result. From SIGNED_WORK_FROM_HEIGHT on, every job in a block must carry
a proof the chain checks by itself:

* the **miner's signed receipt**: job commitment, answer hash, token count
  and payout address, signed by the miner's node key;
* **signed votes** from the job's committee, which the chain draws itself.

**Who can be drawn.** Addresses that earned useful work recently, weighted by
how much (the work units credited to them over the last
VALIDATOR_WINDOW_BLOCKS). A validator signs with the wallet key of that
address, so mining with an address is what makes it eligible, and being early
stops counting once you stop working (decided 2026-11-15). From
VALIDATOR_BOND_FROM_HEIGHT it must also hold a deposit of at least
VALIDATOR_BOND_ATOMS (a bond transaction, wallet/bond.py), which it loses
part of if caught voting dishonestly (disputes, below). Until at least 3
addresses qualify, BOOTSTRAP_VALIDATORS (the founder's keys, published) fill
the pool; they need no deposit.

**The draw.** Seeded by the hash of block `seed_height` and by the job
commitment. Each validator's place depends only on that seed and its own
weight (proto/draw.py), so excluding someone (the miner, a disputer) does
not reshuffle the rest. The job commits to its `seed_height` when it is made (it is part
of the job commitment, which a self-pay payment signs and the chain
recomputes, and every vote signs it too), so nobody can re-roll the
committee by waiting for another block.
The job must be recorded within SEED_MAX_AGE blocks of its seed. The miner's
own payout address is never drawn for its own job. No validator's weight
counts for more than CAP_PERCENT of the pool once the pool has 10 or more
members. From FOUNDER_CAP_FROM_HEIGHT the founder's addresses together
(FOUNDER_ADDRESSES and every bootstrap validator: its validators and its
miners' payout addresses) hold at most FOUNDER_CAP_PERCENT of the weight of
those who can be drawn, whenever the others are enough to fill the committee
alone (`founder_cap`). Integer arithmetic only: every node must draw the same
committee.

**Size and quorum.** k = 3 judges while the pool has fewer than 10 members,
5 under 30, 7 above. Exactly k are drawn, with no spares. A job is accepted
when at least ceil(2k/3) of them sign "accept". A missing vote counts the
same as a reject, so a gateway gains nothing by leaving votes out, and up to
floor(k/3) validators can be offline.

**What a dishonest gateway can still do.** For self-pay jobs the wallet
picks the job id and checks the seed is the chain tip, so the gateway can't
steer the draw; it can only refuse a job (the wallet then goes elsewhere).
Every job is self-pay: the gateway pays for nothing itself.

**Disputes.** A job on chain can be disputed for DISPUTE_WINDOW_BLOCKS:

* *audit*: whoever holds the prompt and the answer (the payer) shows them to
  an audit panel of 2k+1 validators, drawn from the hash of the block after
  the one that recorded the job (unknown when the first votes were cast) and
  never including the original voters or the miner. If at least two thirds
  of the panel sign "reject", every original validator that signed "accept"
  is slashed: SLASH_PERCENT of its deposit, half to the disputer, half
  burned, and the rest is locked for the unbonding delay.
* *double vote*: two signatures by one validator, accept and reject, for the
  same job. Its whole deposit is burned.

An audit panel judges with the same checks as any validator. It catches a
small committee that approved obvious junk; it does not prove which model
ran. That is the third kind:

* *spot check* (from SPOT_CHECK_FROM_HEIGHT; proto/trace.py): every job then
  commits to a logit trace in the miner's signed receipt. The hash of the
  block after the job's selects SPOT_CHECK_PERCENT of jobs and
  SPOT_CHECK_POSITIONS positions in each. Nobody has to accuse anyone:
    1. the miner of a selected job must put those positions on chain (a
       *reveal* transaction, signed by its node key) within
       SPOT_REVEAL_BLOCKS. The chain checks, with no model, that it opens the
       committed trace and that the emitted token is the one the revealed
       logits and the job's seed dictate; a reveal that fails is not accepted.
    2. No reveal by the deadline: the miner's payout address is slashed
       automatically (SLASH_PERCENT of whatever it has locked, burned).
    3. With the reveal public, panel members that hold the same model
       recompute that position. If two thirds of the panel sign "mismatch",
       the miner is slashed the same way, half going to the checker.
  Panel members without the model abstain, so a model few validators hold
  can't be convicted at step 3 (steps 1 and 2 still bite).
  From SPOT_RISK_FROM_HEIGHT the share of a miner's jobs that is selected
  follows what it has at stake (`risk_bps`) instead of a flat percentage.
  With MINER_BOND_ATOMS > 0, a miner must hold that much deposit to mine at
  all (off by default: a new miner has no coins yet).

  **Pay is held.** What a job earns its miner (the user's payment and the
  miner's share of that block's reward) is not spendable for
  PAY_HOLD_BLOCKS. If the miner is convicted over that job in the
  meantime, by silence or by a panel, the payment goes back to whoever
  paid and the reward share is burned. So even a miner with no deposit
  loses something, and a cheated user is refunded.

  **Who is on the panel for step 3.** See `spot_panel`: the validators that
  mined the same model recently, counted by their work on it, when at least
  SPOT_MODEL_PANEL_MIN exist; otherwise the general pool, where members
  without the model abstain. A model that only one operator runs has nobody
  else who could recompute it; steps 1 and 2 and the held pay still apply.

**Listed models.** MODEL_LIST names the models whose work the chain records,
with the weight of each (`listed_models`). Any miner can claim any model id,
and a model nobody else holds can't be recomputed. Empty: every model.

**Consensus settings.** MODEL_LIST, SPOT_RISK_FROM_HEIGHT, BOOTSTRAP_VALIDATORS, VALIDATOR_WINDOW_BLOCKS,
COMMITTEE_SEED_MAX_AGE, VALIDATOR_CAP_PERCENT, MAX_WORK_WEIGHT,
VALIDATOR_BOND_FROM_HEIGHT, VALIDATOR_BOND_ATOMS, UNBOND_DELAY_BLOCKS,
DISPUTE_WINDOW_BLOCKS, SLASH_PERCENT, VALIDATOR_REWARD_PERCENT,
SPOT_CHECK_FROM_HEIGHT, SPOT_CHECK_PERCENT, SPOT_CHECK_POSITIONS, SPOT_REVEAL_BLOCKS,
PAY_HOLD_BLOCKS, SPOT_MODEL_PANEL_MIN, MINER_BOND_ATOMS, FOUNDER_ADDRESSES,
FOUNDER_CAP_FROM_HEIGHT and FOUNDER_CAP_PERCENT decide
which blocks are valid, like the other *_FROM_HEIGHT settings: every node on
a network must use the same values, and changing one rewrites history.
BOOTSTRAP_VALIDATORS is therefore a schedule, `addr,addr` from genesis or
`H1:addr,addr;H2:addr,...` with each list applying from its height, so keys
can be rotated without re-judging old blocks.
FOUNDER_ADDRESSES is the founder's published list, in the same format, except
that each list adds to the earlier ones from its height (an address stays the
founder's once listed): `addr,addr` or `0:addr,addr;H2:addr`. Bootstrap
validators always count as the founder's, so they need not be repeated. The
founder cap uses the job's seed height (for a dispute, its pool height), the
height every node draws at. Off by default (FOUNDER_CAP_FROM_HEIGHT = 10**12);
FOUNDER_CAP_PERCENT defaults to 10. Add an address to FOUNDER_ADDRESSES only
with a height past the tip: listing it from an earlier height re-draws old
committees.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from chain.sealers import SealerBook, draw_seed
from proto.chat import embed_units
from proto.draw import weighted_rank
from proto.schemas import canonical_job_params, job_accepted, job_inner_commitment
from proto.signing import reveal_signed_ok
from proto.trace import MAX_TRACE_TOKENS, TOP_K, challenge_positions, check_reveal, selected, selected_bps
from haruhi_wallet.keys import PUBLIC_KEY_HEX, SIGNATURE_HEX
from proto.signing import (
    audit_message,
    bind_seed,
    spot_message,
    miner_id_of,
    result_message,
    validator_address,
    verify,
    vote_message,
)

VALIDATOR_WINDOW_BLOCKS = int(os.getenv("VALIDATOR_WINDOW_BLOCKS", str(30 * 1440)))  # ~30 days
# A job is recorded at most this many blocks after its seed block: time for
# the miner to answer (up to ~12 minutes) and the judges to vote.
SEED_MAX_AGE = int(os.getenv("COMMITTEE_SEED_MAX_AGE", "20"))
CAP_PERCENT = int(os.getenv("VALIDATOR_CAP_PERCENT", "10"))
# A work unit is an output token times the model's weight; the chain has no
# model registry, so it caps the weight it will believe.
MAX_WORK_WEIGHT = int(os.getenv("MAX_WORK_WEIGHT", "32"))
MIN_COMMITTEE = 3

# Deposits, pay and penalties (off until a network sets the height).
VALIDATOR_BOND_FROM_HEIGHT = int(os.getenv("VALIDATOR_BOND_FROM_HEIGHT", str(10**12)))
VALIDATOR_BOND_ATOMS = int(os.getenv("VALIDATOR_BOND_ATOMS", str(100 * 100_000_000)))
UNBOND_DELAY_BLOCKS = int(os.getenv("UNBOND_DELAY_BLOCKS", str(7 * 1440)))  # ~7 days
DISPUTE_WINDOW_BLOCKS = int(os.getenv("DISPUTE_WINDOW_BLOCKS", "1440"))  # ~1 day, < the unbond delay
SLASH_PERCENT = int(os.getenv("SLASH_PERCENT", "50"))
VALIDATOR_REWARD_PERCENT = int(os.getenv("VALIDATOR_REWARD_PERCENT", "5"))
# Spot checks: from this height every job must commit to a logit trace.
SPOT_CHECK_FROM_HEIGHT = int(os.getenv("SPOT_CHECK_FROM_HEIGHT", str(10**12)))
SPOT_CHECK_PERCENT = int(os.getenv("SPOT_CHECK_PERCENT", "5"))  # share of jobs selected
SPOT_REVEAL_BLOCKS = int(os.getenv("SPOT_REVEAL_BLOCKS", "30"))  # blocks a miner has to reveal
SPOT_CHECK_POSITIONS = int(os.getenv("SPOT_CHECK_POSITIONS", "8"))  # positions checked per selected job
# Blocks a miner's earnings for a job stay unspendable (and forfeitable).
# Longer than the reveal window, so a silent miner's pay is still there to take.
PAY_HOLD_BLOCKS = int(os.getenv("PAY_HOLD_BLOCKS", "60"))
# From this height the check rate follows the pay at risk (risk_bps); SPOT_CHECK_PERCENT is then its floor.
SPOT_RISK_FROM_HEIGHT = int(os.getenv("SPOT_RISK_FROM_HEIGHT", str(10**12)))
# Fewest other validators that mined a model for its spot panels to be drawn from them alone.
SPOT_MODEL_PANEL_MIN = int(os.getenv("SPOT_MODEL_PANEL_MIN", "3"))
# Deposit a miner's payout address must hold to mine (0 = none needed).
MINER_BOND_ATOMS = int(os.getenv("MINER_BOND_ATOMS", "0"))
# Founder cap: from this height the founder's addresses (FOUNDER_ADDRESSES plus
# every bootstrap validator) hold at most this share of the draw weight together.
FOUNDER_CAP_FROM_HEIGHT = int(os.getenv("FOUNDER_CAP_FROM_HEIGHT", str(10**12)))
FOUNDER_CAP_PERCENT = int(os.getenv("FOUNDER_CAP_PERCENT", "10"))


def _schedule(raw: str) -> list[tuple[int, list[str]]]:
    """`addr,addr` or `H1:addr,addr;H2:addr,...` as [(height, addresses)]."""
    out: list[tuple[int, list[str]]] = []
    for part in raw.strip().split(";") if raw.strip() else []:
        start, _, addrs = part.rpartition(":") if ":" in part.split(",")[0] else ("0", ":", part)
        out.append((int(start or 0), [a.strip() for a in addrs.split(",") if a.strip()]))
    return out


@lru_cache(maxsize=8)
def parse_model_list(raw: str) -> tuple[tuple[int, dict[str, tuple[str, int]]], ...]:
    """MODEL_LIST: `H|id=weight,id=weight/embed;H2|...`, each list replacing the
    one before it from its height. A `|` and not a `:`, because ids may hold one
    (`sha256:<hash>`). ValueError if malformed."""
    out: list[tuple[int, dict[str, tuple[str, int]]]] = []
    for part in filter(None, (p.strip() for p in raw.split(";"))):
        start, sep, models = part.partition("|")
        if not sep:
            raise ValueError(f"MODEL_LIST: {part!r} has no height (H|id=weight,...)")
        listed: dict[str, tuple[str, int]] = {}
        for item in filter(None, (m.strip() for m in models.split(","))):
            model_id, sep, spec = item.rpartition("=")
            weight, _, kind = spec.partition("/")
            kind = kind or "text"
            if not sep or not model_id or model_id in listed or kind not in ("text", "embed") \
                    or not 1 <= int(weight) <= MAX_WORK_WEIGHT:
                raise ValueError(f"MODEL_LIST: bad entry {item!r}")
            listed[model_id] = (kind, int(weight))
        if not listed or int(start) < 0 or (out and int(start) <= out[-1][0]):
            raise ValueError(f"MODEL_LIST: {part!r} is empty or its height isn't past the one before")
        out.append((int(start), listed))
    return tuple(out)


def listed_models(height: int) -> dict[str, tuple[str, int]] | None:
    """model id -> (job kind, weight) for jobs seeded at `height`; None: any model."""
    current = None
    for start, listed in parse_model_list(os.getenv("MODEL_LIST", "").strip()):
        if start <= height:
            current = listed
    return current


parse_model_list(os.getenv("MODEL_LIST", "").strip())  # a malformed list stops the node at start


def bootstrap_validators(height: int = 0) -> list[str]:
    """The bootstrap list in force at `height` (see "Consensus settings")."""
    current: list[str] = []
    for start, addrs in _schedule(os.getenv("BOOTSTRAP_VALIDATORS", "")):
        if start <= height:
            current = addrs
    return current


def founder_addresses(height: int = 0) -> set[str]:
    """The founder's addresses at `height` (see "Consensus settings"): every
    FOUNDER_ADDRESSES list that has started, plus every bootstrap validator
    list that has started (a rotated-out bootstrap key is still the founder's)."""
    out: set[str] = set()
    for name in ("FOUNDER_ADDRESSES", "BOOTSTRAP_VALIDATORS"):
        for start, addrs in _schedule(os.getenv(name, "")):
            if start <= height:
                out.update(addrs)
    return out


def _work_by_address(block: dict[str, Any]) -> dict[str, int]:
    """Work per payout address. Only real addresses: anything else could
    never sign a vote and would only take seats."""
    from haruhi_wallet.address import is_valid_address

    out: dict[str, int] = {}
    for e in (block.get("pouw") or {}).get("work") or []:
        a = e.get("payout_address", "")
        if a and is_valid_address(a):
            out[a] = out.get(a, 0) + int(e.get("work_units", 0))
    return out


def _work_by_model(block: dict[str, Any]) -> dict[tuple[str, str], int]:
    """Work per (model, payout address), from entries that name their model (signed work)."""
    from haruhi_wallet.address import is_valid_address

    out: dict[tuple[str, str], int] = {}
    for e in (block.get("pouw") or {}).get("work") or []:
        a, m = e.get("payout_address", ""), e.get("model_id")
        if a and isinstance(m, str) and m and is_valid_address(a):
            out[(m, a)] = out.get((m, a), 0) + int(e.get("work_units", 0))
    return out


def _take(totals: dict, removed: dict) -> None:
    for k, u in removed.items():
        left = totals.get(k, 0) - u
        if left > 0:
            totals[k] = left
        else:
            totals.pop(k, None)


def _bond_changes(block: dict[str, Any]) -> list[tuple[str, int | None]]:
    """(address, change in active deposit) per bond transaction in the block,
    in order; None = slashed, which ends the active deposit."""
    out: list[tuple[str, int | None]] = []
    for tx in block.get("tx") or []:
        b = tx.get("bond")
        if b:
            atoms = int(b["atoms"])
            out.append((b["from_address"], atoms if b["kind"] == "bond" else -atoms))
        d = tx.get("dispute") or tx.get("noreveal")
        if d:
            out.extend((a, None) for a in d.get("slashed") or [])
    return out


class ValidatorWindow:
    """Work per address over the last `size` blocks with work and each
    address's active deposit, both readable at any of the last `keep` heights
    (a committee is drawn from a recent block, not necessarily the tip).

    Blocks without jobs don't age the work out (docs/BLOCKS-WITHOUT-JOBS.md):
    a quiet month of them would otherwise empty the pool and hand judging
    back to the bootstrap validators. They still count as heights for `keep`,
    since a committee seed is a height."""

    def __init__(self, size: int = VALIDATOR_WINDOW_BLOCKS, keep: int | None = None) -> None:
        self.size = max(1, int(size))
        self.keep = max(1, int(keep if keep is not None else SEED_MAX_AGE + 2))
        self._window: deque[tuple[int, dict[str, int], dict[tuple[str, str], int]]] = deque()
        self._totals: dict[str, int] = {}
        self._mtotals: dict[tuple[str, str], int] = {}  # (model, address) -> work on that model
        self._bonded: dict[str, int] = {}
        # (height, hash, work added, work dropped, deposits before, model work added, model work
        # dropped) for the last `keep` blocks
        self._recent: deque[tuple] = deque()
        self.sealers = SealerBook()  # registered sealer keys and hash chains (chain/sealers.py)

    def push_block(self, block: dict[str, Any]) -> None:
        h = int(block.get("height", 0))
        added = _work_by_address(block) if h >= 1 else {}
        madded = _work_by_model(block) if h >= 1 else {}
        dropped: dict[str, int] = {}
        mdropped: dict[tuple[str, str], int] = {}
        if h >= 1 and (block.get("pouw") or {}).get("work"):
            self._window.append((h, added, madded))
        for a, u in added.items():
            self._totals[a] = self._totals.get(a, 0) + u
        for k, u in madded.items():
            self._mtotals[k] = self._mtotals.get(k, 0) + u
        while len(self._window) > self.size:
            _, old, mold = self._window.popleft()
            for a, u in old.items():
                dropped[a] = dropped.get(a, 0) + u
            for k, u in mold.items():
                mdropped[k] = mdropped.get(k, 0) + u
            _take(self._totals, old)
            _take(self._mtotals, mold)
        before: dict[str, int] = {}
        for a, change in _bond_changes(block):
            cur = self._bonded.get(a, 0)
            before.setdefault(a, cur)
            new = 0 if change is None else max(0, cur + change)
            if new:
                self._bonded[a] = new
            else:
                self._bonded.pop(a, None)
        self.sealers.apply(block)
        # The draw seed, not the hash, once sealers sign (chain/sealers.py).
        seed = draw_seed(block) if block.get("hash") else ""
        self._recent.append((h, seed, added, dropped, before, madded, mdropped))
        while len(self._recent) > self.keep:
            self._recent.popleft()

    def tip_height(self) -> int:
        return self._recent[-1][0] if self._recent else -1

    def hash_at(self, height: int) -> str | None:
        """The draw seed of block `height` (its hash before SEALERS_FROM_HEIGHT)."""
        for entry in self._recent:
            if entry[0] == height:
                return entry[1]
        return None

    def weights_at(self, height: int) -> dict[str, int] | None:
        """Work per address in the window ending at `height`, or None if that
        height is no longer (or not yet) remembered."""
        if self.hash_at(height) is None:
            return None
        t = dict(self._totals)
        for entry in reversed(self._recent):
            if entry[0] <= height:
                break
            _take(t, entry[2])
            for a, u in entry[3].items():
                t[a] = t.get(a, 0) + u
        return t

    def model_weights_at(self, height: int, model_id: str) -> dict[str, int] | None:
        """Work per address on `model_id` in the window ending at `height`."""
        if self.hash_at(height) is None:
            return None
        t = dict(self._mtotals)
        for entry in reversed(self._recent):
            if entry[0] <= height:
                break
            _take(t, entry[5])
            for k, u in entry[6].items():
                t[k] = t.get(k, 0) + u
        return {a: w for (m, a), w in t.items() if m == model_id}

    def bonded_at(self, height: int) -> dict[str, int] | None:
        """Active deposit per address after block `height`."""
        if self.hash_at(height) is None:
            return None
        t = dict(self._bonded)
        for entry in reversed(self._recent):
            if entry[0] <= height:
                break
            for a, old in entry[4].items():
                if old:
                    t[a] = old
                else:
                    t.pop(a, None)
        return t

    def pool_at(self, height: int) -> dict[str, int] | None:
        """Who may judge at `height`: recent work, and a deposit once required."""
        weights = self.weights_at(height)
        if weights is None or height < VALIDATOR_BOND_FROM_HEIGHT:
            return weights
        bonded = self.bonded_at(height) or {}
        return {a: w for a, w in weights.items() if bonded.get(a, 0) >= VALIDATOR_BOND_ATOMS}

    def copy(self) -> "ValidatorWindow":
        w = ValidatorWindow(self.size, self.keep)
        w._window = deque((h, dict(d), dict(m)) for h, d, m in self._window)
        w._totals = dict(self._totals)
        w._mtotals = dict(self._mtotals)
        w._bonded = dict(self._bonded)
        w._recent = deque((e[0], e[1], *(dict(x) for x in e[2:])) for e in self._recent)
        w.sealers = self.sealers.copy()
        return w


@dataclass
class Committee:
    seed_height: int
    seed_hash: str
    k: int  # validators drawn
    quorum: int  # how many of them must accept
    candidates: list[str] = field(default_factory=list)  # exactly the k drawn

    def as_dict(self) -> dict[str, Any]:
        return {"seed_height": self.seed_height, "seed_hash": self.seed_hash, "k": self.k,
                "quorum": self.quorum, "candidates": list(self.candidates)}


def _cap(pool: dict[str, int]) -> int:
    """The largest weight c such that no capped weight exceeds CAP_PERCENT of
    the capped total: c = floor(sum(min(w, c)) * CAP_PERCENT / 100). Found by
    stepping down from the largest weight; integers, so every node agrees."""
    c = max(pool.values())
    for _ in range(256):
        nxt = max(1, sum(min(w, c) for w in pool.values()) * CAP_PERCENT // 100)
        if nxt >= c:
            return c
        c = nxt
    return c


def committee_size(pool: int) -> int:
    return 3 if pool < 10 else 5 if pool < 30 else 7


def founder_cap(pool: dict[str, int], founders: set[str] | frozenset[str],
                exclude: set[str] | frozenset[str], k: int) -> dict[str, int]:
    """The pool with the founder's weight scaled down (see "Consensus settings").

    Over the members that can be drawn (not excluded), the founder's addresses
    together may hold at most FOUNDER_CAP_PERCENT of the weight: with F their
    total and O everyone else's, the most they may hold is
    T = floor(O * FOUNDER_CAP_PERCENT / (100 - FOUNDER_CAP_PERCENT)), and if
    F > T each founder weight w becomes floor(w * T / F); one that rounds to 0
    sits this draw out. Only when at least `k` others can be drawn, so they
    can fill the committee alone; otherwise the founder is needed for seats
    and nothing changes. Integers only, so every node agrees."""
    if not founders or FOUNDER_CAP_PERCENT >= 100:
        return pool
    if sum(1 for a in pool if a not in founders and a not in exclude) < k:
        return pool
    f = sum(w for a, w in pool.items() if a in founders and a not in exclude)
    o = sum(w for a, w in pool.items() if a not in founders and a not in exclude)
    t = o * max(0, FOUNDER_CAP_PERCENT) // (100 - max(0, FOUNDER_CAP_PERCENT))
    if f <= t:
        return pool
    out = {a: (w * t // f if a in founders else w) for a, w in pool.items()}
    return {a: w for a, w in out.items() if w > 0}


def draw_committee(weights: dict[str, int], seed_height: int, seed_hash: str, job_commitment: str,
                   exclude: set[str] | frozenset[str] = frozenset(),
                   bootstrap: list[str] | None = None, audit: bool = False,
                   founders: set[str] | None = None) -> Committee | None:
    """The committee for one job, or None if fewer than 3 could judge.
    `seed_height`: the block whose pool this is (a job's seed, or a dispute's
    pool height); the bootstrap list and the founder cap follow it.
    `audit`: the larger panel (2k+1) that re-judges a disputed job.
    `bootstrap`, `founders`: override the settings (tests)."""
    pool = {a: int(w) for a, w in weights.items() if int(w) > 0}
    boot = bootstrap if bootstrap is not None else bootstrap_validators(seed_height)
    if sum(1 for a in pool if a not in exclude) < MIN_COMMITTEE:
        for a in boot:
            pool.setdefault(a, 1)
    n = sum(1 for a in pool if a not in exclude)
    if n < MIN_COMMITTEE:
        return None
    if len(pool) >= 10:
        cap = _cap(pool)
        pool = {a: min(w, cap) for a, w in pool.items()}
    k = committee_size(n)
    if audit:
        k = min(n, 2 * k + 1)
    if seed_height >= FOUNDER_CAP_FROM_HEIGHT:
        if founders is None:
            founders = founder_addresses(seed_height) | set(boot)
        pool = founder_cap(pool, founders, exclude, k)
    seed = f"{'audit|' if audit else ''}{seed_hash}|{job_commitment}"
    # Rank everyone, then leave out the excluded: their absence moves nobody else.
    ranked = [a for a in weighted_rank(pool, seed, len(pool)) if a not in exclude][:k]
    return Committee(seed_height=seed_height, seed_hash=seed_hash, k=k,
                     quorum=-(-2 * k // 3), candidates=ranked)


# ------------------------------------------------------------------ proof

# A proof has two parts. The facts stay in the block for good: what was run,
# when, and who voted how. The signatures (hybrid keys and signatures, about
# 10.7 kB of hex each) are committed through one hash, `sigs_hash`, so a node
# may drop them from blocks behind a checkpoint and keep only that hash: the
# block's work root, and so its hash, stay the same. See docs/pouw.md "Pruning".
PROOF_FACTS = ("job_commitment", "job_inner", "job_kind", "model_id", "tokens_generated", "seed_height",
               "trace_root", "trace_len")
PROOF_SIGNATURES = ("miner_pubkey", "miner_sig", "payout_pubkey", "payout_sig")
VOTE_SIGNATURES = ("validator_pubkey", "signature")


def _sha256_json(body: Any) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def is_pruned(entry: dict[str, Any]) -> bool:
    """Whether a work entry's signatures were dropped, leaving their hash."""
    return "sigs_hash" in entry


def sigs_hash(entry: dict[str, Any]) -> str:
    """Commitment to an entry's signatures: the miner's, the payout address's and each vote's."""
    if is_pruned(entry):
        return _hex(entry["sigs_hash"], 64)
    return _sha256_json({
        **{k: entry.get(k) for k in PROOF_SIGNATURES},
        "votes": [[v.get(k, "") for k in VOTE_SIGNATURES] for v in entry.get("votes") or []],
    })


def proof_hash(entry: dict[str, Any]) -> str:
    """Commitment to a work entry's proof, folded into the block's work root."""
    return _sha256_json({
        **{k: entry.get(k) for k in PROOF_FACTS},
        "votes": [[v["validator_id"], bool(v["accept"])] for v in entry.get("votes") or []],
        "sigs": sigs_hash(entry),
    })


def prune_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """The entry without its signatures. Same proof hash, so the same block hash."""
    if is_pruned(entry) or "seed_height" not in entry:
        return entry
    out = {k: v for k, v in entry.items() if k not in PROOF_SIGNATURES}
    out["votes"] = [{k: x for k, x in v.items() if k not in VOTE_SIGNATURES} for v in entry.get("votes") or []]
    out["sigs_hash"] = sigs_hash(entry)
    return out


def pruned_entry_ok(entry: dict[str, Any]) -> bool:
    """A pruned entry is well formed: a signed-work entry with the hash and no signature left
    beside it (one left behind would be covered by nothing)."""
    if "seed_height" not in entry or any(k in entry for k in PROOF_SIGNATURES):
        return False
    if any(k in v for v in entry.get("votes") or [] for k in VOTE_SIGNATURES):
        return False
    try:
        _hex(entry.get("sigs_hash"), 64)
    except ValueError:
        return False
    return True


def compact_votes(votes: list[Any]) -> list[dict[str, Any]]:
    """What a block stores per vote: enough to check its signature."""
    out = []
    for v in votes:
        d = v if isinstance(v, dict) else v.model_dump()
        out.append({"validator_id": d["validator_id"], "validator_pubkey": d.get("validator_pubkey", ""),
                    "accept": bool(d["accept"]), "signature": d.get("signature", "")})
    return out


def _count_votes(votes: list[dict[str, Any]], committee: Committee, message_for) -> tuple[str, int, int]:
    """(error, accepts, rejects) over signed votes from distinct committee members."""
    seen: set[str] = set()
    accepts = rejects = 0
    for v in votes:
        addr = v["validator_id"]
        if addr in seen:
            return f"two votes from {addr}", 0, 0
        seen.add(addr)
        if addr not in committee.candidates:
            return f"{addr} is not on this job's committee", 0, 0
        if validator_address(v["validator_pubkey"]) != addr:
            return f"vote key is not {addr}'s", 0, 0
        if not verify(v["validator_pubkey"], message_for(bool(v["accept"])), v.get("signature", "")):
            return f"bad vote signature from {addr}", 0, 0
        if v["accept"]:
            accepts += 1
        else:
            rejects += 1
    return "", accepts, rejects


def verify_proof(entry: dict[str, Any], committee: Committee | None) -> str:
    """'' if the entry's receipt and votes prove the work, else why not."""
    try:
        if bind_seed(str(entry["job_inner"]), int(entry["seed_height"])) != entry["job_commitment"]:
            return "the job commitment does not name this seed block"
        pub = entry.get("miner_pubkey", "")
        if entry.get("miner_id") != miner_id_of(pub):
            return "miner_id is not the signing key's"
        msg = result_message(
            job_id=entry["job_id"], job_commitment=entry["job_commitment"], job_kind=entry["job_kind"],
            model_id=entry["model_id"],
            output_hash=entry["output_hash"], tokens_generated=int(entry["tokens_generated"]),
            payout_address=entry["payout_address"], trace_root=str(entry.get("trace_root") or ""),
            trace_len=int(entry.get("trace_len") or 0),
        )
        if not verify(pub, msg, entry.get("miner_sig", "")):
            return "bad miner signature"
        # Fail closed: a kind with no rules here is refused, so adding one to
        # ACCEPTED_JOB_KINDS can't arrive without its own unit cap.
        units, tokens = int(entry["work_units"]), int(entry["tokens_generated"])
        max_weight = MAX_WORK_WEIGHT
        listed = listed_models(int(entry["seed_height"]))
        if listed is not None:
            kind, max_weight = listed.get(entry["model_id"], ("", 0))
            if not kind:
                return f"{entry['model_id']!r} is not on this network's model list"
            if kind != entry["job_kind"]:
                return f"{entry['model_id']!r} is listed for {kind} jobs"
        if entry["job_kind"] == "text":
            if units > max(1, tokens) * max_weight:
                return f"{units} work units from {tokens} signed tokens"
        elif entry["job_kind"] == "embed":
            # Embedding tokens count EMBED_TOKENS_PER_UNIT to a unit (docs/BUILDERS.md).
            if tokens < 1 or units > embed_units(tokens) * max_weight:
                return f"{units} work units from {tokens} embedded tokens"
        else:
            return f"no work rules for job kind {entry['job_kind']!r}"
        if committee is None:
            return f"no committee can be drawn at height {entry.get('seed_height')}"
        votes = entry.get("votes") or []

        def message_for(accept: bool) -> bytes:
            return vote_message(job_id=entry["job_id"], job_commitment=entry["job_commitment"],
                                output_hash=entry["output_hash"], accept=accept,
                                seed_height=int(entry["seed_height"]))

        err, accepts, _ = _count_votes(votes, committee, message_for)
        if err:
            return err
        if accepts < committee.quorum:
            return f"{accepts} of the {committee.k} validators drawn accept; {committee.quorum} needed"
        if round(accepts / len(votes), 6) != round(float(entry["accept_ratio"]), 6):
            return "accept_ratio does not match the votes"
        return ""
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, ZeroDivisionError) as exc:
        return f"malformed proof: {exc}"


# ---------------------------------------------------------------- disputes


def _hex(value: Any, length: int) -> str:
    if not isinstance(value, str) or len(value) != length or any(c not in "0123456789abcdef" for c in value):
        raise ValueError(f"expected {length} lowercase hex characters")
    return value


def _int(value: Any, low: int = 0) -> int:
    if type(value) is not int or not low <= value < 2**62:
        raise ValueError("expected a plain integer")
    return value


def _text(value: Any, limit: int = 128) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        raise ValueError("expected a short string")
    return value


def normalize_dispute(d: Any) -> dict[str, Any]:
    """The dispute with exactly its own fields, strictly typed, or ValueError.
    Everything else works on this form, so one dispute has one spelling (and
    one id), and nothing unexpected is carried into a block."""
    if not isinstance(d, dict):
        raise ValueError("a dispute is an object")
    kind = d.get("kind")
    if kind == "double_seal":
        return normalize_double_seal(d)
    out: dict[str, Any] = {"kind": kind, "job_height": _int(d.get("job_height"), 1),
                           "job_id": _text(d.get("job_id"))}
    if kind in ("audit", "spot"):
        votes = d.get("votes")
        if not isinstance(votes, list) or len(votes) > 64:
            raise ValueError("votes must be a short list")
        out["beneficiary"] = _text(d.get("beneficiary"))
        out["pool_height"] = _int(d.get("pool_height"))
        out["votes"] = []
        for v in votes:
            if not isinstance(v, dict) or type(v.get("accept")) is not bool:
                raise ValueError("malformed vote")
            out["votes"].append({"validator_id": _text(v.get("validator_id")),
                                 "validator_pubkey": _hex(v.get("validator_pubkey"), PUBLIC_KEY_HEX),
                                 "accept": v["accept"], "signature": _hex(v.get("signature"), SIGNATURE_HEX)})
    elif kind == "double_vote":
        out["validator_pubkey"] = _hex(d.get("validator_pubkey"), PUBLIC_KEY_HEX)
        out["sig_accept"] = _hex(d.get("sig_accept"), SIGNATURE_HEX)
        out["sig_reject"] = _hex(d.get("sig_reject"), SIGNATURE_HEX)
    else:
        raise ValueError("unknown dispute kind")
    return out


MAX_HEADER_BYTES = 32_768  # a header's sealer fields, registration included, are about 15 kB


def _header(h: Any) -> dict[str, Any]:
    """A block without its bodies: what its hash commits to, and the sealer's signature."""
    import json as _json

    if not isinstance(h, dict):
        raise ValueError("a header is an object")
    salt = h.get("salt", "")
    if salt != "":
        salt = _hex(salt, 32)
    sealer = h.get("sealer")
    if not isinstance(sealer, dict) or len(_json.dumps(sealer)) > MAX_HEADER_BYTES:
        raise ValueError("a header carries its sealer fields")
    if not isinstance(sealer.get("address"), str):
        raise ValueError("a header's sealer names an address")
    return {"height": _int(h.get("height"), 1), "prev": _hex(h.get("prev"), 64), "time": _int(h.get("time")),
            "work_root": _hex(h.get("work_root"), 64), "tx_root": _hex(h.get("tx_root"), 64), "salt": salt,
            "sealer": sealer, "sealer_sig": _hex(h.get("sealer_sig"), SIGNATURE_HEX)}


def normalize_double_seal(d: dict[str, Any]) -> dict[str, Any]:
    """Two blocks one sealer signed at one height (chain/sealers.py). `job_height`
    is that height, so the dispute window and ids work as for other kinds."""
    headers = d.get("headers")
    if not isinstance(headers, list) or len(headers) != 2:
        raise ValueError("a double seal names exactly two headers")
    import json as _json

    hs = sorted((_header(h) for h in headers), key=lambda h: _json.dumps(h, sort_keys=True))
    return {"kind": "double_seal", "job_height": hs[0]["height"], "job_id": "",
            "address": _text(d.get("address")), "headers": hs}


def dispute_id(d: dict[str, Any]) -> str:
    """One dispute of each kind per job (and per validator, for double votes;
    per sealer address and height, for double seals). `d` must be normalized."""
    who = {"double_vote": d.get("validator_pubkey"), "double_seal": d.get("address")}.get(d["kind"]) or ""
    return hashlib.sha256(f"{d['kind']}|{d['job_height']}|{d['job_id']}|{who}".encode()).hexdigest()


def verify_audit(d: dict[str, Any], entry: dict[str, Any], panel: Committee | None) -> tuple[str, list[str]]:
    """(error, addresses to slash) for an audit dispute against work `entry`."""
    try:
        if panel is None:
            return "no audit panel can be drawn (too few other validators)", []

        def message_for(accept: bool) -> bytes:
            return audit_message(job_id=entry["job_id"], job_commitment=entry["job_commitment"],
                                 output_hash=entry["output_hash"], accept=accept,
                                 beneficiary=d["beneficiary"])

        err, _, rejects = _count_votes(d.get("votes") or [], panel, message_for)
        if err:
            return err, []
        if rejects < panel.quorum:
            return f"{rejects} of the {panel.k} auditors reject; {panel.quorum} needed", []
        return "", sorted(v["validator_id"] for v in entry.get("votes") or [] if v["accept"])
    except (KeyError, TypeError, ValueError) as exc:
        return f"malformed dispute: {exc}", []


def risk_bps(held_atoms: int, locked_atoms: int) -> int:
    """How often a miner's jobs are checked, in hundredths of a percent:
    held / (held + what one conviction takes of its deposit), rounded up, never
    under SPOT_CHECK_PERCENT. `held_atoms`: its earnings not yet released, this
    block's included. Without a deposit every job is checked, so nobody needs
    one to mine; at this rate a burst of cheated jobs loses more than it earns
    (docs/spot-checks.md "Deposits")."""
    floor = SPOT_CHECK_PERCENT * 100
    held, at_stake = max(0, int(held_atoms)), max(0, int(locked_atoms)) * SLASH_PERCENT // 100
    if held + at_stake <= 0:
        return 10_000
    return min(10_000, max(floor, -(-10_000 * held // (held + at_stake))))


def check_rates(block: dict[str, Any]) -> dict[str, int] | None:
    """payout address -> check rate its block recorded; None before SPOT_RISK_FROM_HEIGHT.
    ValueError if a block that must record them doesn't: None would mean the flat rate."""
    if int(block.get("height", 0)) < SPOT_RISK_FROM_HEIGHT:
        return None
    rates = block["tx"][0].get("check_bps")
    if not isinstance(rates, dict):
        raise ValueError("the block records no check rates")
    return rates


def check_rates_well_formed(block: dict[str, Any], work: list[dict[str, Any]]) -> bool:
    """One rate for each address paid for work in the block. Whether each is the
    right one takes the balances, so that is checked when the block is applied."""
    try:
        rates = check_rates(block)
    except ValueError:
        return False
    if rates is None:
        return True  # nothing reads it yet; nodes from before the rule ignore it too
    return (set(rates) == {e["payout_address"] for e in work}
            and all(type(r) is int and SPOT_CHECK_PERCENT * 100 <= r <= 10_000 for r in rates.values()))


def spot_selected(entry: dict[str, Any], next_block_hash: str, rates: dict[str, int] | None = None) -> bool:
    """Whether the chain selected this job for a spot check. `rates`: its block's `check_rates`."""
    if not entry.get("trace_root") or int(entry.get("trace_len") or 0) < 1:
        return False
    if rates is not None:
        return selected_bps(next_block_hash, entry["job_id"], rates[entry["payout_address"]])
    return selected(next_block_hash, entry["job_id"], SPOT_CHECK_PERCENT)


def _number(value: Any) -> float:
    if type(value) not in (int, float) or value != value or abs(value) > 1e30:
        raise ValueError("expected a finite number")
    return float(value)


def normalize_reveal(r: Any) -> dict[str, Any]:
    """A reveal transaction with exactly its own fields, strictly typed, or ValueError."""
    if not isinstance(r, dict) or not isinstance(r.get("params"), dict) or not isinstance(r.get("reveal"), dict):
        raise ValueError("a reveal is an object with params and reveal")
    p, v = r["params"], r["reveal"]
    tokens, positions, leaves = v.get("tokens"), v.get("positions"), v.get("leaves")
    if not (isinstance(tokens, list) and 1 <= len(tokens) <= MAX_TRACE_TOKENS
            and isinstance(positions, list) and isinstance(leaves, list)
            and 1 <= len(positions) == len(leaves) <= 64):
        raise ValueError("malformed reveal")
    out_leaves = []
    for leaf in leaves:
        if not isinstance(leaf, dict):
            raise ValueError("malformed leaf")
        ids, logits, proof = leaf.get("ids"), leaf.get("logits"), leaf.get("proof")
        if not (isinstance(ids, list) and isinstance(logits, list) and len(ids) == TOP_K
                and len(logits) == TOP_K and isinstance(proof, list) and len(proof) <= 40):
            raise ValueError("malformed leaf")
        out_leaves.append({"position": _int(leaf.get("position")), "ids": [_int(i) for i in ids],
                           "logits": [_number(x) for x in logits], "proof": [_hex(h, 64) for h in proof]})
    return {
        "job_height": _int(r.get("job_height"), 1),
        "job_id": _text(r.get("job_id")),
        "params": {
            "job_kind": _text(p.get("job_kind")),
            "model_id": _text(p.get("model_id")), "prompt_sha256": _hex(p.get("prompt_sha256"), 64),
            "temperature": _number(p.get("temperature")), "max_tokens": _int(p.get("max_tokens")),
            "sample_seed": _int(p.get("sample_seed")),
            "params": canonical_job_params(p.get("params")),
        },
        "reveal": {
            "positions": [_int(x) for x in positions],
            "tokens": [_int(t) for t in tokens],
            "leaves": out_leaves,
            "leaves_root": _hex(v.get("leaves_root"), 64),
            "miner_pubkey": _hex(v.get("miner_pubkey"), PUBLIC_KEY_HEX),
            "signature": _hex(v.get("signature"), SIGNATURE_HEX),
        },
    }


def verify_reveal(r: dict[str, Any], entry: dict[str, Any], next_block_hash: str,
                  rates: dict[str, int] | None = None) -> str:
    """'' if a (normalized) reveal is the one the chain asked this job's miner for."""
    if not spot_selected(entry, next_block_hash, rates):
        return "that job was not selected for a spot check"
    p, v = r["params"], r["reveal"]
    if job_inner_commitment(job_id=entry["job_id"], **p) != entry.get("job_inner"):
        return "those are not the job's parameters"
    # The opened commitment must be the kind the block recorded, and one this
    # network accepts: catches a job committed as another kind but booked as text.
    if p["job_kind"] != entry.get("job_kind") or not job_accepted(p["job_kind"], p["params"]):
        return "the job was committed as another kind of work than the block records"
    positions = spot_positions(entry, next_block_hash)
    if v["positions"] != positions:
        return "those are not the positions the chain drew for this job"
    if v["miner_pubkey"] != entry.get("miner_pubkey") or not reveal_signed_ok(
            v, entry["job_id"], entry["trace_root"], positions, entry["miner_pubkey"]):
        return "the reveal is not signed by the job's miner"
    return check_reveal(v, entry["trace_root"], int(entry["trace_len"]), positions,
                        p["temperature"], p["sample_seed"])


def unrevealed(block: dict[str, Any], next_block_hash: str, revealed) -> list[list[str]]:
    """[job id, payout address] of each selected job in `block` whose miner never revealed."""
    work, rates = (block.get("pouw") or {}).get("work") or [], check_rates(block)
    return sorted([e["job_id"], e["payout_address"]] for e in work
                  if spot_selected(e, next_block_hash, rates) and e["job_id"] not in revealed)


def spot_panel(vw: "ValidatorWindow", pool_height: int, seed_hash: str, entry: dict[str, Any],
               beneficiary: str) -> tuple[Committee | None, dict[str, int] | None, int]:
    """(panel, weights, weight needed) for a logit check of `entry`.

    **Model panel** (weights is a dict). Validators that mined the same model
    recently hold the file. When at least SPOT_MODEL_PANEL_MIN of them are
    eligible besides the accused, they are the panel, each counting for its
    work on that model. A conviction needs "mismatch" from at least
    SPOT_MODEL_PANEL_MIN of them holding two thirds of ALL recent work on
    that model, the accused's own included. So addresses that merely touched
    the model can't convict anyone: framing a miner takes twice its own work
    on the model. The other side of that: a miner doing more than a third of
    a model's work can't be convicted on logits by the rest.

    **General panel** (weights is None) otherwise: drawn from everyone, two
    thirds of the seats must say "mismatch", and members without the model
    abstain."""
    general = vw.pool_at(pool_height)
    if general is None:
        return None, None, 0
    accused = entry["payout_address"]
    work = vw.model_weights_at(pool_height, str(entry.get("model_id") or "")) or {}
    holders = {a: w for a, w in work.items() if a in general and a not in (accused, beneficiary) and w > 0}
    if len(holders) >= max(MIN_COMMITTEE, SPOT_MODEL_PANEL_MIN):
        names = sorted(holders, key=lambda a: (-holders[a], a))[:64]
        total = sum(holders.values()) + int(work.get(accused, 0))
        panel = Committee(seed_height=pool_height, seed_hash=seed_hash, k=len(names),
                          quorum=max(MIN_COMMITTEE, SPOT_MODEL_PANEL_MIN), candidates=names)
        return panel, {a: holders[a] for a in names}, -(-2 * total // 3)
    return draw_committee(general, pool_height, seed_hash, entry["job_commitment"],
                          exclude={accused, beneficiary}, audit=True), None, 0


def spot_positions(entry: dict[str, Any], next_block_hash: str) -> list[int]:
    """The trace positions checked for a job, from the block sealed after it."""
    return challenge_positions(next_block_hash, entry["job_id"], int(entry["trace_len"]), SPOT_CHECK_POSITIONS)


def verify_spot(d: dict[str, Any], entry: dict[str, Any], panel: Committee | None,
                next_block_hash: str, weights: dict[str, int] | None = None,
                needed_weight: int = 0) -> tuple[str, list[str]]:
    """(error, [miner payout address]) for a spot-check dispute: the panel
    says the miner's revealed logits are not the model's."""
    try:
        if panel is None:
            return "no panel can be drawn (too few other validators)", []
        if not entry.get("trace_root") or int(entry.get("trace_len") or 0) < 1:
            return "that job committed to no trace", []
        positions = spot_positions(entry, next_block_hash)

        def message_for(match: bool) -> bytes:
            return spot_message(job_id=entry["job_id"], job_commitment=entry["job_commitment"],
                                output_hash=entry["output_hash"], trace_root=entry["trace_root"],
                                positions=positions, match=match, beneficiary=d["beneficiary"],
                                miner_pubkey=entry["miner_pubkey"])

        err, _, mismatches = _count_votes(d.get("votes") or [], panel, message_for)
        if err:
            return err, []
        if mismatches < panel.quorum:
            return f"{mismatches} of the {panel.k} checkers found a mismatch; {panel.quorum} needed", []
        if weights is not None:
            weight = sum(weights[v["validator_id"]] for v in d.get("votes") or [] if not v["accept"])
            if weight < needed_weight:
                return (f"checkers with {weight} work units on this model found a mismatch; "
                        f"{needed_weight} needed"), []
        return "", [entry["payout_address"]]
    except (KeyError, TypeError, ValueError) as exc:
        return f"malformed dispute: {exc}", []


def verify_double_vote(d: dict[str, Any], entry: dict[str, Any]) -> tuple[str, list[str]]:
    """(error, [address]) for proof that one key signed accept and reject."""
    try:
        pub = d["validator_pubkey"]
        for accept, sig in ((True, d["sig_accept"]), (False, d["sig_reject"])):
            msg = vote_message(job_id=entry["job_id"], job_commitment=entry["job_commitment"],
                               output_hash=entry["output_hash"], accept=accept,
                               seed_height=int(entry["seed_height"]))
            if not verify(pub, msg, sig):
                return "both signatures must be that validator's, for this job", []
        return "", [validator_address(pub)]
    except (KeyError, TypeError, ValueError) as exc:
        return f"malformed dispute: {exc}", []


def split_validator_reward(pool_atoms: int, work: list[dict[str, Any]]) -> dict[str, int]:
    """Share `pool_atoms` among the validators whose votes are in `work`: each
    job's weight is its work units, split equally among everyone who voted on
    it (accept or reject, so there is no pay for agreeing). Floor shares; the
    leftover goes to the largest share (ties: the lowest address)."""
    units: dict[str, int] = {}
    for e in work:
        votes = e.get("votes") or []
        if not votes:
            continue
        each = int(e["work_units"]) * 420 // len(votes)  # 420 divides evenly by up to 7 voters
        for v in votes:
            units[v["validator_id"]] = units.get(v["validator_id"], 0) + each
    total = sum(units.values())
    if total <= 0 or pool_atoms <= 0:
        return {}
    shares = {a: pool_atoms * u // total for a, u in units.items()}
    leftover = pool_atoms - sum(shares.values())
    if leftover:
        shares[min(units, key=lambda a: (-units[a], a))] += leftover
    return shares
