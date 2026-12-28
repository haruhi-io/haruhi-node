"""Inference gateway: matches jobs to miners, has validators judge them, and
hands the work to the chain. Every job is paid by whoever asked for it, from
their own wallet (`/v1/jobs`); the gateway holds no coins and pays nobody."""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from gateway import apidocs
from gateway.blocklist import Blocklist
from gateway.sanctions import SDN_CSV_URL, SanctionsList
from gateway.terms import TERMS_NOT_ACCEPTED, TermsLog, terms_info
from gateway.ratelimit import KeyedLimiter, RateLimited, retry_after_header
from gateway.chain_client import ChainSubmitError
from gateway.market import AUTO_MODEL, CapacityMarket
from gateway.payer import PaymentError, min_charge_for, quoted_floor, split_charge
from proto.units import hrh
from gateway.orchestrator import CheckRefused, CommitteeUnavailable, ModelMismatchError, Orchestrator, ReceiptError
from gateway.pull import AuthError, PullMiners
from gateway.selfpay import OutsideValidators, PreparedJob, PreparedJobs, SelfPayError
from gateway.validators import ValidatorAuthError, ValidatorPool, as_dict as task_dict
from ledger.rewards import RewardLedger
from miner.capacity import build_capacity_offer
from miner.worker import MinerBusyError
from miner.share import evaluate_share, share_reward_atoms
from proto.capacity import CapacityOffer, QuoteRequest
from proto.chat import ChatError, decode_output, job_prompt, parse_chat
from proto.schemas import (
    ChatCompletionRequest, ChatMessage, InferenceJob, JobResult, billable_units, canonical_job_params,
    job_accepted, job_kind_accepted, priority_memo,
)
from haruhi_wallet.address import is_valid_address
from haruhi_wallet.tx import TransferTx

ATOMS_PER_COIN = 100_000_000
LEDGER_PATH = os.getenv("LEDGER_PATH", "data/rewards.db")
USE_MARKET = os.getenv("USE_CAPACITY_MARKET", "1") not in ("0", "false", "False")
# Used when a request names no model. Set it to whatever is reliably served
# (the 8B at launch). Never the largest model by default.
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "pouw-cpu-8b")
# Used for an embedding job that names no model (or pouw-auto).
DEFAULT_EMBED_MODEL = os.getenv("DEFAULT_EMBED_MODEL", "nomic-embed-text-v1.5")
# Prompts are not priced yet (the price covers max_tokens only),
# and reading a long prompt is the slowest part of CPU inference. Miners refuse
# prompts over their context (N_CTX, 2048 tokens on the frontier) anyway; this
# refuses them up front with a clear error. ~3 characters per token is a safe
# lower bound for English, so 6,000 characters stays under 2,048 tokens.
MAX_PROMPT_CHARS = int(os.getenv("MAX_PROMPT_CHARS", "6000"))
# Per-key limits, per minute; 0 (the default here) turns one
# off, and deploy/home/docker-compose.yml turns them on (240 / 120). The home
# Caddy limits per IP; these follow the miner or validator key across
# addresses. A miner polls about 3 times a minute per slot while idle, and
# again straight after each job.
MINER_POLL_RATE_PER_MIN = int(os.getenv("MINER_POLL_RATE_PER_MIN", "0"))
VALIDATOR_POLL_RATE_PER_MIN = int(os.getenv("VALIDATOR_POLL_RATE_PER_MIN", "0"))


def _prompt_too_long(prompt: str) -> HTTPException | None:
    if MAX_PROMPT_CHARS > 0 and len(prompt) > MAX_PROMPT_CHARS:
        return HTTPException(status_code=413, detail={
            "error": "prompt_too_long",
            "message": f"the prompt is {len(prompt)} characters; this gateway takes at most {MAX_PROMPT_CHARS}",
        })
    return None

# Operator-only routes (blocking a paying address, listing a push miner).
ADMIN_KEY = os.getenv("GATEWAY_ADMIN_KEY", "")
# SQLite file for the paying addresses blocked after abuse reports. Empty
# keeps the list in memory, so it resets when the gateway restarts.
BLOCKLIST_PATH = os.getenv("BLOCKLIST_PATH", "")
# OFAC screening: paying and payout addresses on
# OFAC's SDN list are refused. The list is downloaded every
# SANCTIONS_REFRESH_HOURS (0, the default here, never downloads; the compose
# files set 24) and saved to SANCTIONS_PATH so a restart keeps it.
# Geo-blocking happens at the edge (deploy/edge/write-caddyfile.sh).
SANCTIONS_PATH = os.getenv("SANCTIONS_PATH", "")
SANCTIONS_URL = os.getenv("SANCTIONS_URL", SDN_CSV_URL)
SANCTIONS_REFRESH_HOURS = float(os.getenv("SANCTIONS_REFRESH_HOURS", "0"))
# Clickwrap terms (gateway/terms.py). With TERMS_VERSION set, /v1/jobs needs
# `accept_terms` equal to it (else 428 terms_not_accepted); empty asks for
# nothing (testnet). Each (paying address, version) is logged the first time
# it is accepted, in TERMS_LOG_PATH (empty: in memory), as evidence of assent.
TERMS_VERSION = os.getenv("TERMS_VERSION", "").strip()
TERMS_URL = os.getenv("TERMS_URL", "https://haruhi.io/terms")
PRIVACY_URL = os.getenv("PRIVACY_URL", "https://haruhi.io/abuse")
RISK_URL = os.getenv("RISK_URL", "https://haruhi.io/risk")
TERMS_LOG_PATH = os.getenv("TERMS_LOG_PATH", "")
# Wind-down. GATEWAY_NOTICE: a short public notice shown in
# /health and in every refusal below. GATEWAY_CLOSED: any value but empty or
# "0" makes /v1/jobs and /v1/quote answer 503 gateway_closed; jobs already
# prepared still run, validate and settle.
GATEWAY_NOTICE = os.getenv("GATEWAY_NOTICE", "").strip()
GATEWAY_CLOSED = os.getenv("GATEWAY_CLOSED", "").strip() not in ("", "0", "false", "False")
# Logging policy (docs/LOGGING-POLICY.md): no prompt or answer
# text is stored, and no record of who paid: that is the payer's own transfer, on chain.

TAG_INFERENCE = "Inference"
TAG_SELF_PAY = "Pay with your own coins"
TAG_OPERATOR = "Operator"
TAG_NETWORK = "Network"
TAG_MINERS = "Miners"
TAG_VALIDATORS = "Validators"

