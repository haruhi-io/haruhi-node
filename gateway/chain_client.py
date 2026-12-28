"""Submit attested PoUW work to the reference chain node."""

from __future__ import annotations

import os
from typing import Any

import httpx

from gateway.payer import MATCH_DRAWN_PAY
from proto.schemas import Attestation, InferenceJob, JobResult, PouwCommitment
from haruhi_wallet.tx import TransferTx
from wallet.fees import transfer_fee


class ChainSubmitError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"chain refused work ({status}): {detail}")
        self.status = status
        self.detail = detail


class ChainClient:
    def __init__(self, base_url: str | None = None) -> None:
        self.base_url = (base_url if base_url is not None else os.getenv("CHAIN_URL", "")).rstrip(
            "/"
        )

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    def tip_height(self) -> int | None:
        if not self.enabled:
            return None
        return int(self._get("/health").get("height", 0))

    def tip_heights(self) -> tuple[int, int | None] | None:
        """(height, work height) of the tip. The height moves every minute while
        the node seals blocks without jobs; the work height moves only when jobs
        land (docs/BLOCKS-WITHOUT-JOBS.md)."""
        if not self.enabled:
            return None
        h = self._get("/health")
        work = h.get("work_height")
        return int(h.get("height", 0)), (int(work) if work is not None else None)

    def _get(self, path: str) -> dict[str, Any]:
        with httpx.Client(timeout=10.0) as client:
            resp = client.get(f"{self.base_url}{path}")
            resp.raise_for_status()
            return resp.json()

    def burn_rules(self) -> tuple[int, int]:
        """(burn floor per work unit right now, least fee any transfer burns)."""
        rules = self._get("/work/pending")
        return int(rules["min_burn_atoms_per_unit"]), int(rules.get("min_tx_fee_atoms", 1000))

    def matching_tip(self) -> int:
        """The tip per work unit that matches what the chain's own jobs pay; 0 on a chain without them."""
        return int(self._get("/work/pending").get("matching_tip_atoms_per_unit") or 0) if MATCH_DRAWN_PAY else 0

    def transfer_fee(self) -> int:
        """A fee that is enough for a transfer that pays for no job."""
        return transfer_fee(self._get("/work/pending"))

    def returns_unused_burn(self) -> bool:
        """Whether the chain gives a payer back the burn their job didn't use."""
        return bool(self._get("/work/pending").get("returns_unused_burn"))

    def model_list(self) -> dict[str, int] | None:
        """model id -> work weight for the models the chain records work for;
        None if it takes any (or doesn't say)."""
        models = self._get("/work/pending").get("models")
        return None if models is None else {m: int(v["work_weight"]) for m, v in models.items()}

    def median_work(self) -> int | None:
        """Median work units per block the burn floor (and, from
        REWARD_BY_WORK_FROM_HEIGHT, the reward) is measured against.
        None from a node that doesn't publish it."""
        value = self._get("/work/pending").get("burn_floor_median_work")
        return int(value) if value is not None else None

    def in_bootstrap(self) -> bool:
        """Whether the next block still takes work without a payment
        (before work height FEE_REQUIRED_FROM_HEIGHT, when nobody holds coins
        yet; blocks without jobs don't count toward it)."""
        return not self._get("/work/pending")["fees_required"]

    def outside_validators(self) -> int:
        """Validators in the chain's pool at the tip that are not the founder's."""
        return int(self._get("/work/pool")["outside_validators"])

    def account(self, address: str) -> tuple[int, int]:
        """(spendable atoms, next nonce) for `address`, counting the mempool."""
        bal = int(self._get(f"/wallet/balance/{address}")["atoms"])
        n = self._get(f"/wallet/nonce/{address}")
        return bal - int(n.get("pending_spend_atoms", 0)), int(n["next_nonce"])

    def hold(self, payment: TransferTx, identity: Any = None) -> dict[str, Any]:
        """Reserve a self-pay payment on the chain while its job runs, so the
        payer can't spend that nonce from under the miner. With `identity`
        (the gateway's node key) only this gateway can release it early.
        Raises ChainSubmitError."""
        return self._post("/work/hold", {"payment": payment.model_dump(),
                                         "gateway_pubkey": identity.node_id if identity else ""})

    def send(self, tx: TransferTx) -> dict[str, Any]:
        """Broadcast a plain signed transfer (not a job payment). Raises ChainSubmitError."""
        return self._post("/tx/send", tx.model_dump())

    def release(self, txid: str, identity: Any = None) -> None:
        """Free a held payment whose job didn't go through. Best effort: an
        unreleased hold lapses on its own."""
        from proto.signing import release_message

        sig = identity.sign(release_message(txid)).hex() if identity else ""
        try:
            self._post("/work/release", {"txid": txid, "signature": sig})
        except Exception:  # noqa: BLE001
            pass

    def committee(self, job_commitment: str, payout_address: str,
                  seed_height: int | None = None) -> dict[str, Any]:
        """The chain's committee for a job, drawn at `seed_height` (default:
        the tip), and whether signed work is required for the next block."""
        from urllib.parse import urlencode

        q = {"job_commitment": job_commitment, "payout_address": payout_address}
        if seed_height is not None and seed_height >= 0:
            q["seed_height"] = seed_height
        return self._get(f"/work/committee?{urlencode(q)}")

    def audit_committee(self, job_height: int, job_id: str, beneficiary: str,
                        kind: str = "audit") -> dict[str, Any]:
        from urllib.parse import urlencode

        q = urlencode({"job_height": job_height, "job_id": job_id, "beneficiary": beneficiary, "kind": kind})
        return self._get(f"/work/audit_committee?{q}")

    def job(self, job_id: str) -> dict[str, Any] | None:
        """Where a job was recorded ({height, tip, entry}), or None if not yet."""
        try:
            return self._get(f"/work/job/{job_id}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise

    def dispute(self, evidence: dict[str, Any]) -> dict[str, Any]:
        return self._post("/work/dispute", evidence)

    def submit_pouw(
        self,
        job: InferenceJob,
        result: JobResult,
        attestation: Attestation,
        payment: TransferTx | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            return {"skipped": True, "reason": "CHAIN_URL not set"}
        commitment = PouwCommitment(
            job_id=job.job_id,
            job_commitment=job.commitment(),
            output_hash=result.output_hash,
            work_root=attestation.work_root(),
            miner_id=result.miner_id,
            validator_ids=[v.validator_id for v in attestation.votes],
            payout_address=attestation.payout_address,
            work_units=attestation.work_units,
        )
        # Paid to the address the miner itself reported, bound into the work root.
        # Never the gateway's own address.
        payload: dict[str, Any] = {
            "commitment": commitment.model_dump(),
            "attestation": attestation.model_dump(),
        }
        if payment is not None:
            payload["payment"] = payment.model_dump()
        return self._post("/work/submit", payload)

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(f"{self.base_url}{path}", json=payload)
            if resp.status_code >= 400:
                raise ChainSubmitError(resp.status_code, resp.text)
            return resp.json()