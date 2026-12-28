"""The chain's own jobs: rounds, batches, picks, checks and pay
(docs/DRAWN-JOBS.md). Consensus from DRAWN_JOBS_FROM_HEIGHT, off by default.

Round r starts at block DRAWN_JOBS_FROM_HEIGHT + 60 r. By offset from there:

    0          the block's seed fixes the round's jobs
    11 .. 70   batches go in. Exactly one round takes batches at any height
    76         the block's seed picks the jobs to check, and who checks each
    77 .. 96   miners reveal their picked jobs
    97 .. 146  each checker commits to its verdicts and its own numbers
    147 .. 156 checkers open what they committed to
    160        picks that passed are paid, deposits come back or are burned

A pick pays only if two thirds of its checkers say "match". Two thirds
"mismatch", or no reveal, burns the deposit behind it. Anything else is
undecided: no pay, and the deposit comes back.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections import Counter
from typing import Any, Callable

from chain.emission import reward_atoms
from haruhi_wallet.address import is_valid_address
from haruhi_wallet.keys import PUBLIC_KEY_HEX, SIGNATURE_HEX, is_public_key_hex
from proto.draw import weighted_rank
from proto.drawn import (
    ABSTAIN,
    FIRST_BATCH,
    JOB_TEMPERATURE,
    JOB_TOKENS,
    LAST_BATCH,
    MATCH,
    MAX_JOBS,
    MISMATCH,
    OPENINGS,
    PICK_AT,
    POSITIONS,
    REVEALS,
    ROUND_BLOCKS,
    SETTLE_AT,
    SHEETS,
    TOP_VALUES,
    batch_message,
    job,
    positions,
    registration_ok,
    sheet_commit,
    sheet_message,
    stamp_ok,
)
from proto.signing import verify
from proto.trace import TOP_K, check_reveal, merkle_verify, trace_root

DRAWN_JOBS_FROM_HEIGHT = int(os.getenv("DRAWN_JOBS_FROM_HEIGHT", str(10**12)))
DRAWN_JOBS_MODEL = os.getenv("DRAWN_JOBS_MODEL", "").strip()  # H|model_id=file sha256;H2|...
DRAWN_JOBS_SHARE_PERCENT = int(os.getenv("DRAWN_JOBS_SHARE_PERCENT", "10"))  # of the scheduled reward
DRAWN_PICKS = int(os.getenv("DRAWN_PICKS", "120"))  # a round
DRAWN_OPEN_PICKS = int(os.getenv("DRAWN_OPEN_PICKS", "6"))  # of those, kept for batches without a deposit
DRAWN_OPEN_SEATS = int(os.getenv("DRAWN_OPEN_SEATS", "200"))  # batches without a deposit, a round
# Stamp: scrypt with this N (65536 = 64 MB) and how many tries it must be
# worth: about 5 to 55 minutes of one thread on the development PC.
DRAWN_STAMP_N = int(os.getenv("DRAWN_STAMP_N", "65536"))
DRAWN_STAMP_MIN_TRIES = int(os.getenv("DRAWN_STAMP_MIN_TRIES", "1500"))
DRAWN_STAMP_MAX_TRIES = int(os.getenv("DRAWN_STAMP_MAX_TRIES", "16000"))
# Checkers of the network's first weeks, `addr,addr` or `H1:addrs;H2:addrs`
# (`H:` alone ends it). While the list isn't empty, one of them has a seat on
# every pick and nothing is decided without its vote: otherwise three honest
# picks under three addresses would be enough to approve one's own fakes.
DRAWN_START_CHECKERS = os.getenv("DRAWN_START_CHECKERS", "").strip()
# How far two checkers' own numbers may be apart, on average, in hundredths of a logit.
DRAWN_CHECK_TOLERANCE = int(os.getenv("DRAWN_CHECK_TOLERANCE", "100"))
SETTINGS = ("DRAWN_START_CHECKERS", "DRAWN_CHECK_TOLERANCE", "DRAWN_JOBS_MODEL", "DRAWN_JOBS_SHARE_PERCENT", "DRAWN_PICKS", "DRAWN_OPEN_PICKS", "DRAWN_OPEN_SEATS",
            "DRAWN_STAMP_N", "DRAWN_STAMP_MIN_TRIES", "DRAWN_STAMP_MAX_TRIES")

CHECKERS = 5  # seats per pick
CHECKER_SHARE_PERCENT = 5  # of what a pick pays
STAKE_PERCENT = 90  # of what a pick pays: less than its miner gets, so one pick pays for the next deposit
HOLDER_ROUNDS = 720  # a pick that passed makes its miner a checker for about 30 days
PAY_ROUNDS = 5  # what these jobs earn now: the middle one of this many rounds
MAX_BATCHES_PER_BLOCK = 100
MAX_STAMPS_PER_BLOCK = 20  # each costs every node about 0.2 s

BATCH_KEYS = {"address", "round", "n", "root", "stakes", "stamp", "reg", "sig"}
REG_KEYS = {"pubkey", "max_deposit_atoms", "epoch", "auth_pubkey", "auth_sig"}
_HEX64 = re.compile(r"[0-9a-f]{64}")
_LIMIT = 2**63


def parse_models(raw: str) -> tuple[tuple[int, str, str], ...]:
    """DRAWN_JOBS_MODEL: `H|id=sha256;H2|...`, each in force from its height. ValueError if malformed."""
    out: list[tuple[int, str, str]] = []
    for part in filter(None, (p.strip() for p in raw.split(";"))):
        start, sep, rest = part.partition("|")
        model, eq, sha = rest.rpartition("=")
        if not (sep and eq and model and _HEX64.fullmatch(sha)) or int(start) < 0 or (out and int(start) <= out[-1][0]):
            raise ValueError(f"DRAWN_JOBS_MODEL: bad entry {part!r} (H|model_id=sha256 of its file)")
        out.append((int(start), model, sha))
    return tuple(out)


def model_at(height: int) -> tuple[str, str] | None:
    """(model id, file sha256) for a round that starts at `height`."""
    found = None
    for start, model, sha in parse_models(DRAWN_JOBS_MODEL):
        if start <= height:
            found = (model, sha)
    return found


# A node that would run other rules than the network's must not start.
if DRAWN_JOBS_FROM_HEIGHT < 10**12 and (DRAWN_JOBS_FROM_HEIGHT < 1 or model_at(DRAWN_JOBS_FROM_HEIGHT) is None):
    raise ValueError("DRAWN_JOBS_FROM_HEIGHT needs a height of 1 or more, and a DRAWN_JOBS_MODEL in force from it")
parse_models(DRAWN_JOBS_MODEL)


def start_of(rnd: int) -> int:
    return DRAWN_JOBS_FROM_HEIGHT + ROUND_BLOCKS * rnd


def open_round(height: int) -> int | None:
    """The round block `height` takes batches for."""
    past = height - DRAWN_JOBS_FROM_HEIGHT - FIRST_BATCH
    return past // ROUND_BLOCKS if past >= 0 else None


def round_at(height: int, offset: int) -> int | None:
    """The round for which block `height` is the one at `offset`."""
    past = height - DRAWN_JOBS_FROM_HEIGHT - offset
    return past // ROUND_BLOCKS if past >= 0 and past % ROUND_BLOCKS == 0 else None


def pick_atoms(rnd: int) -> int:
    """What one pick pays, and the deposit behind it. By the chain's height,
    not the work height paid jobs go by: that one stands still while nobody
    pays for jobs, and these coins would then never get fewer."""
    return max(1, reward_atoms(start_of(rnd)) * DRAWN_JOBS_SHARE_PERCENT * ROUND_BLOCKS // (100 * DRAWN_PICKS))


def stake_atoms(rnd: int) -> int:
    """The deposit behind one pick."""
    return pick_atoms(rnd) * STAKE_PERCENT // 100


def paid_share(atoms: int, height: int) -> int:
    """What the chain's own jobs leave of the schedule's reward to paid jobs."""
    return atoms - atoms * DRAWN_JOBS_SHARE_PERCENT // 100 if height >= DRAWN_JOBS_FROM_HEIGHT else atoms


def start_checkers(height: int) -> list[str]:
    from chain.committee import _schedule

    current: list[str] = []
    for start, addrs in _schedule(DRAWN_START_CHECKERS):
        if start <= height:
            current = addrs
    return current


def needed(seats: int) -> int:
    return -(-2 * seats // 3)


def _is_int(v: Any, low: int, high: int = _LIMIT) -> bool:
    return type(v) is int and low <= v < high


def _is_hex(v: Any, length: int) -> bool:
    return isinstance(v, str) and len(v) == length and all(c in "0123456789abcdef" for c in v)


def malformed(b: Any) -> str:
    """'' if a batch has exactly its own fields, strictly typed."""
    if not isinstance(b, dict) or set(b) != BATCH_KEYS:
        return "a batch has exactly the fields " + ", ".join(sorted(BATCH_KEYS))
    if not isinstance(b["address"], str) or not is_valid_address(b["address"]):
        return "bad address"
    if not (_is_int(b["round"], 0) and _is_int(b["n"], 1, MAX_JOBS + 1) and _is_hex(b["root"], 64)
            and _is_int(b["stakes"], 0, DRAWN_PICKS + 1) and _is_hex(b["sig"], SIGNATURE_HEX)):
        return "bad round, n, root, stakes or signature"
    if b["stakes"] > b["n"]:
        return "more picks staked than jobs"
    s, reg = b["stamp"], b["reg"]
    if (s is None) == (b["stakes"] == 0):
        return "a batch has either a deposit or a stamp"
    if s is not None and not (isinstance(s, dict) and set(s) == {"nonce", "tries"} and _is_int(s["nonce"], 0)
                              and _is_int(s["tries"], 1)):
        return "malformed stamp"
    if reg is not None and _bad_reg(reg):
        return "malformed registration"
    return ""


def _bad_reg(reg: Any) -> bool:
    return not (isinstance(reg, dict) and set(reg) == REG_KEYS and _is_int(reg["max_deposit_atoms"], 0)
                and _is_int(reg["epoch"], 0) and _is_hex(reg["pubkey"], PUBLIC_KEY_HEX)
                and _is_hex(reg["auth_pubkey"], PUBLIC_KEY_HEX) and _is_hex(reg["auth_sig"], SIGNATURE_HEX)
                and is_public_key_hex(reg["pubkey"]))


def _is_list(v: Any, length: int, ok: Callable[[Any], bool]) -> bool:
    return isinstance(v, list) and len(v) == length and all(ok(x) for x in v)


def malformed_proof(kind: str, t: Any) -> str:
    """The same for a reveal, a checker's sheet or its opening."""
    fields = {"drawn_reveal": {"round", "address", "job", "tokens", "leaves", "leaves_root", "proof"},
              "drawn_sheet": {"address", "round", "commit", "reg", "sig"},
              "drawn_open": {"address", "round", "verdicts", "values", "salt"}}[kind]
    if not isinstance(t, dict) or set(t) != fields:
        return "it has exactly the fields " + ", ".join(sorted(fields))
    if not _is_int(t["round"], 0) or not isinstance(t["address"], str) or not is_valid_address(t["address"]):
        return "bad round or address"
    if kind == "drawn_reveal":
        def leaf_ok(x: Any) -> bool:
            return (isinstance(x, dict) and set(x) == {"ids", "logits", "proof"}
                    and _is_list(x["ids"], TOP_K, lambda i: _is_int(i, 0, 2**31))
                    # Floats only: 5 and 5.0 hash alike, and a block has one spelling.
                    and _is_list(x["logits"], TOP_K, lambda f: type(f) is float and abs(f) < 1e30)
                    and _is_list(x["proof"], (JOB_TOKENS - 1).bit_length(), lambda h: _is_hex(h, 64)))
        good = (_is_int(t["job"], 0, MAX_JOBS) and _is_list(t["tokens"], JOB_TOKENS, lambda i: _is_int(i, 0, 2**31))
                and _is_list(t["leaves"], POSITIONS, leaf_ok) and _is_hex(t["leaves_root"], 64)
                and isinstance(t["proof"], list) and len(t["proof"]) <= 20 and all(_is_hex(h, 64) for h in t["proof"]))
        return "" if good else "malformed reveal"
    if kind == "drawn_sheet":
        good = _is_hex(t["commit"], 64) and _is_hex(t["sig"], SIGNATURE_HEX) and (t["reg"] is None or not _bad_reg(t["reg"]))
        return "" if good else "malformed sheet"
    v = t["verdicts"]
    if not (isinstance(v, str) and 1 <= len(v) <= DRAWN_PICKS and set(v) <= {MATCH, MISMATCH, ABSTAIN}
            and _is_hex(t["salt"], 32)):
        return "malformed opening"

    def values_ok(x: Any) -> bool:
        return (isinstance(x, list) and len(x) == 2 and _is_list(x[0], TOP_VALUES, lambda i: _is_int(i, 0, 2**31))
                and len(set(x[0])) == TOP_VALUES and _is_list(x[1], TOP_VALUES, lambda c: _is_int(c, -10**9, 10**9)))
    return "" if _is_list(t["values"], len(v) - v.count(ABSTAIN), values_ok) else "malformed opening"