app = FastAPI(
    title="Haruhi Inference API",
    version="0.4.0",
    description="LLM inference run by Haruhi miners, paid in HRH from your own wallet.",
    # /docs is the hand-laid-out reference (gateway/apidocs.py); Swagger stays for poking.
    docs_url="/swagger",
    openapi_tags=[
        {"name": TAG_INFERENCE, "description": "Ask a model something, see the models and what they cost."},
        {"name": TAG_SELF_PAY, "description": "Pay the miner for each request straight from your own "
         "wallet. The gateway never holds your coins, and there are no accounts or keys."},
        {"name": TAG_NETWORK, "description": "Gateway health, live miners, recent rewards."},
        {"name": TAG_MINERS, "description": "Used by mining software, not by API users."},
        {"name": TAG_VALIDATORS, "description": "Used by validator software. Validators connect out, "
         "take judging tasks for jobs the chain drew them for, and send back signed votes."},
        {"name": TAG_OPERATOR, "description": "For whoever runs this gateway (admin key)."},
    ],
)
ledger = RewardLedger(LEDGER_PATH)
orchestrator = Orchestrator(ledger=ledger)
blocklist = Blocklist(BLOCKLIST_PATH)
sanctions = SanctionsList(SANCTIONS_PATH, SANCTIONS_URL, SANCTIONS_REFRESH_HOURS)
sanctions.start()
terms_log = TermsLog(TERMS_LOG_PATH)
market = CapacityMarket()
pull = PullMiners(market)
orchestrator.pull = pull
prepared = PreparedJobs()
outside_validators = OutsideValidators()  # SELF_PAY_MIN_OUTSIDE_VALIDATORS (gateway/selfpay.py)
validator_pool = ValidatorPool()
miner_poll_limit = KeyedLimiter(MINER_POLL_RATE_PER_MIN)
validator_poll_limit = KeyedLimiter(VALIDATOR_POLL_RATE_PER_MIN)
validator_check_limit = KeyedLimiter(int(os.getenv("VALIDATOR_CHECK_RATE_PER_MIN", "120")))


def _limit(limiter: KeyedLimiter, key: str, what: str) -> None:
    """429 with Retry-After once `key` is over its per-minute limit."""
    try:
        limiter.check(key)
    except RateLimited as exc:
        raise HTTPException(status_code=429, headers=retry_after_header(exc), detail={
            "error": "rate_limited",
            "message": f"too many requests for this {what}; {exc}",
        }) from exc
orchestrator.validator_pool = validator_pool


def _gateway_identity():
    """This gateway's node key: it signs the release of self-pay holds it
    placed, so nobody else can free a payment while its miner works."""
    path = os.getenv("GATEWAY_KEY", "")
    if not path and os.getenv("CHAIN_URL"):
        path = os.path.join(os.path.dirname(LEDGER_PATH) or ".", "gateway_key.json")
    if not path:
        return None
    from shard.transport import NodeIdentity

    return NodeIdentity.load_or_create(path)


gateway_identity = _gateway_identity()


def register_local_miner() -> None:
    """Advertise the in-process miner (no MINER_URL) for exactly what it runs."""
    worker = orchestrator.miner
    if worker is None or orchestrator.miner_url:
        return
    offer = build_capacity_offer(
        miner_id=worker.miner_id,
        model_id=worker.model_id,
        model_path=worker.model_path,
        backend=worker.backend,
    )
    offer.endpoint = ""  # run in-process
    if getattr(worker, "identity", None) is not None:
        from proto.sealing import publish_enc_key

        offer.node_pubkey = worker.identity.node_id
        offer.enc_pubkey, offer.enc_sig = publish_enc_key(worker.identity)
    market.register_offer(offer, pinned=True)


register_local_miner()


class BlockPayerRequest(BaseModel):
    address: str
    reason: str = Field(default="abuse report", max_length=200)
    blocked: bool = Field(default=True, description="false lifts the block")


class ShareRequest(BaseModel):
    miner_id: str
    total_ram_gb: float
    share_gb: float | None = None


class SharePayoutRequest(BaseModel):
    job_atoms: int
    shares_gb: list[float]


class ChatCompletionResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    created: int
    model: str
    choices: list[dict[str, Any]]
    usage: dict[str, int]
    pouw: dict[str, Any] = Field(default_factory=dict)


def _require_admin(x_admin_key: str | None) -> None:
    """Operator-only routes: always need GATEWAY_ADMIN_KEY."""
    import hmac

    if not ADMIN_KEY or not x_admin_key or not hmac.compare_digest(x_admin_key, ADMIN_KEY):
        raise HTTPException(status_code=403, detail="admin key required")


def _sample_seed() -> int:
    """A fresh sampling seed for a job (proto/trace.py): with it the miner
    samples by the public rule and commits to a logit trace. -1 without a
    chain, where nobody could check one."""
    import secrets

    return secrets.randbelow(2**31) if orchestrator.chain.enabled else -1


def _spot_beneficiary() -> str:
    """Who receives the checker's share when this gateway's own spot checks convict."""
    return os.getenv("SPOT_BENEFICIARY", "")


def _endpoint_of(miner_id: str) -> str | None:
    offer = market.offers.get(miner_id)
    return offer.endpoint or None if offer is not None else None


def _seed_height() -> int:
    """The chain tip, which a new job names as the block its validators are
    drawn from (chain/committee.py). -1 without a chain."""
    if not orchestrator.chain.enabled:
        return -1
    try:
        tip = orchestrator.chain.tip_height()
    except Exception:  # noqa: BLE001 - chain down: the job fails later with a clear error
        return -1
    return -1 if tip is None else int(tip)


def _budget_atoms(body: ChatCompletionRequest) -> int | None:
    if body.max_price_atoms is not None:
        return body.max_price_atoms
    if body.max_price_coins is not None:
        return int(body.max_price_coins * ATOMS_PER_COIN)
    return None


@app.get("/health", tags=[TAG_NETWORK], summary="Gateway health",
         responses=apidocs.example(apidocs.EX_HEALTH))
def health() -> dict[str, Any]:
    chain_height = chain_work_height = None
    try:
        chain_height, chain_work_height = orchestrator.chain.tip_heights() or (None, None)
    except Exception:  # noqa: BLE001
        chain_height = chain_work_height = None
    return {
        "status": "ok",
        "height": ledger.next_height() - 1,
        "chain_height": chain_height,
        "chain_work_height": chain_work_height,  # blocks with jobs: moves only when work lands
        "chain_url": orchestrator.chain.base_url or None,
        "capacity_market": USE_MARKET,
        "pays_on_chain": orchestrator.chain.enabled,
        "network": market.network_stats(),
        "pull": pull.stats(),
        "validators": validator_pool.stats(),
        "gateway_key": gateway_identity.node_id if gateway_identity else None,
        "sanctions": sanctions.stats(),
        "terms": {"required": bool(TERMS_VERSION), "version": TERMS_VERSION or None},
        "notice": GATEWAY_NOTICE or None,
        "closed": GATEWAY_CLOSED,
    }


def _require_open() -> None:
    """503 gateway_closed once this gateway is winding down (GATEWAY_CLOSED)."""
    if GATEWAY_CLOSED:
        raise HTTPException(status_code=503, detail={
            "error": "gateway_closed",
            "message": "this gateway takes no new jobs" + (f": {GATEWAY_NOTICE}" if GATEWAY_NOTICE else ""),
            "notice": GATEWAY_NOTICE or None,
        })


def _terms() -> dict[str, Any]:
    return terms_info(TERMS_VERSION, TERMS_URL, PRIVACY_URL, RISK_URL)


@app.get("/v1/terms", tags=[TAG_SELF_PAY], summary="Terms a self-pay job must accept",
         responses=apidocs.example(apidocs.EX_TERMS))
