"""Collecting signed votes from the committee the chain draws.

The gateway no longer chooses who judges a job. It asks the chain for the
job's ranked candidates (`/work/committee`) and needs `k` signed votes from
them. Validators reach the gateway the way pull miners do, connecting out and
long-polling, so a home machine needs no open port:

    POST /v1/validator/poll   {wait_s}           -> 200 {task} or 204
    POST /v1/validator/vote   {task_id, vote}    -> 200

Each call is signed with the validator's wallet key (X-Validator-Key, X-Ts,
X-Sig over path, timestamp and body hash), so the gateway knows which address
is asking and hands it only tasks it was drawn for.

Other vote sources: push validators (VALIDATOR_URLS, asked over HTTP) and
in-process judges holding a key (dev and tests). Unsigned votes never count
once signed work is active.
"""

from __future__ import annotations

import concurrent.futures as cf
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from proto.schemas import InferenceJob, JobResult, ValidatorVote
from proto.signing import validator_address, verify
from proto.validator_auth import sign_headers, signed_message  # noqa: F401
from haruhi_wallet.keys import is_public_key_hex

MAX_SKEW_S = 120
VALIDATOR_TTL_S = float(os.getenv("VALIDATOR_TTL_S", "60"))
VOTE_TIMEOUT_S = float(os.getenv("VOTE_TIMEOUT_S", "30"))
# Once a job's outcome is fixed, how long votes still on the way are waited
# for. They count in the block, and validator pay goes by votes in the block.
VOTE_GRACE_S = float(os.getenv("VOTE_GRACE_S", "1"))


class ValidatorAuthError(ValueError):
    pass


@dataclass
class _Task:
    task_id: str
    address: str
    job: InferenceJob
    result: JobResult
    audit_beneficiary: str = ""  # set for a dispute's audit vote
    spot: dict | None = None  # set for a spot check: positions, trace_root, trace_len, reveal
    taken: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    vote: ValidatorVote | None = None


class ValidatorPool:
    """Pull validators connected to this gateway, by address."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_poll: dict[str, float] = {}
        self._queues: dict[str, list[_Task]] = {}
        self._tasks: dict[str, _Task] = {}
        self._enc: dict[str, dict[str, str]] = {}  # address -> published encryption key

    def authenticate(self, headers, path: str, body: bytes, now: float | None = None) -> str:
        """The calling validator's address, or ValidatorAuthError."""
        pub = headers.get("x-validator-key", "")
        ts = headers.get("x-ts", "")
        sig = headers.get("x-sig", "")
        if not is_public_key_hex(pub) or not ts.isdigit():
            raise ValidatorAuthError("missing or malformed X-Validator-Key / X-Ts")
        if abs((now if now is not None else time.time()) - int(ts)) > MAX_SKEW_S:
            raise ValidatorAuthError("clock skew too large; check this computer's time")
        if not verify(pub, signed_message(path, ts, body), sig):
            raise ValidatorAuthError("bad signature")
        return validator_address(pub)

    def is_live(self, address: str) -> bool:
        return time.time() - self._last_poll.get(address, 0.0) <= VALIDATOR_TTL_S

    def live(self) -> list[str]:
        return [a for a in self._last_poll if self.is_live(a)]

    def _take(self, address: str) -> _Task | None:
        with self._lock:
            q = self._queues.get(address) or []
            while q:
                t = q.pop(0)
                if t.task_id in self._tasks:
                    t.taken.set()
                    return t
            return None

    def heartbeat(self, address: str, enc_key: dict[str, str] | None = None) -> None:
        from proto.sealing import enc_key_ok

        with self._lock:
            self._last_poll[address] = time.time()
            self._queues.setdefault(address, [])
            if (enc_key and enc_key.get("validator_id") == address
                    and validator_address(enc_key.get("validator_pubkey", "")) == address
                    and enc_key_ok(enc_key["validator_pubkey"], enc_key.get("enc_pubkey", ""),
                                   enc_key.get("enc_sig", ""))):
                self._enc[address] = dict(enc_key)

    def enc_keys(self) -> dict[str, dict[str, str]]:
        with self._lock:
            return {a: dict(k) for a, k in self._enc.items() if self.is_live(a)}

    def poll(self, address: str, wait_s: float, enc_key: dict[str, str] | None = None) -> _Task | None:
        self.heartbeat(address, enc_key)
        deadline = time.monotonic() + max(0.0, min(wait_s, 30.0))
        while True:
            t = self._take(address)
            if t is not None or time.monotonic() >= deadline:
                return t
            time.sleep(0.05)

    def deliver(self, address: str, task_id: str, vote: ValidatorVote | None) -> None:
        with self._lock:
            t = self._tasks.get(task_id)
            if t is None or t.address != address:
                raise ValidatorAuthError("no such task for this validator")
            del self._tasks[task_id]
            self._last_poll[address] = time.time()
        if vote is None:  # the validator abstains (a spot check it can't run)
            t.done.set()
            return
        if (vote.validator_id != address or vote.audit_beneficiary != t.audit_beneficiary
                or vote.spot_positions != ([int(p) for p in t.spot["positions"]] if t.spot else [])
                or not vote.signature_ok()):
            return  # an unsigned, foreign or wrong-kind vote: the task just fails
        t.vote = vote
        t.done.set()

    def ask(self, address: str, job: InferenceJob, result: JobResult, timeout: float,
            audit_beneficiary: str = "", spot: dict | None = None) -> ValidatorVote | None:
        """Queue a judging task for one connected validator and wait for its vote."""
        t = _Task(task_id=uuid.uuid4().hex, address=address, job=job, result=result,
                  audit_beneficiary=audit_beneficiary, spot=spot)
        with self._lock:
            self._queues.setdefault(address, []).append(t)
            self._tasks[t.task_id] = t
        try:
            t.done.wait(timeout)
        finally:
            with self._lock:
                self._tasks.pop(t.task_id, None)
        return t.vote

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"validators_live": len(self.live()), "vote_tasks_outstanding": len(self._tasks)}