def tx_id(kind: str, t: dict[str, Any]) -> str:
    job_part = f":{t['job']}" if kind == "drawn_reveal" else ""
    return hashlib.sha256(f"{kind}:{t['address']}:{t['round']}{job_part}".encode()).hexdigest()


def batch_id(b: dict[str, Any]) -> str:
    return tx_id("drawn_batch", b)


def _alike(a: list[list[int]], b: list[list[int]]) -> bool:
    """Whether two checkers' own numbers come from the same model and answer."""
    x, y = dict(zip(*a)), dict(zip(*b))
    both = set(x) & set(y)
    return len(both) * 2 > TOP_VALUES and sum(abs(x[i] - y[i]) for i in both) <= DRAWN_CHECK_TOLERANCE * len(both)


def check_in_block(batches: list[Any], height: int, seed_at: Callable[[int], str], stamps: bool = True) -> str:
    """What can be said about a block's batches from the blocks alone. What
    needs the state (`DrawnBook.refusal`) shows when the block is applied.
    `stamps` False: stamps this node, or a checkpoint, already vouches for."""
    if not batches:
        return ""
    rnd = open_round(height)
    if rnd is None:
        return "no round takes batches"
    if len(batches) > MAX_BATCHES_PER_BLOCK:
        return "too many batches in one block"
    seen = set()
    for b in batches:
        err = malformed(b)
        if err:
            return err
        if b["round"] != rnd:
            return "that round takes no batches now"
        if b["address"] in seen:
            return "two batches from one address"
        seen.add(b["address"])
    stamped = [b for b in batches if b["stamp"]]
    if len(stamped) > MAX_STAMPS_PER_BLOCK:
        return "too many stamps in one block"
    if stamps and stamped:
        seed = seed_at(start_of(rnd))
        if not all(stamp_ok(seed, b["address"], b["stamp"], DRAWN_STAMP_N) for b in stamped):
            return "a stamp isn't worth the tries it states"
    return ""


