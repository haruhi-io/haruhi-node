"""The miner's side of the chain's own jobs (docs/DRAWN-JOBS.md): compute them
when nobody asks for anything, hand in one batch a round, reveal the picked
ones, and check other miners' picks when the chain gives this address a seat.

It does nothing until the chain says a round is open, so it can ship before
the rules are on.

What must survive a restart is on disk before it is sent: every computed
trace, the signed batch, and a checker's opening. A batch that was handed in
and can't be revealed loses its deposit.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import os
import secrets
import threading
import zlib
from array import array
from pathlib import Path
from typing import Any, Callable, Sequence

from proto import drawn as rules
from proto.drawn import JOB_TEMPERATURE, JOB_TOKENS, LAST_BATCH, OPENINGS, REVEALS, ROUND_BLOCKS, SETTLE_AT, SHEETS
from proto.signing import sign_with
from proto.trace import TOP_K, Trace, compare_logits
from proto.units import ATOMS_PER_COIN

ROW = 4 * JOB_TOKENS * (1 + 2 * TOP_K)  # a trace on disk: tokens, ids, logits
RECORD = ROW + 4  # and a checksum
STAMP_JOBS = 4  # a batch without a deposit takes one pick however many jobs it holds
HAND_IN_EARLY = 4  # blocks kept free before the last one that takes batches
HAND_IN_SPREAD = 8  # miners spread their batches over this many blocks
SHEET_EARLY = 5  # the same for a checker still replaying
KEEP_AFTER = 20  # blocks a settled round is kept, in case of a reorg


class ModelRunner:
    """The chain's own jobs on this miner's model, behind real requests."""

    def __init__(self, worker: Any) -> None:
        self.worker = worker

    @property
    def ready(self) -> bool:
        return self.worker._engine is not None  # N_PARALLEL=1 keeps no traces

    @property
    def parallel(self) -> int:
        return self.worker.parallel

    @property
    def n_vocab(self) -> int:
        return self.worker._engine.n_vocab

    def holds(self, sha256: str) -> bool:
        from miner.capacity import model_file_sha256

        return self.ready and model_file_sha256(self.worker.model_path) == sha256

    def _tokens(self, prompt: str) -> list[int]:
        from proto.schemas import InferenceJob, prompt_from_messages

        chat = prompt_from_messages(rules.job_messages(prompt))
        return self.worker._prompt_tokens(InferenceJob(model_id=self.worker.model_id, prompt=chat))[0]

    def _when_idle(self, call: Callable[[], Any]) -> Any:
        from miner.batch_engine import Preempted

        while True:
            try:
                return call()
            except Preempted:
                continue  # it waits in the engine until nobody asks for anything

    def run(self, prompt: str, sample_seed: int) -> Trace:
        tokens = self._tokens(prompt)
        return self._when_idle(lambda: self.worker._engine.generate(
            tokens, JOB_TOKENS, temperature=JOB_TEMPERATURE, job_seed=sample_seed, no_end=True, background=True)).trace

    def logits(self, prompt: str, answer: Sequence[int], positions: Sequence[int]) -> dict[int, Any]:
        from miner.batch_engine import penalize

        engine, tokens = self.worker._engine, self._tokens(prompt)
        got = self._when_idle(lambda: engine.logits_at(tokens, list(answer), list(positions), background=True))
        return {p: penalize(v, engine.not_end) for p, v in got.items()}

    def tolerances(self, model_id: str) -> tuple[float, float]:
        from miner.worker import registry_flags
        from proto.trace import model_tolerances

        return model_tolerances(registry_flags(model_id))


def check_pick(runner: Any, job_seed: str, pick_seed: str, address: str, job: int, reveal: dict[str, Any],
               model_id: str) -> tuple[str, list[list[int]]]:
    """(verdict, this checker's own numbers) for a revealed pick. The chain has
    already checked that the reveal opens the batch and obeys the sampling rule."""
    prompt = rules.job(job_seed, address, job)["prompt"]
    at, own = rules.positions(pick_seed, address, job)
    known = [t if 0 <= t < runner.n_vocab else 0 for t in reveal["tokens"]]  # the same stand-in for every checker
    mine = runner.logits(prompt, known, [*at, own])
    tol, mean = runner.tolerances(model_id)
    good = known == reveal["tokens"] and not any(
        compare_logits(leaf["ids"], leaf["logits"], mine[p], tol, mean) for leaf, p in zip(reveal["leaves"], at))
    return rules.MATCH if good else rules.MISMATCH, rules.own_values(mine[own])


def _write(path: Path, body: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(body, f)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


class TraceFile:
    """A round's traces on disk, one record per job number, and their roots in memory."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.roots: dict[int, str] = {}
        self._lock = threading.Lock()
        self._f = open(path, "r+b" if path.exists() else "w+b")  # noqa: SIM115 - open as long as the round

    def load(self) -> None:
        """Find what an earlier run computed. A record cut off by a crash fails its checksum."""
        for i in range(os.fstat(self._f.fileno()).st_size // RECORD):
            trace = self.read(i)
            if trace is not None:
                self.roots[i] = trace.root()

    def put(self, i: int, trace: Trace) -> None:
        if len(trace) != JOB_TOKENS:
            raise ValueError(f"an answer of {len(trace)} tokens instead of {JOB_TOKENS}")
        row = array("i", trace.tokens).tobytes()
        row += b"".join(a.tobytes() for a in trace._ids) + b"".join(a.tobytes() for a in trace._logits)
        root = trace.root()
        with self._lock:
            self._f.seek(i * RECORD)
            self._f.write(row + zlib.crc32(row).to_bytes(4, "big"))
            self.roots[i] = root

    def read(self, i: int) -> Trace | None:
        with self._lock:
            self._f.seek(i * RECORD)
            raw = self._f.read(RECORD)
        row = raw[:ROW]
        if len(raw) != RECORD or zlib.crc32(row) != int.from_bytes(raw[ROW:], "big") or not any(row):
            return None
        ints, floats = array("i"), array("f")
        ints.frombytes(row[: 4 * JOB_TOKENS * (1 + TOP_K)])
        floats.frombytes(row[4 * JOB_TOKENS * (1 + TOP_K):])
        trace = Trace()
        for k in range(JOB_TOKENS):
            at = JOB_TOKENS + k * TOP_K
            trace.add(ints[k], ints[at:at + TOP_K], floats[k * TOP_K:(k + 1) * TOP_K])
        return trace

    def count(self) -> int:
        """Jobs from number 0 on without a gap: what a batch can claim."""
        n = 0
        while n in self.roots:
            n += 1
        return n

    def sync(self) -> None:
        with self._lock:
            self._f.flush()
            os.fsync(self._f.fileno())

    def close(self, delete: bool = False) -> None:
        with self._lock:
            self._f.close()
        if delete:
            self.path.unlink(missing_ok=True)


class Round:
    """This miner's part of one round."""

    def __init__(self, folder: Path, rnd: int, seed: str, start: int, model_id: str, sha256: str) -> None:
        self.rnd, self.seed, self.start, self.model_id, self.sha256 = rnd, seed, start, model_id, sha256
        name = f"round-{rnd}-{hashlib.sha256(seed.encode()).hexdigest()[:16]}"
        self.meta = folder / f"{name}.json"
        self.traces = TraceFile(folder / f"{name}.bin")
        self.batch: dict[str, Any] | None = None  # signed: never replaced by another
        self.roots: list[str] = []  # of the batch
        self.stamp: dict[str, int] | None = None
        self.by_stamp: bool | None = None  # no coins for a deposit; None until looked up
        self.stamping = False
        self.over = False  # nothing more to compute or hand in
        self.done = False  # its reveals are in, or it is too late for them
        self._next = 0
        self._again: list[int] = []

    @classmethod
    def load(cls, meta: Path) -> "Round":
        d = json.loads(meta.read_text("utf-8"))
        r = cls(meta.parent, d["round"], d["seed"], d["start"], d["model_id"], d["sha256"])
        r.batch, r.roots, r.stamp = d["batch"], d["roots"], d["stamp"]
        r.over = r.batch is not None
        if not r.over:
            r.traces.load()
        return r

    def save(self) -> None:
        _write(self.meta, {"round": self.rnd, "seed": self.seed, "start": self.start, "model_id": self.model_id,
                           "sha256": self.sha256, "batch": self.batch, "roots": self.roots, "stamp": self.stamp})

    def take(self, most: int) -> int | None:
        """The lowest job number nobody has computed or is computing. Caller holds the lock."""
        if self._again:
            return heapq.heappop(self._again)
        while self._next in self.traces.roots:
            self._next += 1
        if self._next >= most:
            return None
        self._next += 1
        return self._next - 1

    def give_back(self, i: int) -> None:
        heapq.heappush(self._again, i)

    def drop(self) -> None:
        self.over = True
        self.traces.close(delete=True)
        self.meta.unlink(missing_ok=True)


class Check:
    """This address's seats in one round."""

    def __init__(self, path: Path, rnd: int, info: dict[str, Any]) -> None:
        self.path, self.rnd, self.info = path, rnd, info
        self.found: dict[tuple[str, int], tuple[str, list[list[int]]]] = {}
        self.taken: set[tuple[str, int]] = set()
        self.picks: list[tuple[str, int]] = []
        self.opening: dict[str, Any] | None = None
        self.opened = False
        if path.exists():
            d = json.loads(path.read_text("utf-8"))
            self.opening, self.picks = d["opening"], [(a, int(i)) for a, i in d["picks"]]

    def save(self) -> None:
        _write(self.path, {"round": self.rnd, "opening": self.opening, "picks": self.picks})


class DrawnWork:
    """`step()` talks to the chain, `check_one()` and `compute_one()` use the model.

    `mining_key`: signs batches and sheets. `address_key`: authorises it, when
    this machine holds it; otherwise `reg`, made with `python -m wallet authorize-drawn`."""

    def __init__(self, runner: Any, address: str, mining_key: Any, chains: list[str], folder: Path, *,
                 address_key: Any = None, reg: dict[str, Any] | None = None, http: Any = None, compute: bool = True,
                 mine: bool = True,
                 deposit_percent: int = 0, max_deposit_atoms: int = 300 * ATOMS_PER_COIN,
                 disk_bytes: int = 2 * 10**9, log: Callable[[str], None] = print) -> None:
        self.runner, self.address, self.key = runner, address, mining_key
        self.pubkey = sign_with(mining_key, b"")[0]
        self.address_key, self.reg = address_key, reg
        self.chains = list(dict.fromkeys(c.rstrip("/") for c in chains if c))
        self.http = http
        if http is None:
            import httpx

            self.http = httpx.Client(timeout=20)
        self.compute = compute  # False: the model stays unused, only reveals and openings go out
        self.mine = mine  # False: checks others, computes nothing of its own (miner/checker.py)
        self.deposit_percent, self.max_deposit = max(0, min(100, int(deposit_percent))), int(max_deposit_atoms)
        self.max_jobs = max(1, min(rules.MAX_JOBS, disk_bytes // (4 * RECORD)))  # about four rounds at a time
        self.log = log  # deposits are off unless the owner turns them on: they lock coins
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._said: set[str] = set()
        self.rounds: dict[str, Round] = {}  # by seed: a reorg gives a round other jobs
        self.checks: dict[tuple[int, str], Check] = {}
        self.target: Round | None = None  # what is computed now
        self.jobs_done = 0
        for meta in sorted(self.folder.glob("round-*.json")):
            try:
                r = Round.load(meta)
                self.rounds[r.seed] = r
            except (OSError, ValueError, KeyError) as exc:
                self.log(f"[miner] can't read {meta.name}: {exc}")

    # ---- what the dashboard and the launcher ask

    def pending(self) -> int:
        """Rounds that still need this miner running: a missed reveal costs the deposit."""
        with self._lock:
            return (sum(r.batch is not None and not r.done for r in self.rounds.values())
                    + sum(c.opening is not None and not c.opened for c in self.checks.values()))

    def _say(self, text: str) -> None:
        """A line that would otherwise repeat every step."""
        if text not in self._said:
            self._said.add(text)
            self.log(f"[miner] {text}")

    # ---- the chain

    def _get(self, chain: str, path: str) -> dict[str, Any] | None:
        try:
            r = self.http.get(chain + path)
            body = r.json() if r.status_code == 200 else None
            return body if isinstance(body, dict) else None
        except Exception:  # noqa: BLE001 - that node is down or answering nonsense
            return None

    def _post(self, path: str, body: dict[str, Any]) -> bool:
        """To every node: one that drops it can't cost a deposit."""
        taken, why = False, ""
        for chain in self.chains:
            try:
                r = self.http.post(chain + path, json=body)
                taken = taken or r.status_code == 200
                why = why if r.status_code in (200, 409) else f"{r.status_code} {r.text[:200]}"
            except Exception as exc:  # noqa: BLE001
                why = type(exc).__name__
        if not taken and why:
            self._say(f"the chain's own jobs: {path} not taken: {why}")
        return taken

    def step(self) -> None:
        chain, info = next(((c, i) for c in self.chains if (i := self._get(c, "/drawn")) and "next_height" in i), ("", None))
        if info is None:
            return
        self._clean(int(info["next_height"]))
        self._aim(info)
        with self._lock:
            mine = [r for r in self.rounds.values() if r.batch is not None]
        for r in mine:
            self._look_after(r)
        r = self.target
        if r is not None and info.get("open") and info["seed"] == r.seed:
            self._hand_in(r, info, chain)
        self._look_at_seats(info)

    def _clean(self, height: int) -> None:
        with self._lock:
            for seed, r in list(self.rounds.items()):
                past = height - r.start
                if past > SETTLE_AT + KEEP_AFTER or (r.batch is None and past > LAST_BATCH):
                    if r is self.target:
                        self.target = None
                    r.drop()
                    del self.rounds[seed]
            for key, c in list(self.checks.items()):
                if height - c.info["start"] > OPENINGS[1] + KEEP_AFTER:
                    c.path.unlink(missing_ok=True)
                    del self.checks[key]

    # ---- mining

    def _aim(self, info: dict[str, Any]) -> None:
        """Compute for the round that takes batches until ours is in, then for the next."""
        if not (self.compute and self.mine):
            return
        if self.address in (info.get("start_checkers") or []):
            return self._say("this address is a start checker, so it doesn't mine the chain's own jobs")
        if self.deposit_percent == 0:
            self._say("computing the chain's own jobs while nobody asks for anything, at most one paid an hour. With "
                      "DRAWN_DEPOSIT_PERCENT set it can win more, by locking that part of your coins for about 3 hours "
                      "at a time; an answer that fails its check or isn't revealed in time costs 90% of its pay")
        for part in ((info if info.get("open") else None), info.get("next")):
            if not part:
                continue
            if not self.runner.holds(part["model_sha256"]):
                self._say(f"the chain's own jobs use {part['model_id']}, which this miner doesn't run")
                continue
            with self._lock:
                r = self.rounds.get(part["seed"])
                if r is None:
                    r = Round(self.folder, int(part["round"]), part["seed"], int(part["start_height"]),
                              part["model_id"], part["model_sha256"])
                    r.save()
                    self.rounds[r.seed] = r
                if not r.over:
                    self.target = r
                    return
        with self._lock:
            self.target = None

    def compute_one(self) -> bool:
        """Compute the next job of the round aimed at. False if there is none."""
        with self._lock:
            r = self.target
            if r is None or r.over:
                return False
            i = r.take(STAMP_JOBS if r.by_stamp else self.max_jobs)
        if i is None:
            return False
        try:
            j = rules.job(r.seed, self.address, i)
            trace = self.runner.run(j["prompt"], j["sample_seed"])
            with self._lock:
                if not r.over:
                    r.traces.put(i, trace)
                    self.jobs_done += 1
        except Exception:
            with self._lock:
                r.give_back(i)
            raise
        return True

    def _free_atoms(self, chain: str) -> int | None:
        balance = self._get(chain, f"/wallet/balance/{self.address}")
        nonce = self._get(chain, f"/wallet/nonce/{self.address}")
        if balance is None or nonce is None:
            return None  # not the same as having none
        return max(0, int(balance.get("atoms") or 0) - int(nonce.get("pending_spend_atoms") or 0))

    def _registration(self, chain: str) -> tuple[dict[str, Any] | None, int] | None:
        """(what to register with the next batch or sheet, the most this key
        may put up a round), or None if the address hasn't authorised it."""
        have = self._get(chain, f"/drawn/address/{self.address}")
        if have is None:
            return None
        same = have.get("pubkey") == self.pubkey
        if self.address_key is None:
            if self.reg and self.reg["pubkey"] == self.pubkey and (have["epoch"] is None or self.reg["epoch"] > have["epoch"]):
                return self.reg, int(self.reg["max_deposit_atoms"])
            if same:
                return None, int(have["max_deposit_atoms"])
            self._say("the payout key isn't on this machine and DRAWN_AUTH doesn't authorise this miner: it can't "
                      "take part in the chain's own jobs")
            return None
        if same and have["max_deposit_atoms"] == self.max_deposit:
            return None, self.max_deposit
        epoch = 0 if have["epoch"] is None else int(have["epoch"]) + 1
        return rules.registration(self.address_key, self.key, self.max_deposit, epoch), self.max_deposit

    def _stakes(self, info: dict[str, Any], n: int, free: int, most: int, fee: int) -> int:
        """How many picks to put a deposit behind: about as many as this many
        jobs will win, and no more coins than allowed. One is worth it with
        any balance that covers it."""
        unit = int(info["stake_atoms"])
        spend = min(free - fee, most)
        can = min(spend // unit, max(1, min(free * self.deposit_percent // 100, spend) // unit)) if spend >= unit else 0
        if self.deposit_percent == 0:
            can = 0
        expect = int(info["picks"]) * n / (n + int(info["claimed"]))
        return max(0, min(can, n, int(info["picks"]), math.ceil(expect + 2 * math.sqrt(expect)) + 1))

    def _hand_in(self, r: Round, info: dict[str, Any], chain: str) -> None:
        offset = int(info["next_height"]) - r.start
        spread = int(hashlib.sha256(f"{r.seed}|{self.address}".encode()).hexdigest(), 16) % HAND_IN_SPREAD
        due = offset >= LAST_BATCH - HAND_IN_EARLY - spread
        with self._lock:
            n = r.traces.count()
        if r.by_stamp is not None and not (due or (r.by_stamp and r.stamp)):
            return  # nothing to decide yet
        got, free = self._registration(chain), self._free_atoms(chain)
        if got is None or free is None:
            return
        reg, most = got
        fee = int(info["fee_atoms"]) * (3 if reg else 1)
        stakes = self._stakes(info, max(1, n), free, most, fee)
        r.by_stamp = stakes == 0
        if r.by_stamp and r.stamp is None:
            if info["stamp"]["seats_left"] <= 0:
                self._say(f"no deposit and no free seat left in round {r.rnd} of the chain's own jobs")
            elif not r.stamping:
                r.stamping = True
                threading.Thread(target=self._stamp, args=(r, info["stamp"]["tries"], info["stamp"]["n"]),
                                 name="stamp", daemon=True).start()
            return
        if not n or not (due or r.by_stamp):
            return
        with self._lock:
            r.over = True  # what is still being computed is too late
            n = r.traces.count()
            r.roots = [r.traces.roots[i] for i in range(n)]
        r.traces.sync()
        r.batch = rules.sign_batch(self.key, r.seed, address=self.address, round=r.rnd, n=n, stakes=min(stakes, n),
                                   stamp=r.stamp if not stakes else None, reg=reg, root=rules.batch_root(r.roots))
        r.save()  # before anyone sees it
        if self._post("/drawn/batch", r.batch):
            backed = f"{stakes} deposit(s), {stakes * int(info['stake_atoms']) / ATOMS_PER_COIN:g} HRH" if stakes else "a stamp"
            self.log(f"[miner] handed in {n} of the chain's own jobs for round {r.rnd}, with {backed}")

    def _stamp(self, r: Round, tries: int, memory_n: int) -> None:
        nonce = 0
        while not self._stop.is_set() and not r.over and r.by_stamp:
            stamp = {"nonce": nonce, "tries": int(tries)}
            if rules.stamp_ok(r.seed, self.address, stamp, memory_n):
                with self._lock:
                    if not r.over:
                        r.stamp = stamp
                        r.save()
                break
            nonce += 1
        r.stamping = False

    def _look_after(self, r: Round) -> None:
        """Get a signed batch into a block, then its picked jobs revealed."""
        finished = []
        for chain in self.chains:
            m = self._get(chain, f"/drawn/miner/{r.rnd}/{self.address}")
            if m is None:
                continue
            offset = int(m["next_height"]) - r.start
            finished.append(offset > REVEALS[1] or bool(m["pick_seed"]) and all(p["revealed"] for p in m["picks"]))
            if m["batch"] is None:
                if offset <= LAST_BATCH and not m["waiting"]:
                    if r.batch["reg"] and (self._get(chain, f"/drawn/address/{self.address}") or {}).get("pubkey") == self.pubkey:
                        # Registered meanwhile, by a checker's sheet. The same batch without it.
                        r.batch = rules.sign_batch(self.key, r.seed, reg=None, **{
                            k: r.batch[k] for k in ("address", "round", "n", "root", "stakes", "stamp")})
                        r.save()
                    self._post("/drawn/batch", r.batch)
                continue
            if m["batch"]["root"] != r.batch["root"]:
                self._say(f"round {r.rnd}: another miner handed in a batch for {self.address}. "
                          "Give each miner an address of its own")
                continue
            if not m["pick_seed"] or not REVEALS[0] <= offset <= REVEALS[1]:
                continue
            for p in m["picks"]:
                trace = None if p["revealed"] else r.traces.read(p["job"])
                if trace is not None:
                    self._post("/drawn/proof", {"drawn_reveal": rules.make_reveal(
                        r.rnd, self.address, p["job"], trace, r.roots, m["pick_seed"])})
                elif not p["revealed"]:
                    self._say(f"round {r.rnd}: the answer to picked job {p['job']} is missing or damaged on disk")
        r.done = bool(finished) and all(finished)

    # ---- checking

    def _look_at_seats(self, info: dict[str, Any]) -> None:
        if not info.get("open"):
            return
        for rnd in range(max(0, int(info["round"]) - 2), int(info["round"])):  # the rounds being checked now
            start = int(info["start_height"]) - ROUND_BLOCKS * (int(info["round"]) - rnd)
            for chain in self.chains:
                seats = self._get(chain, f"/drawn/checker/{rnd}/{self.address}")
                if seats is not None and seats.get("pick_seed"):
                    self._seats(rnd, {**seats, "start": start}, chain)
                    break

    def _seats(self, rnd: int, seats: dict[str, Any], chain: str) -> None:
        offset = int(seats["next_height"]) - seats["start"]
        picks = [(p["address"], int(p["job"])) for p in seats["picks"]]
        if not picks or offset > OPENINGS[1]:
            return
        with self._lock:
            key = (rnd, seats["pick_seed"])
            c = self.checks.get(key)
            if c is None:
                name = f"check-{rnd}-{hashlib.sha256(seats['pick_seed'].encode()).hexdigest()[:16]}.json"
                c = self.checks[key] = Check(self.folder / name, rnd, {**seats, "chain": chain})
            c.opened = bool(seats["opened"])
            if c.opening is None:
                c.picks = picks
            missing = [p for p in c.picks if p not in c.found]
        if offset > SHEETS[1]:
            if seats["sheet_in"] and not c.opened and c.opening is not None:
                self._post("/drawn/proof", {"drawn_open": c.opening})
            return
        if offset < SHEETS[0] or seats["sheet_in"]:
            return
        if c.opening is not None and c.picks != picks:
            c.opening, c.picks = None, picks  # a reorg changed the reveals; nothing is on chain yet
            return
        if c.opening is None:
            if missing and offset < SHEETS[1] - SHEET_EARLY:
                return  # still replaying
            found = [c.found.get(p) for p in picks]
            if not any(found):
                return
            c.opening = rules.opening(self.address, rnd, "".join(f[0] if f else rules.ABSTAIN for f in found),
                                      [f[1] for f in found if f], secrets.token_hex(16))
            c.save()  # the sheet can't be opened without it
        got = self._registration(chain)
        if got is not None and self._post("/drawn/proof", {
                "drawn_sheet": rules.sign_sheet(self.key, c.opening, seats["pick_seed"], got[0])}):
            v = c.opening["verdicts"]
            self._say(f"checked {len(v)} picked jobs of round {rnd}: {v.count(rules.MATCH)} match, "
                      f"{v.count(rules.MISMATCH)} don't, {v.count(rules.ABSTAIN)} not done in time")

    def check_one(self) -> bool:
        """Replay one pick this address has a seat on. False if there is none.
        In random order: what isn't done in time gets no verdict, and picks
        come sorted by address, so a cheat could choose one that comes last."""
        if not self.compute:
            return False
        with self._lock:
            c, left = next(((c, left) for _, c in sorted(self.checks.items()) if c.opening is None
                            and (left := [p for p in c.picks if p not in c.found and p not in c.taken])), (None, []))
            if c is None:
                return False
            pick = secrets.choice(left)
            c.taken.add(pick)
        try:
            if not self.runner.holds(c.info["model_sha256"]):
                self._say(f"can't check the chain's own jobs: this miner doesn't run {c.info['model_id']}")
                return False  # stays taken: it won't change while this runs
            reveal = self._get(c.info["chain"], f"/drawn/reveal/{c.rnd}/{pick[0]}/{pick[1]}")
            if reveal is None:
                raise RuntimeError("the reveal can't be read")
            found = check_pick(self.runner, c.info["job_seed"], c.info["pick_seed"], *pick, reveal, c.info["model_id"])
        except Exception:
            with self._lock:
                c.taken.discard(pick)
            raise
        with self._lock:
            c.found[pick] = found
        return True

    # ---- running it

    def start(self, stop: threading.Event, every_s: float = 30.0) -> None:
        def talk() -> None:
            while not stop.is_set():
                try:
                    self.step()
                except Exception as exc:  # noqa: BLE001 - never stop revealing over one bad answer
                    self.log(f"[miner] the chain's own jobs: {type(exc).__name__}: {exc}")
                stop.wait(every_s)
            self._stop.set()

        def use_model() -> None:
            while not stop.is_set():
                try:
                    if self.check_one() or self.compute_one():
                        continue
                except Exception as exc:  # noqa: BLE001
                    self.log(f"[miner] one of the chain's own jobs failed: {type(exc).__name__}: {exc}")
                stop.wait(5)

        threading.Thread(target=talk, name="drawn", daemon=True).start()
        if self.compute and self.runner.ready:
            for i in range(self.runner.parallel):
                threading.Thread(target=use_model, name=f"drawn-{i}", daemon=True).start()
