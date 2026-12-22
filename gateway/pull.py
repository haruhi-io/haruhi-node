"""Pull-mode miners: miners connect out, so home PCs need no open port.

Before, the gateway called each miner at `http://<miner>/mine`. A miner on a
home connection sits behind a router, so joining meant port forwarding, and
`/v1/capacity/register` took any `miner_id` on trust.

Now a miner long-polls the gateway:

    POST /v1/miner/poll    {offer, wait_s}      -> 200 {job} or 204 (nothing yet)
    POST /v1/miner/result  {job_id, result}     -> 200, or {job_id, error}
    POST /v1/miner/chunk   {job_id, offset, text} -> 200 (streamed jobs only)

A streamed job (`job.stream`) gets its answer in pieces while the miner
writes it; each piece is passed on to the asker at once. The final result
must start with every piece sent, or the job fails and the miner isn't paid.

Every call is signed with the miner's node key (Ed25519 + ML-DSA-65) (headers X-Node-Id,
X-Ts, X-Sig over path, timestamp and body hash). The gateway names the miner
after its key (`m-<first 16 hex>`), so nobody can take over another miner's
listing or post a result for a job they were not given.

Each poll is also the miner's heartbeat: it refreshes the capacity offer.
A miner that stops polling drops out of matching after OFFER_TTL_S.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from miner.worker import MinerBusyError
from proto.capacity import CapacityOffer
from proto.schemas import InferenceJob, JobResult
from proto.pull_auth import miner_id_for, sign_headers, signed_message  # noqa: F401
from shard.transport import verify_sig
from haruhi_wallet.keys import is_public_key_hex

PREFIX = "pull:"
MAX_SKEW_S = 120
OFFER_TTL_S = float(os.getenv("PULL_OFFER_TTL_S", "60"))
PICKUP_TIMEOUT_S = float(os.getenv("PULL_PICKUP_TIMEOUT_S", "120"))
RESULT_TIMEOUT_S = float(os.getenv("PULL_RESULT_TIMEOUT_S", "600"))
MAX_MINERS = int(os.getenv("PULL_MAX_MINERS", "2000"))
MAX_SLOTS = 64
# DoS guards. A miner identity is a free keypair, so:
# * a miner silent this long gives up its slot when the table is full
STALE_S = float(os.getenv("PULL_STALE_S", "600"))
# * one IP may bring at most this many new identities per hour
NEW_PER_IP_PER_HOUR = int(os.getenv("PULL_NEW_PER_IP_PER_HOUR", "20"))
# * a new miner holds one job at a time until it has delivered this many
PROBATION_JOBS = int(os.getenv("PULL_PROBATION_JOBS", "3"))
# * a miner that takes jobs and doesn't answer this often in STRIKE_WINDOW_S
#   is benched (out of matching, polls refused) for BENCH_S
STRIKES = int(os.getenv("PULL_STRIKES", "3"))
STRIKE_WINDOW_S = float(os.getenv("PULL_STRIKE_WINDOW_S", "600"))
BENCH_S = float(os.getenv("PULL_BENCH_S", "600"))


def client_ip(headers) -> str:
    """The caller's IP as the proxies in front report it (leftmost
    X-Forwarded-For; the edge Caddy overwrites whatever a client sends)."""
    xff = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return xff or "direct"


class AuthError(ValueError):
    pass


@dataclass
class _Pending:
    job: InferenceJob
    miner_id: str
    taken: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    result: JobResult | None = None
    error: str | None = None
    on_text: Callable[[str], None] | None = None  # streamed jobs: called with the text so far
    partial: str = ""


class PullMiners:
    def __init__(self, market, offer_ttl_s: float | None = None) -> None:
        self.market = market
        self.offer_ttl_s = OFFER_TTL_S if offer_ttl_s is None else offer_ttl_s
        self.pickup_timeout_s = PICKUP_TIMEOUT_S
        self.result_timeout_s = RESULT_TIMEOUT_S
        self._lock = threading.Lock()
        self._queues: dict[str, deque[_Pending]] = {}
        self._jobs: dict[str, _Pending] = {}  # job_id -> pending (queued or taken)
        self._last_poll: dict[str, float] = {}
        self._ip_of: dict[str, str] = {}  # node_id -> IP of its latest signed call
        self._new_by_ip: dict[str, list[float]] = {}  # IP -> when it brought new identities
        self._delivered: dict[str, int] = {}  # miner_id -> results delivered
        self._strikes: dict[str, list[float]] = {}  # miner_id -> jobs taken but not answered
        self._benched_until: dict[str, float] = {}

    # ------------------------------------------------------------ auth

    def authenticate(self, headers, path: str, body: bytes, now: float | None = None) -> str:
        """Returns the caller's node_id or raises AuthError."""
        node_id = headers.get("x-node-id", "")
        ts = headers.get("x-ts", "")
        sig = headers.get("x-sig", "")
        if not is_public_key_hex(node_id) or not ts.isdigit():
            raise AuthError("missing or malformed X-Node-Id / X-Ts")
        if abs((now if now is not None else time.time()) - int(ts)) > MAX_SKEW_S:
            raise AuthError("clock skew too large; check this computer's time")
        try:
            raw = bytes.fromhex(sig)
        except ValueError as exc:
            raise AuthError("malformed X-Sig") from exc
        if not verify_sig(node_id, signed_message(path, ts, body), raw):
            raise AuthError("bad signature")
        with self._lock:
            self._ip_of[node_id] = client_ip(headers)
        return node_id

    # ------------------------------------------------------- miner side

    def heartbeat(self, node_id: str, offer: CapacityOffer) -> str:
        """Record the miner's offer under the name its key gives it."""
        from haruhi_wallet.address import is_valid_address

        miner_id = miner_id_for(node_id)
        now = time.time()
        with self._lock:
            benched = self._benched_until.get(miner_id, 0.0)
            if benched > now:
                raise AuthError(f"benched for {benched - now:.0f}s: took jobs and didn't answer them")
            if miner_id not in self._last_poll:
                ip = self._ip_of.get(node_id, "direct")
                recent = [t for t in self._new_by_ip.get(ip, []) if now - t < 3600]
                if len(recent) >= NEW_PER_IP_PER_HOUR:
                    raise AuthError("too many new miner identities from this address; try again later")
                if len(self._last_poll) >= MAX_MINERS:
                    self._reap_stale_locked(now)
                if len(self._last_poll) >= MAX_MINERS:
                    raise AuthError("gateway is at its miner limit")
                recent.append(now)
                self._new_by_ip[ip] = recent
            self._last_poll[miner_id] = now
            self._queues.setdefault(miner_id, deque())
            outstanding = self._outstanding(miner_id)
            on_probation = self._delivered.get(miner_id, 0) < PROBATION_JOBS
        if offer.payout_address and not is_valid_address(offer.payout_address):
            raise AuthError(f"invalid payout address {offer.payout_address!r}")
        offer.miner_id = miner_id
        offer.endpoint = PREFIX + miner_id
        if offer.node_pubkey != node_id:  # never a key other than the one that signed this poll
            offer.node_pubkey, offer.enc_pubkey, offer.enc_sig = node_id, "", ""
        offer.parallel = max(1, min(MAX_SLOTS, offer.parallel))
        offer.max_queue = max(0, min(MAX_SLOTS, offer.max_queue))
        if on_probation:
            # Unproven: one job at a time, so a fake miner can stall one request, not dozens.
            offer.parallel, offer.max_queue = 1, 0
        offer.in_flight = outstanding  # the gateway's count, not the miner's claim
        offer.updated_at = time.time()
        self.market.register_offer(offer)
        return miner_id

    def _outstanding(self, miner_id: str) -> int:
        """Jobs queued for or running on this miner. Caller holds the lock."""
        return sum(1 for p in self._jobs.values() if p.miner_id == miner_id)

    def _forget_locked(self, miner_id: str) -> None:
        self._last_poll.pop(miner_id, None)
        self._queues.pop(miner_id, None)
        offers = getattr(self.market, "offers", None)
        pinned = getattr(self.market, "pinned", set())
        if offers is not None and miner_id not in pinned:
            offers.pop(miner_id, None)

    def _reap_stale_locked(self, now: float) -> None:
        """Free the slots of miners silent for STALE_S with no jobs in hand."""
        busy = {p.miner_id for p in self._jobs.values()}
        for mid in [m for m, t in self._last_poll.items() if now - t > STALE_S and m not in busy]:
            self._forget_locked(mid)

    def _strike_locked(self, miner_id: str, now: float) -> None:
        """The miner took a job and didn't answer. Enough of these benches it."""
        hits = [t for t in self._strikes.get(miner_id, []) if now - t < STRIKE_WINDOW_S] + [now]
        self._strikes[miner_id] = hits
        if len(hits) >= STRIKES:
            self._benched_until[miner_id] = now + BENCH_S
            self._strikes.pop(miner_id, None)
            self._forget_locked(miner_id)

    def _take(self, miner_id: str) -> _Pending | None:
        """The waiting job with the highest queue-jump priority;
        among equals, the one queued first."""
        with self._lock:
            q = self._queues.get(miner_id)
            if not q:
                return None
            live = [p for p in q if p.job.job_id in self._jobs]  # drop ones dispatch gave up on
            if not live:
                q.clear()
                return None
            best = live[0]
            for p in live[1:]:
                if p.job.priority_atoms > best.job.priority_atoms:
                    best = p
            q.clear()
            q.extend(p for p in live if p is not best)
            best.taken.set()
            return best

    async def poll(self, miner_id: str, wait_s: float) -> InferenceJob | None:
        deadline = time.monotonic() + max(0.0, min(wait_s, 30.0))
        while True:
            p = self._take(miner_id)
            if p is not None:
                return p.job
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(0.05)

    def deliver(self, node_id: str, job_id: str, result: JobResult | None, error: str | None) -> None:
        miner_id = miner_id_for(node_id)
        with self._lock:
            p = self._jobs.get(job_id)
            if p is None or p.miner_id != miner_id or not p.taken.is_set():
                raise AuthError("no such job assigned to this miner")
            del self._jobs[job_id]
            self._last_poll[miner_id] = time.time()
            if result is not None:
                self._delivered[miner_id] = self._delivered.get(miner_id, 0) + 1
        if result is not None:
            if result.job_id != job_id:
                p.error = "result is for a different job"
            elif result.miner_sig and result.miner_pubkey != node_id:
                p.error = "result signed by a different key than the miner's"
            else:
                result.miner_id = miner_id  # the key's name, whatever the miner wrote
                p.result = result
        else:
            p.error = error or "miner reported an error"
        p.done.set()

    def chunk(self, node_id: str, job_id: str, offset: int, text: str) -> None:
        """More of a streamed job's answer. `offset` is where `text` starts:
        a repeat of a piece already taken is ignored, a gap is refused."""
        miner_id = miner_id_for(node_id)
        with self._lock:
            p = self._jobs.get(job_id)
            if p is None or p.miner_id != miner_id or not p.taken.is_set():
                raise AuthError("no such job assigned to this miner")
            if p.on_text is None:
                raise AuthError("this job isn't streamed")
            if offset != len(p.partial):
                if offset + len(text) <= len(p.partial) and p.partial[offset:offset + len(text)] == text:
                    return  # a resend
                raise AuthError(f"chunk at {offset}, but {len(p.partial)} characters were received")
            if len(p.partial) + len(text) > max(16_384, 32 * p.job.max_tokens):
                raise AuthError("more text than the job allows")
            p.partial += text
            sofar, sink = p.partial, p.on_text
        try:
            sink(sofar)
        except Exception:  # noqa: BLE001 - the asker going away doesn't stop the job
            with self._lock:
                p.on_text = None

    # ------------------------------------------------------ gateway side

    def is_live(self, miner_id: str) -> bool:
        return time.time() - self._last_poll.get(miner_id, 0.0) <= self.offer_ttl_s

    def dispatch(self, miner_id: str, job: InferenceJob,
                 on_text: Callable[[str], None] | None = None) -> JobResult:
        """Queue a job for a pull miner and block until it answers. With
        `on_text` the job is streamed: it is called with the answer so far
        each time the miner sends more."""
        if on_text is not None:
            job = job.model_copy(update={"stream": True})
        p = _Pending(job=job, miner_id=miner_id, on_text=on_text)
        offer = self.market.offers.get(miner_id)
        with self._lock:
            if miner_id not in self._queues or not self.is_live(miner_id) or offer is None:
                raise MinerBusyError(f"miner {miner_id} is offline")
            outstanding = self._outstanding(miner_id)
            if outstanding >= offer.parallel + offer.max_queue:
                raise MinerBusyError(f"miner {miner_id} busy: {outstanding} jobs in flight")
            self._queues[miner_id].append(p)
            self._jobs[job.job_id] = p
            offer.in_flight = outstanding + 1  # seen by the next match right away
        try:
            if not p.taken.wait(self.pickup_timeout_s):
                with self._lock:
                    self._strike_locked(miner_id, time.time())
                raise MinerBusyError(f"miner {miner_id} did not pick up the job")
            if not p.done.wait(self.result_timeout_s):
                with self._lock:
                    self._strike_locked(miner_id, time.time())
                raise MinerBusyError(f"miner {miner_id} did not answer in time")
        finally:
            with self._lock:
                self._jobs.pop(job.job_id, None)
                offer.in_flight = self._outstanding(miner_id)
        if p.error:
            raise MinerBusyError(f"miner {miner_id}: {p.error}")
        assert p.result is not None
        if p.partial and not p.result.output_text.startswith(p.partial):
            # The asker read text the signed answer doesn't contain.
            raise MinerBusyError(f"miner {miner_id}: the answer it signed doesn't start with the text it streamed")
        return p.result

    def stats(self) -> dict:
        with self._lock:
            live = [m for m in self._last_poll if self.is_live(m)]
            return {"pull_miners_live": len(live), "pull_jobs_outstanding": len(self._jobs)}