def extra_job_atoms(rnd: int, batches: dict[str, dict[str, Any]], picks: list[tuple[str, int]], paid: int,
                    undecided: int) -> int:
    """What one more token of computing would have earned a miner in a round, in
    atoms. Less than pay divided by jobs, for two reasons: a batch whose whole
    deposit was drawn gains nothing from more jobs, and a miner that holds a
    share s of the jobs mostly competes with itself (it gains 1 - s of the
    average; taken over all of them, by size). Batches with a stamp don't
    count: one job wins them as much as a thousand."""
    drawn = Counter(a for a, _ in picks)
    room = {a: b["n"] for a, b in batches.items() if drawn[a] < b["stakes"]}
    total = sum(room.values())
    if not total or not paid:
        return 0
    each = pick_atoms(rnd) - pick_atoms(rnd) * CHECKER_SHARE_PERCENT // 100
    others = total * total - sum(n * n for n in room.values())
    return sum(drawn[a] for a in room) * each * paid * others // ((paid + undecided) * total**3 * JOB_TOKENS)


def _number(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest(), "big")


def draw(batches: dict[str, dict[str, Any]], seed: str) -> list[tuple[str, int]]:
    """The (address, job) pairs to check. Batches with a deposit are drawn by
    their number of jobs, each at most `stakes` times; batches with a stamp at
    most once each, all alike. Picks one way can't use go to the other."""
    stamped = [a for a in batches if not batches[a]["stakes"]]
    room = {a: batches[a]["stakes"] for a in sorted(batches) if batches[a]["stakes"]}
    for_deposits = DRAWN_PICKS - min(DRAWN_OPEN_PICKS, len(stamped))
    counts: dict[str, int] = {}
    total = sum(batches[a]["n"] for a in room)
    for k in range(for_deposits):
        if not room:
            break
        at = _number(f"{seed}|drawn-batch|{k}") % total
        for a in room:
            at -= batches[a]["n"]
            if at < 0:
                break
        counts[a] = counts.get(a, 0) + 1
        room[a] -= 1
        if not room[a]:
            del room[a]
            total -= batches[a]["n"]
    left = DRAWN_PICKS - sum(counts.values())
    for a in sorted(stamped, key=lambda a: (_number(f"{seed}|drawn-stamp|{a}"), a))[:left]:
        counts[a] = 1
    picks: list[tuple[str, int]] = []
    for a in sorted(counts):
        jobs: set[int] = set()
        k = 0
        while len(jobs) < counts[a]:
            jobs.add(_number(f"{seed}|drawn-job|{a}|{k}") % batches[a]["n"])
            k += 1
        picks.extend((a, i) for i in sorted(jobs))
    return picks


