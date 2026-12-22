"""HTTP validator service: POST /vote with job+result, returns a signed ValidatorVote.

The validator signs with a wallet key (VALIDATOR_WALLET, label
VALIDATOR_LABEL, created on first start). Its identity is that key's
address: put it in the chain's BOOTSTRAP_VALIDATORS for a network's first
judges, or mine with it to join the work-weighted pool (chain/committee.py).
"""

from __future__ import annotations

import os

from fastapi import FastAPI
from pydantic import BaseModel

from proto.schemas import InferenceJob, JobResult, ValidatorVote
from validator.judge import JudgeValidator

app = FastAPI(title="PoUW Validator", version="0.2.0")


def _load_judge() -> JudgeValidator:
    path = os.getenv("VALIDATOR_WALLET", "")
    if not path:
        return JudgeValidator(validator_id=os.getenv("VALIDATOR_ID", "validator-1"))
    from haruhi_wallet.store import WalletStore

    label = os.getenv("VALIDATOR_LABEL", "validator")
    store = WalletStore(path)
    if label not in {a.label for a in store.accounts}:
        acct = store.create(label)
        print(f"[validator] created validator key {acct.address} in {path}")
    return JudgeValidator(keypair=store.keypair(label), embedder=_load_embedder())


def _load_embedder():
    """EMBED_MODEL_PATH (with EMBED_MODEL_ID, default nomic-embed-text-v1.5):
    an embedding model to recompute embedding answers with (docs/BUILDERS.md).
    Without it, embedding answers are only checked for their shape."""
    path = os.getenv("EMBED_MODEL_PATH", "")
    if not path:
        return None
    from miner.worker import MinerWorker

    worker = MinerWorker(model_path=path, model_id=os.getenv("EMBED_MODEL_ID", "nomic-embed-text-v1.5"))
    if worker.job_kind != "embed" or worker.backend != "llama":
        print(f"[validator] EMBED_MODEL_PATH {path} isn't a loadable embedding model; not recomputing")
        return None
    if not worker._holds_exact_model(worker.model_id):
        print(f"[validator] EMBED_MODEL_PATH {path} isn't the build the registry pins for {worker.model_id}; "
              "not recomputing")
        return None
    print(f"[validator] recomputing embedding answers with {worker.model_id}")
    return worker.embed_vectors


judge = _load_judge()


class VoteRequest(BaseModel):
    job: InferenceJob
    result: JobResult


@app.get("/health")
def health() -> dict[str, object]:
    return {"status": "ok", "validator_id": judge.validator_id, "signs": judge.keypair is not None,
            "enc_key": judge.enc_key()}


@app.post("/vote", response_model=ValidatorVote)
def vote(body: VoteRequest) -> ValidatorVote:
    return judge.evaluate(body.job, body.result)


class AuditRequest(VoteRequest):
    beneficiary: str


class SpotRequest(AuditRequest):
    spot: dict


@app.post("/spot")
def spot(body: SpotRequest) -> ValidatorVote | None:
    """Spot-check one revealed trace position. This service holds no model,
    so it only votes on reveals that are provably malformed; else null."""
    return judge.spot(body.job, body.result, body.beneficiary, body.spot)


@app.post("/audit", response_model=ValidatorVote)
def audit(body: AuditRequest) -> ValidatorVote:
    """Re-judge a disputed job (chain/committee.py "Disputes")."""
    return judge.audit(body.job, body.result, body.beneficiary)


def main() -> None:
    import uvicorn

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8101"))
    uvicorn.run("validator.service:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()