VoteFn = Callable[..., "ValidatorVote | None"]  # (job, result, audit_beneficiary="")


def collect_signed_votes(
    candidates: list[str],
    sources: dict[str, VoteFn],
    job: InferenceJob,
    result: JobResult,
    audit_beneficiary: str = "",
    spot: dict | None = None,
    quorum: int | None = None,
    grace_s: float = 0.0,
) -> list[ValidatorVote]:
    """Ask every drawn validator this gateway can reach, all at once, and
    return the valid signed votes. There are no spares to fall back on: a
    validator that doesn't answer simply doesn't count (chain/committee.py).
    With `audit_beneficiary`, collect audit votes for a dispute instead; with
    `spot` as well, spot-check verdicts (validators may abstain).

    With `quorum` (a job's own votes), stop waiting once the outcome is fixed
    (docs/latency.md option A): `quorum` accepts are in, or so few answers
    are still to come that `quorum` accepts can no longer be reached. Votes
    arriving within `grace_s` after that still count; later ones are
    dropped. The chain takes any quorum of valid votes from the committee,
    so this changes how long the asker waits, not what the chain accepts."""
    reachable = [a for a in candidates if a in sources]
    want_commitment = job.commitment()

    def ok(v: ValidatorVote | None, addr: str) -> bool:
        if v is None or v.validator_id != addr or v.job_id != job.job_id:
            return False
        if v.job_commitment != want_commitment or v.output_hash != result.output_hash:
            return False
        if v.audit_beneficiary != audit_beneficiary:
            return False
        if v.spot_positions != ([int(p) for p in spot["positions"]] if spot else []):
            return False
        if spot and (v.trace_root != spot["trace_root"] or v.miner_pubkey != result.miner_pubkey):
            return False
        if not audit_beneficiary and v.seed_height != job.seed_height:
            return False
        return v.signature_ok()

    votes: list[ValidatorVote] = []
    if not reachable:
        return votes
    ex = cf.ThreadPoolExecutor(max_workers=len(reachable))
    try:
        futures = {ex.submit(sources[a], job, result, audit_beneficiary, spot): a for a in reachable}
        pending = set(futures)
        fixed_at: float | None = None
        while pending:
            wait = None if fixed_at is None else max(0.0, fixed_at + grace_s - time.monotonic())
            done, pending = cf.wait(pending, timeout=wait, return_when=cf.FIRST_COMPLETED)
            if not done:
                break  # the grace is over
            for fut in done:
                try:
                    v = fut.result()
                except Exception:  # noqa: BLE001 - a validator that errors doesn't count
                    v = None
                if ok(v, futures[fut]):
                    votes.append(v)
            if quorum is not None and fixed_at is None:
                accepts = sum(1 for v in votes if v.accept)
                if accepts >= quorum or accepts + len(pending) < quorum:
                    fixed_at = time.monotonic()
                    if grace_s <= 0:
                        break
    finally:
        # Askers still waiting give up on their own timeout; nobody waits for them.
        ex.shutdown(wait=False, cancel_futures=True)
    order = {a: i for i, a in enumerate(candidates)}
    return sorted(votes, key=lambda v: order[v.validator_id])


class PushValidators:
    """HTTP validators (VALIDATOR_URLS): POST /vote. Their addresses come from /health."""

    def __init__(self, urls: list[str]) -> None:
        self.urls = urls
        self._by_address: dict[str, str] = {}
        self._enc: dict[str, dict[str, str]] = {}
        self._checked = 0.0

    def _refresh(self) -> None:
        if time.time() - self._checked <= 60 or not self.urls:
            return
        found: dict[str, str] = {}
        enc: dict[str, dict[str, str]] = {}
        with httpx.Client(timeout=5.0) as client:
            for url in self.urls:
                try:
                    info = client.get(f"{url.rstrip('/')}/health").json()
                    if info.get("signs"):
                        found[info["validator_id"]] = url.rstrip("/")
                        if info.get("enc_key"):
                            enc[info["validator_id"]] = info["enc_key"]
                except Exception:  # noqa: BLE001
                    continue
        self._by_address, self._enc, self._checked = found, enc, time.time()

    def enc_keys(self) -> dict[str, dict[str, str]]:
        self._refresh()
        return dict(self._enc)

    def sources(self) -> dict[str, VoteFn]:
        self._refresh()

        def asker(url: str) -> VoteFn:
            def ask(job: InferenceJob, result: JobResult, audit_beneficiary: str = "",
                    spot: dict | None = None) -> ValidatorVote | None:
                body = {"job": job.model_dump(), "result": result.model_dump()}
                if audit_beneficiary:
                    body["beneficiary"] = audit_beneficiary
                if spot:
                    body["spot"] = spot
                path = "spot" if spot else "audit" if audit_beneficiary else "vote"
                with httpx.Client(timeout=VOTE_TIMEOUT_S) as client:
                    r = client.post(f"{url}/{path}", json=body)
                    if r.status_code == 200 and r.json() is None:
                        return None
                    r.raise_for_status()
                    return ValidatorVote.model_validate(r.json())
            return ask

        return {addr: asker(url) for addr, url in self._by_address.items()}


def as_dict(task: _Task) -> dict[str, Any]:
    return {"task_id": task.task_id, "job": task.job.model_dump(), "result": task.result.model_dump(),
            "audit_beneficiary": task.audit_beneficiary, "spot": task.spot}