class DrawnBook:
    """The state behind all of it, after the blocks applied so far."""

    def __init__(self) -> None:
        self.keys: dict[str, tuple[str, int, int]] = {}  # address -> (mining key, most atoms a round, epoch)
        self.rounds: dict[int, dict[str, dict[str, Any]]] = {}  # not settled yet: address -> n, root, stakes
        self.picks: dict[int, list[tuple[str, int]]] = {}
        # Once drawn: seed (of the draw), start (start checkers in force), seats (checkers of
        # each pick), reveals (pick number -> reveal), sheets (checker -> commitment), opened
        # (checker -> pick number -> (verdict, own numbers)).
        self.checks: dict[int, dict[str, Any]] = {}
        self.passed: dict[int, dict[str, int]] = {}  # round -> address -> picks that passed
        # Not needed by any rule, for prices and explorers: a settled round -> its batches,
        # jobs and what one more token would have earned. And all these jobs so far.
        self.settled: dict[int, dict[str, int]] = {}
        self.minted_atoms = self.burned_atoms = 0
        self.tries = DRAWN_STAMP_MIN_TRIES  # what a stamp must be worth in the round taking batches

    def copy(self) -> "DrawnBook":
        c = DrawnBook()
        c.keys, c.picks, c.passed, c.tries = dict(self.keys), dict(self.picks), dict(self.passed), self.tries
        c.settled, c.minted_atoms, c.burned_atoms = dict(self.settled), self.minted_atoms, self.burned_atoms
        c.rounds = {r: dict(b) for r, b in self.rounds.items()}  # a recorded batch never changes
        c.checks = {r: {k: dict(v) if isinstance(v, dict) else v for k, v in x.items()} for r, x in self.checks.items()}
        return c

    def locked_atoms(self, address: str | None = None) -> int:
        return sum(b["stakes"] * stake_atoms(r) for r, batches in self.rounds.items()
                   for a, b in batches.items() if address in (None, a))

    def seats(self, rnd: int) -> int:
        return sum(not b["stakes"] for b in self.rounds.get(rnd, {}).values())

    def _key(self, address: str, reg: dict[str, Any] | None) -> tuple[tuple[str, int, int] | None, str]:
        """(the mining key in force once `reg` counts, why it can't)."""
        key = self.keys.get(address)
        if reg is not None:
            if key is not None and reg["epoch"] <= key[2]:
                return None, "a new mining key needs a higher epoch"
            if not registration_ok(address, reg):
                return None, "the address did not authorise this mining key"
            key = (reg["pubkey"], reg["max_deposit_atoms"], reg["epoch"])
        return key, "" if key is not None else "that address has no mining key registered"

    def refusal(self, b: dict[str, Any], height: int, seed: str) -> str:
        """Why a well-formed batch may not go into block `height`, balance aside. '' if it may."""
        a = b["address"]
        if b["round"] != open_round(height):
            return "that round takes no batches now"
        if a in self.rounds.get(b["round"], {}):
            return "that address already handed in a batch this round"
        if b["stamp"]:
            if b["stamp"]["tries"] != self.tries:
                return f"a stamp must be worth {self.tries} tries this round"
            if self.seats(b["round"]) >= DRAWN_OPEN_SEATS:
                return "every seat without a deposit is taken this round"
        key, err = self._key(a, b["reg"])
        if key is None:
            return err
        if b["stakes"] * stake_atoms(b["round"]) > key[1]:
            return "a larger deposit than the address allowed its mining key"
        if not verify(key[0], batch_message(b, seed), b["sig"]):
            return "bad signature"
        return ""

    def _register(self, address: str, reg: dict[str, Any] | None) -> None:
        if reg is not None:
            self.keys[address] = (reg["pubkey"], reg["max_deposit_atoms"], reg["epoch"])

    def record(self, b: dict[str, Any]) -> None:
        self._register(b["address"], b["reg"])
        self.rounds.setdefault(b["round"], {})[b["address"]] = {k: b[k] for k in ("n", "root", "stakes")}

    def assigned(self, rnd: int, checker: str) -> list[int]:
        """The numbers of the picks a checker has a seat on that were revealed, in order.
        Final once reveals are over, which is when sheets start."""
        c = self.checks.get(rnd) or {"seats": [], "reveals": {}}
        return [p for p, seats in enumerate(c["seats"]) if checker in seats and p in c["reveals"]]

    def proof_refusal(self, kind: str, t: dict[str, Any], height: int) -> str:
        """Why a well-formed reveal, sheet or opening may not go into block `height`."""
        a, rnd, c = t["address"], t["round"], self.checks.get(t["round"])
        first, last = {"drawn_reveal": REVEALS, "drawn_sheet": SHEETS, "drawn_open": OPENINGS}[kind]
        if c is None or not first <= height - start_of(rnd) <= last:
            return "that round doesn't take these now"
        if kind == "drawn_reveal":
            if (a, t["job"]) not in self.picks[rnd]:
                return "that job wasn't picked"
            if self.picks[rnd].index((a, t["job"])) in c["reveals"]:
                return "already revealed"
            batch, root = self.rounds[rnd][a], trace_root(t["tokens"], t["leaves_root"])
            if len(t["proof"]) != (batch["n"] - 1).bit_length() \
                    or not merkle_verify(root, t["job"], t["proof"], batch["root"]):
                return "it isn't the job the batch committed to"
            at = positions(c["seed"], a, t["job"])[0]
            shown = {**t, "positions": at, "leaves": [{**x, "position": p} for x, p in zip(t["leaves"], at)]}
            return check_reveal(shown, root, JOB_TOKENS, at, JOB_TEMPERATURE, job(c["job_seed"], a, t["job"])["sample_seed"])
        if kind == "drawn_sheet":
            if not self.assigned(rnd, a):
                return "that address has nothing to check this round"
            if a in c["sheets"]:
                return "already handed in"
            key, err = self._key(a, t["reg"])
            if key is None:
                return err
            return "" if verify(key[0], sheet_message(t, c["seed"]), t["sig"]) else "bad signature"
        if a in c["opened"]:
            return "already opened"
        if c["sheets"].get(a) != sheet_commit(t, c["seed"]):
            return "it isn't what the sheet committed to"
        return "" if len(t["verdicts"]) == len(self.assigned(rnd, a)) else "one verdict per assigned pick"

    def record_proof(self, kind: str, t: dict[str, Any]) -> None:
        a, rnd = t["address"], t["round"]
        c = self.checks[rnd]
        if kind == "drawn_reveal":
            c["reveals"][self.picks[rnd].index((a, t["job"]))] = t
        elif kind == "drawn_sheet":
            self._register(a, t["reg"])
            c["sheets"][a] = t["commit"]
        else:
            values = iter(t["values"])
            c["opened"][a] = {p: (v, next(values)) for p, v in zip(self.assigned(rnd, a), t["verdicts"]) if v != ABSTAIN}

    def outcome(self, rnd: int, p: int) -> tuple[str, list[str]]:
        """(paid | failed | silent | undecided, the checkers who earn their part) for a pick."""
        c = self.checks[rnd]
        if p not in c["reveals"]:
            return "silent", []
        seats = c["seats"][p]
        if not c["start"] and len(seats) < 3:
            return "undecided", []
        votes = {a: c["opened"][a][p] for a in seats if p in c["opened"].get(a, {})}
        for verdict, name in ((MATCH, "paid"), (MISMATCH, "failed")):
            same = [a for a in seats if a in votes and votes[a][0] == verdict]
            if len(same) >= needed(len(seats)) and (not c["start"] or set(same) & set(c["start"])):
                def earns(a: str) -> bool:
                    others = [_alike(votes[a][1], votes[o][1]) for o in same if o != a]
                    return 2 * sum(others) >= len(others)
                return name, [a for a in same if earns(a)]
        return "undecided", []

    def settle(self, height: int) -> tuple[dict[str, int], dict[str, Any] | None]:
        """Close the round that ends with block `height`: (address -> atoms of deposit that
        come back, the `drawn_pay` entry the block must carry, None if no job was picked)."""
        rnd = round_at(height, SETTLE_AT)
        if rnd is None:
            return {}, None
        for past in (self.passed, self.settled):
            for old in [r for r in past if r <= rnd - HOLDER_ROUNDS]:
                del past[old]
        batches, picks = self.rounds.pop(rnd, {}), self.picks.get(rnd) or []
        self.settled[rnd] = note = {
            "batches": len(batches), "with_deposit": sum(b["stakes"] > 0 for b in batches.values()),
            "jobs": sum(b["n"] for b in batches.values()), "picks": len(picks),
            "paid": 0, "failed": 0, "silent": 0, "undecided": 0,
            "minted_atoms": 0, "burned_atoms": 0, "extra_token_atoms": 0}
        back = {a: b["stakes"] * stake_atoms(rnd) for a, b in batches.items() if b["stakes"]}
        if not picks:
            self.picks.pop(rnd, None)
            self.checks.pop(rnd, None)
            return back, None
        each = pick_atoms(rnd)
        for_checkers = each * CHECKER_SHARE_PERCENT // 100
        pay: dict[str, int] = {}
        passed: dict[str, int] = {}
        counts = {"paid": 0, "failed": 0, "silent": 0, "undecided": 0}
        burned = 0
        for p, (a, _) in enumerate(picks):
            result, checkers = self.outcome(rnd, p)
            counts[result] += 1
            if result == "paid":
                pay[a] = pay.get(a, 0) + each - for_checkers
                passed[a] = passed.get(a, 0) + 1
            elif result in ("failed", "silent") and a in back:
                back[a] -= stake_atoms(rnd)
                burned += stake_atoms(rnd)
            for c in checkers:  # an absent checker's part is never minted
                pay[c] = pay.get(c, 0) + for_checkers // len(self.checks[rnd]["seats"][p])
        if passed:
            self.passed[rnd] = passed
        note.update(counts, minted_atoms=sum(pay.values()), burned_atoms=burned,
                    extra_token_atoms=extra_job_atoms(rnd, batches, picks, counts["paid"], counts["undecided"]))
        self.minted_atoms += sum(pay.values())
        self.burned_atoms += burned
        del self.picks[rnd], self.checks[rnd]
        return back, {"round": rnd, "pay": [[a, pay[a]] for a in sorted(pay) if pay[a]], "burned_atoms": burned, **counts}

    def token_atoms(self) -> int:
        """What one more token of these jobs earns a miner now: the middle of
        the last PAY_ROUNDS rounds, so one odd round doesn't move it. A
        missing round counts as nothing."""
        last = max(self.settled, default=-1)
        return sorted(self.settled.get(last - k, {}).get("extra_token_atoms", 0) for k in range(PAY_ROUNDS))[PAY_ROUNDS // 2]

    def _seat(self, rnd: int, height: int, seed: str) -> list[list[str]]:
        """Who checks each pick: up to CHECKERS of those whose own picks passed
        lately, by how many, never the pick's miner. While there are start
        checkers, one of them has one of the seats."""
        holders: dict[str, int] = {}
        for counts in self.passed.values():
            for a, n in counts.items():
                holders[a] = holders.get(a, 0) + n
        start, out = start_checkers(height), []
        for a, i in self.picks[rnd]:
            key = f"{seed}|drawn-checkers|{a}|{i}"
            first = weighted_rank({s: 1 for s in start if s != a}, key + "|start", 1)
            pool = {h: n for h, n in holders.items() if h != a and h not in start}
            out.append(first + weighted_rank(pool, key, CHECKERS - len(first)))
        return out

    def after_block(self, height: int, seed_at: Callable[[int], str]) -> None:
        """What block `height` decides once all of it is applied."""
        closed = round_at(height, LAST_BATCH)
        if closed is not None:
            full = self.seats(closed) >= DRAWN_OPEN_SEATS
            self.tries = (min(DRAWN_STAMP_MAX_TRIES, self.tries * 2) if full
                          else max(DRAWN_STAMP_MIN_TRIES, self.tries // 2))
        rnd = round_at(height, PICK_AT)
        if rnd is not None:
            seed = seed_at(height)
            self.picks[rnd] = draw(self.rounds.get(rnd, {}), seed)
            self.checks[rnd] = {"seed": seed, "job_seed": seed_at(start_of(rnd)), "start": start_checkers(height),
                                "seats": self._seat(rnd, height, seed), "reveals": {}, "sheets": {}, "opened": {}}
