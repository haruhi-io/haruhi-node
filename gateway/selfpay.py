"""Self-pay: a user pays the miner for one job from their own wallet.

The gateway never holds the user's coins. It only:

1. prepares a job: picks a miner, prices it, and returns the exact transfer
   to sign (miner's address, amount, burn, and the job's commitment);
2. checks the signed transfer is that transfer, runs the job, and hands the
   payment to the chain together with the attested work.

The transfer is bound to the job (`TransferTx.job_commitment`), so the chain
accepts it only as the payment of that one job, in the block that records
the work. Nobody, the gateway included, can spend it any other way. If the
job fails, the gateway never submits it and the coins never move; the next
transfer the wallet signs at the same nonce replaces it.

Bootstrap: before FEE_REQUIRED_FROM_HEIGHT nobody holds coins yet, and the
chain takes work without a payment. A job prepared then is a bootstrap job:
no price, no payment, and its run sends none. The chain decides when this
ends; a bootstrap job that lands after it is refused, and nothing moves.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field

from proto.capacity import Quote
from proto.schemas import InferenceJob
from haruhi_wallet.tx import TransferTx, verify_transfer

PREPARED_TTL_S = float(os.getenv("SELF_PAY_TTL_S", "120"))
MAX_PREPARED = int(os.getenv("SELF_PAY_MAX_PREPARED", "10000"))
# Unpaid prepared jobs one payer address may have waiting. Preparing needs no
# key, so without this one funded address could fill the table for everyone.
MAX_PREPARED_PER_PAYER = int(os.getenv("SELF_PAY_MAX_PER_PAYER", "3"))


class SelfPayError(ValueError):
    """The signed payment doesn't match the prepared job, or the job is gone."""

    def __init__(self, status: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = error


@dataclass
class PreparedJob:
    job: InferenceJob
    payer_address: str
    payout_address: str
    miner_endpoint: str
    quote: Quote
    to_miner_atoms: int
    burn_atoms: int
    nonce: int
    expires_at: float
    running: bool = False
    memo: str = ""  # proto.schemas.priority_memo, where the chain gives back unused burn
    bootstrap: bool = False  # unpaid: the chain is still before FEE_REQUIRED_FROM_HEIGHT

    @property
    def charge_atoms(self) -> int:
        return self.to_miner_atoms + self.burn_atoms

    def payment_request(self) -> dict | None:
        """The transfer the user must sign, field for field. None for a bootstrap job."""
        if self.bootstrap:
            return None
        return {
            "from_address": self.payer_address,
            "to_address": self.payout_address,
            "atoms": self.to_miner_atoms,
            "fee_atoms": self.burn_atoms,
            "nonce": self.nonce,
            "job_commitment": self.job.commitment(),
            **({"memo": self.memo} if self.memo else {}),
        }

    def check_payment(self, tx: TransferTx | None) -> None:
        """Raise SelfPayError unless `tx` is exactly the requested transfer,
        validly signed (or, for a bootstrap job, there is none)."""
        want = self.payment_request()
        if want is None:
            if tx is not None:
                raise SelfPayError(400, "payment_mismatch", "this is a bootstrap job; send no payment")
            return
        if tx is None:
            raise SelfPayError(400, "payment_mismatch", "this job needs the signed payment")
        for k in ("from_address", "to_address", "atoms", "fee_atoms", "nonce", "job_commitment"):
            if getattr(tx, k) != want[k]:
                raise SelfPayError(400, "payment_mismatch",
                                   f"payment {k} is {getattr(tx, k)!r}; this job needs {want[k]!r}")
        if self.memo and tx.memo != self.memo:
            # Without it the chain would give the priority back.
            raise SelfPayError(400, "payment_mismatch",
                               f"payment memo is {tx.memo!r}; this job needs {self.memo!r} (update your wallet)")
        check = verify_transfer(tx)
        if not check.ok:
            raise SelfPayError(400, "bad_payment", f"payment is not a valid signed transfer: {check.error}")


@dataclass
class PreparedJobs:
    """Jobs waiting for their payment, kept in memory for PREPARED_TTL_S."""

    ttl_s: float = PREPARED_TTL_S
    max_jobs: int = MAX_PREPARED
    max_per_payer: int = MAX_PREPARED_PER_PAYER
    _jobs: dict[str, PreparedJob] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _expire_locked(self, now: float) -> None:
        for jid in [j for j, p in self._jobs.items() if p.expires_at < now and not p.running]:
            del self._jobs[jid]

    def add(self, p: PreparedJob, now: float | None = None) -> None:
        with self._lock:
            self._expire_locked(time.time() if now is None else now)
            # Over the payer's cap: drop their oldest unpaid job (a retry
            # replaces an abandoned one instead of being refused).
            waiting = sorted((o for o in self._jobs.values()
                              if o.payer_address == p.payer_address and not o.running),
                             key=lambda o: o.expires_at)
            for old in waiting[: max(0, len(waiting) - self.max_per_payer + 1)]:
                del self._jobs[old.job.job_id]
            if p.job.job_id in self._jobs:
                raise SelfPayError(409, "duplicate_job", "that job id is already waiting; use a fresh one")
            if len(self._jobs) >= self.max_jobs:
                raise SelfPayError(503, "busy", "too many jobs waiting for payment; retry shortly")
            self._jobs[p.job.job_id] = p

    def claim(self, job_id: str, tx: TransferTx | None, now: float | None = None) -> PreparedJob:
        """Take a prepared job to run it with payment `tx`. One run per job."""
        now = time.time() if now is None else now
        with self._lock:
            p = self._jobs.get(job_id)
            if p is None or (p.expires_at < now and not p.running):
                self._jobs.pop(job_id, None)
                raise SelfPayError(404, "unknown_job", "no such prepared job (expired or never made); prepare it again")
            if p.running:
                raise SelfPayError(409, "already_running", "this job is already running")
            p.check_payment(tx)
            # One running job per payer. With two, the second payment's nonce
            # depends on the first one landing; if the first job failed, the
            # chain would refuse the second payment after its miner had worked.
            if any(o.running and o.payer_address == p.payer_address for o in self._jobs.values()):
                raise SelfPayError(409, "payer_busy",
                                   "another job paid from this address is still running; "
                                   "wait for it, or pay from a second address")
            p.running = True
            return p

    def finish(self, job_id: str) -> None:
        """Drop the job after a run, whatever happened: a retry is a new job."""
        with self._lock:
            self._jobs.pop(job_id, None)


# Independent validators before self-pay opens to the public:
# with N > 0, paid jobs are refused until the chain's validator pool holds at
# least N addresses that are not the founder's (FOUNDER_ADDRESSES and the
# bootstrap validators, as the chain node counts them on /work/pool).
MIN_OUTSIDE_VALIDATORS = int(os.getenv("SELF_PAY_MIN_OUTSIDE_VALIDATORS", "0"))
OUTSIDE_VALIDATORS_TTL_S = float(os.getenv("SELF_PAY_OUTSIDE_VALIDATORS_TTL_S", "60"))


class OutsideValidators:
    """How many validators outside the founder's addresses the chain has, read
    from the chain node and cached for `ttl_s`. Fails closed: if the chain
    can't be read and nothing is cached, the count is 0."""

    def __init__(self, minimum: int = MIN_OUTSIDE_VALIDATORS, ttl_s: float = OUTSIDE_VALIDATORS_TTL_S) -> None:
        self.minimum = int(minimum)
        self.ttl_s = float(ttl_s)
        self._lock = threading.Lock()
        self._count: int | None = None
        self._at = 0.0

    def count(self, chain) -> int:
        with self._lock:
            now = time.monotonic()
            if self._count is None or now - self._at >= self.ttl_s:
                try:
                    self._count = int(chain.outside_validators())
                    self._at = now
                except Exception:  # noqa: BLE001 - keep the last good count; none yet means 0
                    pass
            return self._count or 0

    def shortfall(self, chain) -> int:
        """How many more outside validators paid self-pay needs (0 = open)."""
        if self.minimum <= 0:
            return 0
        return max(0, self.minimum - self.count(chain))
