"""Routes jobs to miner, collects validator votes, settles ledger rewards."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Sequence

import httpx

from chain.emission import reward_atoms
from gateway.chain_client import ChainClient
from gateway.payer import PaymentError
from ledger.rewards import RewardLedger
from miner.worker import MinerBusyError, MinerWorker
from proto.schemas import Attestation, InferenceJob, JobResult, ValidatorVote, billable_units, job_accepted

VOTE_WAIT_S = float(os.getenv("VOTE_TIMEOUT_S", "30"))
SPOT_WAIT_S = float(os.getenv("SPOT_TIMEOUT_S", "300"))
JUDGE_CHECKS_AT_ONCE = int(os.getenv("JUDGE_CHECKS_AT_ONCE", "4"))  # judges' spot checks running at one time


class CheckRefused(ValueError):
    """A judge's spot check this gateway won't run (now): 409 = ask again later."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
from gateway.validators import VOTE_GRACE_S, PushValidators, ValidatorPool, collect_signed_votes
from validator.judge import JudgeValidator, quorum_from_votes
from haruhi_wallet.address import is_valid_address
from haruhi_wallet.tx import TransferTx


class ModelMismatchError(RuntimeError):
    """The miner answered with a different model than the job named."""


class ReceiptError(RuntimeError):
    """The miner's signed receipt is missing or doesn't match the job."""


class CommitteeUnavailable(RuntimeError):
    """Not enough of the chain-drawn validators answered (or none can be drawn)."""


