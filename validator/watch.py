"""Start spot checks as a job's own judge, without its gateway (docs/spot-checks.md).

A judge already holds the prompt and the answer of every job it voted on.
This keeps them, in memory only, until the chain says the job isn't selected
for a spot check or its pay is released. For a selected job, once the miner's
reveal is on chain:

1. The miner's receipt is rebuilt from the chain entry. A vote doesn't cover
   the trace commitment, so the receipt a judge was shown can differ from the
   recorded one.
2. If this machine holds the model, it replays the job. A match ends it.
3. On a mismatch it asks a gateway, any gateway, to put the check to the
   panel the chain draws. The prompt goes sealed to the panel's keys, so that
   gateway can't read it. The panel's signed votes come back, and this judge
   files the evidence itself too.
4. Without the model, it leaves the check to the job's other judges if two or
   more of them mined the model. Otherwise it takes the check to the panel
   unscreened, in turn, except for sealed prompts: those are only passed on
   after a mismatch.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from proto.schemas import InferenceJob, JobResult, ValidatorVote
from proto.validator_auth import sign_headers

KEEP_JOBS = 2000  # the most jobs kept; the oldest go first
KEEP_BYTES = 64 * 1024 * 1024  # and the most text, whichever is reached first
KEEP_S = 6 * 3600.0  # nothing is kept longer, whatever the chain nodes say
UNRECORDED_S = 7200.0  # a job no node has recorded by then never will be
TURN_BLOCKS = 3  # blocks between one judge's turn and the next, for unscreened checks
HOLD_BLOCKS = 60  # when a chain node doesn't say until when a check can settle
MAX_REPLAYS = 3  # different (trace, positions) replayed per job: nodes should all name one


@dataclass
class _Kept:
    job: InferenceJob  # with the readable prompt
    output_text: str
    sealed: bool  # the asker sealed this prompt
    at: float
    verdicts: dict[tuple, bool | None] = field(default_factory=dict)
    settled: set[tuple] = field(default_factory=set)  # nothing left to do for these
    turn_from: int | None = None  # tip when the reveal was first seen
    gateways_done: set[tuple] = field(default_factory=set)  # (gateway, key)

    @property
    def size(self) -> int:
        return len(self.job.prompt) + len(self.output_text)


class JobWatch:
    def __init__(self, judge, gateways: list[str], chains: list[str], http: Any, log=print) -> None:
        self.judge = judge
        self.address = judge.validator_id
        self.gateways = [g.rstrip("/") for g in gateways if g]
        self.chains = list(dict.fromkeys(c.rstrip("/") for c in chains if c))
        self.http = http
        self.log = log
        self._lock = threading.Lock()
        self._kept: dict[str, _Kept] = {}
        self._bytes = 0
        self.stats = {"matched": 0, "mismatched": 0, "asked": 0, "convicted": 0}

    def __len__(self) -> int:
        with self._lock:
            return len(self._kept)

    def remember(self, job: InferenceJob, result: JobResult) -> bool:
        """Keep a job this validator just judged, if it can be spot-checked."""
        if job.sample_seed < 0 or not result.trace_root:
            return False
        sealed = bool(job.prompt_sha256)
        try:
            if sealed and not job.prompt:
                job = self.judge.open_job(job, result)
        except (KeyError, ValueError, RuntimeError):
            return False
        item = _Kept(job=job, output_text=result.output_text, sealed=sealed, at=time.time())
        with self._lock:
            if job.job_id in self._kept:
                return False
            self._kept[job.job_id] = item
            self._bytes += item.size
            while self._kept and (len(self._kept) > KEEP_JOBS or self._bytes > KEEP_BYTES):
                self._drop_locked(next(iter(self._kept)))
        return True

    def _drop_locked(self, job_id: str) -> None:
        item = self._kept.pop(job_id, None)
        if item is not None:
            self._bytes -= item.size

    def step(self) -> None:
        """Look every kept job up once and do what is due."""
        with self._lock:
            waiting = list(self._kept.items())
        for job_id, item in waiting:
            try:
                finished = self._look(item)
            except Exception as exc:  # noqa: BLE001 - one job's trouble must not stop the others
                self.log(f"[validator] spot check of {job_id} failed: {exc}")
                finished = False
            if finished or time.time() - item.at > KEEP_S:
                with self._lock:
                    self._drop_locked(job_id)

    def run(self, stop: threading.Event, every_s: float = 20.0) -> None:
        while not stop.wait(every_s):
            self.step()

    # ---- one job

    def _look(self, item: _Kept) -> bool:
        """True once there is nothing left to do. Every chain node is asked,
        and the job is only dropped when all that answered agree, so one node
        that lies or lags can't end a check."""
        infos, unknown = [], 0
        for chain in self.chains:
            try:
                r = self.http.get(f"{chain}/work/job/{item.job.job_id}", timeout=10)
                if r.status_code == 404:
                    unknown += 1
                elif r.status_code == 200:
                    info = r.json()
                    info["spot"]["known"], int(info["tip"]), int(info["height"])  # must be there
                    infos.append(info)
            except Exception:  # noqa: BLE001 - that node is down or answering nonsense
                continue
        if not infos:
            return unknown > 0 and time.time() - item.at > UNRECORDED_S
        return all([self._handle(item, info) for info in infos]) and not unknown

    def _handle(self, item: _Kept, info: dict[str, Any]) -> bool:
        spot, entry, tip = info["spot"], info["entry"], int(info["tip"])
        if not spot["known"]:
            return False
        settle_by = int(spot.get("settle_by") or int(info["height"]) + HOLD_BLOCKS - 1)
        if not spot.get("selected") or tip >= settle_by:
            return True
        reveal = info.get("reveal")
        if not reveal:
            return False  # the chain itself slashes a miner that stays silent
        result = JobResult.from_entry(entry, item.output_text)
        if (entry["job_id"] != item.job.job_id or result.job_commitment != item.job.commitment()
                or result.output_hash != JobResult.hash_output(item.output_text)):
            return True  # not the job and answer this validator judged
        positions = [int(p) for p in spot["positions"]]
        key = (result.trace_root, tuple(positions))
        if key in item.settled:
            return True
        if item.turn_from is None:
            item.turn_from = tip
        if key not in item.verdicts:
            if len(item.verdicts) >= MAX_REPLAYS:
                return True
            vote = self.judge.spot(item.job, result, self.address, {
                "positions": positions, "trace_root": result.trace_root, "trace_len": result.trace_len,
                "reveal": reveal})
            item.verdicts[key] = None if vote is None else vote.accept
            if vote is not None:
                self.stats["matched" if vote.accept else "mismatched"] += 1
            if vote is not None and not vote.accept:
                self.log(f"[validator] job {item.job.job_id}: the miner's reveal doesn't match its model "
                         f"({vote.reason}); asking the panel")
        verdict = item.verdicts[key]
        if verdict is None and (item.sealed or len(spot.get("holders") or []) >= 2):
            verdict = True  # nothing for this judge to do
        if verdict is None:
            judges = [v["validator_id"] for v in entry.get("votes") or []]
            turn = judges.index(self.address) if self.address in judges else len(judges)
            if tip < item.turn_from + TURN_BLOCKS * turn:
                return False
        if verdict or self._ask_panel(item, info, key):
            item.settled.add(key)
            return True
        return False

    # ---- the panel, through any gateway

    def _ask_panel(self, item: _Kept, info: dict[str, Any], key: tuple) -> bool:
        """True once a gateway brought the panel's answer, or none is left to ask."""
        for gateway in self.gateways:
            if (gateway, key) in item.gateways_done:
                continue
            try:
                out = self._check(gateway, item, info)
            except Exception as exc:  # noqa: BLE001 - down or answering nonsense: try the next, come back later
                self.log(f"[validator] {gateway} can't run the spot check now: {exc}")
                continue
            state = out.get("state")
            if state in ("running", "retry"):
                if state == "running":
                    return False  # one gateway at a time: the panel shouldn't replay it twice
                continue
            if state == "done" and self._settled_by(item, info, key, out):
                return True
            item.gateways_done.add((gateway, key))  # refused, or no panel answer from there
        return all((g, key) in item.gateways_done for g in self.gateways)

    def _post(self, gateway: str, payload: dict[str, Any]) -> dict[str, Any]:
        path = "/v1/validator/check"
        body = json.dumps(payload).encode()
        r = self.http.post(gateway + path, content=body, timeout=60,
                           headers=sign_headers(self.judge.keypair, path, body))
        if r.status_code == 200:
            return r.json()
        if r.status_code in (409, 429) or r.status_code >= 500:
            return {"state": "retry"}  # its node is behind, it is busy, or it is having trouble
        self.log(f"[validator] {gateway} refused the spot check: {r.status_code} {r.text[:200]}")
        return {"state": "refused"}

    def _check(self, gateway: str, item: _Kept, info: dict[str, Any]) -> dict[str, Any]:
        from proto.sealing import encrypt_prompt, prompt_sha256, seal

        # Always sent sealed: this gateway may not be the one that had the
        # prompt. The commitment covers the prompt's hash, so it stays the same.
        job = item.job.model_copy(update={
            "prompt": "", "prompt_sha256": prompt_sha256(item.job.prompt), "sealed_prompt": "", "prompt_key": "",
            "committee": []})
        payload = {"job": job.model_dump(), "output_text": item.output_text, "sealed_keys": {}}
        out = self._post(gateway, payload)
        if out.get("state") != "keys":
            return out
        panel = self._panel(info)
        keys = [k for k in out.get("keys") or [] if k.get("validator_id") in panel and self._key_ok(k)]
        if not keys:
            return {"state": "refused"}
        ciphertext, k = encrypt_prompt(item.job.prompt)
        payload["job"]["sealed_prompt"] = ciphertext
        payload["sealed_keys"] = {e["validator_id"]: seal(e["enc_pubkey"], k) for e in keys}
        out = self._post(gateway, payload)
        if out.get("state") == "running":
            self.stats["asked"] += 1
        return out

    @staticmethod
    def _key_ok(k: dict[str, str]) -> bool:
        from proto.sealing import enc_key_ok
        from proto.signing import validator_address

        try:
            return (validator_address(k["validator_pubkey"]) == k["validator_id"]
                    and enc_key_ok(k["validator_pubkey"], k["enc_pubkey"], k["enc_sig"]))
        except (KeyError, TypeError, ValueError):
            return False

    def _panel(self, info: dict[str, Any]) -> set[str]:
        """Who the chain draws for this check: the prompt is sealed to nobody else."""
        for chain in self.chains:
            try:
                r = self.http.get(f"{chain}/work/audit_committee?job_height={int(info['height'])}"
                                  f"&job_id={info['entry']['job_id']}&beneficiary={self.address}&kind=spot", timeout=10)
                if r.status_code == 200:
                    return set(r.json()["panel"]["candidates"]) - {self.address}
            except Exception:  # noqa: BLE001
                continue
        return set()

    def _settled_by(self, item: _Kept, info: dict[str, Any], key: tuple, out: dict[str, Any]) -> bool:
        """Whether the panel's answer ends it. The gateway isn't taken at its
        word: a conviction must be accepted by a chain node this judge asks,
        and a "match" needs the panel's own signatures."""
        if out.get("upheld") and out.get("evidence"):
            for chain in self.chains:
                try:
                    r = self.http.post(f"{chain}/work/dispute", json=out["evidence"], timeout=30)
                except Exception:  # noqa: BLE001
                    continue
                if r.status_code == 200 or "already" in r.text:
                    self.stats["convicted"] += 1
                    self.log(f"[validator] job {item.job.job_id}: the panel found a mismatch too; evidence filed")
                    return True
            return False
        panel, matched = self._panel(info), set()
        for raw in out.get("votes") or []:
            try:
                v = ValidatorVote.model_validate(raw)
            except ValueError:
                continue
            if (v.accept and v.validator_id in panel and v.job_id == item.job.job_id
                    and v.job_commitment == item.job.commitment() and v.trace_root == key[0]
                    and tuple(v.spot_positions) == key[1] and v.miner_pubkey == info["entry"]["miner_pubkey"]
                    and v.output_hash == info["entry"]["output_hash"] and v.signature_ok()):
                matched.add(v.validator_id)
        return len(matched) >= max(1, int(out.get("needed") or 1))