def get_terms() -> dict[str, Any]:
    """The terms of service, privacy notice and risk notice this gateway
    asks you to accept. When `required` is true, read them and send
    `accept_terms` equal to `version` with every `POST /v1/jobs`. A new
    version means reading and accepting again."""
    return _terms()


def _require_terms(payer_address: str, accepted: str) -> None:
    """428 unless the request accepts this gateway's current terms; logs the first acceptance."""
    if not TERMS_VERSION:
        return
    if accepted != TERMS_VERSION:
        t = _terms()
        raise HTTPException(status_code=428, detail={
            "error": TERMS_NOT_ACCEPTED,
            "message": f"accept this gateway's terms (version {TERMS_VERSION}) first: read {t['terms_url']}, "
                       f"{t['privacy_url']} and {t['risk_url']}, then send accept_terms={TERMS_VERSION!r}",
            **t,
        })
    terms_log.record(payer_address, TERMS_VERSION)


@app.get("/v1/models", tags=[TAG_INFERENCE], summary="List models",
         responses=apidocs.example(apidocs.EX_MODELS))
def list_models() -> dict[str, Any]:
    """Every model in this gateway's default catalog, marked live or not
    (`catalogued: true`), then every other model a live miner serves
    (`catalogued: false`). An uncatalogued model's id is `sha256:<file hash>`:
    that names the exact weights, so you never get a substitute. `names` are
    the labels miners gave it, unchecked. It counts work weight 1.

    `min_price_atoms_per_1k_tokens` is the least 1,000 output tokens of that
    model can cost: the chain's burn floor times the model's work weight."""
    market.reload_registry()
    market.refresh_offers()
    if orchestrator.chain.enabled:
        try:
            market.listed = orchestrator.chain.model_list()
        except Exception:  # noqa: BLE001 - chain unreachable: keep the last list
            pass
    avail = market.availability()
    auto = market.match(AUTO_MODEL, 256)
    # Least a request can pay per 1,000 output tokens of a weight-1 model.
    floor_1k = None
    if orchestrator.chain.enabled:
        try:
            floor_1k = min_charge_for(quoted_floor(orchestrator.chain.burn_rules()[0]), 1000,
                                      match_per_unit=orchestrator.chain.matching_tip())
        except Exception:  # noqa: BLE001 - chain unreachable: list models without prices
            floor_1k = None
    data: list[dict[str, Any]] = [
        {
            "id": AUTO_MODEL,
            "object": "model",
            "owned_by": "pouw",
            "pouw": {
                "available": auto.matched,
                "resolves_to": auto.model_id if auto.matched else None,
                "description": "Largest model live right now that fits your max price.",
            },
        }
    ]
    for m in market.list_models():
        weight = (market.listed or {}).get(m.model_id, m.work_weight)
        data.append(
            {
                "id": m.model_id,
                "object": "model",
                "owned_by": "pouw",
                "pouw": {
                    **avail.get(m.model_id, {}),
                    "size_class": m.size_class,
                    "min_ram_gb": m.min_ram_gb,
                    "sharding": m.sharding,
                    "description": m.description,
                    "work_weight": weight,
                    "min_price_atoms_per_1k_tokens": (
                        (floor_1k * billable_units(m.job_kind, 1000, weight) // 1000) if floor_1k else None),
                    # "text" models chat; "embed" models take embedding jobs.
                    "job_kind": m.job_kind,
                    # How it writes tool calls; null: it can't take `tools`.
                    "tool_format": m.tool_format,
                },
            }
        )
    for mid, a in avail.items():
        if a.get("catalogued"):
            continue
        data.append(
            {
                "id": mid,
                "object": "model",
                "owned_by": "pouw",
                "pouw": {
                    **a,
                    "size_class": "unknown",
                    "min_ram_gb": 0,
                    "sharding": None,
                    "description": "Not in this gateway's catalog. Named by its file hash; names are miners' labels.",
                    "work_weight": 1,
                    "min_price_atoms_per_1k_tokens": floor_1k,
                    "job_kind": "text",
                    "tool_format": None,
                },
            }
        )
    return {"object": "list", "default_model": DEFAULT_MODEL, "data": data}


_ERROR_STATUS = {"unknown_model": 404, "no_capacity": 503, "over_budget": 402}


def _available_ids() -> list[str]:
    return [mid for mid, a in market.availability().items() if a["available"]]


def connection_mode(offer: CapacityOffer) -> str:
    """How the gateway reaches a miner.

    pull       - the miner connects out and long-polls; no open port needed
    direct     - the gateway calls the miner's URL; its port must be open
    in-process - the miner runs inside this gateway
    """
    if offer.endpoint.startswith("pull:"):
        return "pull"
    return "direct" if offer.endpoint else "in-process"


def _offer_row(o: CapacityOffer) -> dict[str, Any]:
    row = o.model_dump()
    row["connection"] = connection_mode(o)
    row["needs_open_port"] = row["connection"] == "direct"
    if row["connection"] == "pull":
        row["live"] = pull.is_live(o.miner_id)
    return row


@app.get("/v1/capacity", tags=[TAG_NETWORK], summary="Live miners and their offers")
def list_capacity() -> dict[str, Any]:
    offers = market.refresh_offers() or list(market.offers.values())
    return {
        "offers": [_offer_row(o) for o in offers],
        "network": market.network_stats(),
    }


@app.post("/v1/capacity/register", tags=[TAG_MINERS], summary="List a push miner (operator)")
def register_capacity(
    offer: CapacityOffer,
    x_admin_key: str | None = Header(default=None),
) -> dict[str, Any]:
    """Operator-listed push miners. Public miners use /v1/miner/poll instead."""
    if ADMIN_KEY and x_admin_key != ADMIN_KEY:
        raise HTTPException(status_code=401, detail="admin key required; miners join via /v1/miner/poll")
    if offer.endpoint.startswith("pull:") or offer.miner_id.startswith("m-"):
        raise HTTPException(status_code=400, detail="pull miner names are reserved for signed miners")
    decision = evaluate_share(offer.ram_gb, offer.share_gb)
    offer.share_gb = float(decision["share_gb"])
    offer.share_eligible = bool(decision["accepted"])
    offer.earns_share_coins = bool(decision["earns_coins"])
    market.register_offer(offer)
    return {"accepted": True, "miner_id": offer.miner_id, "share": decision}


class PollBody(BaseModel):
    offer: CapacityOffer
    wait_s: float = 25.0


class ResultBody(BaseModel):
    job_id: str
    result: JobResult | None = None
    error: str | None = None


class ChunkBody(BaseModel):
    job_id: str
    offset: int = Field(ge=0)
    text: str


MAX_PULL_BODY = 1 << 20


async def _signed(request: Request) -> tuple[str, bytes]:
    body = await request.body()
    if len(body) > MAX_PULL_BODY:
        raise HTTPException(status_code=413, detail="body too large")
    try:
        return pull.authenticate(request.headers, request.url.path, body), body
    except AuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@app.post("/v1/miner/poll", tags=[TAG_MINERS], summary="Heartbeat and wait for a job")
async def miner_poll(request: Request) -> Response:
    """Pull miners: heartbeat + wait for a job. 204 = nothing yet."""
    node_id, body = await _signed(request)
    _limit(miner_poll_limit, node_id, "miner key")
    try:
        req = PollBody.model_validate_json(body)
        if sanctions.is_listed(req.offer.payout_address):
            raise HTTPException(status_code=403, detail="payout address is on the OFAC SDN list; this gateway can't route work to it")
        miner_id = pull.heartbeat(node_id, req.offer)
    except AuthError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    job = await pull.poll(miner_id, req.wait_s)
    if job is None:
        return Response(status_code=204, headers={"X-Miner-Id": miner_id})
    return Response(
        content=job.model_dump_json(),
        media_type="application/json",
        headers={"X-Miner-Id": miner_id},
    )


@app.post("/v1/miner/result", tags=[TAG_MINERS], summary="Deliver a job's result")
async def miner_result(request: Request) -> dict[str, Any]:
    """Signed like `/v1/miner/poll`. Only the miner the job was handed to may answer it."""
    node_id, body = await _signed(request)
    try:
        req = ResultBody.model_validate_json(body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        pull.deliver(node_id, req.job_id, req.result, req.error)
    except AuthError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/v1/miner/chunk", tags=[TAG_MINERS], summary="Send more of a streamed job's answer")
async def miner_chunk(request: Request) -> dict[str, Any]:
    """Signed like `/v1/miner/poll`. For a job with `stream: true`: `text` is
    the answer from character `offset` on. The final result must start with
    everything sent here, or the job fails unpaid."""
    node_id, body = await _signed(request)
    try:
        req = ChunkBody.model_validate_json(body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        pull.chunk(node_id, req.job_id, req.offset, req.text)
    except AuthError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/v1/capacity/share", tags=[TAG_MINERS], summary="Offer a share of your RAM")
def enroll_share(body: ShareRequest) -> dict[str, Any]:
    """Accept a memory share, or refuse 4 GB or less with no coin payout."""
    decision = evaluate_share(body.total_ram_gb, body.share_gb)
    return {"miner_id": body.miner_id, **decision}


@app.post("/v1/capacity/share/payout", tags=[TAG_MINERS], summary="Split a job's coins by RAM share")
def share_payout(body: SharePayoutRequest) -> dict[str, Any]:
    """Split a job's coins by piece size. Shares of 4 GB or less get 0."""
    atoms = share_reward_atoms(body.job_atoms, body.shares_gb)
    return {
        "job_atoms": body.job_atoms,
        "shares_gb": body.shares_gb,
        "reward_atoms": atoms,
        "earns_coins": [a > 0 for a in atoms],
    }


@app.post("/v1/quote", tags=[TAG_INFERENCE], summary="Price a request before sending it",
          responses=apidocs.example(apidocs.EX_QUOTE))
def quote(body: QuoteRequest) -> dict[str, Any]:
    """Which miner would take the job and what it would cost. Nothing is
    charged. The price shown can still rise to the chain's burn floor when the
    request is sent; `/v1/jobs` gives the exact figure."""
    _require_open()
    market.refresh_offers()
    max_atoms = body.max_price_atoms
    if max_atoms is None and body.max_price_coins is not None:
        max_atoms = int(body.max_price_coins * ATOMS_PER_COIN)
    q = market.match(body.model or DEFAULT_MODEL, body.max_tokens, max_atoms)
    return q.model_dump()


@app.post("/v1/blocked", tags=[TAG_OPERATOR], summary="Block or unblock a paying address (operator)")
def block_payer(body: BlockPayerRequest, x_admin_key: str | None = Header(default=None)) -> dict[str, Any]:
    """After an abuse report about a self-pay user: this gateway stops
    preparing jobs paid by that address. It changes nothing on chain, and
    other gateways decide for themselves."""
    _require_admin(x_admin_key)
    if body.blocked:
        if not is_valid_address(body.address):
            raise HTTPException(status_code=400, detail="not a valid address for this network")
        blocklist.block(body.address, body.reason)
        return {"address": body.address, "blocked": True}
    return {"address": body.address, "blocked": False, "was_blocked": blocklist.unblock(body.address)}


@app.get("/v1/blocked", tags=[TAG_OPERATOR], summary="List blocked paying addresses (operator)")
def list_blocked(x_admin_key: str | None = Header(default=None)) -> dict[str, Any]:
    _require_admin(x_admin_key)
    return {"blocked": blocklist.list()}


@app.get("/v1/rewards", tags=[TAG_NETWORK], summary="Recently settled jobs")
def rewards(limit: int = 20) -> dict[str, Any]:
    return {"rewards": [r.model_dump() for r in ledger.recent(limit)]}


def _readable(job: InferenceJob) -> Any:
    """The job's chat prompt, or None when the gateway can't read it (sealed,
    an embedding job, or broken)."""
    if job.job_kind != "text" or (job.prompt_sha256 and not job.prompt):
        return None
    try:
        return parse_chat(job.prompt)
    except ChatError:
        return None


def _completion(job: InferenceJob, result: JobResult, attestation: Any, requested: str,
                quote_info: Any, burned: int, to_miner: int, extra: dict[str, Any]) -> ChatCompletionResponse:
    cp = _readable(job)
    if job.job_kind == "embed":
        # The tokens of an embedding job are its input; there is no output to count.
        prompt_tokens, completion_tokens = result.tokens_generated, 0
    else:
        prompt_tokens = max(1, len(cp.text().split())) if cp is not None else 1
        completion_tokens = result.tokens_generated
    answer = decode_output(result.output_text, cp)
    return ChatCompletionResponse(
        id=f"chatcmpl-{uuid.uuid4().hex[:12]}",
        created=int(time.time()),
        model=job.model_id,
        choices=[{"index": 0, **answer}],
        usage={
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        pouw={
            "job_id": job.job_id,
            "job_kind": job.job_kind,
            # What the miner signed (output_hash is its sha256). For a tool job
            # it is the JSON the message above was decoded from.
            "output_text": result.output_text,
            "requested_model": requested,
            "work_root": attestation.work_root(),
            "miner_id": result.miner_id,
            "quorum_passed": attestation.quorum_passed,
            "accept_ratio": attestation.accept_ratio,
            "output_hash": result.output_hash,
            **extra,
            "fee_burned_atoms": burned,
            "fee_to_miner_atoms": to_miner,
            "priority_atoms": job.priority_atoms,
            "quote": quote_info.model_dump() if quote_info else None,
            "chain": orchestrator.last_chain_submit,
            "proof": _proof(attestation, result),
        },
    )


def _proof(attestation: Any, result: JobResult) -> dict[str, Any] | None:
    """What a wallet needs to check the answer without trusting this gateway:
    the miner's signed receipt and the committee's signed votes."""
    if not getattr(attestation, "miner_sig", ""):
        return None
    return {
        "job_commitment": attestation.job_commitment,
        "job_inner": attestation.job_inner,
        "trace_root": attestation.trace_root,
        "trace_len": attestation.trace_len,
        "model_id": attestation.model_id,
        "tokens_generated": attestation.tokens_generated,
        "job_kind": attestation.job_kind,
        "payout_address": attestation.payout_address,
        "output_hash": attestation.output_hash,
        "miner_pubkey": attestation.miner_pubkey,
        "miner_sig": attestation.miner_sig,
        "seed_height": attestation.seed_height,
        "votes": [
            {"validator_id": v.validator_id, "validator_pubkey": v.validator_pubkey,
             "accept": v.accept, "signature": v.signature}
            for v in attestation.votes
        ],
    }


# ----------------------------------------------------------- validators


class ValidatorPollBody(BaseModel):
    wait_s: float = 25.0
    enc_key: dict[str, str] | None = None  # for sealed prompts (proto/sealing.py)


class ValidatorVoteBody(BaseModel):
    task_id: str
    vote: dict[str, Any] | None = None  # null = abstain (a spot check it can't run)


async def _validator(request: Request) -> tuple[str, bytes]:
    body = await request.body()
    if len(body) > MAX_PULL_BODY:
        raise HTTPException(status_code=413, detail="body too large")
    try:
        return validator_pool.authenticate(request.headers, request.url.path, body), body
    except ValidatorAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@app.post("/v1/validator/poll", tags=[TAG_VALIDATORS], summary="Heartbeat and wait for a judging task")
async def validator_poll(request: Request) -> Response:
    """Signed with the validator's wallet key (X-Validator-Key, X-Ts, X-Sig).
    Answers 200 with `{task_id, job, result}` when a job this validator was
    drawn for needs its vote, or 204 after `wait_s` with nothing to do."""
    import asyncio

    address, body = await _validator(request)
    _limit(validator_poll_limit, address, "validator key")
    try:
        req = ValidatorPollBody.model_validate_json(body or b"{}")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    task = await asyncio.to_thread(validator_pool.poll, address, req.wait_s, req.enc_key)
    headers = {"X-Validator-Id": address}
    if task is None:
        return Response(status_code=204, headers=headers)
    import json as _json

    return Response(content=_json.dumps(task_dict(task)), media_type="application/json", headers=headers)


@app.post("/v1/validator/vote", tags=[TAG_VALIDATORS], summary="Send a signed vote")
async def validator_vote(request: Request) -> dict[str, Any]:
    """The vote must be signed by the same key as the request, for the task's
    job and answer. A vote that doesn't verify counts as no vote."""
    from proto.schemas import ValidatorVote

    address, body = await _validator(request)
    try:
        req = ValidatorVoteBody.model_validate_json(body)
        vote = ValidatorVote.model_validate(req.vote) if req.vote is not None else None
        validator_pool.deliver(address, req.task_id, vote)
    except ValidatorAuthError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"ok": True}


class ValidatorCheckBody(BaseModel):
    job: dict[str, Any]  # with `prompt` empty; `sealed_prompt` once the panel's keys are known
    output_text: str
    sealed_keys: dict[str, str] = Field(default_factory=dict)  # the prompt's key, sealed to each panel member


@app.post("/v1/validator/check", tags=[TAG_VALIDATORS], summary="Bring a spot check of a job you judged")
async def validator_check(request: Request) -> dict[str, Any]:
    """For a validator whose vote is in the job, whichever gateway had it:
    puts the miner's on-chain reveal to the panel the chain draws. Answers
    `{state}`: `keys` (send the prompt sealed to these), `running` (ask again)
    or `done` (the panel's signed votes). 409 means not yet."""
    import asyncio

    address, body = await _validator(request)
    _limit(validator_check_limit, address, "validator key")
    try:
        req = ValidatorCheckBody.model_validate_json(body)
        job = InferenceJob.model_validate(req.job)
        return await asyncio.to_thread(orchestrator.judge_check, address, job, req.output_text, req.sealed_keys)
    except CheckRefused as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="the chain node isn't answering") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ------------------------------------------------------------- self-pay


class PrepareJobRequest(ChatCompletionRequest):
    model_config = {"json_schema_extra": {"examples": [{
        "payer_address": apidocs.PAYER_EXAMPLE,
        "model": "pouw-cpu-8b",
        "messages": [{"role": "user", "content": "What is proof of useful work?"}],
        "max_tokens": 64,
        "max_price_coins": 100,
    }]}}

    payer_address: str = Field(description="Your wallet address. The payment you sign comes from it.")
    messages: list[ChatMessage] = Field(
        default_factory=list,
        description="The conversation so far, oldest first. Leave empty and send `prompt_sha256` "
        "to seal the prompt instead.")
    seed_height: int | None = Field(
        default=None,
        description="Optional: the chain tip as your wallet sees it. The job's validators are drawn "
        "from that block, so sending it leaves the gateway no choice of draw.")
    miner_address: str = Field(
        default="",
        description="Optional: the payout address of the miner you want. Wallets draw it themselves "
        "from miners with work on chain, so the gateway doesn't choose who sees the job.")
    job_id: str = Field(
        default="",
        description="Optional: a fresh random id (32 hex) chosen by your wallet. The validators who "
        "judge the job are drawn from it, so a gateway that can't choose it can't steer the draw.")
    prompt_sha256: str = Field(
        default="",
        description="Sealed prompts: sha256 of the prompt (the canonical JSON document of proto/chat.py). "
        "The gateway never sees the prompt; you send it encrypted to the miner in `/run`.")
    accept_terms: str = Field(
        default="",
        description="The terms version you accept (`version` from `GET /v1/terms`). Required when "
        "the gateway's terms are `required`; otherwise ignored.")
    job_kind: str = Field(
        default="text",
        description="The kind of work: `text` (chat, takes `messages`) or `embed` (embeddings, takes "
        "`input`; `max_tokens` is then the input tokens you pay for).")
    input: str | list[str] | None = Field(
        default=None,
        description="Embedding jobs: the text or texts to embed (at most 64).")
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Kind-specific parameters. Text jobs send `{}`. `image_sha256` is reserved "
        "for a later vision kind and is refused until that kind is accepted.")


class RunJobRequest(BaseModel):
    model_config = {"json_schema_extra": {"examples": [{"payment": apidocs.EX_SIGNED_PAYMENT}]}}

    payment: TransferTx | None = Field(
        default=None,
        description="The transfer from `payment` in the `/v1/jobs` answer, signed by your wallet. "
        "Every field must match it exactly. Leave it out for a bootstrap job (`bootstrap: true`)."
    )
    sealed_prompt: str = Field(default="", description="Sealed prompts: the prompt encrypted under a fresh key K.")
    prompt_key: str = Field(default="", description="Sealed prompts: K sealed to the miner's `enc_pubkey`.")
    stream: bool = Field(
        default=False,
        description="Read the answer as it is written: server-sent events instead of one JSON body. "
        "`event: text` carries `{\"text\"}`, the next piece of the answer; then exactly one of "
        "`event: completion` (the same body as without streaming) or `event: error` "
        "(`{\"status\", \"detail\"}`, as an error status would carry). Text arrives before the "
        "validators judge it: only `completion` means it was accepted and paid.")


def _self_pay_error(status: int, error: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": error, "message": message})


@app.post("/v1/jobs", tags=[TAG_SELF_PAY], summary="Prepare a job you pay for yourself",
          responses=apidocs.example(apidocs.EX_PREPARED, apidocs.PREPARE_ERRORS))
def prepare_job(body: PrepareJobRequest) -> dict[str, Any]:
    """Step 1 of 2. Picks a miner and prices the job, then returns the exact
    transfer your wallet must sign: `atoms` to the miner, `fee_atoms` burned,
    bound to this one job by `job_commitment`. Nothing is charged yet.

    Before signing, check it: `job_commitment` must be the sha256 of the job
    fields shown (the wallet does this for you), and `atoms + fee_atoms` must
    be what you agreed to pay. Then send it to `POST /v1/jobs/{job_id}/run`
    within `expires_at`.

    The price covers the longest answer `max_tokens` allows. Where the chain
    gives back what a job didn't use, the answer's `returned_atoms` says how
    much of the burn went back to your address. A job that jumps the queue
    then has a `memo` to sign too: it names the priority, which is never
    given back.

    No key or account is needed: the payment is the authorisation."""
    if not USE_MARKET or not orchestrator.chain.enabled:
        raise _self_pay_error(503, "self_pay_unavailable", "this gateway is not connected to a chain")
    if not is_valid_address(body.payer_address):
        raise _self_pay_error(400, "bad_address", f"not a valid address for this network: {body.payer_address!r}")
    if blocklist.is_blocked(body.payer_address):
        raise _self_pay_error(403, "payer_blocked", "this gateway no longer serves this address; see its abuse policy")
    _require_open()
    if sanctions.is_listed(body.payer_address):
        raise _self_pay_error(403, "payer_sanctioned", "this address is on the OFAC SDN list; this gateway can't serve it")
    _require_terms(body.payer_address, body.accept_terms)
    sealed = bool(body.prompt_sha256)
    embed = body.job_kind == "embed"
    if sealed and (len(body.prompt_sha256) != 64 or body.messages or body.input is not None):
        raise _self_pay_error(400, "bad_request", "send either the prompt or a 64-hex prompt_sha256, not both")
    if not job_kind_accepted(body.job_kind):
        raise _self_pay_error(400, "job_kind_refused",
                              f"this network only accepts text and embed jobs, not {body.job_kind!r}")
    prompt = ""
    if not sealed:
        try:
            prompt = job_prompt(body.job_kind, messages=body.messages, tools=body.tools,
                                tool_choice=body.tool_choice, response_format=body.response_format,
                                embed_input=body.input)
        except ChatError as exc:
            raise _self_pay_error(400, "bad_request", str(exc)) from exc
    try:
        kind_params = canonical_job_params(body.params)
    except (TypeError, ValueError) as exc:
        raise _self_pay_error(400, "bad_request", str(exc)) from exc
    if not job_accepted(body.job_kind, kind_params):
        raise _self_pay_error(400, "job_kind_refused",
                              "this network only accepts text and embed jobs with empty params")
    if not sealed and (err := _prompt_too_long(prompt)) is not None:
        raise err
    wants_tools = bool(body.tools) and body.tool_choice != "none"
    budget = _budget_atoms(body)
    requested = body.model or (DEFAULT_EMBED_MODEL if embed else DEFAULT_MODEL)
    if embed and requested == AUTO_MODEL:
        requested = DEFAULT_EMBED_MODEL
    units = billable_units(body.job_kind, body.max_tokens, 1)  # before the model's weight
    try:
        chain_floor, min_fee = orchestrator.chain.burn_rules()
        # Quote over the floor, so a block sealed while the job runs doesn't void it.
        floor, match = quoted_floor(chain_floor), orchestrator.chain.matching_tip()
        spendable, nonce = orchestrator.chain.account(body.payer_address)
        bootstrap = orchestrator.chain.in_bootstrap()
        market.listed = orchestrator.chain.model_list()
    except httpx.HTTPError as exc:
        raise _self_pay_error(503, "chain_unreachable", f"cannot read the chain: {exc}") from exc
    if not bootstrap and (short := outside_validators.shortfall(orchestrator.chain)):
        raise _self_pay_error(503, "outside_validators_needed",
                              f"paid jobs open once {outside_validators.minimum} validators outside the "
                              f"founder's addresses judge on this chain; {short} more needed")

    market.refresh_offers()
    q = market.match(requested, body.max_tokens, budget, assign=True, require_payout=True,
                     require_sealing=sealed, miner_address=body.miner_address,
                     floor_atoms=min_charge_for(floor, units, match_per_unit=match), job_kind=body.job_kind, tools=wants_tools)
    if not q.matched:
        raise HTTPException(
            status_code=_ERROR_STATUS.get(q.error, 503),
            detail={"error": q.error, "message": q.reason, "available_models": _available_ids(),
                    "quote": q.model_dump()},
        )
    if q.payout_address == body.payer_address:
        raise _self_pay_error(409, "self_transfer", "the chosen miner pays out to your own address; "
                              "the chain refuses a transfer to yourself")
    info = market.get_model(q.model_id)
    kind_served = info.job_kind if info is not None else "text"
    if kind_served != body.job_kind:
        raise _self_pay_error(400, "wrong_job_kind", f"{q.model_id} serves {kind_served} jobs, not "
                              f"{body.job_kind}" + ("; pick an embedding model" if embed else ""))
    if wants_tools and not (info is not None and info.tool_format):
        raise _self_pay_error(400, "tools_unsupported", f"{q.model_id} can't call tools; models with a "
                              "tool_format in GET /v1/models can")
    units = billable_units(body.job_kind, body.max_tokens, q.work_weight)  # the most work the job can count as
    charge = max(q.quote_atoms, min_charge_for(floor, units, match_per_unit=match))
    priority = max(body.priority_atoms, int((body.priority_coins or 0) * ATOMS_PER_COIN))
    to_miner, burn = split_charge(charge + priority, units, floor, extra_burn=priority)
    burn = max(burn, min_fee)  # every transfer burns at least the chain's minimum fee
    total = to_miner + burn
    if bootstrap:
        # Before FEE_REQUIRED_FROM_HEIGHT nobody holds coins and the chain takes
        # unpaid work: this job is free, and its run sends no payment.
        to_miner = burn = total = priority = 0
    try:
        memo = priority_memo(priority) if priority and orchestrator.chain.returns_unused_burn() else ""
    except httpx.HTTPError as exc:
        raise _self_pay_error(503, "chain_unreachable", f"cannot read the chain: {exc}") from exc
    if budget is not None and total > budget:
        raise _self_pay_error(402, "over_budget", f"this request costs {hrh(total)}; your budget is {hrh(budget)}")
    if spendable < total:
        raise _self_pay_error(402, "insufficient_funds",
                              f"{body.payer_address} can spend {hrh(spendable)}; this request costs {hrh(total)}")

    if body.job_id and (len(body.job_id) != 32 or any(c not in "0123456789abcdef" for c in body.job_id)):
        raise _self_pay_error(400, "bad_request", "job_id must be 32 lowercase hex characters")
    seed = _seed_height()
    if body.seed_height is not None:
        if not seed - 1 <= body.seed_height <= seed:
            raise _self_pay_error(409, "stale_seed", f"seed_height {body.seed_height} is not this "
                                  f"gateway's chain tip ({seed}); read the tip again and retry")
        seed = body.seed_height
    job = InferenceJob(
        **({"job_id": body.job_id} if body.job_id else {}),
        job_kind=body.job_kind,
        params=kind_params,
        model_id=q.model_id,
        prompt=prompt,
        prompt_sha256=body.prompt_sha256,
        temperature=body.temperature,
        max_tokens=body.max_tokens,
        escrow_atoms=total,
        requester=body.payer_address,
        work_weight=q.work_weight,
        priority_atoms=priority,
        seed_height=seed,
        sample_seed=_sample_seed(),
    )
    p = PreparedJob(
        job=job, payer_address=body.payer_address, payout_address=q.payout_address,
        miner_endpoint=q.endpoint, quote=q, to_miner_atoms=to_miner, burn_atoms=burn,
        nonce=nonce, expires_at=time.time() + prepared.ttl_s, bootstrap=bootstrap, memo=memo,
    )
    try:
        prepared.add(p)
    except SelfPayError as exc:
        raise _self_pay_error(exc.status, exc.error, str(exc)) from exc
    return {
        "object": "pouw.prepared_job",
        "job_id": job.job_id,
        "expires_at": int(p.expires_at),
        "job": {
            "job_id": job.job_id,
            "job_kind": job.job_kind,
            "params": job.params,
            "model_id": job.model_id,
            **({"prompt_sha256": job.prompt_sha256} if sealed else {"prompt": job.prompt}),
            "temperature": job.temperature,
            "max_tokens": job.max_tokens,
            "seed_height": job.seed_height,
            "sample_seed": job.sample_seed,
        },
        "job_commitment": job.commitment(),
        "miner_id": q.miner_id,
        "miner_keys": {"node_pubkey": q.node_pubkey, "enc_pubkey": q.enc_pubkey, "enc_sig": q.enc_sig}
        if sealed else None,
        "price": {
            "total_atoms": total,
            "to_miner_atoms": to_miner,
            "burn_atoms": burn,
            "priority_atoms": priority,
            "work_units_max": units,
            "burn_floor_per_unit": floor,
            # Above 0: the tip is raised to what the chain's own jobs pay for the same computing.
            "matching_tip_per_unit": match,
        },
        "payment": p.payment_request(),
        "bootstrap": bootstrap,
        "quote": q.model_dump(),
    }


@app.post("/v1/jobs/{job_id}/run", response_model=ChatCompletionResponse, tags=[TAG_SELF_PAY],
          summary="Pay for and run a prepared job",
          responses=apidocs.example(apidocs.EX_COMPLETION_SELF, apidocs.RUN_ERRORS))
def run_job(job_id: str, body: RunJobRequest) -> Any:
    """Step 2 of 2. Send the signed transfer. The gateway checks it is exactly
    the one asked for, runs the job on the chosen miner, has validators judge
    the answer, and only then hands your payment to the chain together with
    the work. The answer comes back in OpenAI's chat completion format.

    Before the miner starts, the chain holds your payment: until the job
    settles, your address can't spend that nonce or those coins any other
    way, so the miner can't be left unpaid. If anything fails (the miner,
    the judges, the chain), the hold is released, the payment is never
    applied, and your coins don't move. One job per paying address runs at
    a time.

    With `stream: true` the answer comes as server-sent events while the
    miner writes it (see `stream`). A miner that doesn't stream yet sends
    its whole answer at the end."""
    if body.stream:
        return _run_streamed(job_id, body)
    return _run_prepared(job_id, body)


# A streamed run answers with an error status if it fails this fast
# (a stale price, a busy payer); after that, failures come as an error event.
STREAM_FIRST_WAIT_S = float(os.getenv("STREAM_FIRST_WAIT_S", "5"))
STREAM_KEEPALIVE_S = 15.0  # a comment line while nothing is written, so proxies keep the connection


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _run_streamed(job_id: str, body: RunJobRequest) -> Response:
    events: queue.Queue[tuple[str, Any]] = queue.Queue()

    def work() -> None:
        try:
            events.put(("done", _run_prepared(job_id, body, on_text=lambda t: events.put(("text", t)))))
        except HTTPException as exc:
            events.put(("error", exc))
        except Exception as exc:  # noqa: BLE001 - reported to the asker, never dropped
            events.put(("error", HTTPException(500, {"error": "gateway_error", "message": str(exc)})))

    threading.Thread(target=work, name=f"run-{job_id[:8]}", daemon=True).start()
    try:
        first: tuple[str, Any] | None = events.get(timeout=STREAM_FIRST_WAIT_S)
    except queue.Empty:
        first = None
    if first is not None and first[0] == "error":
        exc = first[1]
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)

    def gen():
        sent, item = "", first
        while True:
            if item is None:
                yield ": keep-alive\n\n"
            elif item[0] == "text":
                if len(item[1]) > len(sent) and item[1].startswith(sent):
                    yield _sse("text", {"text": item[1][len(sent):]})
                    sent = item[1]
            elif item[0] == "done":
                out = item[1].model_dump()
                full = out["choices"][0]["message"].get("content") or ""
                if full.startswith(sent) and len(full) > len(sent):
                    yield _sse("text", {"text": full[len(sent):]})
                yield _sse("completion", out)
                return
            else:
                yield _sse("error", {"status": item[1].status_code, "detail": item[1].detail})
                return
            try:
                item = events.get(timeout=STREAM_KEEPALIVE_S)
            except queue.Empty:
                item = None

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _returned(payment: TransferTx | None) -> int:
    """Atoms of `payment` the chain gives back because the job used less than
    it was paid for (0 where it doesn't). The chain works it out again for the
    block the job lands in; that is nearly always the next one."""
    got = (orchestrator.last_chain_submit or {}).get("returned") or {}
    # last_chain_submit may already be another job's: only this payment's counts.
    return int(got.get("atoms", 0)) if payment is not None and got.get("txid") == payment.txid else 0


def _run_prepared(job_id: str, body: RunJobRequest, on_text=None) -> ChatCompletionResponse:
    try:
        p = prepared.claim(job_id, body.payment)
    except SelfPayError as exc:
        raise _self_pay_error(exc.status, exc.error, str(exc)) from exc
    if p.job.prompt_sha256:
        if not (body.sealed_prompt and body.prompt_key):
            prepared.finish(job_id)
            raise _self_pay_error(400, "bad_request", "a sealed job needs sealed_prompt and prompt_key")
        p.job.sealed_prompt, p.job.prompt_key = body.sealed_prompt, body.prompt_key
    held = settled = False
    try:
        # Re-check the price, then reserve the payment on the chain before a
        # miner spends time on it: from here the payer can't spend that nonce
        # or those coins any other way, so the miner can't be left unpaid.
        # A bootstrap job has no payment to check or hold.
        try:
            floor = 0
            if not p.bootstrap:
                floor, _ = orchestrator.chain.burn_rules()
        except httpx.HTTPError as exc:
            raise _self_pay_error(503, "chain_unreachable", f"cannot read the chain: {exc}") from exc
        units = billable_units(p.job.job_kind, p.job.max_tokens, p.job.work_weight)
        if not p.bootstrap and p.burn_atoms - p.job.priority_atoms < floor * units:
            raise _self_pay_error(409, "price_moved", "the chain's burn floor rose since this job was "
                                  "prepared; prepare it again")
        try:
            if body.payment is not None:
                orchestrator.chain.hold(body.payment, gateway_identity)
                held = True
        except httpx.HTTPError as exc:
            raise _self_pay_error(503, "chain_unreachable", f"cannot reach the chain: {exc}") from exc
        except ChainSubmitError as exc:
            if exc.status == 404:
                raise _self_pay_error(503, "self_pay_unavailable",
                                      "the chain node is too old to hold payments") from exc
            if "nonce" in exc.detail:
                raise _self_pay_error(409, "stale_nonce", "another transfer from your address went first; "
                                      "prepare again") from exc
            if "held" in exc.detail:
                raise _self_pay_error(409, "payer_busy", "another job paid from this address is still "
                                      "running") from exc
            if "insufficient" in exc.detail:
                raise _self_pay_error(402, "insufficient_funds",
                                      f"{p.payer_address} can't cover {p.charge_atoms} atoms") from exc
            raise _self_pay_error(402, "chain_refused", f"{exc.detail}; nothing was spent") from exc
        try:
            result, attestation = orchestrator.execute(
                p.job, miner_url_override=p.miner_endpoint or None, payment=body.payment,
                payout_hint=p.payout_address, **({"on_text": on_text} if on_text is not None else {}),
            )
        except ModelMismatchError as exc:
            raise _self_pay_error(502, "model_mismatch", f"{exc}; nothing was spent") from exc
        except ReceiptError as exc:
            raise _self_pay_error(502, "bad_receipt", f"{exc}; nothing was spent") from exc
        except CommitteeUnavailable as exc:
            raise _self_pay_error(503, "validators_unavailable", f"{exc}; nothing was spent") from exc
        except PaymentError as exc:
            raise _self_pay_error(402, "payment_failed", f"{exc}; nothing was spent") from exc
        except ChainSubmitError as exc:
            raise _self_pay_error(402 if exc.status == 402 else 502, "chain_refused",
                                  f"{exc.detail}; nothing was spent") from exc
        except MinerBusyError as exc:
            raise HTTPException(
                status_code=503,
                detail={"error": "miner_busy", "message": f"{exc}; nothing was spent, prepare again"},
            ) from exc
        except Exception as exc:  # noqa: BLE001 - e.g. a direct miner's HTTP error
            raise _self_pay_error(502, "miner_error", f"{exc}; nothing was spent") from exc
        if not attestation.quorum_passed:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "rejected",
                    "message": "validators rejected the answer; nothing was spent",
                    "accept_ratio": attestation.accept_ratio,
                    "votes": [v.model_dump() for v in attestation.votes],
                },
            )
        settled = True  # the chain took the work and the payment; the hold is used up
        orchestrator.queue_spot_check(p.job, result, p.miner_endpoint or None, _spot_beneficiary())
        back = _returned(body.payment)
        return _completion(p.job, result, attestation, p.quote.requested_model or p.job.model_id,
                           p.quote, p.burn_atoms - back, p.to_miner_atoms,
                           {"paid_by": None if p.bootstrap else p.payer_address,
                            "payment_txid": body.payment.txid if body.payment else None,
                            "charged_atoms": p.charge_atoms - back, "returned_atoms": back,
                            "bootstrap": p.bootstrap})
    finally:
        if held and not settled and body.payment is not None:
            orchestrator.chain.release(body.payment.txid, gateway_identity)  # free the payer's coins now
        prepared.finish(job_id)