class Orchestrator:
    def __init__(
        self,
        ledger: RewardLedger,
        miner: MinerWorker | None = None,
        miner_url: str | None = None,
        validator_urls: Sequence[str] | None = None,
        local_validators: Sequence[JudgeValidator] | None = None,
        reward_atoms_fixed: int | None = None,
        quorum_threshold: float = 0.67,
        chain_client: ChainClient | None = None,
    ) -> None:
        self.ledger = ledger
        self.miner_url = miner_url if miner_url is not None else os.getenv("MINER_URL", "")
        # LOCAL_MINER=0: a public gateway that only routes to outside miners.
        local = os.getenv("LOCAL_MINER", "1") not in ("0", "false", "False")
        self.miner = miner or (None if self.miner_url or not local else MinerWorker())
        self.pull = None  # gateway.pull.PullMiners, set by the app
        env_urls = os.getenv("VALIDATOR_URLS", "")
        self.validator_urls = list(validator_urls or ([u for u in env_urls.split(",") if u]))
        if local_validators is not None:
            self.local_validators = list(local_validators)
        elif not self.validator_urls:
            # Default spike: 3 in-process validators
            self.local_validators = [
                JudgeValidator(validator_id=f"validator-{i}") for i in range(1, 4)
            ]
        else:
            self.local_validators = []
        # Prefer chain height subsidy; fall back to fixed atoms for offline spike.
        env_fixed = os.getenv("REWARD_ATOMS")
        self.reward_atoms_fixed = (
            reward_atoms_fixed
            if reward_atoms_fixed is not None
            else (int(env_fixed) if env_fixed else None)
        )
        self.quorum_threshold = quorum_threshold
        self.chain = chain_client if chain_client is not None else ChainClient()
        self.last_chain_submit: dict[str, Any] | None = None
        # Signed work: validators connected to this
        # gateway, push validators that sign, and in-process judges with keys.
        self.validator_pool: ValidatorPool | None = None
        self.push_validators = PushValidators(self.validator_urls)
        # Spot checks waiting for the block after their job (proto/trace.py).
        self._spot_queue: list[dict[str, Any]] = []
        self._spot_lock = threading.Lock()
        self._spot_thread: threading.Thread | None = None
        # Checks brought by a job's own judges (judge_check), by job id.
        self._judge_checks: dict[str, dict[str, Any]] = {}
        self._judge_lock = threading.Lock()
        self.spot_stats = {"checked": 0, "matched": 0, "mismatched": 0, "no_reveal": 0, "undecided": 0}

    def execute(
        self,
        job: InferenceJob,
        miner_url_override: str | None = None,
        payment: TransferTx | None = None,
        payout_hint: str = "",
        on_text=None,
    ) -> tuple[JobResult, Attestation]:
        """Run, judge and settle one job. `payment` is a transfer the user
        signed themselves (self-pay); the gateway never pays. Without one the
        work only lands during bootstrap, before the chain requires payment.
        `payout_hint` is the chosen miner's address when it is known: the
        committee is then drawn before the miner works, so a job whose judges
        can't be reached fails before anyone has done anything (and a sealed
        job's miner gets the keys to seal the prompt to them).
        `on_text(text_so_far)` streams the answer while the miner writes it
        (pull and in-process miners; a push miner answers whole). Judging
        and settling still wait for the whole answer."""
        if not job_accepted(job.job_kind, job.params):
            raise ValueError(f"this network only runs text jobs, not {job.job_kind!r}")
        if payment is not None and not self.chain.enabled:
            raise PaymentError("paying a miner directly needs a chain (CHAIN_URL)")
        drawn = None
        if payout_hint:
            info = self._committee(job, payout_hint)
            if info is not None and info.get("signed_work"):
                drawn = info.get("committee")
                if drawn is None:
                    raise CommitteeUnavailable("the chain can't draw a committee for this job yet")
                sources = self.vote_sources()
                reachable = [a for a in drawn["candidates"] if a in sources]
                if len(reachable) < int(drawn["quorum"]):
                    raise CommitteeUnavailable(
                        f"only {len(reachable)} of the {drawn['k']} validators drawn for this job are "
                        f"connected here; {drawn['quorum']} are needed")
        if job.sealed_prompt:
            if drawn is None:
                raise CommitteeUnavailable("sealed prompts need signed work and a committee on the chain")
            self._seal_committee(job, drawn)
        result = self._run_miner(job, miner_url_override=miner_url_override, on_text=on_text)
        if job.model_id and result.model_id != job.model_id:
            # Checked before votes and payout: a substituted model earns nothing.
            raise ModelMismatchError(
                f"job paid for {job.model_id!r}, miner reported {result.model_id!r}"
            )
        payout = result.payout_address
        if not is_valid_address(payout):
            # The chain credits the string as given: a miner id or a mangled address
            # would be an account no key can spend from.
            raise ReceiptError(f"the miner's payout address {payout!r} is not a valid haruhi address")
        # Output tokens, capped by what the job allowed (the miner cannot
        # inflate its share), times the model's weight from the registry:
        # a bigger model's token costs and earns more.
        work_units = billable_units(job.job_kind, min(int(result.tokens_generated), int(job.max_tokens)),
                                    job.work_weight)
        info = {"signed_work": True, "committee": drawn} if drawn else self._committee(job, payout)
        if drawn and payout != payout_hint:
            raise ReceiptError("the miner's payout address isn't the one its committee was drawn for")
        if info is not None and info.get("signed_work"):
            attestation = self._signed_attestation(job, result, payout, work_units, info.get("committee"))
        else:
            votes = self._collect_votes(job, result)
            attestation = quorum_from_votes(
                job_id=job.job_id,
                miner_id=result.miner_id,
                output_hash=result.output_hash,
                votes=votes,
                threshold=self.quorum_threshold,
                payout_address=payout,
                work_units=work_units,
                job_kind=job.job_kind,
            )
        self.last_chain_submit = None
        if attestation.quorum_passed:
            if payment is not None and attestation.payout_address != payment.to_address:
                # The user signed coins to the address the miner advertised.
                # Never hand the chain a payment for someone else's work.
                raise PaymentError(
                    f"miner reported payout address {attestation.payout_address!r}, "
                    f"but the payment goes to {payment.to_address!r}; nothing was spent"
                )
            if self.chain.enabled:
                # The payment is the requester's own (self-pay). The gateway
                # never pays: work without one only lands while the chain
                # still takes unpaid work (before FEE_REQUIRED_FROM_HEIGHT).
                self.last_chain_submit = self.chain.submit_pouw(job, result, attestation, payment)
            # Logged only after the chain accepted the work (and its payment).
            self.ledger.settle_from_attestation(attestation, self._payout_atoms())
        return result, attestation

    def _committee(self, job: InferenceJob, payout: str) -> dict[str, Any] | None:
        if not self.chain.enabled or not hasattr(self.chain, "committee"):
            return None
        try:
            info = self.chain.committee(job.commitment(), payout, job.seed_height)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None  # a chain node from before signed work
            raise
        if info.get("signed_work") and job.seed_height < 0:
            raise CommitteeUnavailable("the job names no seed block for its committee")
        return info

    def _seal_committee(self, job: InferenceJob, committee: dict[str, Any]) -> None:
        """Hand the miner its judges' encryption keys, so it can seal the
        prompt key to them after answering. (So for sealed jobs the miner
        knows its judges before answering; it still can't choose them.)"""
        keys = self.enc_keys()
        job.committee = [keys[a] for a in committee["candidates"] if a in keys]
        if len(job.committee) < int(committee["quorum"]):
            raise CommitteeUnavailable(
                f"only {len(job.committee)} of the {committee['k']} validators drawn can read sealed prompts")

    def enc_keys(self) -> dict[str, dict[str, str]]:
        """Published encryption keys of every validator this gateway can reach."""
        keys: dict[str, dict[str, str]] = {}
        for v in self.local_validators:
            k = v.enc_key() if hasattr(v, "enc_key") else None
            if k:
                keys[v.validator_id] = k
        keys.update(self.push_validators.enc_keys())
        if self.validator_pool is not None:
            keys.update(self.validator_pool.enc_keys())
        return keys

    def vote_sources(self) -> dict[str, Any]:
        """Every validator this gateway can reach, by address."""
        sources: dict[str, Any] = {}
        for v in self.local_validators:
            if getattr(v, "keypair", None) is not None:
                sources[v.validator_id] = _local_asker(v)
        sources.update(self.push_validators.sources())
        pool = self.validator_pool
        if pool is not None:
            for addr in pool.live():
                sources[addr] = _pool_asker(pool, addr)
        return sources

    def _signed_attestation(self, job: InferenceJob, result: JobResult, payout: str, work_units: int,
                            committee: dict[str, Any] | None) -> Attestation:
        """Votes from the chain-drawn committee, plus the proof the chain re-checks."""
        if result.job_commitment != job.commitment() or not result.receipt_ok():
            raise ReceiptError("the miner's signed receipt is missing or doesn't match the job")
        from haruhi_wallet.address import is_valid_address

        if not is_valid_address(payout):
            raise ReceiptError("signed work needs the miner's payout address; it reported none")
        if committee is None:
            raise CommitteeUnavailable("the chain can't draw a committee for this job yet")
        k, quorum = int(committee["k"]), int(committee["quorum"])
        if int(committee["seed_height"]) != job.seed_height:
            raise CommitteeUnavailable("the committee was not drawn from the job's seed block")
        votes = collect_signed_votes(committee["candidates"], self.vote_sources(), job, result,
                                     quorum=quorum, grace_s=VOTE_GRACE_S)
        if len(votes) < quorum:
            raise CommitteeUnavailable(
                f"only {len(votes)} of the {k} validators drawn for this job answered; {quorum} are needed")
        accepts = sum(1 for v in votes if v.accept)
        return Attestation(
            job_id=job.job_id,
            miner_id=result.miner_id,
            output_hash=result.output_hash,
            votes=votes,
            quorum_passed=accepts >= quorum,
            accept_ratio=accepts / len(votes),
            payout_address=payout,
            work_units=work_units,
            job_kind=job.job_kind,
            job_commitment=result.job_commitment,
            job_inner=job.inner_commitment(),
            trace_root=result.trace_root,
            trace_len=int(result.trace_len),
            payout_pubkey=result.payout_pubkey,
            payout_sig=result.payout_sig,
            model_id=result.model_id,
            tokens_generated=int(result.tokens_generated),
            miner_pubkey=result.miner_pubkey,
            miner_sig=result.miner_sig,
            seed_height=int(committee["seed_height"]),
        )

    def audit(self, job: InferenceJob, output_text: str, job_height: int, beneficiary: str) -> dict[str, Any]:
        """Run a dispute: show the job and its answer to the audit panel the
        chain draws, and if two thirds reject it, file the evidence."""
        from chain.committee import compact_votes

        info = self.chain.audit_committee(job_height, job.job_id, beneficiary)
        output_hash = JobResult.hash_output(output_text)
        if job.commitment() != info["job_commitment"] or output_hash != info["output_hash"]:
            raise ValueError("that is not the job and answer recorded on the chain")
        result = JobResult(job_id=job.job_id, miner_id="", model_id=job.model_id, job_kind=job.job_kind,
                           output_text=output_text, output_hash=output_hash, tokens_generated=0, latency_ms=0.0)
        panel = info["panel"]
        votes = collect_signed_votes(panel["candidates"], self.vote_sources(), job, result,
                                     audit_beneficiary=beneficiary)
        rejects = sum(1 for v in votes if not v.accept)
        out: dict[str, Any] = {
            "upheld": rejects >= int(panel["quorum"]), "rejects": rejects, "answered": len(votes),
            "panel_size": int(panel["k"]), "needed": int(panel["quorum"]),
            "reasons": sorted({v.reason for v in votes if not v.accept}),
        }
        if out["upheld"]:
            out["chain"] = self.chain.dispute({
                "kind": "audit", "job_height": job_height, "job_id": job.job_id, "beneficiary": beneficiary,
                "pool_height": info["pool_height"], "votes": compact_votes(votes),
            })
        return out

    def spot_check(self, job: InferenceJob, result: JobResult, job_height: int, beneficiary: str,
                   miner_endpoint: str | None = None, reveal: dict[str, Any] | None = None,
                   keep: dict[str, Any] | None = None) -> dict[str, Any]:
        """Have the panel recompute one position of a job's logit trace
        (proto/trace.py) and file the evidence if two thirds find a mismatch.
        `reveal`: the miner's reveal from the chain (jobs the chain selected);
        without one the miner is asked directly. `job` must carry the
        readable prompt, or one sealed to the panel (`result.sealed_keys`),
        and `result` the miner's signed receipt. `keep`, if given, receives
        the panel's signed votes and the evidence."""
        from chain.committee import compact_votes

        info = self.chain.audit_committee(job_height, job.job_id, beneficiary, kind="spot")
        if job.commitment() != info["job_commitment"] or result.output_hash != info["output_hash"]:
            raise ValueError("that is not the job and answer recorded on the chain")
        if result.trace_root != info["trace_root"] or not result.receipt_ok():
            raise ValueError("the miner's receipt is not the one recorded on the chain")
        positions = [int(p) for p in info["positions"]]
        if reveal is None:
            ask = InferenceJob(model_id=job.model_id, prompt="", reveal_job_id=job.job_id,
                               reveal_positions=positions)
            try:
                reveal = self._run_miner(ask, miner_url_override=miner_endpoint).metrics.get("reveal")
            except Exception:  # noqa: BLE001 - offline, busy, or an older miner
                reveal = None
        panel = info["panel"]
        out: dict[str, Any] = {"upheld": False, "positions": positions, "panel_size": int(panel["k"]),
                               "needed": int(panel["quorum"])}
        if not reveal:
            # Asked directly, silence proves nothing. For jobs the chain
            # selected, the chain itself slashes a miner that doesn't reveal.
            return {**out, "revealed": False, "reason": "the miner did not reveal those positions"}
        spot = {"positions": positions, "trace_root": info["trace_root"], "trace_len": info["trace_len"],
                "reveal": reveal}
        votes = collect_signed_votes(panel["candidates"], self.vote_sources(), job, result,
                                     audit_beneficiary=beneficiary, spot=spot)
        mismatches = [v for v in votes if not v.accept]
        upheld = len(mismatches) >= int(panel["quorum"])
        if info.get("weights") is not None:  # a panel of the model's own miners, counted by their work on it
            upheld = upheld and (sum(int(info["weights"][v.validator_id]) for v in mismatches)
                                 >= int(info["needed_weight"]))
        out.update(revealed=True, answered=len(votes), matches=len(votes) - len(mismatches),
                   mismatches=len(mismatches), reasons=sorted({v.reason for v in mismatches}),
                   upheld=upheld, model_panel=info.get("weights") is not None)
        evidence = {"kind": "spot", "job_height": job_height, "job_id": job.job_id, "beneficiary": beneficiary,
                    "pool_height": info["pool_height"], "votes": compact_votes(votes)}
        if keep is not None:  # before filing: a node that refuses it mustn't lose it
            keep.update(out, votes=[v.model_dump() for v in votes], evidence=evidence if upheld else None)
        if out["upheld"]:
            out["chain"] = self.chain.dispute(evidence)
        return out

    def judge_check(self, address: str, job: InferenceJob, output_text: str,
                    sealed_keys: dict[str, str]) -> dict[str, Any]:
        """A spot check brought by one of the job's own judges
        (validator/watch.py), whichever gateway had the job. Answers at once,
        and the judge asks again for the outcome:

        `keys`: send the prompt sealed to these panel members' keys.
        `running`: the panel is at it. `done`: its signed votes, and the
        evidence if it found a mismatch.

        Only for a job the chain selected, with its reveal on chain, brought
        by an address whose vote is in it. A check the panel decided isn't run
        again; an undecided one can be brought once by each judge. Raises
        CheckRefused."""
        where = self.chain.job(job.job_id)
        spot = (where or {}).get("spot") or {}
        if where is None or not spot.get("known"):
            raise CheckRefused(409, "the job isn't on this gateway's chain with a block after it yet")
        entry = where["entry"]
        if address not in {v["validator_id"] for v in entry.get("votes") or []}:
            raise CheckRefused(403, "only a validator that voted on this job can bring its check")
        if not spot.get("selected"):
            raise CheckRefused(400, "the chain didn't select this job")
        if not where.get("reveal"):
            raise CheckRefused(409, "the miner's reveal isn't on chain yet")
        if job.prompt or job.commitment() != entry["job_commitment"]:
            raise CheckRefused(400, "that is not the job on the chain, or its prompt isn't sealed")
        if JobResult.hash_output(output_text) != entry["output_hash"]:
            raise CheckRefused(400, "that is not the answer on the chain")
        with self._judge_lock:
            state = self._judge_checks.get(job.job_id)
            if state is not None:
                if state["out"] is None:
                    return {"state": "running"}
                if state["decided"] or address in state["starters"]:
                    return {"state": "done", **state["out"]}
        height = int(where["height"])
        if not job.sealed_prompt or not sealed_keys:
            info = self.chain.audit_committee(height, job.job_id, address, kind="spot")
            keys = self.enc_keys()
            return {"state": "keys", "keys": [keys[a] for a in info["panel"]["candidates"] if a in keys]}
        with self._judge_lock:
            now = time.time()
            for jid in [j for j, s in self._judge_checks.items() if s["out"] is not None and now - s["at"] > 7200]:
                del self._judge_checks[jid]
            state = self._judge_checks.get(job.job_id)
            if state is not None and state["out"] is None:
                return {"state": "running"}
            if sum(1 for s in self._judge_checks.values() if s["out"] is None) >= JUDGE_CHECKS_AT_ONCE:
                raise CheckRefused(409, "busy with other checks; ask again")
            starters = (state["starters"] if state else set()) | {address}
            state = self._judge_checks[job.job_id] = {"at": now, "starters": starters, "decided": False, "out": None}
        result = JobResult.from_entry(entry, output_text)
        result.sealed_keys = dict(sealed_keys)

        def run() -> None:
            keep: dict[str, Any] = {}
            try:
                self.spot_check(job, result, height, address, reveal=where["reveal"], keep=keep)
            except Exception as exc:  # noqa: BLE001 - the judge still gets the votes and files them itself
                print(f"[gateway] a judge's spot check of {job.job_id}: {exc}")
            out = {"upheld": bool(keep.get("upheld")), "matches": keep.get("matches", 0),
                   "mismatches": keep.get("mismatches", 0), "needed": keep.get("needed", 0),
                   "votes": keep.get("votes", []), "evidence": keep.get("evidence")}
            with self._judge_lock:
                state["decided"] = out["upheld"] or 0 < out["needed"] <= out["matches"]
                state["out"] = out

        threading.Thread(target=run, name="judge-check", daemon=True).start()
        return {"state": "running"}

    def queue_spot_check(self, job: InferenceJob, result: JobResult, miner_endpoint: str | None,
                         beneficiary: str) -> bool:
        """Remember a finished job until the chain says whether it is selected
        for a spot check (chain/committee.py). This gateway holds the prompt,
        so it can take the miner's on-chain reveal to the panel. Sealed jobs
        can't be queued: only their payer has the prompt."""
        if not beneficiary or not result.trace_root or not self.chain.enabled or job.prompt_sha256:
            return False
        with self._spot_lock:
            if len(self._spot_queue) >= 5000:
                return False
            self._spot_queue.append({"job": job, "result": result, "endpoint": miner_endpoint,
                                     "beneficiary": beneficiary, "at": time.time()})
            if self._spot_thread is None and os.getenv("SPOT_CHECK_THREAD", "1") != "0":
                self._spot_thread = threading.Thread(target=self._spot_loop, name="spot-checks", daemon=True)
                self._spot_thread.start()
        return True

    def _spot_loop(self) -> None:
        while True:
            time.sleep(15)
            try:
                self.process_spot_queue()
            except Exception as exc:  # noqa: BLE001
                print(f"[gateway] spot check failed: {exc}")

    def process_spot_queue(self) -> list[dict[str, Any]]:
        """Run the queued spot checks whose job is on chain with a block after it."""
        with self._spot_lock:
            waiting, self._spot_queue = self._spot_queue, []
        done: list[dict[str, Any]] = []
        for item in waiting:
            try:
                where = self.chain.job(item["job"].job_id)
            except Exception:  # noqa: BLE001
                where = None
            spot = (where or {}).get("spot") or {}
            if where is None or not spot.get("known"):
                if time.time() - item["at"] < 1800:  # not recorded yet, or no next block yet
                    with self._spot_lock:
                        self._spot_queue.append(item)
                continue
            if not spot.get("selected"):
                continue  # the chain didn't pick it
            reveal = where.get("reveal")
            if reveal is None:
                if int(where["tip"]) <= int(spot["deadline"]):
                    with self._spot_lock:
                        self._spot_queue.append(item)  # the miner still has time
                else:
                    self.spot_stats["checked"] += 1
                    self.spot_stats["no_reveal"] += 1  # the chain slashes it
                continue
            try:
                out = self.spot_check(item["job"], item["result"], int(where["height"]),
                                      item["beneficiary"], item["endpoint"], reveal=reveal)
            except Exception as exc:  # noqa: BLE001
                out = {"upheld": False, "error": str(exc)}
            self.spot_stats["checked"] += 1
            key = ("mismatched" if out.get("upheld") else "no_reveal" if out.get("revealed") is False
                   else "matched" if out.get("matches") else "undecided")
            self.spot_stats[key] += 1
            if out.get("upheld") or out.get("revealed") is False:
                print(f"[gateway] spot check of {item['job'].job_id} on {item['result'].miner_id}: {out}")
            done.append({"job_id": item["job"].job_id, "miner_id": item["result"].miner_id, **out})
        return done

    def _payout_atoms(self) -> int:
        if self.chain.enabled:
            # The chain pays: one block per interval, split by work. The local
            # ledger only logs the job, so it never shows coins that don't exist.
            return 0
        if self.reward_atoms_fixed is not None:
            return self.reward_atoms_fixed
        return reward_atoms(1)

    def _run_miner(
        self,
        job: InferenceJob,
        miner_url_override: str | None = None,
        on_text=None,
    ) -> JobResult:
        url = miner_url_override or self.miner_url
        if url and url.startswith("pull:"):
            if self.pull is None:
                raise MinerBusyError("pull miners are not enabled on this gateway")
            if on_text is None:
                return self.pull.dispatch(url[len("pull:"):], job)
            return self.pull.dispatch(url[len("pull:"):], job, on_text=on_text)
        if url:
            with httpx.Client(timeout=120.0) as client:
                resp = client.post(
                    f"{url.rstrip('/')}/mine",
                    json={"job": job.model_dump()},
                )
                resp.raise_for_status()
                return JobResult.model_validate(resp.json())
        assert self.miner is not None
        if on_text is None:
            return self.miner.run_job(job)
        return self.miner.run_job(job, on_partial=on_text)

    def _collect_votes(self, job: InferenceJob, result: JobResult) -> list[ValidatorVote]:
        votes: list[ValidatorVote] = []
        for v in self.local_validators:
            votes.append(v.evaluate(job, result))
        if self.validator_urls:
            payload = {"job": job.model_dump(), "result": result.model_dump()}
            with httpx.Client(timeout=30.0) as client:
                for url in self.validator_urls:
                    resp = client.post(f"{url.rstrip('/')}/vote", json=payload)
                    resp.raise_for_status()
                    votes.append(ValidatorVote.model_validate(resp.json()))
        return votes

def _pool_asker(pool: ValidatorPool, address: str):
    def ask(job: InferenceJob, result: JobResult, audit_beneficiary: str = "",
            spot: dict | None = None) -> ValidatorVote | None:
        # A spot check replays part of the job on the validator's own model: give it time.
        return pool.ask(address, job, result, SPOT_WAIT_S if spot else VOTE_WAIT_S, audit_beneficiary, spot)
    return ask


def _local_asker(judge: JudgeValidator):
    def ask(job: InferenceJob, result: JobResult, audit_beneficiary: str = "",
            spot: dict | None = None) -> ValidatorVote | None:
        if spot:
            return judge.spot(job, result, audit_beneficiary, spot)
        return judge.audit(job, result, audit_beneficiary) if audit_beneficiary else judge.evaluate(job, result)
    return ask