# -------------------------------------------------------------- disputes


class DisputeRequest(BaseModel):
    job_height: int = Field(description="Height of the block that recorded the job.")
    job: dict[str, Any] = Field(
        description="The job as you were given it in `/v1/jobs`: `job_id`, `model_id`, `temperature`, "
        "`max_tokens`, `seed_height`, and `prompt` (for a sealed job, `prompt_sha256` plus the "
        "plain `prompt`, which you choose to reveal to the auditors).")
    output_text: str = Field(description="The answer you received.")
    beneficiary: str = Field(description="Your address: it receives half of what is slashed.")
    proof: dict[str, Any] | None = Field(
        default=None,
        description="`pouw.proof` from the answer. With it the miner's logit trace is spot-checked too.")
    miner_id: str = Field(default="", description="`pouw.miner_id` from the answer.")


@app.post("/v1/disputes", tags=[TAG_SELF_PAY], summary="Dispute an answer that should not have passed")
def dispute(body: DisputeRequest) -> dict[str, Any]:
    """If validators approved junk for a job you paid for, show the job and
    the answer to an audit panel. The chain draws the panel (larger than the
    original committee, from a block sealed after it voted, never including
    it). If two thirds of the panel reject the answer, every validator that
    approved it loses half its deposit; half of that goes to `beneficiary`
    and half is burned. `upheld: false` costs you nothing.

    Possible for about a day after the job, and from one block after it."""
    if not orchestrator.chain.enabled:
        raise _self_pay_error(503, "self_pay_unavailable", "this gateway is not connected to a chain")
    if not is_valid_address(body.beneficiary):
        raise _self_pay_error(400, "bad_address", "beneficiary is not a valid address")
    try:
        fields = dict(body.job)
        prompt = fields.pop("prompt", "")
        job = InferenceJob(prompt="" if fields.get("prompt_sha256") else prompt, **fields)
        if job.prompt_sha256:
            job = job.opened(prompt)
        out = orchestrator.audit(job, body.output_text, body.job_height, body.beneficiary)
        p = body.proof or {}
        if p.get("trace_root"):
            # Also check the miner ran the model: one position of its logit trace.
            result = JobResult(
                job_id=job.job_id, miner_id=body.miner_id, model_id=p.get("model_id", job.model_id),
                job_kind=p.get("job_kind", job.job_kind),
                output_text=body.output_text, output_hash=JobResult.hash_output(body.output_text),
                tokens_generated=int(p.get("tokens_generated", 0)), latency_ms=0.0,
                payout_address=p.get("payout_address", ""), job_commitment=p.get("job_commitment", ""),
                miner_pubkey=p.get("miner_pubkey", ""), miner_sig=p.get("miner_sig", ""),
                trace_root=p["trace_root"], trace_len=int(p.get("trace_len", 0)))
            try:
                out["spot"] = orchestrator.spot_check(job, result, body.job_height, body.beneficiary,
                                                      _endpoint_of(body.miner_id))
            except (httpx.HTTPStatusError, ChainSubmitError, ValueError) as exc:
                out["spot"] = {"upheld": False, "error": str(exc)}
        return out
    except httpx.HTTPStatusError as exc:
        raise _self_pay_error(400, "not_disputable", exc.response.text) from exc
    except ChainSubmitError as exc:
        raise _self_pay_error(400, "chain_refused", exc.detail) from exc
    except (ValueError, TypeError) as exc:
        raise _self_pay_error(400, "bad_request", str(exc)) from exc


# ----------------------------------------------------------------- docs


@app.get("/docs", include_in_schema=False, response_class=HTMLResponse)
def api_docs(request: Request) -> HTMLResponse:
    base = os.getenv("PUBLIC_BASE_URL", "") or str(request.base_url).rstrip("/")
    return HTMLResponse(apidocs.render(app.openapi(), base_url=base))


def main() -> None:
    import uvicorn

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8080"))
    uvicorn.run("gateway.app:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()