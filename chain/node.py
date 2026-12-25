"""
Original PoUW chain daemon (greenfield — not a Litecoin/Bitcoin fork).

JSON-RPC-ish API, PoUW mining, peer hello/sync, optional ZMQ for explorers.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any, NamedTuple

import zmq
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from chain.burn_floor import WorkWindow, block_work_units, floor_per_unit
from chain.consensus import BlockTemplate, PouwBlockValidator
from chain.emission import reward_atoms
from chain.p2p import NETWORK_MAGIC, PROTOCOL_VERSION, USER_AGENT, PeerBook, dialback_url
from chain.store import CAN_SPILL, BlockList, LogFile, Ref, scan_log
from chain.upnp import PortMapper
from proto.schemas import ACCEPTED_JOB_KINDS, Attestation, PouwCommitment, job_kind_accepted, work_root_of
from haruhi_wallet.address import is_valid_address
from haruhi_wallet.keys import is_public_key_hex, require_pq
from haruhi_wallet.network import looks_like_address
from wallet.htlc import (
    HtlcClaimTx,
    HtlcLockTx,
    HtlcRefundTx,
    HtlcReleaseTx,
    verify_claim,
    verify_lock,
    verify_refund,
    verify_release,
)
from haruhi_wallet.tx import TransferTx, verify_transfer
from chain.sealers import (
    RANK_REORG_BLOCKS,
    SEAL_ROTATE_AFTER_BLOCKS,
    SEAL_BACKOFF_S,
    SEALERS_FROM_HEIGHT,
    chain_secret,
    check_sealer,
    draw_seed,
    hash_steps,
    next_seed,
    rank_of,
    ranking_pool,
    sealer_digest,
    header_of,
    SEALER_BAN_BLOCKS,
    verify_double_seal,
)
from chain.committee import (
    DISPUTE_WINDOW_BLOCKS,
    FOUNDER_CAP_FROM_HEIGHT,
    FOUNDER_CAP_PERCENT,
    MINER_BOND_ATOMS,
    PAY_HOLD_BLOCKS,
    SEED_MAX_AGE,
    SPOT_CHECK_FROM_HEIGHT,
    SPOT_CHECK_POSITIONS,
    SPOT_REVEAL_BLOCKS,
    normalize_reveal,
    spot_selected,
    unrevealed,
    verify_reveal,
    SLASH_PERCENT,
    UNBOND_DELAY_BLOCKS,
    VALIDATOR_BOND_ATOMS,
    VALIDATOR_BOND_FROM_HEIGHT,
    VALIDATOR_REWARD_PERCENT,
    Committee,
    ValidatorWindow,
    compact_votes,
    dispute_id,
    draw_committee,
    founder_addresses,
    is_pruned,
    normalize_dispute,
    proof_hash,
    prune_entry,
    pruned_entry_ok,
    split_validator_reward,
    spot_panel,
    spot_positions,
    verify_audit,
    verify_double_vote,
    verify_proof,
    verify_spot,
)
from wallet.bond import BondTx, verify_bond
from proto.signing import miner_auth_ok, release_message, seal_message, sign_with, verify as verify_sig
from proto.trace import MAX_TRACE_TOKENS, valid_job_id

NETWORK = os.getenv("NETWORK", "regtest")
RPC_USER = os.getenv("RPC_USER", "pouw")
# No default: /rpc stays disabled (503) until RPC_PASSWORD is set.
RPC_PASSWORD = os.getenv("RPC_PASSWORD", "")
ZMQ_BIND = os.getenv("ZMQ_BIND", "tcp://0.0.0.0:28332")
POUW_ACTIVATION_HEIGHT = int(os.getenv("POUW_ACTIVATION_HEIGHT", "0"))
# From this height on, every job must carry the miner's signed receipt and
# signed votes from the committee the chain draws (chain/committee.py).
# Off until a network sets it, so old chains replay.
SIGNED_WORK_FROM_HEIGHT = int(os.getenv("SIGNED_WORK_FROM_HEIGHT", str(10**12)))
# Sync safety. A peer's chain is checked block by block, and:
# * CHECKPOINTS ("height:hash,height:hash") pins known blocks, so a node
#   can't be fed another history from before them (set one when signed work
#   is switched on, and from time to time after);
# * a sync may replace at most MAX_REORG_BLOCKS of this node's own blocks;
# * blocks dated in the future are refused;
# * /connect, and /sync from a peer this node doesn't know, need CHAIN_ADMIN_KEY
#   (X-Admin-Key); with no key set they are refused.
CHECKPOINTS = {
    int(h): x.strip() for h, _, x in
    (p.partition(":") for p in os.getenv("CHECKPOINTS", "").split(",") if p.strip())
}
if not 1 <= SPOT_CHECK_POSITIONS <= 64:
    raise SystemExit("SPOT_CHECK_POSITIONS must be between 1 and 64 (a reveal holds at most 64 positions)")
if PAY_HOLD_BLOCKS < SPOT_REVEAL_BLOCKS + 3:
    # A silent miner is slashed in the block after its reveal window; its
    # held pay must still be there to forfeit.
    raise SystemExit("PAY_HOLD_BLOCKS must be at least SPOT_REVEAL_BLOCKS + 3")
if UNBOND_DELAY_BLOCKS <= DISPUTE_WINDOW_BLOCKS:
    # Otherwise a validator could vote dishonestly, unbond, and be paid out
    # before a dispute can land.
    raise SystemExit("UNBOND_DELAY_BLOCKS must be longer than DISPUTE_WINDOW_BLOCKS")
MAX_REORG_BLOCKS = int(os.getenv("MAX_REORG_BLOCKS", "100"))
# Finality: a block with more than MAX_REORG_BLOCKS confirmations,
# or at or below a checkpoint this node holds, can't be replaced by any sync.
FINALITY_BLOCKS = MAX_REORG_BLOCKS + 1
MAX_FUTURE_S = int(os.getenv("MAX_BLOCK_FUTURE_S", "120"))
# Once sealers are ranked, a block dated ahead would let a lower rank take its
# slot early (chain/sealers.py), so the tolerance is kept well under
# SEAL_BACKOFF_S. Sealing nodes need a synchronised clock (NTP).
SEALED_FUTURE_S = int(os.getenv("SEALED_BLOCK_FUTURE_S", "5"))


def _dated_too_late(block: dict[str, Any], now: float) -> bool:
    """Whether a peer's block is dated further ahead than this node accepts."""
    ahead = SEALED_FUTURE_S if int(block.get("height", 0)) >= SEALERS_FROM_HEIGHT else MAX_FUTURE_S
    return int(block.get("time", 0)) > now + ahead
CHAIN_ADMIN_KEY = os.getenv("CHAIN_ADMIN_KEY", "")
PEER_ID = os.getenv("PEER_ID", f"node-{uuid.uuid4().hex[:8]}")
# Append-only block log (one JSON block per line). Empty = in-memory only.
# A name ending in .gz is written gzip-compressed, one gzip member per block:
# keys and signatures are hex, so this roughly halves the file.
CHAIN_DATA = os.getenv("CHAIN_DATA", "")
# How many recent blocks stay in memory whole; older ones are read back from
# CHAIN_DATA when needed (chain/store.py). Without CHAIN_DATA all of them stay.
BLOCKS_IN_MEMORY = int(os.getenv("BLOCKS_IN_MEMORY", "256"))
# Drop the signatures of old jobs from this node's blocks, keeping their hash
# (docs/pouw.md "Pruning"). Only behind a checkpoint, and only blocks old
# enough that no dispute can cite them. Off by default: a node that keeps
# everything can serve the full history to anyone.
PRUNE_PROOFS = os.getenv("PRUNE_PROOFS", "0") not in ("0", "false", "False", "")
# Consensus: at most one block per interval. Work done in between is batched
# into the next block and the reward is split by work. Matches tokenomics.md.
BLOCK_INTERVAL_S = int(os.getenv("BLOCK_INTERVAL_S", "60"))
MAX_WORK_PER_BLOCK = int(os.getenv("MAX_WORK_PER_BLOCK", "1000"))
# A self-pay payment held while its job runs (/work/hold). Longer than a
# gateway waits for a miner (pickup 120 s + result 600 s by default).
PAYMENT_HOLD_S = float(os.getenv("PAYMENT_HOLD_S", "900"))
MAX_HELD_PAYMENTS = int(os.getenv("MAX_HELD_PAYMENTS", "10000"))
# From this work height on (the count of blocks that carry jobs, this one
# included; blocks without jobs don't count), every job in a block must carry
# a signed coin payment to its miner that burns at least
# `burn_floor_per_unit(height)` per work unit. Before it, nobody holds coins
# yet, so work may be unpaid (bootstrap). A work height, not a plain height,
# so a quiet launch can't use up the free blocks (docs/BLOCKS-WITHOUT-JOBS.md).
FEE_REQUIRED_FROM_HEIGHT = int(os.getenv("FEE_REQUIRED_FROM_HEIGHT", "1440"))
# Adaptive burn floor (chain/burn_floor.py):
#   floor/unit(h) = ceil(reward(h) / median work units per block over the
#                   BURN_FLOOR_WINDOW_BLOCKS blocks before h)
# A faker profits only while floor < reward / honest work per block; measuring
# the work from the chain keeps the floor at that line, so faking breaks even
# at best. BURN_FLOOR_WORK_TARGET is the bootstrap: empty window slots count
# as this much work (testnet carried ~100-1,350 units per block in 2026-11).
BURN_FLOOR_WORK_TARGET = int(os.getenv("BURN_FLOOR_WORK_TARGET", "1000"))
BURN_FLOOR_WINDOW_BLOCKS = int(os.getenv("BURN_FLOOR_WINDOW_BLOCKS", "1440"))  # ~1 day
# Hard-fork switch: blocks below this height keep the old fixed floor
# (reward / 1,000,000), so a chain that predates the adaptive floor still
# replays. 0 = adaptive from genesis (new chains, mainnet).
BURN_FLOOR_ADAPTIVE_FROM_HEIGHT = int(os.getenv("BURN_FLOOR_ADAPTIVE_FROM_HEIGHT", "0"))
LEGACY_BURN_FLOOR_WORK_TARGET = 1_000_000
# Reward by work (hard-fork switch): from this height a block mints
#   reward(h) * min(work units in the block, median) // median
# with the same median the burn floor uses. A block with less work than the
# median mints only its share of the reward, so a lone tiny job in a quiet
# minute (burning floor * a few units) no longer takes the whole reward:
# faking breaks even at best in every block, not only in full ones. The rest
# is never issued. 0 = from genesis (new chains, mainnet); a chain that
# predates it sets the first height past its tip. Only active together with
# the adaptive floor and once jobs must be paid (FEE_REQUIRED_FROM_HEIGHT):
# before that a job is free anyway, so the bootstrap mints full rewards.
REWARD_BY_WORK_FROM_HEIGHT = int(os.getenv("REWARD_BY_WORK_FROM_HEIGHT", "0"))
AUTO_SEAL = os.getenv("AUTO_SEAL", "1") not in ("0", "false", "False")
# Node policy, not consensus (docs/BLOCKS-WITHOUT-JOBS.md): seal a block every
# BLOCK_INTERVAL_S even when no job is queued. It mints nothing, confirms what
# is waiting, and keeps every deadline that counts blocks (swap locks,
# disputes, unbonding, held pay, spot-check reveals) moving at about one block
# a minute. Off: a block seals only with a job, and a quiet chain stops.
SEAL_EMPTY_BLOCKS = os.getenv("SEAL_EMPTY_BLOCKS", "1") not in ("0", "false", "False", "")
# Follower mode: with UPSTREAM_URL set (a sealing node, e.g.
# https://gateway.haruhi.io/chain) this node never seals. Every
# FOLLOW_INTERVAL_S it adopts the upstream's new blocks, checked exactly like
# /sync, and it forwards writes (work, holds, transfers) and the reads that
# depend on the upstream's mempool (balances, nonces) there. A gateway run by
# someone else points CHAIN_URL at its own follower: it verifies the chain
# itself, and its work still lands in the one chain.
UPSTREAM_URL = os.getenv("UPSTREAM_URL", "").strip().rstrip("/")
FOLLOW_INTERVAL_S = float(os.getenv("FOLLOW_INTERVAL_S", "5"))
# Peers (docs/FULL-NODE.md "Peers"): nodes this one keeps in step with,
# besides its UPSTREAM_URL. A sealer tells them of each block it seals; every
# node asks them for their tip every PEER_POLL_S and syncs when one is ahead;
# writes this node accepts (transactions, work, holds) are passed on to the
# ones that seal. Every block is still checked, and fork choice decides.
SEED_PEERS = [u.strip().rstrip("/") for u in os.getenv("SEED_PEERS", "").split(",") if u.strip()]
# How peers reach this node, sent with each block announcement. Empty: no
# announcements (peers still find new blocks by polling).
PUBLIC_URL = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
PEER_POLL_S = float(os.getenv("PEER_POLL_S", "30"))
GOSSIP = os.getenv("GOSSIP", "1") not in ("0", "false", "False", "")
RELAYED_HEADER = "x-haruhi-relayed"  # set on writes one node passes to another: not passed on again
if UPSTREAM_URL:
    AUTO_SEAL = False
# Every transfer, lock, claim and refund burns at least this much (anti-spam).
MIN_TX_FEE_ATOMS = int(os.getenv("MIN_TX_FEE_ATOMS", "1000"))
# Hash time-locks: expiry must be this many blocks ahead. Blocks are >= 60 s
# apart, so N blocks always last at least N minutes (the swap safety bound).
HTLC_MIN_BLOCKS = int(os.getenv("HTLC_MIN_BLOCKS", "10"))
HTLC_MAX_BLOCKS = int(os.getenv("HTLC_MAX_BLOCKS", "20160"))  # >= 2 weeks
# Wind-down: refuse new hash-locks on this node;
# claims, releases and refunds of existing locks keep working. Node policy,
# not a consensus rule.
HTLC_LOCKS_CLOSED = os.getenv("HTLC_LOCKS_CLOSED", "0") not in ("0", "false", "False", "")

app = FastAPI(title="PoUW Chain Node", version="0.1.0")
# Blocks are mostly hex keys and signatures: /blocks is about half the size compressed.
app.add_middleware(GZipMiddleware, minimum_size=4096, compresslevel=6)

# Follower mode: where each request goes. Work is sent to the upstream's
# public /work/relay; hash locks are not forwarded (their writes are private
# on the sealing node), so a follower refuses them.
_FORWARD_POST = {
    "/work/submit": "/work/relay", "/work/relay": "/work/relay", "/work/hold": "/work/hold",
    "/work/release": "/work/release", "/work/reveal": "/work/reveal", "/work/dispute": "/work/dispute",
    "/tx/send": "/tx/send", "/bond/send": "/bond/send",
}
_FORWARD_GET_PREFIXES = ("/wallet/balance/", "/wallet/nonce/", "/tx/mempool", "/work/pending", "/work/job/")


@app.middleware("http")
async def _forward_to_upstream(request: Request, call_next):
    if not UPSTREAM_URL:
        return await call_next(request)
    from fastapi.responses import JSONResponse, Response

    path = request.url.path
    target = None
    if request.method == "POST":
        if path in _FORWARD_POST:
            target = _FORWARD_POST[path]
        elif path.startswith("/htlc/"):
            return JSONResponse(status_code=409, content={
                "detail": "this node follows UPSTREAM_URL and seals nothing; send hash-lock transactions to a sealing node"})
    elif request.method == "GET" and path.startswith(_FORWARD_GET_PREFIXES):
        target = path
    if target is None:
        return await call_next(request)
    import httpx

    body = await request.body()
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.request(request.method, UPSTREAM_URL + target, content=body,
                                     params=list(request.query_params.multi_items()),
                                     headers={"content-type": request.headers.get("content-type", "application/json")})
    except httpx.HTTPError as exc:
        return JSONResponse(status_code=502, content={"detail": f"upstream unreachable: {type(exc).__name__}"})
    return Response(content=r.content, status_code=r.status_code,
                    media_type=r.headers.get("content-type", "application/json"))
validator = PouwBlockValidator(activation_height=POUW_ACTIVATION_HEIGHT)
peers = PeerBook(self_id=PEER_ID)

_chain_lock = threading.Lock()


class BlockDigest(NamedTuple):
    """What the node still needs to know at once about a block that has left memory."""

    units: int  # work units
    minted: int  # atoms its coinbase issued
    votes: tuple[tuple[str, int], ...]  # (validator, signed votes)
    pruned: bool  # holds a job whose signatures were pruned
    prunable: bool  # holds a signed job that still has them


def _block_digest(b: dict[str, Any]) -> BlockDigest:
    work = (b.get("pouw") or {}).get("work") or []
    votes: dict[str, int] = {}
    for w in work:
        for v in w.get("votes") or []:
            vid = v.get("validator_id", "") if isinstance(v, dict) else ""
            if vid:
                vid = sys.intern(vid)
                votes[vid] = votes.get(vid, 0) + 1
    return BlockDigest(
        units=block_work_units(b),
        minted=sum(int(t.get("value_atoms", 0)) for t in b.get("tx") or [] if t.get("coinbase")),
        votes=tuple(votes.items()),
        pruned=any(is_pruned(e) for e in work),
        prunable=any("seed_height" in e and not is_pruned(e) for e in work),
    )


def _block_list(blocks: Any = ()) -> BlockList:
    return BlockList(blocks, keep=BLOCKS_IN_MEMORY, digest_of=_block_digest)


_blocks = _block_list()  # like a list of blocks; old ones are read from the log
_genesis = {
    "hash": "0" * 64,
    "height": 0,
    "time": 0,  # fixed so every node agrees on genesis
    "tx": [],
    "size": 80,
    "difficulty": 1.0,
    "pouw": None,
}
_blocks.append(_genesis)
_balances: dict[str, int] = {}
_nonces: dict[str, int] = {}  # next expected nonce per address
_mempool: dict[str, Any] = {}  # txid -> TransferTx | HtlcLockTx (nonce-ordered spends)
_htlc_pool: dict[str, Any] = {}  # txid -> HtlcClaimTx | HtlcRefundTx
_htlcs: dict[str, dict[str, Any]] = {}  # lock_id -> lock record
_tx_index: list[dict[str, Any]] = []  # confirmed transfer history
_pending_work: list[dict[str, Any]] = []  # attested jobs waiting for the next block
# txid -> (job-bound TransferTx, expires_at): self-pay payments reserved for a
# job that is running. Not in the mempool, so never drained on their own.
_held: dict[str, tuple[TransferTx, float, str]] = {}  # txid -> (tx, expires_at, gateway key)
_work_window = WorkWindow(BURN_FLOOR_WINDOW_BLOCKS)  # work per block, kept in step with _blocks
_vwindow = ValidatorWindow()  # who did recent work: the committee pool, kept in step with _blocks
_vwindow.push_block(_genesis)
_bonds: dict[str, int] = {}  # active validator deposits
_unbonding: list[dict[str, Any]] = []  # {address, atoms, release_height}: deposits on their way out
_disputed: set[str] = set()  # dispute ids already settled on chain
_dispute_pool: dict[str, dict[str, Any]] = {}  # checked disputes waiting for the next block
_job_heights: dict[str, int] = {}  # job id -> height of the block that recorded it
_revealed: dict[str, dict[str, Any]] = {}  # job id -> its spot-check reveal, once on chain
# Miners' earnings that are not spendable yet (chain/committee.py "Pay is held"):
# {address, atoms, height, kind: "payment" | "reward", job_id, payer}
_held_pay: list[dict[str, Any]] = []
_reveal_pool: dict[str, dict[str, Any]] = {}  # checked reveals waiting for the next block
_sealer_started = False

_zmq_ctx: zmq.Context | None = None
_zmq_sock: zmq.Socket | None = None


def _apply_transfer_locked(tx: TransferTx, hold: tuple[str, int] | None = None) -> None:
    """Caller must hold _chain_lock. Raises ValueError on failure.
    `hold` = (job id, height): this transfer pays a miner for that job, and
    the miner can't spend it until the job's checks are over."""
    check = verify_transfer(tx)
    if not check.ok:
        raise ValueError(check.error)
    if tx.fee_atoms < MIN_TX_FEE_ATOMS:
        raise ValueError(f"fee {tx.fee_atoms} below minimum {MIN_TX_FEE_ATOMS}")
    expected_nonce = _nonces.get(tx.from_address, 0)
    if tx.nonce != expected_nonce:
        raise ValueError(f"bad nonce: got {tx.nonce} expected {expected_nonce}")
    total = tx.atoms + tx.fee_atoms
    bal = _balances.get(tx.from_address, 0)
    if bal < total:
        raise ValueError("insufficient balance")
    _balances[tx.from_address] = bal - total
    if hold is not None:
        _held_pay.append({"address": tx.to_address, "atoms": tx.atoms, "height": hold[1], "kind": "payment",
                          "job_id": hold[0], "payer": tx.from_address})
    else:
        _balances[tx.to_address] = _balances.get(tx.to_address, 0) + tx.atoms
    # fee burned (a cost of use) — not paid to miner in v1 transfer path
    _nonces[tx.from_address] = expected_nonce + 1
    _tx_index.append(
        {
            "txid": tx.txid,
            "from": tx.from_address,
            "to": tx.to_address,
            "atoms": tx.atoms,
            "fee_atoms": tx.fee_atoms,
            "nonce": tx.nonce,
            **({"memo": tx.memo} if tx.memo else {}),
        }
    )


def _check_lock_window(expiry_height: int, height: int) -> None:
    if expiry_height < height + HTLC_MIN_BLOCKS:
        raise ValueError(f"expiry must be at least {HTLC_MIN_BLOCKS} blocks after height {height}")
    if expiry_height > height + HTLC_MAX_BLOCKS:
        raise ValueError(f"expiry may be at most {HTLC_MAX_BLOCKS} blocks after height {height}")


def _apply_lock_locked(tx: HtlcLockTx, height: int) -> None:
    check = verify_lock(tx)
    if not check.ok:
        raise ValueError(check.error)
    if tx.fee_atoms < MIN_TX_FEE_ATOMS:
        raise ValueError(f"fee {tx.fee_atoms} below minimum {MIN_TX_FEE_ATOMS}")
    if tx.atoms <= MIN_TX_FEE_ATOMS:
        # Claims, refunds and releases each pay a fee of at least MIN_TX_FEE_ATOMS out of
        # the lock and must leave something, so a smaller lock could never be settled.
        raise ValueError(f"lock must hold more than {MIN_TX_FEE_ATOMS} atoms, the fee to settle it")
    if tx.txid in _htlcs:
        raise ValueError("lock already exists")
    _check_lock_window(tx.expiry_height, height)
    expected = _nonces.get(tx.from_address, 0)
    if tx.nonce != expected:
        raise ValueError(f"bad nonce: got {tx.nonce} expected {expected}")
    bal = _balances.get(tx.from_address, 0)
    if bal < tx.atoms + tx.fee_atoms:
        raise ValueError("insufficient balance")
    _balances[tx.from_address] = bal - tx.atoms - tx.fee_atoms
    _nonces[tx.from_address] = expected + 1
    _htlcs[tx.txid] = {
        "lock_id": tx.txid,
        "from_address": tx.from_address,
        "to_address": tx.to_address,
        "atoms": tx.atoms,
        "hash_hex": tx.hash_hex,
        "expiry_height": tx.expiry_height,
        "locked_height": height,
        "state": "open",
        "preimage_hex": None,
        "settled_height": None,
    }
    _tx_index.append({"txid": tx.txid, "kind": "htlc_lock", "from": tx.from_address,
                      "to": tx.to_address, "atoms": tx.atoms, "fee_atoms": tx.fee_atoms,
                      "nonce": tx.nonce})


def _apply_claim_locked(tx: HtlcClaimTx, height: int) -> None:
    lock = _htlcs.get(tx.lock_id)
    if lock is None or lock["state"] != "open":
        raise ValueError("lock is not open")
    check = verify_claim(tx, lock)
    if not check.ok:
        raise ValueError(check.error)
    if not MIN_TX_FEE_ATOMS <= tx.fee_atoms < lock["atoms"]:
        raise ValueError("bad claim fee")
    paid = lock["atoms"] - tx.fee_atoms
    _balances[lock["to_address"]] = _balances.get(lock["to_address"], 0) + paid
    lock.update(state="claimed", preimage_hex=tx.preimage_hex, settled_height=height)
    _tx_index.append({"txid": tx.txid, "kind": "htlc_claim", "from": lock["from_address"],
                      "to": lock["to_address"], "atoms": paid, "fee_atoms": tx.fee_atoms,
                      "lock_id": tx.lock_id})


def _apply_refund_locked(tx: HtlcRefundTx, height: int) -> None:
    lock = _htlcs.get(tx.lock_id)
    if lock is None or lock["state"] != "open":
        raise ValueError("lock is not open")
    if height < lock["expiry_height"]:
        raise ValueError(f"refund not allowed before height {lock['expiry_height']}")
    check = verify_refund(tx, lock)
    if not check.ok:
        raise ValueError(check.error)
    if not MIN_TX_FEE_ATOMS <= tx.fee_atoms < lock["atoms"]:
        raise ValueError("bad refund fee")
    back = lock["atoms"] - tx.fee_atoms
    _balances[lock["from_address"]] = _balances.get(lock["from_address"], 0) + back
    lock.update(state="refunded", settled_height=height)
    _tx_index.append({"txid": tx.txid, "kind": "htlc_refund", "from": lock["from_address"],
                      "to": lock["from_address"], "atoms": back, "fee_atoms": tx.fee_atoms,
                      "lock_id": tx.lock_id})


def _apply_release_locked(tx: HtlcReleaseTx, height: int) -> None:
    """Recipient gives up the claim: coins go back to the sender, at any height."""
    lock = _htlcs.get(tx.lock_id)
    if lock is None or lock["state"] != "open":
        raise ValueError("lock is not open")
    check = verify_release(tx, lock)
    if not check.ok:
        raise ValueError(check.error)
    if not MIN_TX_FEE_ATOMS <= tx.fee_atoms < lock["atoms"]:
        raise ValueError("bad release fee")
    back = lock["atoms"] - tx.fee_atoms
    _balances[lock["from_address"]] = _balances.get(lock["from_address"], 0) + back
    lock.update(state="released", settled_height=height)
    _tx_index.append({"txid": tx.txid, "kind": "htlc_release", "from": lock["to_address"],
                      "to": lock["from_address"], "atoms": back, "fee_atoms": tx.fee_atoms,
                      "lock_id": tx.lock_id})


_SETTLE_ORDER = {HtlcClaimTx: 0, HtlcReleaseTx: 1, HtlcRefundTx: 2}
_SETTLE_APPLY = {
    HtlcClaimTx: ("htlc_claim", lambda tx, h: _apply_claim_locked(tx, h)),
    HtlcReleaseTx: ("htlc_release", lambda tx, h: _apply_release_locked(tx, h)),
    HtlcRefundTx: ("htlc_refund", lambda tx, h: _apply_refund_locked(tx, h)),
}


def _pending_from_locked(address: str) -> list[Any]:
    return sorted((t for t in _mempool.values() if t.from_address == address), key=lambda t: t.nonce)


def _spend_of(tx: Any) -> int:
    """Atoms a queued transaction takes out of the spendable balance."""
    return tx.spend_atoms if isinstance(tx, BondTx) else tx.atoms + tx.fee_atoms


def _apply_bond_locked(tx: BondTx, height: int) -> None:
    """Lock a deposit, or start withdrawing one. Raises ValueError."""
    check = verify_bond(tx)
    if not check.ok:
        raise ValueError(check.error)
    if tx.fee_atoms < MIN_TX_FEE_ATOMS:
        raise ValueError(f"fee {tx.fee_atoms} below minimum {MIN_TX_FEE_ATOMS}")
    expected = _nonces.get(tx.from_address, 0)
    if tx.nonce != expected:
        raise ValueError(f"bad nonce: got {tx.nonce} expected {expected}")
    bal = _balances.get(tx.from_address, 0)
    if bal < tx.spend_atoms:
        raise ValueError("insufficient balance")
    if tx.kind == "bond":
        _bonds[tx.from_address] = _bonds.get(tx.from_address, 0) + tx.atoms
    else:
        left = _bonds.get(tx.from_address, 0) - tx.atoms
        if left < 0:
            raise ValueError("unbonding more than is bonded")
        if left:
            _bonds[tx.from_address] = left
        else:
            _bonds.pop(tx.from_address, None)
        _unbonding.append({"address": tx.from_address, "atoms": tx.atoms,
                           "release_height": height + UNBOND_DELAY_BLOCKS})
    _balances[tx.from_address] = bal - tx.spend_atoms
    _nonces[tx.from_address] = expected + 1
    _tx_index.append({"txid": tx.txid, "kind": tx.kind, "from": tx.from_address, "to": "",
                      "atoms": tx.atoms, "fee_atoms": tx.fee_atoms, "nonce": tx.nonce})


def _held_payments(work: list[dict[str, Any]], height: int) -> dict[str, tuple[str, int]]:
    """payment txid -> (job id, height) for the job payments in a block that are held."""
    if height < SPOT_CHECK_FROM_HEIGHT:
        return {}
    return {e["payment_txid"]: (e["job_id"], height) for e in work if e.get("payment_txid")}


def _credit_coinbase_locked(outputs: list[dict[str, Any]], height: int) -> None:
    """Pay out a block reward. Miners' shares are held like their job payments; validators' are not."""
    for out in outputs:
        addr, atoms = out["address"], int(out["value_atoms"])
        if height >= SPOT_CHECK_FROM_HEIGHT and not out.get("validator"):
            _held_pay.append({"address": addr, "atoms": atoms, "height": height, "kind": "reward",
                              "job_id": "", "payer": ""})
        else:
            _balances[addr] = _balances.get(addr, 0) + atoms


def _release_pay_locked(height: int) -> None:
    """Make miners' earnings spendable once their hold is over. Runs first in
    every block, when sealing and when replaying, so both agree."""
    due = [e for e in _held_pay if e["height"] + PAY_HOLD_BLOCKS <= height]
    if not due:
        return
    _held_pay[:] = [e for e in _held_pay if e["height"] + PAY_HOLD_BLOCKS > height]
    for e in due:
        _balances[e["address"]] = _balances.get(e["address"], 0) + e["atoms"]


def _forfeit_pay_locked(address: str, job_height: int, job_id: str) -> tuple[int, int]:
    """A miner convicted over a job loses what that job earned it, if still
    held: the payment goes back to whoever paid, and its share of that
    block's reward is burned. Returns (refunded, burned)."""
    refunded = burned = 0
    keep = []
    for e in _held_pay:
        mine = e["address"] == address and e["height"] == job_height
        if mine and e["kind"] == "payment" and e["job_id"] == job_id:
            _balances[e["payer"]] = _balances.get(e["payer"], 0) + e["atoms"]
            refunded += e["atoms"]
        elif mine and e["kind"] == "reward":
            burned += e["atoms"]
        else:
            keep.append(e)
    _held_pay[:] = keep
    return refunded, burned


def _release_unbonded_locked(height: int) -> None:
    """Return deposits whose waiting period ends at `height`. Runs first in
    every block, when sealing and when replaying, so both agree."""
    due = [u for u in _unbonding if u["release_height"] <= height]
    if not due:
        return
    _unbonding[:] = [u for u in _unbonding if u["release_height"] > height]
    for u in due:
        _balances[u["address"]] = _balances.get(u["address"], 0) + u["atoms"]


def _slash_locked(addresses: list[str], percent: int, height: int) -> int:
    """Take `percent` of everything each address has locked. Returns the total taken."""
    taken = 0
    for addr in addresses:
        total = _bonds.pop(addr, 0) + sum(u["atoms"] for u in _unbonding if u["address"] == addr)
        _unbonding[:] = [u for u in _unbonding if u["address"] != addr]
        penalty = total * percent // 100
        taken += penalty
        if total - penalty:
            # Out of the pool; what is left comes back after the usual wait.
            _unbonding.append({"address": addr, "atoms": total - penalty,
                               "release_height": height + UNBOND_DELAY_BLOCKS})
    return taken


def _reveal_window(height: int) -> int:
    """The job height whose reveal deadline passes with block `height`: its
    miners had blocks J+2 .. J+1+SPOT_REVEAL_BLOCKS to reveal. < 1 = none."""
    return height - 2 - SPOT_REVEAL_BLOCKS


def _noreveal_for(height: int, chain: list[dict[str, Any]] | None = None,
                  revealed: Any = None) -> dict[str, Any] | None:
    """The automatic slash block `height` must carry: miners of selected jobs
    that never revealed. None if there is nobody to slash."""
    chain = _blocks if chain is None else chain
    j = _reveal_window(height)
    if j < max(1, SPOT_CHECK_FROM_HEIGHT):
        return None
    jobs = unrevealed(chain[j], draw_seed(chain[j + 1]), _revealed if revealed is None else revealed)
    if not jobs:
        return None
    return {"job_height": j, "jobs": jobs, "slashed": sorted({addr for _, addr in jobs})}


def _apply_noreveal_locked(n: dict[str, Any], height: int) -> None:
    taken = _slash_locked(n["slashed"], SLASH_PERCENT, height)  # all burned
    refunded = 0
    for job_id, addr in n["jobs"]:
        back, burned = _forfeit_pay_locked(addr, n["job_height"], job_id)
        refunded, taken = refunded + back, taken + burned
    _tx_index.append({"txid": hashlib.sha256(f"noreveal:{height}".encode()).hexdigest(), "kind": "noreveal",
                      "from": "", "to": "", "atoms": refunded, "fee_atoms": taken, "nonce": 0,
                      "slashed": list(n["slashed"])})


def _check_reveal_tx(r: Any, height: int, chain: list[dict[str, Any]] | None = None,
                     revealed: Any = None) -> str:
    """'' if a reveal may go into block `height`."""
    chain = _blocks if chain is None else chain
    try:
        r = normalize_reveal(r)
        j = r["job_height"]
        if height < SPOT_CHECK_FROM_HEIGHT:
            return "spot checks are not active yet"
        if not j + 2 <= height <= j + 1 + SPOT_REVEAL_BLOCKS:
            return "outside the reveal window for that job"
        if r["job_id"] in (_revealed if revealed is None else revealed):
            return "already revealed"
        entry = next((e for e in chain[j]["pouw"]["work"] if e["job_id"] == r["job_id"]), None)
        if entry is None:
            return "no job with that id in that block"
        if is_pruned(entry):
            return "that job's signatures are pruned"
        return verify_reveal(r, entry, draw_seed(chain[j + 1]))
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError) as exc:
        return f"malformed reveal: {exc}"


def _apply_reveal_locked(r: dict[str, Any], height: int) -> None:
    _revealed[r["job_id"]] = {**r["reveal"], "height": height}
    _tx_index.append({"txid": hashlib.sha256(f"reveal:{r['job_id']}".encode()).hexdigest(), "kind": "reveal",
                      "from": "", "to": "", "atoms": 0, "fee_atoms": 0, "nonce": 0, "job_id": r["job_id"]})


def _apply_dispute_locked(d: dict[str, Any], height: int) -> None:
    """Slash the validators a settled dispute names (already verified)."""
    percent = 100 if d["kind"] in ("double_vote", "double_seal") else SLASH_PERCENT
    taken = _slash_locked(d.get("slashed") or [], percent, height)
    reward = taken // 2 if d["kind"] in ("audit", "spot") else 0  # the rest is burned
    if reward:
        _balances[d["beneficiary"]] = _balances.get(d["beneficiary"], 0) + reward
    if d["kind"] == "spot":
        for addr in d.get("slashed") or []:
            _, burned = _forfeit_pay_locked(addr, d["job_height"], d["job_id"])
            taken += burned
    _disputed.add(dispute_id(d))
    _tx_index.append({"txid": dispute_id(d), "kind": "dispute", "from": "", "to": d.get("beneficiary", ""),
                      "atoms": reward, "fee_atoms": taken - reward, "nonce": 0,
                      "slashed": list(d.get("slashed") or [])})


def _purge_holds_locked(now: float | None = None) -> None:
    now = time.time() if now is None else now
    for txid in [k for k, (_, exp, _g) in _held.items() if exp < now]:
        del _held[txid]


def _hold_of_locked(address: str) -> TransferTx | None:
    for tx, _, _g in _held.values():
        if tx.from_address == address:
            return tx
    return None


def _admit_tx_locked(tx: TransferTx | HtlcLockTx | BondTx) -> None:
    """Mempool admission for nonce-ordered spends (transfers, locks, bonds).
    Sequential nonces per address are allowed, so a gateway can pay for many
    jobs within one block interval. Raises ValueError."""
    if isinstance(tx, BondTx):
        check = verify_bond(tx)
    else:
        check = verify_lock(tx) if isinstance(tx, HtlcLockTx) else verify_transfer(tx)
    if not check.ok:
        raise ValueError(check.error)
    if tx.fee_atoms < MIN_TX_FEE_ATOMS:
        raise ValueError(f"fee {tx.fee_atoms} below minimum {MIN_TX_FEE_ATOMS}")
    _purge_holds_locked()
    if _hold_of_locked(tx.from_address) is not None:
        # Its nonce is reserved for a running job; spending it now would leave
        # that job's miner unpaid. Free again once the job settles or expires.
        raise ValueError("a payment from this address is held for a running job; retry after it settles")
    if isinstance(tx, HtlcLockTx):
        if tx.atoms <= MIN_TX_FEE_ATOMS:
            raise ValueError(f"lock must hold more than {MIN_TX_FEE_ATOMS} atoms, the fee to settle it")
        if tx.txid in _htlcs:
            raise ValueError("lock already exists")
        _check_lock_window(tx.expiry_height, _blocks[-1]["height"] + 1)
    pending = _pending_from_locked(tx.from_address)
    expected = _nonces.get(tx.from_address, 0) + len(pending)
    if tx.nonce != expected:
        raise ValueError(f"bad nonce: got {tx.nonce} expected {expected}")
    spent = sum(_spend_of(t) for t in pending)
    if _balances.get(tx.from_address, 0) - spent < _spend_of(tx):
        raise ValueError("insufficient balance")
    if isinstance(tx, BondTx) and tx.kind == "unbond":
        leaving = sum(t.atoms for t in pending if isinstance(t, BondTx) and t.kind == "unbond")
        coming = sum(t.atoms for t in pending if isinstance(t, BondTx) and t.kind == "bond")
        if _bonds.get(tx.from_address, 0) + coming - leaving < tx.atoms:
            raise ValueError("unbonding more than is bonded")
    _mempool[tx.txid] = tx


def _drain_mempool_locked(height: int, max_txs: int = 100) -> list[dict[str, Any]]:
    """Apply queued spends, then claims, releases, refunds. Returns block tx entries.
    Claims go first, so a recipient who claimed in time always wins."""
    included: list[dict[str, Any]] = []
    held = _held_payments(_pending_work, height)  # a drained job payment always goes in with its job
    ordered = sorted(_mempool.items(), key=lambda kv: (kv[1].from_address, kv[1].nonce))
    for txid, tx in ordered:
        if len(included) >= max_txs:
            break
        try:
            if isinstance(tx, HtlcLockTx):
                _apply_lock_locked(tx, height)
                entry = {"coinbase": False, "htlc_lock": tx.model_dump()}
            elif isinstance(tx, BondTx):
                _apply_bond_locked(tx, height)
                entry = {"coinbase": False, "bond": tx.model_dump()}
            else:
                _apply_transfer_locked(tx, held.get(txid))
                entry = {"coinbase": False, "transfer": tx.model_dump()}
        except ValueError:
            _mempool.pop(txid, None)  # drop invalid under current state
            continue
        _mempool.pop(txid, None)
        included.append(entry)
    settles = sorted(_htlc_pool.items(), key=lambda kv: (_SETTLE_ORDER[type(kv[1])], kv[0]))
    for txid, tx in settles:
        if len(included) >= max_txs:
            break
        try:
            kind, apply = _SETTLE_APPLY[type(tx)]
            apply(tx, height)
            entry = {"coinbase": False, kind: tx.model_dump()}
        except ValueError:
            # A refund that is merely early stays queued; anything else is dropped.
            lock = _htlcs.get(tx.lock_id)
            early = (
                isinstance(tx, HtlcRefundTx) and lock is not None and lock["state"] == "open"
                and height < lock["expiry_height"]
            )
            if not early:
                _htlc_pool.pop(txid, None)
            continue
        _htlc_pool.pop(txid, None)
        included.append(entry)
    due = _noreveal_for(height)
    if due is not None:
        _apply_noreveal_locked(due, height)
        included.append({"coinbase": False, "noreveal": due})
    for rid, r in sorted(_reveal_pool.items()):
        del _reveal_pool[rid]
        if _check_reveal_tx(r, height):
            continue  # too late, or already revealed: dropped
        r = normalize_reveal(r)
        _apply_reveal_locked(r, height)
        included.append({"coinbase": False, "reveal": r})
    for did, d in sorted(_dispute_pool.items()):
        del _dispute_pool[did]
        err, slashed = _check_dispute(d, height)
        if err:
            continue  # no longer provable at this height: dropped
        settled = {**normalize_dispute(d), "slashed": slashed}
        _apply_dispute_locked(settled, height)
        included.append({"coinbase": False, "dispute": settled})
    return included


def split_reward(total_atoms: int, work: list[dict[str, Any]], height: int = 0) -> list[dict[str, Any]]:
    """Split one block reward across payout addresses by attested work units.

    Deterministic (every node must get the same answer): addresses sorted,
    floor shares, leftover atoms to the address with the most work
    (ties: the lowest address).

    From VALIDATOR_BOND_FROM_HEIGHT, VALIDATOR_REWARD_PERCENT of the reward
    goes to the validators whose votes are in the block (chain/committee.py
    `split_validator_reward`); the miners split the rest.
    """
    vshares: dict[str, int] = {}
    if height >= max(VALIDATOR_BOND_FROM_HEIGHT, SIGNED_WORK_FROM_HEIGHT):
        # Only votes the chain has verified (signed work) earn anything.
        vshares = split_validator_reward(total_atoms * VALIDATOR_REWARD_PERCENT // 100,
                                         [e for e in work if "seed_height" in e])
    vouts = [{"address": a, "value_atoms": vshares[a], "work_units": 0, "validator": True}
             for a in sorted(vshares)]
    total_atoms -= sum(vshares.values())
    units: dict[str, int] = {}
    for e in work:
        units[e["payout_address"]] = units.get(e["payout_address"], 0) + int(e["work_units"])
    total_units = sum(units.values())
    if total_units <= 0:
        return []
    addrs = sorted(units)
    shares = {a: total_atoms * units[a] // total_units for a in addrs}
    leftover = total_atoms - sum(shares.values())
    if leftover:
        top = min(addrs, key=lambda a: (-units[a], a))
        shares[top] += leftover
    return [{"address": a, "value_atoms": shares[a], "work_units": units[a]} for a in addrs] + vouts


def _entry_root(e: dict[str, Any]) -> str:
    return work_root_of(
        job_id=e["job_id"],
        miner_id=e["miner_id"],
        output_hash=e["output_hash"],
        quorum_passed=bool(e["quorum_passed"]),
        accept_ratio=float(e["accept_ratio"]),
        payout_address=e["payout_address"],
        work_units=int(e["work_units"]),
        job_kind=e["job_kind"],
    )


def block_work_root(work: list[dict[str, Any]]) -> str:
    """Commits to each job's work root, the payment that paid for it, and
    (for signed work) its proof: the miner's receipt and the votes."""
    return hashlib.sha256(
        json.dumps(
            [[e["work_root"], e.get("payment_txid") or ""] + ([proof_hash(e)] if "seed_height" in e else [])
             for e in work],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def committee_for(job_commitment: str, payout_address: str, seed_height: int, height: int,
                  vwindow: ValidatorWindow | None = None) -> Committee | None:
    """The committee for a job recorded at `height`, drawn at `seed_height`.
    `vwindow` must hold the blocks before `height` (default: the live chain)."""
    vw = vwindow or _vwindow
    if not height - 1 - SEED_MAX_AGE <= seed_height <= height - 1:
        return None
    seed_hash, pool = vw.hash_at(seed_height), vw.pool_at(seed_height)
    if seed_hash is None or pool is None:
        return None
    return draw_committee(pool, seed_height, seed_hash, job_commitment, exclude={payout_address})


def _check_dispute(d: dict[str, Any], height: int, chain: list[dict[str, Any]] | None = None,
                   vwindow: ValidatorWindow | None = None,
                   disputed: set[str] | None = None) -> tuple[str, list[str]]:
    """(error, validators to slash) for a dispute settled in block `height`.
    `chain` holds the blocks before it, indexed by height."""
    chain = _blocks if chain is None else chain
    vw = vwindow or _vwindow
    try:
        d = normalize_dispute(d)
        if d["kind"] == "double_seal":
            return _check_double_seal(d, height, disputed, chain, vw)
        if height < max(VALIDATOR_BOND_FROM_HEIGHT, SIGNED_WORK_FROM_HEIGHT):
            return "disputes are not active yet", []
        jh = d["job_height"]
        if not 1 <= jh < height or height - jh > DISPUTE_WINDOW_BLOCKS:
            return "the job is not within the dispute window", []
        if dispute_id(d) in (_disputed if disputed is None else disputed):
            return "already disputed", []
        entry = next((e for e in chain[jh]["pouw"]["work"] if e["job_id"] == d["job_id"]), None)
        if entry is None or "seed_height" not in entry:
            return "no signed job with that id in that block", []
        if is_pruned(entry):
            return "that job's signatures are pruned", []
        if d["kind"] == "double_vote":
            return verify_double_vote(d, entry)
        if jh + 1 > height - 1:
            return "wait one block: the audit panel is drawn from the block after the job's", []
        ph = d["pool_height"]
        if not max(jh + 1, height - 1 - SEED_MAX_AGE) <= ph <= height - 1:
            return "pool_height must be a recent block after the job's", []
        pool = vw.pool_at(ph)
        if pool is None:
            return "pool_height is not a recent block", []
        if not is_valid_address(d["beneficiary"]):
            return "beneficiary is not a valid address", []
        if d["kind"] == "spot":
            # Only for jobs recorded under the spot-check rules: before them a
            # payout address never had to agree to the miner naming it.
            if jh < SPOT_CHECK_FROM_HEIGHT or not miner_auth_ok(
                    entry.get("miner_pubkey", ""), entry["payout_address"],
                    str(entry.get("payout_pubkey") or ""), str(entry.get("payout_sig") or "")):
                return "that job was recorded before spot checks applied to it", []
            if height - jh >= PAY_HOLD_BLOCKS:
                return "too late: a logit check must settle while the job's pay is still held", []
            # The miner is the accused; the validators that voted may check too.
            panel, weights, needed = spot_panel(vw, ph, draw_seed(chain[jh + 1]), entry, d["beneficiary"])
            return verify_spot(d, entry, panel, draw_seed(chain[jh + 1]), weights, needed)
        exclude = {v["validator_id"] for v in entry.get("votes") or []} | {entry["payout_address"], d["beneficiary"]}
        panel = draw_committee(pool, ph, draw_seed(chain[jh + 1]), entry["job_commitment"], exclude=exclude, audit=True)
        return verify_audit(d, entry, panel)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError) as exc:
        return f"malformed dispute: {exc}", []


def _header_hash(h: dict[str, Any]) -> str:
    return _block_hash(h["height"], h["prev"], h["work_root"], h["tx_root"], h["time"], h["salt"],
                       sealer_digest(h["sealer"]))


def _check_double_seal(d: dict[str, Any], height: int, disputed: set[str] | None = None,
                       chain: list[dict[str, Any]] | None = None,
                       vwindow: ValidatorWindow | None = None) -> tuple[str, list[str]]:
    """(error, [address]) for a double-seal dispute settled in block `height`
    (`d` normalized). Active with the sealer rules, bonds or not: the ban works
    without a deposit, and a deposit, once there is one, is burned."""
    jh = d["job_height"]
    if jh < max(2, SEALERS_FROM_HEIGHT) or not jh < height or height - jh > DISPUTE_WINDOW_BLOCKS:
        return "the offence is not a sealed height within the dispute window", []
    if dispute_id(d) in (_disputed if disputed is None else disputed):
        return "already disputed", []
    # Both must be children of this chain's block below them. A reset keeps
    # genesis and the sealer keys: without this, a block from the old chain
    # and one from the new would "prove" a double seal by an honest sealer.
    chain = _blocks if chain is None else chain
    if not 1 <= jh - 1 < len(chain) or any(h["prev"] != chain[jh - 1]["hash"] for h in d["headers"]):
        return "both blocks must follow this chain's block below them", []
    return verify_double_seal(d, _header_hash, (vwindow or _vwindow).sealers)


def double_seal_evidence(a: dict[str, Any], b: dict[str, Any], prev_a: str, prev_b: str) -> dict[str, Any] | None:
    """A double-seal dispute from two blocks at one height, if one sealer
    signed both (the chain checks each under the key in force for it)."""
    sa, sb = a.get("sealer"), b.get("sealer")
    if not (isinstance(sa, dict) and isinstance(sb, dict)) or a.get("hash") == b.get("hash"):
        return None
    if a.get("height") != b.get("height") or sa.get("address") != sb.get("address"):
        return None
    return {"kind": "double_seal", "address": sa["address"],
            "headers": [header_of(a, prev_a, tx_root(a.get("tx") or [])),
                        header_of(b, prev_b, tx_root(b.get("tx") or []))]}


def _file_double_seal_locked(a: dict[str, Any], b: dict[str, Any], prev_a: str, prev_b: str) -> bool:
    """Queue the dispute if `a` and `b` prove a double seal. Best effort."""
    try:
        d = double_seal_evidence(a, b, prev_a, prev_b)
        if d is None:
            return False
        err, _ = _check_dispute(d, _blocks[-1]["height"] + 1)
        if err:
            return False
        d = normalize_dispute(d)
        if dispute_id(d) in _dispute_pool:
            return False
        _dispute_pool[dispute_id(d)] = d
        print(f"[chain] {d['address']} sealed two blocks at height {d['job_height']}: dispute queued")
        return True
    except Exception:  # noqa: BLE001 - evidence is a bonus; never break a sync over it
        return False


def _check_signed_entry(e: dict[str, Any], height: int, vwindow: ValidatorWindow | None = None) -> str:
    if "seed_height" not in e:
        return "signed work required: miner receipt and committee votes"
    committee = committee_for(e.get("job_commitment", ""), e["payout_address"], int(e["seed_height"]),
                              height, vwindow)
    bad = verify_proof(e, committee)
    if bad:
        return bad
    # Token counts and logit traces are text-job rules.
    # Fail closed: a kind with no rules of its own here is refused.
    kind = e.get("job_kind")
    if kind not in ("text", "embed"):
        return f"no work rules for job kind {kind!r}"
    if kind == "embed":
        # An embedding has no sampling to trace; its validators check it
        # (docs/BUILDERS.md "Phase 4"). A trace would be spot-checked as text.
        if e.get("trace_root") or e.get("trace_len"):
            return "an embedding job carries no logit trace"
    if height < SPOT_CHECK_FROM_HEIGHT:
        return ""
    if kind == "text":
        root = e.get("trace_root")
        if (not isinstance(root, str) or len(root) != 64 or type(e.get("trace_len")) is not int
                or e["trace_len"] < 1):
            return "the job commits to no logit trace (spot checks need one)"
        if int(e["tokens_generated"]) > e["trace_len"] or e["trace_len"] > MAX_TRACE_TOKENS:
            return "more tokens are billed than the trace holds, or the trace is too long to reveal"
    if not valid_job_id(e["job_id"]):
        return "the job id has characters a miner couldn't look it up by"
    # Penalties fall on the payout address, so it must have agreed to this miner key.
    if not miner_auth_ok(e.get("miner_pubkey", ""), e["payout_address"], str(e.get("payout_pubkey") or ""),
                         str(e.get("payout_sig") or "")):
        return "the payout address has not authorised this miner key"
    if MINER_BOND_ATOMS > 0:
        bonded = (vwindow or _vwindow).bonded_at(int(e["seed_height"])) or {}
        if bonded.get(e["payout_address"], 0) < MINER_BOND_ATOMS:
            return f"the miner's address holds less than the {MINER_BOND_ATOMS}-atom deposit mining needs"
    return ""


def _window(window: WorkWindow | None) -> WorkWindow:
    # `is None`, not `or`: a window with no blocks in it yet is empty (falsy),
    # and replaying a chain from genesis must not read the live one instead.
    return _work_window if window is None else window


def median_work(window: WorkWindow | None = None) -> int:
    """Median work units per block with work that the next floor is measured against."""
    return _window(window).median(BURN_FLOOR_WORK_TARGET)


def next_work_height(window: WorkWindow | None = None) -> int:
    """The work height the next block with jobs will have: blocks with work
    in `window` (the blocks before it; default: the live chain's), plus one.
    The emission schedule and the bootstrap count these, not heights."""
    return _window(window).work_height + 1


def fees_required(window: WorkWindow | None = None) -> bool:
    """Must a job in the next block with work carry a payment?"""
    return next_work_height(window) >= FEE_REQUIRED_FROM_HEIGHT


def burn_floor_per_unit(height: int, window: WorkWindow | None = None) -> int:
    """Floor per work unit at `height`. `window` must hold the blocks before
    `height`; the default is the live chain's, right for the next block."""
    reward = reward_atoms(next_work_height(window))
    if height < BURN_FLOOR_ADAPTIVE_FROM_HEIGHT:
        return floor_per_unit(reward, LEGACY_BURN_FLOOR_WORK_TARGET)
    return floor_per_unit(reward, median_work(window))


def _work_list_units(work: list[dict[str, Any]]) -> int:
    return sum(int(e.get("work_units", 0)) for e in work)


def block_reward_atoms(height: int, work_units: int, window: WorkWindow | None = None) -> int:
    """What the coinbase of a block at `height` with `work_units` of work mints.
    `window` must hold the blocks before `height` (default: the live chain's).

    A block without work mints nothing. A block with work takes the schedule's
    reward at its work height, so blocks without jobs never use up the
    schedule (docs/BLOCKS-WITHOUT-JOBS.md)."""
    if int(work_units) <= 0:
        return 0
    full = reward_atoms(next_work_height(window))
    if height < max(REWARD_BY_WORK_FROM_HEIGHT, BURN_FLOOR_ADAPTIVE_FROM_HEIGHT) or not fees_required(window):
        return full
    median = max(1, median_work(window))
    return full * min(max(0, int(work_units)), median) // median


def min_burn_atoms(work_units: int, height: int, window: WorkWindow | None = None) -> int:
    return burn_floor_per_unit(height, window) * max(1, int(work_units))


def _apply_block_locked(b: dict[str, Any]) -> None:
    """Apply one block to state. Strict: any transfer that fails makes the
    whole block invalid (ValueError). Caller rebuilds on failure."""
    if int(b.get("height", 0)) >= 1:
        _release_unbonded_locked(b["height"])
        _release_pay_locked(b["height"])
    held = _held_payments((b.get("pouw") or {}).get("work") or [], int(b.get("height", 0)))
    for tx in b.get("tx") or []:
        if tx.get("coinbase"):
            _credit_coinbase_locked(tx.get("outputs") or [], int(b.get("height", 0)))
        else:
            h = b["height"]
            if tx.get("transfer"):
                t = TransferTx.model_validate(tx["transfer"])
                _apply_transfer_locked(t, held.get(t.txid))
            elif tx.get("htlc_lock"):
                _apply_lock_locked(HtlcLockTx.model_validate(tx["htlc_lock"]), h)
            elif tx.get("htlc_claim"):
                _apply_claim_locked(HtlcClaimTx.model_validate(tx["htlc_claim"]), h)
            elif tx.get("htlc_refund"):
                _apply_refund_locked(HtlcRefundTx.model_validate(tx["htlc_refund"]), h)
            elif tx.get("htlc_release"):
                _apply_release_locked(HtlcReleaseTx.model_validate(tx["htlc_release"]), h)
            elif tx.get("bond"):
                _apply_bond_locked(BondTx.model_validate(tx["bond"]), h)
            elif tx.get("dispute"):
                _apply_dispute_locked(tx["dispute"], h)
            elif tx.get("reveal"):
                _apply_reveal_locked(tx["reveal"], h)
            elif tx.get("noreveal"):
                _apply_noreveal_locked(tx["noreveal"], h)
            else:
                raise ValueError("unknown transaction type")
            _tx_index[-1]["height"] = h
            _tx_index[-1]["block_hash"] = b["hash"]
    validator.seen_job_ids.update(e["job_id"] for e in ((b.get("pouw") or {}).get("work") or []))
    _job_heights.update((e["job_id"], b["height"]) for e in ((b.get("pouw") or {}).get("work") or []))
    _work_window.push_block(b)
    _vwindow.push_block(b)


def _rebuild_state_locked() -> None:
    """Recompute balances, nonces, history, locks, seen jobs and the work
    and validator windows from _blocks."""
    global _work_window, _vwindow
    _work_window = WorkWindow(BURN_FLOOR_WINDOW_BLOCKS)
    _vwindow = ValidatorWindow()
    validator.seen_job_ids = set()
    _balances.clear()
    _nonces.clear()
    _tx_index.clear()
    _mempool.clear()
    _htlc_pool.clear()
    _htlcs.clear()
    _held.clear()
    _bonds.clear()
    _unbonding.clear()
    _disputed.clear()
    _dispute_pool.clear()
    _job_heights.clear()
    _revealed.clear()
    _reveal_pool.clear()
    _held_pay.clear()
    for b in _blocks:
        _apply_block_locked(b)


def checkpoint_anchor(chain: list[dict[str, Any]]) -> int:
    """The highest checkpointed height `chain` (indexed by height) holds with the checkpointed
    hash; 0 if none. Block hashes link back from there, so when every block up to it passes
    `_link_ok`, the chain up to it is the pinned history and nothing else."""
    def hash_at(h: int) -> Any:
        if isinstance(chain, BlockList):
            return chain.hash_at(h)
        return chain[h].get("hash") if isinstance(chain[h], dict) else None

    return max((h for h, x in CHECKPOINTS.items() if 1 <= h < len(chain) and hash_at(h) == x), default=0)


def _cites_pruned(body: dict[str, Any], chain: list[dict[str, Any]] | None) -> bool:
    """Whether a dispute or reveal is about a job whose signatures were pruned."""
    chain = _blocks if chain is None else chain
    work = chain[body["job_height"]]["pouw"]["work"]
    return any(e["job_id"] == body["job_id"] and is_pruned(e) for e in work)


def _has_pruned(block: dict[str, Any]) -> bool:
    return any(is_pruned(e) for e in (block.get("pouw") or {}).get("work") or [])


def _window_after(prev: dict[str, Any]) -> WorkWindow:
    """The work window of the live chain up to and including `prev`: the live
    one when `prev` is the tip, else rebuilt (a block of the live chain checked
    again after later blocks were sealed). Callers that replay or sync pass
    their own window; this default is for checking one block in place."""
    h = int(prev.get("height", 0))
    if prev.get("hash") == _blocks[-1]["hash"] or not 0 <= h < len(_blocks) \
            or _blocks[h].get("hash") != prev.get("hash"):
        return _work_window
    return WorkWindow(BURN_FLOOR_WINDOW_BLOCKS, _blocks[1:h + 1])


def _link_ok(prev: dict[str, Any], block: dict[str, Any], seen_jobs: set[str] | None = None,
             window: WorkWindow | None = None, vwindow: ValidatorWindow | None = None,
             chain: list[dict[str, Any]] | None = None, disputed: set[str] | None = None,
             revealed: set[str] | None = None, anchor: int = 0) -> bool:
    """Every rule a stored or synced block must meet:

    * next height, hash commits to prev hash + work root + every tx
    * at least BLOCK_INTERVAL_S after the previous block (the rate limit)
    * a work list, possibly empty (a block without jobs mints nothing:
      docs/BLOCKS-WITHOUT-JOBS.md); each entry's work root recomputes, quorum
      passed, work_units >= 1, no job seen before
    * from SIGNED_WORK_FROM_HEIGHT: each entry's miner receipt and committee
      votes verify (chain/committee.py)
    * a job-bound (self-pay) transfer is the payment of a work entry in this
      block carrying the same job commitment
    * exactly one coinbase, first, worth exactly `block_reward_atoms` (the
      scheduled reward, scaled down by work from REWARD_BY_WORK_FROM_HEIGHT), and
      split across addresses exactly as `split_reward` says
    * a dispute is provable from the chain before it (`chain`, indexed by
      height) and names exactly the validators its evidence convicts
    * a checkpointed height carries the checkpointed hash
    * a spot-check reveal is the one the chain asked for, in time and once
      (`revealed`: job ids revealed in earlier blocks); and the block slashes
      exactly the miners whose reveal deadline passed without one
    * a work entry whose signatures were pruned is accepted only at or below
      `anchor`: a checkpointed height the chain being checked reaches with
      the checkpointed hash (`checkpoint_anchor`). Nothing there can differ
      from the pinned history, so its signatures, and a dispute or reveal
      that cites it, are taken as already checked. Everything the hashes
      cover is still recomputed: work roots, the reward split, payments.
    """
    try:
        height = block.get("height")
        if not isinstance(height, int) or height != prev["height"] + 1:
            return False
        if window is None:
            window = _window_after(prev)
        if CHECKPOINTS.get(height, block.get("hash")) != block.get("hash"):
            return False
        if int(block.get("time", -1)) < int(prev.get("time", 0)) + BLOCK_INTERVAL_S:
            return False
        txs = block.get("tx") or []
        pouw = block.get("pouw") or {}
        work = pouw.get("work") or []
        salt = block.get("salt", "")
        if height >= SPOT_CHECK_FROM_HEIGHT:
            if not isinstance(salt, str) or len(salt) != 32 or any(c not in "0123456789abcdef" for c in salt):
                return False
        elif salt:
            return False
        if height >= SEALERS_FROM_HEIGHT:
            if not isinstance(block.get("sealer"), dict):
                return False
            sdigest = sealer_digest(block["sealer"])
        elif "sealer" in block or "sealer_sig" in block:
            return False
        else:
            sdigest = ""
        if block.get("hash") != _block_hash(
            height, prev["hash"], pouw.get("work_root", ""), tx_root(txs), int(block["time"]), salt, sdigest
        ):
            return False
        if sdigest and check_sealer(block, prev, vwindow or _vwindow, BLOCK_INTERVAL_S):
            return False
        if not isinstance(work, list) or pouw.get("work_root") != block_work_root(work):
            return False
        # Every entry after the coinbase is exactly one kind of transaction;
        # the coinbase carries none. (Anything else could smuggle a deposit
        # change past the signature checks that run when the block is applied.)
        for i, t in enumerate(txs):
            kinds = [k for k in _ALL_TX_KINDS if k in t]
            if i == 0:
                if kinds or t.get("coinbase") is not True:
                    return False
            elif len(kinds) != 1 or t.get("coinbase") is not False:
                return False
            if "bond" in t and not verify_bond(BondTx.model_validate(t["bond"])).ok:
                return False
        transfers = {t["transfer"]["txid"]: t["transfer"] for t in txs if t.get("transfer")}
        jobs = set()
        used_payments: set[str] = set()
        for e in work:
            if not job_kind_accepted(e.get("job_kind")):
                return False
            if not e.get("quorum_passed") or int(e.get("work_units", 0)) < 1:
                return False
            if e.get("work_root") != _entry_root(e):
                return False
            if e["job_id"] in jobs or (seen_jobs is not None and e["job_id"] in seen_jobs):
                return False
            jobs.add(e["job_id"])
            if is_pruned(e):
                if height > anchor or not pruned_entry_ok(e):
                    return False
            elif height >= SIGNED_WORK_FROM_HEIGHT and _check_signed_entry(e, height, vwindow):
                return False
            pay_id = e.get("payment_txid")
            if not pay_id and fees_required(window):
                return False  # unpaid work after the bootstrap period
            if pay_id:
                pay = transfers.get(pay_id)
                if pay is None or pay_id in used_payments:
                    return False
                if pay["to_address"] != e["payout_address"]:
                    return False
                # window: the blocks before this one (default: the live chain,
                # right when `prev` is its tip).
                if int(pay["fee_atoms"]) < min_burn_atoms(e["work_units"], height, window):
                    return False
                if pay.get("job_commitment") and pay["job_commitment"] != e.get("job_commitment"):
                    return False
                used_payments.add(pay_id)
        # A job-bound (self-pay) transfer counts only as its own job's payment.
        for txid, t in transfers.items():
            if t.get("job_commitment") and txid not in used_payments:
                return False
        coinbases = [t for t in txs if t.get("coinbase")]
        if len(coinbases) != 1 or txs[0] is not coinbases[0]:
            return False
        reward = block_reward_atoms(height, _work_list_units(work), window)
        if int(coinbases[0].get("value_atoms", -1)) != reward:
            return False
        if coinbases[0].get("outputs") != split_reward(reward, work, height):
            return False
        settled: set[str] = set()
        for t in txs:
            d = t.get("dispute")
            if d is None:
                continue
            already = (_disputed if disputed is None else disputed) | settled
            if height <= anchor and _cites_pruned(d, chain):
                if dispute_id(d) in already:
                    return False
                settled.add(dispute_id(d))
                continue
            err, slashed = _check_dispute(d, height, chain, vwindow, already)
            if err or d != {**normalize_dispute(d), "slashed": slashed}:
                return False
            settled.add(dispute_id(d))
        shown: set[str] = set()
        for t in txs:
            r = t.get("reveal")
            if r is None:
                continue
            known = set(_revealed if revealed is None else revealed) | shown
            if height <= anchor and _cites_pruned(r, chain):
                if r["job_id"] in known:
                    return False
                shown.add(r["job_id"])
                continue
            if _check_reveal_tx(r, height, chain, known) or r != normalize_reveal(r):
                return False
            shown.add(r["job_id"])
        slashes = [t["noreveal"] for t in txs if "noreveal" in t]
        due = _noreveal_for(height, chain, revealed)
        if slashes != ([due] if due is not None else []):
            return False
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, IndexError):
        return False
    if seen_jobs is not None:
        seen_jobs.update(jobs)
    if disputed is not None:
        disputed.update(settled)
    if revealed is not None:
        revealed.update(shown)
    return True


def _is_gz(p: Path) -> bool:
    return p.suffix == ".gz"


def _read_log(p: Path) -> tuple[BlockList, int, bool]:
    """(blocks, lines, torn): the blocks of a log up to the first line that
    isn't one, how many lines it holds in all, and whether it ends in a torn
    write (a .gz log is a run of gzip members; one that does not decompress to
    its end, and everything from it on, is left out). Only the blocks' places
    in the log are kept, not the blocks."""
    gz = _is_gz(p)
    file = LogFile.open(p, gz) if CAN_SPILL else None
    blocks, lines, good = _block_list(), 0, True
    for part in scan_log(p, gz):
        if part is None:
            return blocks, lines, True
        offset, length, data = part
        texts = [t for t in data.split(b"\n") if t.strip()]
        lines += len(texts)
        for text in texts:
            if not good:
                break
            try:
                block = json.loads(text)
            except ValueError:
                block = None  # torn write at the tail
            if not isinstance(block, dict):
                good = False
            elif file is not None and len(texts) == 1:
                blocks.add_stored(block, Ref(file, offset, length))
            else:
                blocks.append(block)
    return blocks, lines, False


def _log_bytes(block: dict[str, Any], gz: bool) -> bytes:
    line = (json.dumps(block, separators=(",", ":")) + "\n").encode("utf-8")
    return zlib.compress(line, 6, wbits=31) if gz else line


def _replay(blocks: Any, anchor: int) -> BlockList:
    """Genesis plus the leading blocks that pass every rule."""
    blocks = blocks if isinstance(blocks, BlockList) else _block_list(blocks)
    loaded = _block_list([_genesis])
    seen: set[str] = set()
    window = WorkWindow(BURN_FLOOR_WINDOW_BLOCKS)  # blocks before the one being checked
    vwindow = ValidatorWindow()
    vwindow.push_block(_genesis)
    disputed: set[str] = set()
    revealed: set[str] = set()
    for i in range(len(blocks)):
        block = blocks[i]
        if not _link_ok(loaded[-1], block, seen, window, vwindow, loaded, disputed, revealed, anchor):
            break
        loaded.take(blocks, i, block)
        window.push_block(block)
        vwindow.push_block(block)
    return loaded


def _replay_anchored(blocks: Any) -> BlockList:
    """`_replay`, trusting pruned blocks only when the chain really reaches
    the checkpoint that covers them. If it stops short of it, nothing vouches
    for the pruned blocks it did accept: replay again and stop at the first."""
    anchor = checkpoint_anchor(_block_list([_genesis]) + blocks)
    loaded = _replay(blocks, anchor)
    if anchor and loaded[-1]["height"] < anchor:
        loaded = _replay(blocks, 0)
    return loaded


def load_chain(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Replay the block log. Stops at the first unreadable or unlinked block."""
    p = Path(path)
    loaded = _block_list([_genesis])
    dropped = 0
    if p.exists():
        blocks, lines, torn = _read_log(p)
        loaded = _replay_anchored(blocks)
        del blocks
        dropped = lines - (len(loaded) - 1)
        if torn and not dropped:
            dropped = 1  # the half-written block: rewrite the log so the next append is clean
    with _chain_lock:
        # Apply block by block; a block whose transfers fail (bad signature,
        # nonce, balance) ends the valid chain there.
        _blocks[:] = [_genesis]
        _rebuild_state_locked()
        for n in range(1, len(loaded)):
            block = loaded[n]
            try:
                _apply_block_locked(block)
            except ValueError:
                dropped += len(loaded) - n
                loaded = loaded[:n]
                _blocks[:] = loaded
                _rebuild_state_locked()
                break
            _blocks.take(loaded, n, block)
        pruned = [i for i in range(1, len(_blocks)) if _blocks.digest_at(i).pruned]
        if pruned and checkpoint_anchor(_blocks) < pruned[-1]:
            # Cut short of the checkpoint that covered its pruned blocks.
            dropped += len(_blocks) - pruned[0]
            loaded = _blocks[:pruned[0]]
            _blocks[:] = loaded
            _rebuild_state_locked()
        _pending_work.clear()
        backup = None
        if dropped:
            # Never destroy data: keep the original log, then cut the bad tail
            # so new blocks append cleanly.
            backup = p.with_name(f"{p.stem}.rejected-{int(time.time())}{p.suffix}")
            shutil.copy2(p, backup)
            _rewrite_log_locked(p)
        _lookup_locked("")  # index now, not in the first request that looks up a hash
    if dropped:
        print(f"[chain] dropped {dropped} invalid line(s) from {p}; original kept at {backup}")
    return {"height": loaded.height_at(-1), "dropped": dropped}


_log_file: LogFile | None = None  # CHAIN_DATA, open for reading


def _log_file_of(p: Path) -> LogFile | None:
    """`p` open for reading, reused until another file takes its place."""
    global _log_file
    if not CAN_SPILL:
        return None
    st = os.stat(p)
    if _log_file is None or _log_file.key != (st.st_dev, st.st_ino) or _log_file.gz != _is_gz(p):
        _log_file = LogFile.open(p, _is_gz(p))
    return _log_file


def _append_block_log(block: dict[str, Any]) -> Ref | None:
    """Write a block to the log for good. Where it is, so it can leave memory later."""
    if not CHAIN_DATA:
        return None
    p = Path(CHAIN_DATA)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = _log_bytes(block, _is_gz(p))
    with p.open("ab") as f:
        f.seek(0, os.SEEK_END)
        offset = f.tell()
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    file = _log_file_of(p)
    return Ref(file, offset, len(data)) if file else None


def _rewrite_log_locked(p: Path | None = None) -> None:
    """Atomically replace the log with the current chain (after sync / repair)."""
    target = p or (Path(CHAIN_DATA) if CHAIN_DATA else None)
    if target is None:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    gz = _is_gz(target)
    places: list[tuple[int, int]] = []
    with tmp.open("wb") as f:
        offset = 0
        for i in range(1, len(_blocks)):
            ref = _blocks.ref_at(i)
            # A block that is only on disk is copied as it stands.
            data = ref.raw() if ref is not None and ref.file.gz == gz else _log_bytes(_blocks[i], gz)
            f.write(data)
            places.append((offset, len(data)))
            offset += len(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    file = _log_file_of(target)
    if file is not None:
        for i, (offset, length) in enumerate(places, start=1):
            _blocks.put_on_disk(i, Ref(file, offset, length))


def prune_limit_locked() -> int:
    """The highest block whose signatures may be dropped: far enough behind
    the newest checkpoint this chain holds that no later block can cite it
    (a dispute reaches back DISPUTE_WINDOW_BLOCKS; reveals and held pay less)."""
    return checkpoint_anchor(_blocks) - max(DISPUTE_WINDOW_BLOCKS, PAY_HOLD_BLOCKS, SPOT_REVEAL_BLOCKS + 2)


def prune_proofs() -> dict[str, Any]:
    """Drop the signatures of jobs at or below `prune_limit_locked`, keeping
    their hash, and rewrite the log. Block hashes and all balances are
    unchanged. One way: this node can no longer show those signatures, so the
    network needs nodes that keep them (PRUNE_PROOFS unset)."""
    with _chain_lock:
        limit = prune_limit_locked()
        jobs = 0
        for h in range(1, min(limit + 1, len(_blocks))):
            if not _blocks.digest_at(h).prunable:
                continue
            b = _blocks[h]
            work = b["pouw"]["work"]
            for i, e in enumerate(work):
                if "seed_height" in e and not is_pruned(e):
                    work[i] = prune_entry(e)
                    jobs += 1
            _blocks[h] = b  # it differs from its copy on disk until the log is rewritten
        if jobs:
            _rewrite_log_locked()
    return {"pruned_jobs": jobs, "upto": max(0, limit)}


def _ensure_zmq() -> None:
    global _zmq_ctx, _zmq_sock
    if _zmq_sock is not None:
        return
    try:
        _zmq_ctx = zmq.Context.instance()
        _zmq_sock = _zmq_ctx.socket(zmq.PUB)
        _zmq_sock.bind(ZMQ_BIND)
        print(f"[chain] ZMQ hashblock publishing on {ZMQ_BIND}")
    except zmq.ZMQError as exc:
        print(f"[chain] ZMQ bind failed ({exc}); continuing without pub")
        _zmq_sock = None


class SubmitWorkRequest(BaseModel):
    commitment: PouwCommitment
    attestation: Attestation  # carries the miner's own payout_address + work_units
    # Signed coin payment to the miner for this job: `atoms` to the miner,
    # `fee_atoms` burned (>= burn_floor_per_unit(height) * work_units).
    # Required once the next work height reaches FEE_REQUIRED_FROM_HEIGHT.
    payment: TransferTx | None = None


def tx_root(txs: list[dict[str, Any]]) -> str:
    """Commitment to the block's full transaction list (coinbase + transfers)."""
    return hashlib.sha256(
        json.dumps(txs, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _block_hash(height: int, prev: str, work_root: str, txs_root: str, t: int, salt: str = "",
                sealer: str = "") -> str:
    """`salt`: random bytes the sealer adds from SPOT_CHECK_FROM_HEIGHT on.
    Spot checks are selected by this hash, and without the salt whoever
    submits last could try transactions until its own job isn't picked.
    `sealer`: the digest of the block's sealer fields from SEALERS_FROM_HEIGHT
    (chain/sealers.py); the sealer signs the hash, so it covers them."""
    return hashlib.sha256(
        f"{height}:{prev}:{t}:{work_root}:{txs_root}{':' + salt if salt else ''}"
        f"{':' + sealer if sealer else ''}".encode()).hexdigest()


# UPnP: main() sets _POUW_UPNP_AUTO so only a real node run touches the router
# (tests that start the app never do). UPNP=0 turns it off.
upnp: PortMapper | None = None


def _upnp_status() -> dict[str, Any]:
    if upnp is not None:
        return upnp.snapshot()
    off = os.getenv("UPNP", "1") == "0"
    return {"state": "disabled", "detail": "UPNP=0" if off else "not started by this process"}


def _on_upnp_mapped(ext_port: int) -> None:
    """Port just opened: say hello again so peers re-check us and update."""
    for p in list(peers.peers.values()):
        if not p.inbound:
            try:
                _hello_peer(p.url)
            except Exception:  # noqa: BLE001 - best effort
                pass


@app.on_event("shutdown")
def _shutdown_upnp() -> None:
    if upnp is not None:
        upnp.stop()


@app.on_event("startup")
def startup() -> None:
    global upnp
    require_pq()  # a node that can't check the ML-DSA half of a signature must not start
    if os.getenv("_POUW_UPNP_AUTO") == "1" and os.getenv("UPNP", "1") != "0" and upnp is None:
        upnp = PortMapper(
            int(os.getenv("PORT", "8332")), os.getenv("HOST", "0.0.0.0"), on_mapped=_on_upnp_mapped
        ).start()
    if CHAIN_DATA:
        info = load_chain(CHAIN_DATA)
        print(f"[chain] loaded {CHAIN_DATA} at height {info['height']}")
        if PRUNE_PROOFS:
            done = prune_proofs()
            if done["pruned_jobs"]:
                print(f"[chain] pruned the signatures of {done['pruned_jobs']} job(s) up to height {done['upto']}")
    _ensure_zmq()
    if AUTO_SEAL:
        _sealer_identity()  # load now, so the log shows the key and addresses at start
    global _sealer_started
    if not _sealer_started:
        _sealer_started = True
        threading.Thread(target=_sealer_loop, daemon=True, name="sealer").start()
        if UPSTREAM_URL:
            print(f"[chain] following {UPSTREAM_URL}: sealing nothing, adopting its blocks")
            threading.Thread(target=_follow_loop, daemon=True, name="follower").start()
        if os.getenv("_POUW_UPNP_AUTO") == "1" or SEED_PEERS:  # a real node run, not a test import
            threading.Thread(target=_peer_loop, daemon=True, name="peers").start()


@app.get("/health")
def health() -> dict[str, Any]:
    with _chain_lock:
        tip = _blocks[-1]
        work_height, chain_work = _work_window.work_height, _work_window.total_work
    return {
        "status": "ok",
        "network": NETWORK,
        "coin": "haruhi",
        "greenfield": True,
        "peer_id": PEER_ID,
        "magic": NETWORK_MAGIC.hex(),
        "protocol_version": PROTOCOL_VERSION,
        "user_agent": USER_AGENT,
        "height": tip["height"],
        "bestblockhash": tip["hash"],
        # Fork choice compares total work, not height (docs/BLOCKS-WITHOUT-JOBS.md).
        "work_height": work_height,
        "chain_work": chain_work,
        "peer_count": len(peers.peers),
        # Can other nodes connect to this one? None until a peer has checked.
        "reachable": peers.self_reachable,
        "upnp": _upnp_status()["state"],
        # Followers seal nothing; they adopt and forward to this upstream.
        "sealing": AUTO_SEAL and (_blocks[-1]["height"] + 1 < SEALERS_FROM_HEIGHT or bool(_sealer_identity())),
        "follows": UPSTREAM_URL or None,
    }


# ------------------------------------------------------------ consensus settings

# Settings every node must share to accept the same chain (docs/FULL-NODE.md).
# Schedules are given exactly as written in the environment. CHECKPOINTS is
# published so a new node can copy it, but a follower may pin more or fewer
# blocks, so it isn't compared.
_CONSENSUS_INTS = (
    "POUW_ACTIVATION_HEIGHT", "SIGNED_WORK_FROM_HEIGHT", "BLOCK_INTERVAL_S", "MAX_WORK_PER_BLOCK",
    "FEE_REQUIRED_FROM_HEIGHT", "BURN_FLOOR_WORK_TARGET", "BURN_FLOOR_WINDOW_BLOCKS",
    "BURN_FLOOR_ADAPTIVE_FROM_HEIGHT", "REWARD_BY_WORK_FROM_HEIGHT", "MIN_TX_FEE_ATOMS", "HTLC_MIN_BLOCKS", "HTLC_MAX_BLOCKS",
    # Nodes with different limits would split on a deep fork, and the published finality is this + 1.
    "MAX_REORG_BLOCKS",
)
_COMMITTEE_SETTINGS = {
    # environment name -> chain.committee attribute
    "VALIDATOR_WINDOW_BLOCKS": "VALIDATOR_WINDOW_BLOCKS", "COMMITTEE_SEED_MAX_AGE": "SEED_MAX_AGE",
    "VALIDATOR_CAP_PERCENT": "CAP_PERCENT", "MAX_WORK_WEIGHT": "MAX_WORK_WEIGHT",
    "VALIDATOR_BOND_FROM_HEIGHT": "VALIDATOR_BOND_FROM_HEIGHT", "VALIDATOR_BOND_ATOMS": "VALIDATOR_BOND_ATOMS",
    "UNBOND_DELAY_BLOCKS": "UNBOND_DELAY_BLOCKS", "DISPUTE_WINDOW_BLOCKS": "DISPUTE_WINDOW_BLOCKS",
    "SLASH_PERCENT": "SLASH_PERCENT", "VALIDATOR_REWARD_PERCENT": "VALIDATOR_REWARD_PERCENT",
    "SPOT_CHECK_FROM_HEIGHT": "SPOT_CHECK_FROM_HEIGHT", "SPOT_CHECK_PERCENT": "SPOT_CHECK_PERCENT",
    "SPOT_REVEAL_BLOCKS": "SPOT_REVEAL_BLOCKS", "SPOT_CHECK_POSITIONS": "SPOT_CHECK_POSITIONS",
    "PAY_HOLD_BLOCKS": "PAY_HOLD_BLOCKS", "SPOT_MODEL_PANEL_MIN": "SPOT_MODEL_PANEL_MIN",
    "MINER_BOND_ATOMS": "MINER_BOND_ATOMS", "FOUNDER_CAP_FROM_HEIGHT": "FOUNDER_CAP_FROM_HEIGHT",
    "FOUNDER_CAP_PERCENT": "FOUNDER_CAP_PERCENT",
}
# Sealer rules (chain/sealers.py), read from that module.
_SEALER_SETTINGS = ("SEALERS_FROM_HEIGHT", "SEAL_BACKOFF_S", "ANCHOR_DELAY_BLOCKS", "RANK_REORG_BLOCKS",
                    "SEAL_ROTATE_AFTER_BLOCKS", "SEALER_BAN_BLOCKS")
_CONSENSUS_RAW = ("BOOTSTRAP_VALIDATORS", "FOUNDER_ADDRESSES")
CONSENSUS_NOT_COMPARED = ("CHECKPOINTS",)


def consensus_settings() -> dict[str, str]:
    """This node's consensus settings, as environment values."""
    import chain.committee as committee_mod
    import proto.trace as trace_mod

    out: dict[str, str] = {"NETWORK": NETWORK, "POUW_MAGIC": NETWORK_MAGIC.hex()}
    g = globals()
    for name in _CONSENSUS_INTS:
        out[name] = str(g[name])
    for env, attr in _COMMITTEE_SETTINGS.items():
        out[env] = str(getattr(committee_mod, attr))
    import chain.sealers as sealers_mod

    for name in _SEALER_SETTINGS:
        out[name] = str(getattr(sealers_mod, name))
    out["LOGIT_TOLERANCE"] = repr(trace_mod.LOGIT_TOLERANCE)
    out["LOGIT_MEAN_TOLERANCE"] = repr(trace_mod.LOGIT_MEAN_TOLERANCE)
    for name in _CONSENSUS_RAW:
        out[name] = os.getenv(name, "").strip()
    out["CHECKPOINTS"] = ",".join(f"{h}:{x}" for h, x in sorted(CHECKPOINTS.items()))
    return out


def consensus_differences(mine: dict[str, str], theirs: dict[str, str]) -> list[str]:
    """Names whose values differ, CHECKPOINTS left out."""
    return sorted(k for k in set(mine) | set(theirs)
                  if k not in CONSENSUS_NOT_COMPARED and mine.get(k) != theirs.get(k))


@app.get("/consensus")
def consensus() -> dict[str, Any]:
    """The settings a node needs to accept this chain (scripts/consensus_env.py)."""
    settings = consensus_settings()
    compared = {k: v for k, v in settings.items() if k not in CONSENSUS_NOT_COMPARED}
    digest = hashlib.sha256(json.dumps(compared, sort_keys=True).encode()).hexdigest()
    return {"settings": settings, "not_compared": list(CONSENSUS_NOT_COMPARED), "sha256": digest,
            "finality": finality_info()}


def finality_info() -> dict[str, Any]:
    """The published finality rule (docs/WALLET.md "Finality")."""
    with _chain_lock:
        anchor = checkpoint_anchor(_blocks)
    return {"blocks": FINALITY_BLOCKS, "max_reorg_blocks": MAX_REORG_BLOCKS,
            "block_interval_s": BLOCK_INTERVAL_S, "checkpoint_height": anchor}


def _final_locked(height: int) -> bool:
    """Whether the block at `height` can no longer be replaced on this node."""
    return _blocks[-1]["height"] - height + 1 >= FINALITY_BLOCKS or height <= checkpoint_anchor(_blocks)


@app.get("/rest/block/{block_hash}.json")
def get_block_rest(block_hash: str) -> dict[str, Any]:
    with _chain_lock:
        i = _blocks.find_hash(block_hash)
        if i is not None:
            return _blocks[i]
    raise HTTPException(404, "block not found")


_rpc_basic = HTTPBasic(auto_error=False)


def _check_rpc_auth(creds: HTTPBasicCredentials | None) -> None:
    """HTTP Basic auth for /rpc. Fails closed when no password is configured."""
    if not RPC_PASSWORD:
        raise HTTPException(503, "RPC disabled: set RPC_PASSWORD on the node")
    ok = creds is not None and (
        secrets.compare_digest(creds.username.encode(), RPC_USER.encode())
        & secrets.compare_digest(creds.password.encode(), RPC_PASSWORD.encode())
    )
    if not ok:
        raise HTTPException(401, "bad RPC credentials", headers={"WWW-Authenticate": "Basic"})


@app.post("/rpc")
def rpc(
    payload: dict[str, Any],
    creds: HTTPBasicCredentials | None = Depends(_rpc_basic),
) -> dict[str, Any]:
    """Minimal JSON-RPC surface: getblock, getblockcount, getbestblockhash."""
    _check_rpc_auth(creds)
    method = payload.get("method")
    params = payload.get("params") or []
    req_id = payload.get("id", 1)
    try:
        if method == "getblockcount":
            with _chain_lock:
                result: Any = _blocks[-1]["height"]
        elif method == "getbestblockhash":
            with _chain_lock:
                result = _blocks[-1]["hash"]
        elif method == "getblock":
            block_hash = params[0]
            verbosity = params[1] if len(params) > 1 else 1
            with _chain_lock:
                i = _blocks.find_hash(block_hash)
                block = _blocks[i] if i is not None else None
            if block is None:
                raise ValueError("Block not found")
            result = block if verbosity else block["hash"]
        elif method == "getblockchaininfo":
            with _chain_lock:
                tip = _blocks[-1]
            result = {
                "chain": NETWORK,
                "blocks": tip["height"],
                "bestblockhash": tip["hash"],
                "pouw_activation_height": POUW_ACTIVATION_HEIGHT,
            }
        else:
            raise ValueError(f"Method not found: {method}")
        return {"result": result, "error": None, "id": req_id}
    except Exception as exc:  # noqa: BLE001
        return {
            "result": None,
            "error": {"code": -1, "message": str(exc)},
            "id": req_id,
        }


def _next_seal_at_locked() -> int:
    return int(_blocks[-1]["time"]) + BLOCK_INTERVAL_S


@app.post("/work/submit")
def submit_work(body: SubmitWorkRequest) -> dict[str, Any]:
    """Queue attested work for the next block. Does NOT mint a block.

    One block is sealed per BLOCK_INTERVAL_S at most, holding every job queued
    since the last one. Its reward is split across the miners' own payout
    addresses by work units. Sending more jobs earns a larger share of that
    block, never more blocks.
    """
    c, a = body.commitment, body.attestation
    if c.payout_address != a.payout_address or c.work_units != a.work_units:
        raise HTTPException(400, "commitment and attestation disagree on payout or work")
    if a.work_units < 1:
        raise HTTPException(400, "work_units must be >= 1")
    if not job_kind_accepted(a.job_kind):
        raise HTTPException(400, f"this network only accepts {sorted(ACCEPTED_JOB_KINDS)} jobs")
    pay_to = a.payout_address
    if not pay_to:
        raise HTTPException(400, "missing payout_address")
    if not is_valid_address(pay_to):
        # Rewards credit the string as given: anything but a valid address (a miner id,
        # a typo, stray whitespace) would be an account no key can spend from.
        raise HTTPException(400, "payout_address must be a valid haruhi address")
    with _chain_lock:
        tip = _blocks[-1]
        height = tip["height"] + 1
        template = BlockTemplate(
            height=height,
            prev_hash=tip["hash"],
            commitment=c,
            coinbase_atoms=reward_atoms(height),
            timestamp=time.time(),
        )
        # Not recorded as seen: that set is for jobs in blocks. The pool check
        # below refuses the same job twice while it waits.
        check = validator.validate(template, a, record=False)
        if not check.valid:
            raise HTTPException(400, {"errors": check.errors})
        if any(e["job_id"] == c.job_id for e in _pending_work):
            raise HTTPException(400, {"errors": ["job_id replay"]})
        if len(_pending_work) >= MAX_WORK_PER_BLOCK * 10:
            raise HTTPException(503, "work pool full; retry after the next block")
        entry = {
            "job_id": a.job_id,
            "miner_id": a.miner_id,
            "output_hash": a.output_hash,
            "quorum_passed": a.quorum_passed,
            "accept_ratio": round(a.accept_ratio, 6),
            "payout_address": pay_to,
            "work_units": int(a.work_units),
            "job_kind": a.job_kind,
        }
        entry["work_root"] = _entry_root(entry)
        if entry["work_root"] != c.work_root:
            raise HTTPException(400, "work_root does not match attestation")
        if height >= SIGNED_WORK_FROM_HEIGHT:
            if a.job_commitment != c.job_commitment:
                raise HTTPException(400, "commitment and attestation disagree on the job")
            entry.update({
                "job_commitment": a.job_commitment,
                "job_inner": a.job_inner,
                "trace_root": a.trace_root,
                "trace_len": int(a.trace_len),
                "payout_pubkey": a.payout_pubkey,
                "payout_sig": a.payout_sig,
                "model_id": a.model_id,
                "tokens_generated": int(a.tokens_generated),
                "miner_pubkey": a.miner_pubkey,
                "miner_sig": a.miner_sig,
                "seed_height": int(a.seed_height),
                "votes": compact_votes(a.votes),
            })
            bad = _check_signed_entry(entry, height)
            if bad:
                raise HTTPException(400, {"errors": [f"work proof: {bad}"]})
        pay = body.payment
        if pay is None and fees_required():
            raise HTTPException(402, "payment required: signed transfer to the miner that burns a fee")
        if pay is not None:
            if pay.to_address != pay_to:
                raise HTTPException(400, "payment must go to the miner's payout_address")
            if pay.job_commitment and pay.job_commitment != c.job_commitment:
                raise HTTPException(400, "payment is bound to a different job")
            floor = min_burn_atoms(entry["work_units"], height)
            if pay.fee_atoms < floor:
                raise HTTPException(402, f"payment burns {pay.fee_atoms} atoms; minimum is {floor}")
            if any(e.get("payment_txid") == pay.txid for e in _pending_work):
                raise HTTPException(400, "payment already used")
            held = _held.pop(pay.txid, None)  # its job arrived: release the reservation
            try:
                _admit_tx_locked(pay)
            except ValueError as exc:
                if held is not None:
                    _held[pay.txid] = held
                raise HTTPException(402, f"payment rejected: {exc}") from exc
            entry["payment_txid"] = pay.txid
            if pay.job_commitment:
                entry["job_commitment"] = pay.job_commitment
        _pending_work.append(entry)
        pending = len(_pending_work)
        seal_at = _next_seal_at_locked()
    return {
        "accepted": True,
        "queued": True,
        "next_height": height,
        "pending_jobs": pending,
        "seals_in_s": max(0, seal_at - int(time.time())),
    }


@app.post("/work/relay")
def relay_work(body: SubmitWorkRequest) -> dict[str, Any]:
    """Queue work from any gateway. Unlike /work/submit, which
    stays private, this is public: it takes only work that proves itself. Signed
    work must be active (the miner's signature and the drawn validators' votes
    are checked), and the job must carry the payer's signed payment, so nobody
    can mint by sending made-up work. Followers send their gateway's work here."""
    with _chain_lock:
        height = _blocks[-1]["height"] + 1
    if height < SIGNED_WORK_FROM_HEIGHT:
        raise HTTPException(403, "this node accepts relayed work only once signed work is active")
    if body.payment is None:
        raise HTTPException(402, "relayed work must carry its signed payment")
    return submit_work(body)


class HoldRequest(BaseModel):
    payment: TransferTx
    # The gateway's node key. Only a release signed by it frees the hold
    # early, so /work/hold and /work/release can be reached by any gateway
    # without letting a payer free their own payment mid-job.
    gateway_pubkey: str = ""


@app.post("/work/hold")
def hold_payment(req: HoldRequest) -> dict[str, Any]:
    """Reserve a job-bound (self-pay) payment while its job runs.

    It passes every mempool check (signature, fee, nonce, balance) but is kept
    out of the mempool: it is applied only when /work/submit brings its job.
    Until then the payer can't spend that nonce or those coins any other way,
    so a miner never works for a payment that was spent from under it. An
    unclaimed hold lapses after PAYMENT_HOLD_S. One hold per payer.
    """
    body = req.payment
    if not body.job_commitment:
        raise HTTPException(400, "only a job-bound payment can be held")
    if not is_public_key_hex(req.gateway_pubkey):
        raise HTTPException(400, "a hold needs the placing gateway's key")
    with _chain_lock:
        _purge_holds_locked()
        if body.txid in _held:
            if _held[body.txid][2] != req.gateway_pubkey:
                raise HTTPException(409, "this payment is already held by someone else")
            return {"held": True, "txid": body.txid, "expires_at": int(_held[body.txid][1])}
        if len(_held) >= MAX_HELD_PAYMENTS:
            raise HTTPException(503, "too many held payments; retry shortly")
        if any(e.get("payment_txid") == body.txid for e in _pending_work):
            raise HTTPException(400, "payment already used")
        try:
            _admit_tx_locked(body)  # every check a real spend gets
        except ValueError as exc:
            raise HTTPException(409 if "held" in str(exc) or "nonce" in str(exc) else 402, str(exc)) from exc
        _mempool.pop(body.txid, None)
        expires = time.time() + PAYMENT_HOLD_S
        _held[body.txid] = (body, expires, req.gateway_pubkey)
    return {"held": True, "txid": body.txid, "expires_at": int(expires)}


class ReleaseHoldRequest(BaseModel):
    txid: str
    signature: str = ""  # the holding gateway's signature over release_message(txid)


@app.post("/work/release")
def release_payment(body: ReleaseHoldRequest) -> dict[str, Any]:
    """Drop a held payment whose job failed, so the payer's coins are free at
    once instead of after PAYMENT_HOLD_S. Needs the signature of the gateway
    that placed the hold."""
    with _chain_lock:
        held = _held.get(body.txid)
        if held is None:
            return {"released": False, "txid": body.txid}
        if not verify_sig(held[2], release_message(body.txid), body.signature):
            raise HTTPException(403, "only the gateway that placed the hold may release it")
        del _held[body.txid]
    return {"released": True, "txid": body.txid}


@app.get("/work/committee")
def work_committee(job_commitment: str, payout_address: str = "",
                   seed_height: int | None = None) -> dict[str, Any]:
    """The validators the chain draws for a job (chain/committee.py). Gateways
    ask before collecting votes; wallets ask to check an answer's votes."""
    with _chain_lock:
        tip = _blocks[-1]["height"]
        seed = tip if seed_height is None else int(seed_height)
        c = committee_for(job_commitment, payout_address, seed, tip + 1)
        return {
            "signed_work": tip + 1 >= SIGNED_WORK_FROM_HEIGHT,
            "signed_work_from_height": SIGNED_WORK_FROM_HEIGHT,
            "next_height": tip + 1,
            "seed_max_age": SEED_MAX_AGE,
            "committee": c.as_dict() if c else None,
        }


@app.get("/work/pool")
def work_pool() -> dict[str, Any]:
    """Who has recent work on chain, and how much, at the tip. Committees are
    drawn from it; wallets use it to pick a miner themselves. `validators`:
    who may judge now (work, and a deposit once required); `founder`: which
    of them are the founder's (FOUNDER_ADDRESSES and bootstrap validators);
    `outside_validators`: how many are not (gateways gate self-pay on it)."""
    with _chain_lock:
        tip = _blocks[-1]
        h = tip["height"]
        pool = _vwindow.pool_at(h) or {}
        founders = founder_addresses(h)
        return {
            "height": h,
            "hash": tip["hash"],
            "seed": draw_seed(tip),  # what draws are seeded by (the hash before sealers sign)
            "weights": _vwindow.weights_at(h) or {},
            "bonded": _vwindow.bonded_at(h) or {},
            "bond_required": h >= VALIDATOR_BOND_FROM_HEIGHT,
            "min_bond_atoms": VALIDATOR_BOND_ATOMS,
            "validators": pool,
            "founder": sorted(a for a in pool if a in founders),
            "outside_validators": sum(1 for a in pool if a not in founders),
            "founder_cap": {"from_height": FOUNDER_CAP_FROM_HEIGHT, "percent": FOUNDER_CAP_PERCENT,
                            "active": h >= FOUNDER_CAP_FROM_HEIGHT},
        }


JUDGING_WINDOW_MAX = 30 * 1440  # ~30 days of blocks


@app.get("/work/judging")
def work_judging(blocks: int = 1440) -> dict[str, Any]:
    """Who did the judging: signed votes in the last `blocks` blocks (at most
    ~30 days), split into the founder's addresses (FOUNDER_ADDRESSES and
    bootstrap validators) and everyone else. Published so anyone can check
    the founder's share (docs/validators.md "Launch honesty")."""
    n = max(1, min(int(blocks), JUDGING_WINDOW_MAX))
    with _chain_lock:
        tip = _blocks[-1]
        window = _blocks[-n:]
        founders = founder_addresses(tip["height"])
    founder_votes = outside_votes = 0
    outside: set[str] = set()
    for i in range(len(window)):
        for vid, count in window.digest_at(i).votes:
            if vid in founders:
                founder_votes += count
            else:
                outside_votes += count
                outside.add(vid)
    total = founder_votes + outside_votes
    return {
        "height": tip["height"],
        "from_height": window.height_at(0) if window else tip["height"],
        "blocks": len(window),
        "votes": total,
        "founder_votes": founder_votes,
        "outside_votes": outside_votes,
        "outside_validators": len(outside),
        "founder_share": (founder_votes / total) if total else None,
        "founder_cap": {"from_height": FOUNDER_CAP_FROM_HEIGHT, "percent": FOUNDER_CAP_PERCENT},
    }


@app.post("/bond/send")
def bond_send(body: BondTx) -> dict[str, Any]:
    """Queue a signed bond or unbond transaction (wallet/bond.py)."""
    with _chain_lock:
        if body.txid in _mempool:
            return {"accepted": True, "duplicate": True, "txid": body.txid}
        try:
            _admit_tx_locked(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return {"accepted": True, "txid": body.txid, "status": "mempool"}


@app.get("/bond/{address}")
def bond_status(address: str) -> dict[str, Any]:
    with _chain_lock:
        height = _blocks[-1]["height"]
        bonded = _bonds.get(address, 0)
        return {
            "address": address,
            "bonded_atoms": bonded,
            "unbonding": [u for u in _unbonding if u["address"] == address],
            "min_bond_atoms": VALIDATOR_BOND_ATOMS,
            "bond_required": height >= VALIDATOR_BOND_FROM_HEIGHT,
            "can_validate": bonded >= VALIDATOR_BOND_ATOMS or height < VALIDATOR_BOND_FROM_HEIGHT,
            "unbond_delay_blocks": UNBOND_DELAY_BLOCKS,
        }


@app.get("/work/job/{job_id}")
def work_job(job_id: str) -> dict[str, Any]:
    """Where a job was recorded, and its entry (receipt, votes, trace commitment)."""
    with _chain_lock:
        height = _job_heights.get(job_id)
        if height is None:
            raise HTTPException(404, "no such job on the chain (yet)")
        entry = next(e for e in _blocks[height]["pouw"]["work"] if e["job_id"] == job_id)
        tip = _blocks[-1]["height"]
        spot: dict[str, Any] = {"known": tip >= height + 1, "selected": False}
        if spot["known"]:
            nxt = draw_seed(_blocks[height + 1])
            spot["selected"] = height >= SPOT_CHECK_FROM_HEIGHT and spot_selected(entry, nxt)
            if spot["selected"]:
                # `revealed`: in a block. `pending`: accepted, waiting for the
                # next block (kept in memory only: a miner keeps posting until
                # `revealed`).
                spot.update(positions=spot_positions(entry, nxt), deadline=height + 1 + SPOT_REVEAL_BLOCKS,
                            revealed=job_id in _revealed, pending=job_id in _reveal_pool)
        return {"height": height, "tip": tip, "entry": entry, "spot": spot, "reveal": _revealed.get(job_id)}


@app.post("/work/reveal")
def submit_reveal(r: dict[str, Any]) -> dict[str, Any]:
    """A miner's spot-check reveal for a job the chain selected. It proves
    itself (the miner's signature, the committed trace), so anyone may relay it."""
    with _chain_lock:
        height = _blocks[-1]["height"] + 1
        err = _check_reveal_tx(r, height)
        if err:
            raise HTTPException(400, err)
        r = normalize_reveal(r)
        if r["job_id"] not in _reveal_pool and len(_reveal_pool) >= 5000:
            raise HTTPException(503, "reveal pool full; retry after the next block")
        _reveal_pool[r["job_id"]] = r
    return {"accepted": True, "next_height": height}


@app.get("/work/audit_committee")
def audit_committee(job_height: int, job_id: str, beneficiary: str, kind: str = "audit") -> dict[str, Any]:
    """The panel for a dispute of that job paying `beneficiary`, as it would
    be drawn for the next block, with what its members must sign. `kind`:
    `audit` (re-judge the answer) or `spot` (check the logit trace; also
    returns the position the chain drew)."""
    if kind not in ("audit", "spot"):
        raise HTTPException(400, "kind must be audit or spot")
    with _chain_lock:
        tip = _blocks[-1]["height"]
        entry = next((e for e in (_blocks[job_height]["pouw"] or {}).get("work", [])
                      if e["job_id"] == job_id), None) if 1 <= job_height <= tip else None
        positions: list[int] = []
        if kind == "spot" and entry is not None and entry.get("trace_len") and job_height + 1 <= tip:
            positions = spot_positions(entry, draw_seed(_blocks[job_height + 1]))
        probe = {"kind": kind, "job_height": job_height, "job_id": job_id, "beneficiary": beneficiary,
                 "pool_height": tip, "votes": []}
        err, _ = _check_dispute(probe, tip + 1)
        # With no votes, the only acceptable failure is "not enough votes against".
        if not err.endswith("needed"):
            raise HTTPException(400, err)
        weights, needed = None, 0
        if kind == "spot":
            panel, weights, needed = spot_panel(_vwindow, tip, draw_seed(_blocks[job_height + 1]), entry, beneficiary)
        else:
            exclude = {v["validator_id"] for v in entry.get("votes") or []} | {entry["payout_address"], beneficiary}
            panel = draw_committee(_vwindow.pool_at(tip), tip, draw_seed(_blocks[job_height + 1]),
                                   entry["job_commitment"], exclude=exclude, audit=True)
        return {
            "kind": kind,
            # Spot checks: a panel of the validators that mined this model, each
            # counting for its work on it (chain/committee.py spot_panel).
            "model_panel": weights is not None,
            "weights": weights,
            "needed_weight": needed,
            "pool_height": tip,
            "job_commitment": entry["job_commitment"],
            "output_hash": entry["output_hash"],
            "accepted_by": [v["validator_id"] for v in entry.get("votes") or [] if v["accept"]],
            "panel": panel.as_dict(),
            "positions": positions,
            "trace_root": entry.get("trace_root") or "",
            "trace_len": int(entry.get("trace_len") or 0),
            "miner_id": entry["miner_id"],
            "payout_address": entry["payout_address"],
        }


@app.post("/work/dispute")
def submit_dispute(d: dict[str, Any]) -> dict[str, Any]:
    """Queue a dispute for the next block. It proves itself (signatures the
    chain checks), so anyone may send it."""
    with _chain_lock:
        height = _blocks[-1]["height"] + 1
        err, slashed = _check_dispute(d, height)
        if err:
            raise HTTPException(400, err)
        d = normalize_dispute(d)
        if len(_dispute_pool) >= 1000:
            raise HTTPException(503, "dispute pool full; retry after the next block")
        _dispute_pool[dispute_id(d)] = d
    return {"accepted": True, "would_slash": slashed, "next_height": height}


@app.get("/work/pending")
def pending_work() -> dict[str, Any]:
    with _chain_lock:
        return {
            "jobs": len(_pending_work),
            "work_units": sum(e["work_units"] for e in _pending_work),
            "next_height": _blocks[-1]["height"] + 1,
            "seals_in_s": max(0, _next_seal_at_locked() - int(time.time())),
            "block_interval_s": BLOCK_INTERVAL_S,
            "fee_required_from_height": FEE_REQUIRED_FROM_HEIGHT,  # a work height
            "next_work_height": next_work_height(),
            "fees_required": fees_required(),
            "seals_empty_blocks": SEAL_EMPTY_BLOCKS,
            "min_burn_atoms_per_unit": burn_floor_per_unit(_blocks[-1]["height"] + 1),
            "min_tx_fee_atoms": MIN_TX_FEE_ATOMS,  # every transfer burns at least this
            "burn_floor_work_target": BURN_FLOOR_WORK_TARGET,  # bootstrap work per block
            "burn_floor_median_work": median_work(),
            "burn_floor_window_blocks": BURN_FLOOR_WINDOW_BLOCKS,
            "burn_floor_window_filled": len(_work_window),
            "burn_floor_adaptive_from_height": BURN_FLOOR_ADAPTIVE_FROM_HEIGHT,
        }


def _snapshot_locked() -> tuple:
    return (
        dict(_balances),
        dict(_nonces),
        list(_tx_index),
        dict(_mempool),
        {k: dict(v) for k, v in _htlcs.items()},
        dict(_htlc_pool),
        _work_window.copy(),
        dict(_bonds),
        [dict(u) for u in _unbonding],
        set(_disputed),
        dict(_dispute_pool),
        dict(_revealed),
        dict(_reveal_pool),
        [dict(e) for e in _held_pay],
    )


def _restore_locked(snap: tuple) -> None:
    global _work_window
    (balances, nonces, tx_index, mempool, htlcs, htlc_pool, window, bonds, unbonding, disputed, dpool,
     shown, rpool, held_pay) = snap
    _held_pay[:] = held_pay
    _revealed.clear()
    _revealed.update(shown)
    _reveal_pool.clear()
    _reveal_pool.update(rpool)
    _work_window = window
    _bonds.clear()
    _bonds.update(bonds)
    _unbonding[:] = unbonding
    _disputed.clear()
    _disputed.update(disputed)
    _dispute_pool.clear()
    _dispute_pool.update(dpool)
    _balances.clear()
    _balances.update(balances)
    _nonces.clear()
    _nonces.update(nonces)
    _tx_index[:] = tx_index
    _mempool.clear()
    _mempool.update(mempool)
    _htlcs.clear()
    _htlcs.update(htlcs)
    _htlc_pool.clear()
    _htlc_pool.update(htlc_pool)


_TX_KINDS = ("transfer", "htlc_lock", "htlc_claim", "htlc_refund", "htlc_release", "bond")
_ALL_TX_KINDS = _TX_KINDS + ("dispute", "reveal", "noreveal")


def _entry_txid(entry: dict[str, Any]) -> str:
    for k in _TX_KINDS:
        if k in entry:
            return entry[k]["txid"]
    return ""


# Sealer identity (chain/sealers.py): a wallet key that holds no coins, and
# the pool addresses that authorised it (`python -m wallet authorize-sealer`).
SEALER_WALLET = os.getenv("SEALER_WALLET", "")
SEALER_LABEL = os.getenv("SEALER_LABEL", "sealer")
SEALER_AUTH = os.getenv("SEALER_AUTH", "")  # "auth_pubkey:auth_sig,..." one per address
# The sealer key this node used before (a wallet file holding SEALER_LABEL),
# while it moves its addresses to SEALER_WALLET's key: the old key gives the
# reveal that is due, so the new key registers at once instead of after
# SEAL_ROTATE_AFTER_BLOCKS. Drop it once every address has moved.
SEALER_PREVIOUS_WALLET = os.getenv("SEALER_PREVIOUS_WALLET", "")
SEAL_CHAIN_LENGTH = int(os.getenv("SEAL_CHAIN_LENGTH", "100000"))  # reveals per registration
_sealer_id: tuple[Any, dict[str, tuple[str, str]]] | None = None
_sealer_loaded = False
_sealer_previous: list[Any] = []  # older sealer keys, to give the reveal a move needs
_SEAL_CHAIN_STEP = 1024  # hash-chain values kept: one in this many
# The highest height this node signed for each address, and which chain that
# was on (the hash of its block 1), so it never signs two blocks at one height,
# even after a reorg or a restart: that would be slashed (a double seal).
# Kept next to the sealer wallet. A guard from another chain (before a reset) is ignored.
_seal_guard: dict[str, Any] = {"chain": "", "heights": {}}
_seal_chain_cache: dict[tuple[str, str, int, int], list[str]] = {}


def set_sealer_identity(keypair: Any, auths: dict[str, tuple[str, str]] | None = None,
                        previous: list[Any] | None = None) -> None:
    """Seal with `keypair` for its own address and for each address in `auths`
    (address -> (auth_pubkey, auth_sig)). `previous`: sealer keys used before,
    whose live registrations `keypair` takes over. Tests and operators' scripts."""
    global _sealer_id, _sealer_loaded
    _sealer_previous[:] = [k for k in (previous or []) if k.public_key_hex != keypair.public_key_hex]
    from proto.signing import validator_address

    table = {validator_address(keypair.public_key_hex): ("", "")}
    table.update(auths or {})
    _sealer_id, _sealer_loaded = (keypair, table), True
    _seal_chain_cache.clear()
    _seal_guard.update(chain="", heights={})
    if SEALER_WALLET:
        try:
            saved = json.loads(Path(_guard_path()).read_text())
            _seal_guard.update(chain=str(saved.get("chain", "")), heights=dict(saved.get("heights") or {}))
        except (OSError, ValueError, AttributeError):
            pass


def _guard_path() -> str:
    return SEALER_WALLET + ".signed.json"


def _signed_before_locked(address: str, height: int) -> bool:
    """Whether this node already signed a block at `height` (or above) for `address` on this chain."""
    chain_id = _blocks[1]["hash"] if len(_blocks) > 1 else ""
    if _seal_guard["chain"] != chain_id:
        return False  # a guard from another chain (a reset), or from before this chain had a block 1
    return int(_seal_guard["heights"].get(address, 0)) >= height


def _note_signed_locked(address: str, height: int, block_hash: str) -> None:
    chain_id = _blocks[1]["hash"] if len(_blocks) > 1 else block_hash  # block 1 is this one
    if _seal_guard["chain"] != chain_id:
        _seal_guard.update(chain=chain_id, heights={})
    _seal_guard["heights"][address] = max(height, int(_seal_guard["heights"].get(address, 0)))
    if SEALER_WALLET:
        tmp = _guard_path() + ".tmp"
        Path(tmp).write_text(json.dumps(_seal_guard))
        os.replace(tmp, _guard_path())


def _sealer_identity() -> tuple[Any, dict[str, tuple[str, str]]] | None:
    global _sealer_loaded
    if _sealer_loaded or not SEALER_WALLET:
        return _sealer_id
    _sealer_loaded = True
    from haruhi_wallet.store import WalletStore
    from proto.signing import sealer_auth_ok, validator_address

    store = WalletStore(SEALER_WALLET)
    if SEALER_LABEL not in {a.label for a in store.accounts}:
        print(f"[chain] created sealer key {store.create(SEALER_LABEL).address} in {SEALER_WALLET}")
    kp = store.keypair(SEALER_LABEL)
    auths: dict[str, tuple[str, str]] = {}
    for item in (x.strip() for x in SEALER_AUTH.split(",") if x.strip()):
        pub, _, sig = item.partition(":")
        addr = validator_address(pub) if pub else ""
        if addr and sealer_auth_ok(kp.public_key_hex, addr, pub, sig):
            auths[addr] = (pub, sig)
        else:
            print(f"[chain] SEALER_AUTH entry for {addr or '?'} doesn't authorise this sealer key; ignored")
    previous = []
    if SEALER_PREVIOUS_WALLET:
        try:
            previous = [WalletStore(SEALER_PREVIOUS_WALLET).keypair(SEALER_LABEL)]
            print(f"[chain] previous sealer key {previous[0].public_key_hex[:16]}…: registrations it holds move to this one")
        except Exception as exc:  # a missing or unreadable file: seal on, moves wait out the day
            print(f"[chain] SEALER_PREVIOUS_WALLET unusable ({exc}); moving an address waits for an old registration")
    set_sealer_identity(kp, auths, previous)
    print(f"[chain] sealer key (for `python -m wallet authorize-sealer --sealer-key`): {kp.public_key_hex}")
    print(f"[chain] sealing for {sorted(_sealer_id[1])}")
    return _sealer_id


def _seal_chain_value(key: Any, address: str, epoch: int, n: int, k: int) -> str:
    """SHA256^k(secret) for this key's hash chain at (`address`, `epoch`),
    0 <= k <= n, from checkpoints kept every _SEAL_CHAIN_STEP values."""
    marks = _seal_chain_cache.get((key.public_key_hex, address, epoch, n))
    if marks is None:
        x = chain_secret(key.private_key, address, epoch)
        marks = [x]
        for _ in range(n // _SEAL_CHAIN_STEP):
            x = hash_steps(x, _SEAL_CHAIN_STEP)
            marks.append(x)
        _seal_chain_cache[(key.public_key_hex, address, epoch, n)] = marks
    i = k // _SEAL_CHAIN_STEP
    return hash_steps(marks[i], k - i * _SEAL_CHAIN_STEP)


def _sealer_plan_locked(height: int, prev: dict[str, Any], t: int) -> dict[str, Any] | None:
    """The sealer fields for block `height` sealed at `t` by this node, or
    None if it holds no ranked address or its best rank's slot hasn't come."""
    ident = _sealer_identity()
    if not ident:
        return None
    key, auths = ident
    pool = ranking_pool(_vwindow, height)
    prev_seed = draw_seed(prev)
    ranked = sorted((r, a) for a in auths if (r := rank_of(pool, prev_seed, height, a)) is not None)
    for rank, address in ranked:  # best rank first: its slot opens first
        if t < int(prev["time"]) + BLOCK_INTERVAL_S + rank * SEAL_BACKOFF_S:
            return None
        if _signed_before_locked(address, height):
            continue  # signed this height already (then a reorg): never sign it twice
        sealer = _sealer_fields_locked(key, auths, address, rank, height, prev_seed)
        if sealer is not None:
            return {"sealer": sealer, "key": key}
    return None


_sealer_blocked_logged: set[str] = set()


def _sealer_fields_locked(key: Any, auths: dict[str, tuple[str, str]], address: str, rank: int,
                          height: int, prev_seed: str) -> dict[str, Any] | None:
    """This node's sealer fields for `address` at `height`, or None if it can't
    seal for it yet (another key's chain is live there and not old enough to replace)."""
    st = _vwindow.sealers.get(address)
    ours = (st is not None and st.pubkey == key.public_key_hex and st.used < st.n
            and _seal_chain_value(key, address, st.epoch, st.n, st.n - st.used) == st.target)
    reg, reveal = None, ""
    if not ours:
        old = next((k for k in _sealer_previous if st is not None and st.pubkey == k.public_key_hex
                    and st.used < st.n and _seal_chain_value(k, address, st.epoch, st.n, st.n - st.used) == st.target),
                   None)
        if old is not None and st.due(height):
            # Moving from a key this node held: its reveal lets the new key register now.
            reveal = _seal_chain_value(old, address, st.epoch, st.n, st.n - st.used - 1)
        elif st is not None and st.due(height) and height < st.reg_height + SEAL_ROTATE_AFTER_BLOCKS:
            if address not in _sealer_blocked_logged:  # once: otherwise a stalled sealer is silent
                _sealer_blocked_logged.add(address)
                print(f"[chain] can't seal for {address} yet: another sealer key's registration is live "
                      f"(from block {st.reg_height}). Use that key here, or wait until block "
                      f"{st.reg_height + SEAL_ROTATE_AFTER_BLOCKS} to register this one")
            return None
        epoch = st.epoch + 1 if st is not None else 0
        auth_pub, auth_sig = auths[address]
        n = max(1, min(SEAL_CHAIN_LENGTH, 10**6))
        reg = {"pubkey": key.public_key_hex, "auth_pubkey": auth_pub, "auth_sig": auth_sig,
               "anchor": _seal_chain_value(key, address, epoch, n, n), "n": n, "epoch": epoch}
    elif st.due(height):
        reveal = _seal_chain_value(key, address, st.epoch, st.n, st.n - st.used - 1)
    return {"address": address, "rank": rank, "reveal": reveal,
            "seed": next_seed(prev_seed, reveal), "reg": reg}





def seal_block(now: float | None = None) -> dict[str, Any] | None:
    """Seal one block, if the interval has passed. Else None.

    The block holds every queued job that can go in, and the reward is split
    over them. With no job, it still seals when SEAL_EMPTY_BLOCKS is on: it
    mints nothing, confirms whatever transactions are waiting, and moves the
    deadlines that count blocks (docs/BLOCKS-WITHOUT-JOBS.md). With it off,
    no job means no block.
    """
    t = int(now if now is not None else time.time())
    with _chain_lock:
        if not _pending_work and not SEAL_EMPTY_BLOCKS:
            return None
        tip = _blocks[-1]
        if t < _next_seal_at_locked():
            return None
        height = tip["height"] + 1
        plan = None
        if height >= SEALERS_FROM_HEIGHT:
            plan = _sealer_plan_locked(height, tip, t)
            if plan is None:
                return None  # not a sealer, or not this rank's slot yet
        # Snapshot so a block with no payable work leaves state untouched.
        # Every job must pass the same proof check other nodes will run on this
        # block (a seed that grew too old, work queued before activation, a
        # committee that changed with a sync). Drop failures, and their
        # payments with them, before anything is applied.
        stale = [e for e in _pending_work
                 if not job_kind_accepted(e.get("job_kind"))
                 or (height >= SIGNED_WORK_FROM_HEIGHT and _check_signed_entry(e, height))]
        for e in stale:
            _pending_work.remove(e)
            if e.get("payment_txid"):
                _mempool.pop(e["payment_txid"], None)
        if not _pending_work and not SEAL_EMPTY_BLOCKS:
            return None
        snap = _snapshot_locked()
        index_mark = len(_tx_index)
        _release_unbonded_locked(height)
        _release_pay_locked(height)
        entries = _drain_mempool_locked(height, max_txs=MAX_WORK_PER_BLOCK + 100)
        included = {_entry_txid(e) for e in entries}
        paid_ids = {e["transfer"]["txid"] for e in entries if "transfer" in e}
        work: list[dict[str, Any]] = []
        keep: list[dict[str, Any]] = []
        for e in _pending_work:
            pay_id = e.get("payment_txid")
            if pay_id and pay_id in paid_ids:
                # Its payment was just applied, so it goes in this block even
                # over the cap: deferring it would charge the payer for work
                # that is then dropped (and a job-bound payment needs its job).
                work.append(e)
            elif len(work) >= MAX_WORK_PER_BLOCK:
                keep.append(e)
            elif pay_id and pay_id in _mempool:
                keep.append(e)  # payment not drained this round; try next block
            elif not pay_id and not fees_required():
                work.append(e)
            # else: payment failed or unpaid after bootstrap -> dropped, earns nothing
        if not work and not SEAL_EMPTY_BLOCKS:
            # Undo what was applied; transactions that failed stay discarded.
            failed = (set(snap[3]) | set(snap[5])) - included - set(_mempool) - set(_htlc_pool)
            _restore_locked(snap)
            for txid in failed:
                _mempool.pop(txid, None)
                _htlc_pool.pop(txid, None)
            _pending_work[:] = keep
            return None
        reward = block_reward_atoms(height, _work_list_units(work), _work_window)
        outputs = split_reward(reward, work, height)
        txs: list[dict[str, Any]] = [
            {
                "txid": hashlib.sha256(f"coinbase:{height}".encode()).hexdigest(),
                "coinbase": True,
                "value_atoms": reward,
                "outputs": outputs,
            }
        ]
        txs.extend(entries)
        wroot = block_work_root(work)
        salt = secrets.token_hex(16) if height >= SPOT_CHECK_FROM_HEIGHT else ""
        sealer = plan["sealer"] if plan else None
        bhash = _block_hash(height, tip["hash"], wroot, tx_root(txs), t, salt,
                            sealer_digest(sealer) if sealer else "")
        # Attach height onto the history entries this block added.
        for row in _tx_index[index_mark:]:
            row["height"] = height
            row["block_hash"] = bhash
        block = {
            "hash": bhash,
            "height": height,
            "time": t,
            "tx": txs,
            "size": 256 + 64 * len(entries) + 96 * len(work),
            "difficulty": 1.0,
            "pouw": {"work_root": wroot, "work": work},
            "cbTx": {"vin": [{"coinbase": wroot[:32]}]},
        }
        if salt:
            block["salt"] = salt
        if sealer:
            block["sealer"] = sealer
            _note_signed_locked(sealer["address"], height, bhash)  # durable before the signature exists
            block["sealer_sig"] = sign_with(plan["key"], seal_message(bhash))[1]
        ref = _append_block_log(block)  # durable before it counts
        _blocks.append(block, ref)
        _credit_coinbase_locked(outputs, height)
        validator.seen_job_ids.update(e["job_id"] for e in work)
        _job_heights.update((e["job_id"], height) for e in work)
        _work_window.push_block(block)  # the next floor is measured with this block in
        _vwindow.push_block(block)
        _lookup_locked("")  # index it while it is in memory
        _pending_work[:] = keep

    if _zmq_sock is not None:
        _zmq_sock.send_multipart([b"hashblock", bytes.fromhex(bhash)])
    return block


# Set once the first round of peer polls is over (each peer answered or
# failed). A sealer with SEED_PEERS waits for it, so a node that starts behind
# catches up before it seals: otherwise it could seal a height its peers have
# already filled, and for an address that has just moved here from another
# node, that is a double seal (docs/pouw.md "Who seals"). A round where every
# peer is down still counts, so a lone node seals on.
_peers_checked = threading.Event()


def _may_seal() -> bool:
    return AUTO_SEAL and not (SEED_PEERS and not _peers_checked.is_set())


def _sealer_loop() -> None:
    while True:
        time.sleep(1.0)
        if not _may_seal():
            continue
        try:
            block = seal_block()
            if block:
                _announce_block(block)
            if block and block["pouw"]["work"]:
                print(f"[chain] sealed block {block['height']}: {len(block['pouw']['work'])} job(s)")
            elif block and len(block["tx"]) > 1:  # a heartbeat with nothing in it stays quiet
                print(f"[chain] sealed block {block['height']}: no jobs, {len(block['tx']) - 1} transaction(s)")
        except Exception as exc:  # noqa: BLE001
            print(f"[chain] seal failed: {exc}")


MAX_BLOCKS_PER_REQUEST = 10_000  # the most one request may ask for; more is a DoS lever
# Blocks this node asks a peer for at a time. A block with jobs is ~80 KB of
# JSON, and a page is held in memory whole. Smaller pages would run a fast
# first sync into a gateway's public limit of 120 chain requests a minute.
SYNC_PAGE_BLOCKS = 100
SYNC_TURN_S = 30.0  # how long one peer's sync waits for another's page (_extend_from)


MAX_SUMMARIES_PER_REQUEST = 200  # explorer pages; summaries are small but each walks its block


def _stream_blocks(head: dict[str, Any], blocks: BlockList) -> StreamingResponse:
    """`head` plus {"blocks": [...]} as JSON, a block at a time: a long list never sits in memory."""
    def parts() -> Any:
        yield json.dumps(head, separators=(",", ":")).encode()[:-1] + (b"," if head else b"") + b'"blocks":['
        for i in range(len(blocks)):
            yield (b"," if i else b"") + blocks.json_at(i)
        yield b"]}"

    return StreamingResponse(parts(), media_type="application/json")


@app.get("/blocks")
def blocks_route(limit: int = 20, before: int | None = None, summary: bool = False) -> Any:
    if summary:
        return list_blocks(limit, before, summary=True)
    return _stream_blocks({}, _pick_blocks(limit, before, MAX_BLOCKS_PER_REQUEST)[0])


def _pick_blocks(limit: int, before: int | None, cap: int) -> tuple[BlockList, int]:
    """(up to `limit` blocks below `before`, newest first; the tip's height)."""
    limit = max(1, min(int(limit), cap))
    with _chain_lock:
        end = len(_blocks) if before is None else max(0, min(int(before), len(_blocks)))
        return _blocks[max(0, end - limit):end].turned_round(), _blocks.height_at(-1)


def list_blocks(limit: int = 20, before: int | None = None, summary: bool = False) -> dict[str, Any]:
    """Newest first. `before` pages back (blocks below that height); `summary` drops the bodies.

    A full block carries every post-quantum signature (~130 KB with two jobs), so the explorer
    lists summaries and fetches one block at a time.
    """
    cap = MAX_SUMMARIES_PER_REQUEST if summary else MAX_BLOCKS_PER_REQUEST
    # Capped: an unbounded limit made one public request serialize the whole chain.
    picked, tip = _pick_blocks(limit, before, cap)
    if not summary:
        return {"blocks": list(picked)}
    return {"height": tip, "blocks": [_block_summary(b) for b in picked]}


@app.get("/blocks/after")
def blocks_after_route(height: int, hash: str, limit: int = MAX_BLOCKS_PER_REQUEST) -> Any:
    got = _blocks_after(height, hash, limit)
    if not got["found"]:
        return got
    return _stream_blocks({k: v for k, v in got.items() if k != "blocks"}, got["blocks"])


def blocks_after(height: int, hash: str, limit: int = MAX_BLOCKS_PER_REQUEST) -> dict[str, Any]:
    got = _blocks_after(height, hash, limit)
    return {**got, "blocks": list(got["blocks"])} if got["found"] else got


def _blocks_after(height: int, hash: str, limit: int = MAX_BLOCKS_PER_REQUEST) -> dict[str, Any]:
    """The blocks after the caller's tip, oldest first: how a node keeps up
    without fetching the whole chain (docs/FULL-NODE.md "Limits today").

    `height` and `hash` name the caller's tip. `found` is false when this node
    doesn't hold that block at that height: the caller is on another fork, or
    ahead, and needs a full sync instead."""
    limit = max(1, min(int(limit), MAX_BLOCKS_PER_REQUEST))
    with _chain_lock:
        tip = _blocks[-1]
        if not 0 <= int(height) < len(_blocks) or _blocks.hash_at(int(height)) != hash:
            return {"found": False, "tip_height": tip["height"], "tip_hash": tip["hash"]}
        return {"found": True, "tip_height": tip["height"], "tip_hash": tip["hash"],
                "blocks": _blocks[int(height) + 1:int(height) + 1 + limit]}


def _entry_kind(entry: dict[str, Any]) -> str:
    if entry.get("coinbase"):
        return "coinbase"
    return next((k for k in _ALL_TX_KINDS if k in entry), "unknown")


def _block_entry_txid(entry: dict[str, Any], height: int) -> str:
    """The id an entry is known by: the same one the address history (_tx_index) uses."""
    kind = _entry_kind(entry)
    if kind == "coinbase":
        return entry.get("txid", "")
    if kind in _TX_KINDS:
        return entry[kind].get("txid", "")
    if kind == "noreveal":
        return hashlib.sha256(f"noreveal:{height}".encode()).hexdigest()
    if kind == "reveal":
        return hashlib.sha256(f"reveal:{entry['reveal'].get('job_id', '')}".encode()).hexdigest()
    if kind == "dispute":
        try:
            return dispute_id(entry["dispute"])
        except (KeyError, TypeError, ValueError):
            return ""
    return ""


def _block_summary(b: dict[str, Any]) -> dict[str, Any]:
    txs = b.get("tx") or []
    work = (b.get("pouw") or {}).get("work") or []
    kinds: dict[str, int] = {}
    for e in txs:
        k = _entry_kind(e)
        if k != "coinbase":
            kinds[k] = kinds.get(k, 0) + 1
    coinbase = next((e for e in txs if e.get("coinbase")), None)
    return {
        "hash": b["hash"],
        "height": b["height"],
        "time": b.get("time", 0),
        "size": b.get("size", 0),
        "tx_count": len(txs),
        "tx_kinds": kinds,
        "work_count": len(work),
        "work_units": sum(int(e.get("work_units") or 0) for e in work),
        "tokens_generated": sum(int(e.get("tokens_generated") or 0) for e in work),
        "models": sorted({e.get("model_id", "") for e in work} - {""}),
        "reward_atoms": int(coinbase.get("value_atoms", 0)) if coinbase else 0,
        "sealer_rank": (b.get("sealer") or {}).get("rank") if isinstance(b.get("sealer"), dict) else None,
        "sealer_address": (b.get("sealer") or {}).get("address") if isinstance(b.get("sealer"), dict) else None,
    }


# hash/txid -> height, built from the blocks as they arrive. Entries are checked against the
# chain on every read, and a changed history (reorg, reload) rebuilds the whole index.
_lookup_index: dict[str, int] = {}
_lookup_mark: tuple[int, str] = (0, "")  # (blocks indexed, hash of the last one)


def _lookup_locked(key: str) -> int | None:
    global _lookup_mark
    n, last = _lookup_mark
    if n > len(_blocks) or (n and _blocks.hash_at(n - 1) != last):
        _lookup_index.clear()
        n = 0
    for b in _blocks[n:]:
        h = b["height"]
        _lookup_index[b["hash"]] = h
        for e in b.get("tx") or []:
            txid = _block_entry_txid(e, h)
            if txid:
                _lookup_index[txid] = h
    _lookup_mark = (len(_blocks), _blocks.hash_at(-1))
    return _lookup_index.get(key)


def _block_at_locked(height: int) -> dict[str, Any] | None:
    if 0 <= height < len(_blocks) and _blocks.height_at(height) == height:
        return _blocks[height]
    i = next((i for i in range(len(_blocks)) if _blocks.height_at(i) == height), None)
    return _blocks[i] if i is not None else None


def _is_hex64(s: str) -> bool:
    return len(s) == 64 and all(c in "0123456789abcdef" for c in s)


@app.get("/block/{ref}")
def get_block(ref: str) -> dict[str, Any]:
    """One block by height or by hash, with the tip height so a reader knows its depth."""
    ref = ref.strip().lower()
    with _chain_lock:
        if ref.isascii() and ref.isdigit() and len(ref) <= 12:
            b = _block_at_locked(int(ref))
        elif _is_hex64(ref):
            h = _lookup_locked(ref)
            b = _block_at_locked(h) if h is not None else None
            if b is not None and b["hash"] != ref:
                b = None
        else:
            raise HTTPException(400, "give a height or a 64-character block hash")
        if b is None:
            raise HTTPException(404, "block not found")
        txids = [_block_entry_txid(e, b["height"]) for e in b.get("tx") or []]
        tip = _blocks[-1]["height"]
        return {"tip_height": tip, "confirmations": tip - b["height"] + 1, "final": _final_locked(b["height"]),
                "block": b, "txids": txids}


# Coins issued by the schedule up to a work height, kept incrementally: (work height, atoms).
_emitted_mark: tuple[int, int] = (0, 0)


def _emitted_atoms_locked(height: int) -> int:
    """The schedule's rewards for work heights 1..height (blocks without jobs have none)."""
    global _emitted_mark
    h, total = _emitted_mark
    if height < h:
        h, total = 0, 0  # after a reorg below the mark: recount (rare)
    for x in range(h + 1, height + 1):
        total += reward_atoms(x)
    _emitted_mark = (height, total)
    return total


# Coins the coinbases actually minted up to a height: (height, hash there, atoms).
_minted_mark: tuple[int, str, int] = (0, "", 0)


def _minted_atoms_locked(height: int) -> int:
    """Sum of coinbase values in blocks 1..height of the live chain. Below the
    schedule from REWARD_BY_WORK_FROM_HEIGHT (a light block mints less)."""
    global _minted_mark
    h, mark_hash, total = _minted_mark  # _blocks[i] is the block at height i
    if h > height or (h and _blocks.hash_at(h) != mark_hash):
        h, total = 0, 0  # reorg below the mark: recount
    for x in range(h + 1, height + 1):
        total += _blocks.digest_at(x).minted
    _minted_mark = (height, _blocks.hash_at(height), total)
    return total


@app.get("/supply")
def supply() -> dict[str, Any]:
    """Coin supply for explorers and exchanges, in atoms (1 HRH = 10^8).

    `exists` is every coin on chain now: spendable balances plus coins in open
    swap locks, validator deposits (active and on their way out) and mining
    pay held until its checks end. `scheduled` is the most the emission
    schedule allows up to the tip's work height (the schedule counts only
    blocks with jobs; a block without one mints nothing); `minted` is what the coinbases actually
    issued (less from REWARD_BY_WORK_FROM_HEIGHT, when a block carries less
    than the median work); `unminted` = scheduled - minted, never issued;
    `removed` = minted - exists, the coins burned (fees, burns on jobs,
    slashes, unclaimed rewards). There is no premine and no founder allocation."""
    with _chain_lock:
        tip = _blocks[-1]["height"]
        spendable = sum(int(v) for v in _balances.values())
        locked = {
            "swap_locks": sum(int(l["atoms"]) for l in _htlcs.values() if l.get("state") == "open"),
            "validator_deposits": sum(int(v) for v in _bonds.values()),
            "deposits_unbonding": sum(int(u["atoms"]) for u in _unbonding),
            "held_mining_pay": sum(int(e["atoms"]) for e in _held_pay),
        }
        exists = spendable + sum(locked.values())
        worked = _work_window.work_height
        scheduled = _emitted_atoms_locked(worked)
        minted = _minted_atoms_locked(tip)
    return {
        "height": tip,
        "work_height": worked,
        "exists_atoms": exists,
        "spendable_atoms": spendable,
        "locked_atoms": locked,
        "scheduled_atoms": scheduled,
        "minted_atoms": minted,
        "unminted_atoms": scheduled - minted,
        "removed_atoms": minted - exists,
        "exists_coins": exists / 100_000_000,
        "next_block_reward_atoms": reward_atoms(worked + 1),  # at most; scaled by work, 0 without jobs
    }


class SyncRequest(BaseModel):
    peer_url: str


class HelloRequest(BaseModel):
    peer_url: str = ""
    magic: str
    protocol_version: int
    user_agent: str = USER_AGENT
    peer_id: str
    p2p_port: int = 17170
    height: int = 0
    best_hash: str = ""
    time: int = 0


@app.get("/peers")
def list_peers() -> dict[str, Any]:
    return {
        "self_id": PEER_ID,
        "self": {**peers.self_status(), "upnp": _upnp_status()},
        "peers": peers.list_peers(),
    }


@app.get("/wallet/balance/{address}")
def wallet_balance(address: str) -> dict[str, Any]:
    if looks_like_address(address) and not is_valid_address(address):
        raise HTTPException(400, "invalid pouw address")
    with _chain_lock:
        atoms = int(_balances.get(address, 0))
        nonce = int(_nonces.get(address, 0))
        held = sum(e["atoms"] for e in _held_pay if e["address"] == address)
    return {
        "address": address,
        "atoms": atoms,
        "coins": atoms / 100_000_000,
        # Earned by mining but not spendable until the jobs' checks are over.
        "held_atoms": held,
        "nonce": nonce,
        "valid_format": (not looks_like_address(address)) or is_valid_address(address),
    }


@app.get("/wallet/nonce/{address}")
def wallet_nonce(address: str) -> dict[str, Any]:
    if looks_like_address(address) and not is_valid_address(address):
        raise HTTPException(400, "invalid pouw address")
    with _chain_lock:
        confirmed = int(_nonces.get(address, 0))
        _purge_holds_locked()
        pending = _pending_from_locked(address)
        hold = _hold_of_locked(address)
        if hold is not None:
            pending.append(hold)  # its nonce and coins are spoken for
        return {
            "address": address,
            "nonce": confirmed,
            "next_nonce": confirmed + len(pending),  # use this for a new tx
            "pending_spend_atoms": sum(_spend_of(t) for t in pending),
        }


@app.get("/wallet/history/{address}")
def wallet_history(address: str, limit: int = 50) -> dict[str, Any]:
    limit = max(1, min(int(limit), 500))  # public route: no unbounded responses
    with _chain_lock:
        rows = [
            r
            for r in reversed(_tx_index)
            if r.get("from") == address or r.get("to") == address
        ][:limit]
    return {"address": address, "txs": rows}


@app.get("/tx/mempool")
def tx_mempool() -> dict[str, Any]:
    with _chain_lock:
        return {"txs": [t.model_dump() for t in _mempool.values()]}


# After /tx/mempool: routes match in order, so this one must not shadow it.
@app.get("/tx/{txid}")
def get_tx(txid: str) -> dict[str, Any]:
    """A transaction (or settled work event) by id: confirmed in a block, or waiting in the mempool."""
    txid = txid.strip().lower()
    if not _is_hex64(txid):
        raise HTTPException(400, "give a 64-character transaction id")
    with _chain_lock:
        h = _lookup_locked(txid)
        b = _block_at_locked(h) if h is not None else None
        if b is not None:
            for i, e in enumerate(b.get("tx") or []):
                if _block_entry_txid(e, b["height"]) == txid:
                    tip = _blocks[-1]["height"]
                    return {"txid": txid, "status": "confirmed", "kind": _entry_kind(e),
                            "height": b["height"], "block_hash": b["hash"], "time": b.get("time", 0),
                            "index": i, "tip_height": tip, "confirmations": tip - b["height"] + 1,
                            "final": _final_locked(b["height"]), "entry": e}
        for pool in (_mempool, _htlc_pool):
            tx = pool.get(txid)
            if tx is not None:
                body = tx.model_dump() if hasattr(tx, "model_dump") else dict(tx)
                # TransferTx -> transfer, HtlcLockTx -> htlc_lock: the names blocks use.
                name = type(tx).__name__.removesuffix("Tx")
                kind = "".join("_" + c.lower() if c.isupper() and j else c.lower() for j, c in enumerate(name))
                return {"txid": txid, "status": "pending", "kind": kind, "confirmations": 0, "final": False,
                        "tip_height": _blocks[-1]["height"], "entry": body}
    raise HTTPException(404, "transaction not found")


@app.post("/tx/send")
def tx_send(body: TransferTx) -> dict[str, Any]:
    """Broadcast a signed transfer into the mempool (included on next PoUW block)."""
    if body.job_commitment:
        raise HTTPException(400, "a job-bound payment only goes in with its job, via /work/submit")
    with _chain_lock:
        if body.txid in _mempool:
            return {"accepted": True, "duplicate": True, "txid": body.txid}
        try:
            _admit_tx_locked(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return {"accepted": True, "txid": body.txid, "status": "mempool"}


# ------------------------------------------------------------ hash time-locks


@app.post("/htlc/lock")
def htlc_lock(body: HtlcLockTx) -> dict[str, Any]:
    """Lock coins for a recipient behind sha256(secret) until expiry_height."""
    if HTLC_LOCKS_CLOSED:
        raise HTTPException(503, "this node takes no new hash-locks (winding down); "
                                 "claims and refunds of existing locks still work")
    with _chain_lock:
        if body.txid in _mempool:
            return {"accepted": True, "duplicate": True, "lock_id": body.txid}
        try:
            _admit_tx_locked(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return {"accepted": True, "lock_id": body.txid, "status": "mempool"}


def _admit_settle_locked(tx: HtlcClaimTx | HtlcRefundTx | HtlcReleaseTx) -> None:
    lock = _htlcs.get(tx.lock_id)
    if lock is None:
        raise ValueError("unknown lock (not yet in a block?)")
    if lock["state"] != "open":
        raise ValueError(f"lock already {lock['state']}")
    if any(getattr(p, "lock_id", None) == tx.lock_id and type(p) is type(tx) for p in _htlc_pool.values()):
        raise ValueError("a settlement for this lock is already queued")
    if not MIN_TX_FEE_ATOMS <= tx.fee_atoms < lock["atoms"]:
        raise ValueError(f"fee must be >= {MIN_TX_FEE_ATOMS} and below the locked amount")
    if isinstance(tx, HtlcClaimTx):
        check = verify_claim(tx, lock)
    elif isinstance(tx, HtlcReleaseTx):
        check = verify_release(tx, lock)
    else:
        if _blocks[-1]["height"] + 1 < lock["expiry_height"]:
            raise ValueError(f"refund not allowed before height {lock['expiry_height']}")
        check = verify_refund(tx, lock)
    if not check.ok:
        raise ValueError(check.error)
    _htlc_pool[tx.txid] = tx


@app.post("/htlc/claim")
def htlc_claim(body: HtlcClaimTx) -> dict[str, Any]:
    """Recipient reveals the secret. Only the recipient's signature is accepted,
    so nobody who sees the secret in the mempool can redirect the coins."""
    with _chain_lock:
        try:
            _admit_settle_locked(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return {"accepted": True, "txid": body.txid, "status": "pending"}


@app.post("/htlc/release")
def htlc_release(body: HtlcReleaseTx) -> dict[str, Any]:
    """Recipient gives up the claim; coins return to the sender in the next block.
    Only safe for the recipient if they have NOT locked BTC for this swap."""
    with _chain_lock:
        try:
            _admit_settle_locked(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return {"accepted": True, "txid": body.txid, "status": "pending"}


@app.post("/htlc/refund")
def htlc_refund(body: HtlcRefundTx) -> dict[str, Any]:
    """Sender takes the coins back, only from expiry_height on, if unclaimed."""
    with _chain_lock:
        try:
            _admit_settle_locked(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return {"accepted": True, "txid": body.txid, "status": "pending"}


@app.get("/htlc/{lock_id}")
def htlc_get(lock_id: str) -> dict[str, Any]:
    with _chain_lock:
        lock = _htlcs.get(lock_id)
        if lock is not None:
            return {**lock, "confirmed": True, "height": _blocks[-1]["height"]}
        pending = _mempool.get(lock_id)
        if isinstance(pending, HtlcLockTx):
            return {"lock_id": lock_id, "state": "pending", "confirmed": False,
                    "height": _blocks[-1]["height"]}
    raise HTTPException(404, "lock not found")


@app.get("/htlc")
def htlc_list(address: str) -> dict[str, Any]:
    with _chain_lock:
        rows = [dict(v) for v in _htlcs.values() if address in (v["from_address"], v["to_address"])]
        height = _blocks[-1]["height"]
    return {"address": address, "height": height, "locks": rows}


@app.get("/wallet/richlist")
def wallet_richlist(limit: int = 20) -> dict[str, Any]:
    with _chain_lock:
        ranked = sorted(_balances.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return {
        "balances": [
            {"address": addr, "atoms": atoms, "coins": atoms / 100_000_000}
            for addr, atoms in ranked
        ]
    }


@app.get("/p2p/hello")
def p2p_hello_get() -> dict[str, Any]:
    with _chain_lock:
        tip = _blocks[-1]
    return peers.hello_payload(tip["height"], tip["hash"])


# An open port answers in well under a second, even across continents; a
# closed one behind NAT usually drops packets and runs the full timeout.
DIALBACK_TIMEOUT_S = float(os.getenv("P2P_DIALBACK_TIMEOUT_S", "1.5"))
# Reuse results: open ports rarely close; closed ones may open soon (UPnP).
DIALBACK_CACHE_OPEN_S = 600.0
DIALBACK_CACHE_CLOSED_S = 60.0
_dialback_cache: dict[tuple[str, str], tuple[bool, float]] = {}
_dialback_lock = threading.Lock()


def _dialback(url: str, peer_id: str) -> bool:
    """Cached `_probe_peer`, so repeat hellos answer instantly."""
    key, now = (url, peer_id), time.time()
    with _dialback_lock:
        hit = _dialback_cache.get(key)
    if hit is not None:
        ok, at = hit
        if now - at < (DIALBACK_CACHE_OPEN_S if ok else DIALBACK_CACHE_CLOSED_S):
            return ok
    ok = _probe_peer(url, peer_id)
    with _dialback_lock:
        if len(_dialback_cache) > 4096:
            _dialback_cache.clear()
        _dialback_cache[key] = (ok, time.time())
    return ok


def _probe_peer(url: str, peer_id: str) -> bool:
    """True if `url` answers as the node `peer_id` (its port is open to us)."""
    import httpx

    try:
        r = httpx.get(f"{url}/p2p/hello", timeout=DIALBACK_TIMEOUT_S)
        msg = r.json() if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return False
    return msg.get("magic") == NETWORK_MAGIC.hex() and msg.get("peer_id") == peer_id


@app.post("/p2p/hello")
def p2p_hello_post(body: HelloRequest, request: Request) -> dict[str, Any]:
    """Accept a peer handshake; reject foreign network magic.

    Then dial back to the caller's IP at its advertised port. That tells both
    sides whether the caller can take inbound connections (port forwarded or
    public) or is outbound-only behind NAT. Outbound-only nodes still sync
    fine; they just can't be anyone's first contact."""
    try:
        info = peers.accept_hello(body.model_dump(), body.peer_url or body.peer_id, inbound=True)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    you: dict[str, Any] = {"reachable": None, "seen_as": ""}
    client_host = request.client.host if request.client else ""
    if client_host and client_host != "testclient":
        url = dialback_url(client_host, body.peer_url)
        ok = _dialback(url, info.peer_id)
        peers.mark_reachability(info.peer_id, ok, url)
        you = {"reachable": ok, "seen_as": url}
    with _chain_lock:
        tip = _blocks[-1]
    return {
        "accepted": True,
        "peer": {"peer_id": info.peer_id, "height": info.height},
        "you": you,
        "self": peers.hello_payload(tip["height"], tip["hash"]),
    }


def _require_admin(x_admin_key: Any) -> None:
    # Fails closed: with no key set, nobody gets in. /sync is public for
    # known peers, so an open default would let anyone point it anywhere.
    if not CHAIN_ADMIN_KEY:
        raise HTTPException(403, "CHAIN_ADMIN_KEY is not set: /connect and syncing from an unknown peer are off")
    if x_admin_key != CHAIN_ADMIN_KEY:
        raise HTTPException(401, "admin key required")


@app.post("/sync")
def sync_from_peer(body: SyncRequest, x_admin_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Adopt a peer's chain if it is longer and every block in it is valid
    (signatures, committees, payments, rewards, disputes). It must also
    match this node's checkpoints, share all but the last MAX_REORG_BLOCKS of
    this node's own chain, and contain no block dated in the future.

    No key is needed for a known peer (see /blocks/announce): every block is
    checked and fork choice decides. Any other URL needs the admin key, so a
    stranger can't make this node fetch from wherever they like."""
    url = body.peer_url.strip().rstrip("/")
    if url not in _known_peer_urls():
        _require_admin(x_admin_key)
    return _sync_from(url, upstream=bool(UPSTREAM_URL) and url == UPSTREAM_URL)


_SPEND_TYPES = {"transfer": TransferTx, "htlc_lock": HtlcLockTx, "bond": BondTx}
_SETTLE_TYPES = {"htlc_claim": HtlcClaimTx, "htlc_refund": HtlcRefundTx, "htlc_release": HtlcReleaseTx}


def _pools_locked() -> tuple:
    """What is waiting for a block, before a sync rebuilds state (which empties the pools)."""
    return dict(_mempool), dict(_htlc_pool), dict(_dispute_pool), dict(_reveal_pool), list(_pending_work)


def _requeue_locked(pools: tuple, replaced: list[dict[str, Any]]) -> dict[str, int]:
    """After a sync: queue again what the new chain does not hold and is still valid on it.

    That is everything that was waiting (`pools`, from `_pools_locked`) and the contents of the
    blocks the sync replaced (`replaced`), as a reorg does in Bitcoin: a transfer that was in an
    orphaned block goes back to the mempool instead of vanishing. Each one is checked again
    against the new state, so one the new chain already holds (its nonce is used) or can no
    longer pay for is dropped. Work goes back too, with its payment: a job-bound payment is only
    valid in its job's block, so it is kept only while its job is queued. Stale work (a
    committee or seed the new chain no longer accepts) is dropped by seal_block as usual.
    """
    mempool, htlc_pool, disputes, reveals, work = pools
    spends: dict[str, Any] = dict(mempool)
    settles: dict[str, Any] = dict(htlc_pool)
    disputes, reveals = dict(disputes), dict(reveals)
    orphaned: list[dict[str, Any]] = []
    for b in replaced:
        for t in b.get("tx") or []:
            for kind, cls in _SPEND_TYPES.items():
                if t.get(kind):
                    tx = cls.model_validate(t[kind])
                    spends.setdefault(tx.txid, tx)
            for kind, cls in _SETTLE_TYPES.items():
                if t.get(kind):
                    tx = cls.model_validate(t[kind])
                    settles.setdefault(tx.txid, tx)
            if t.get("dispute"):
                disputes.setdefault(dispute_id(t["dispute"]), t["dispute"])
            if t.get("reveal"):
                reveals.setdefault(t["reveal"]["job_id"], t["reveal"])
        orphaned.extend(e for e in (b.get("pouw") or {}).get("work") or [] if not is_pruned(e))
    queued: set[str] = set()
    jobs: list[dict[str, Any]] = []
    for e in orphaned + work:  # orphaned work is older, so it goes first
        if e["job_id"] not in validator.seen_job_ids and e["job_id"] not in queued:
            queued.add(e["job_id"])
            jobs.append(e)
    payments = {e["payment_txid"] for e in jobs if e.get("payment_txid")}
    back = {"spends": 0, "settles": 0, "disputes": 0, "reveals": 0}
    for txid, tx in sorted(spends.items(), key=lambda kv: (kv[1].from_address, kv[1].nonce)):
        if getattr(tx, "job_commitment", "") and txid not in payments:
            continue  # its job is gone: on its own it would make the block invalid
        try:
            _admit_tx_locked(tx)
            back["spends"] += 1
        except ValueError:
            pass
    for tx in settles.values():
        try:
            _admit_settle_locked(tx)
            back["settles"] += 1
        except ValueError:
            pass
    height = _blocks[-1]["height"] + 1
    for did, d in disputes.items():
        try:
            err = _check_dispute(d, height)[0]
        except Exception:  # noqa: BLE001 - it cites a block the new chain doesn't have
            err = "invalid"
        if not err:
            _dispute_pool[did] = d
            back["disputes"] += 1
    for jid, r in reveals.items():
        if not _check_reveal_tx(r, height):
            _reveal_pool[jid] = r
            back["reveals"] += 1
    # A job whose payment did not make it back is dropped by seal_block; keep the queue in order.
    _pending_work[:] = jobs
    back["jobs"] = len(jobs)
    return back


def _max_plausible_height(now: float | None = None) -> int:
    """The highest a valid chain can be by now: blocks are at least
    BLOCK_INTERVAL_S apart, counted from our block 1 (both chains share it
    unless they split at genesis). A peer claiming more is lying, and paging
    back through its made-up blocks would never end."""
    with _chain_lock:
        if len(_blocks) < 2:
            return 10**12  # nothing to count from yet
        first = int(_blocks[1]["time"])
    now = time.time() if now is None else now
    return 1 + max(0, int(now + MAX_FUTURE_S - first)) // max(1, BLOCK_INTERVAL_S)


def _spool() -> Any:
    """A scratch file, next to the log, for a peer's blocks until they are
    adopted. None: keep them in memory, like every block of a node without a log."""
    if not CHAIN_DATA or not CAN_SPILL:
        return None
    where = Path(CHAIN_DATA).parent
    where.mkdir(parents=True, exist_ok=True)
    return tempfile.TemporaryFile(dir=where)


def _fetch_chain(peer_url: str, http: Any = None) -> BlockList:
    """A peer's chain, oldest first, fetched SYNC_PAGE_BLOCKS at a time (newest
    page first, `before` paging back) down to the first block we hold too:
    below it the two chains are one, because each hash covers the one before,
    and our own blocks are used. Down to genesis if they share nothing else."""
    import httpx

    url = f"{peer_url.rstrip('/')}/blocks"
    newest_first = _block_list()
    spool = _spool()
    file = LogFile(os.dup(spool.fileno()), True) if spool is not None else None
    with _chain_lock:
        ours = _blocks[:]
    joined = -1  # the highest block both chains hold
    limit = _max_plausible_height()
    before: int | None = None

    def get(client: Any, params: dict[str, Any]) -> Any:
        resp = client.get(url, params=params, timeout=30.0)
        resp.raise_for_status()
        return resp.json().get("blocks", [])

    def pages(client: Any) -> None:
        nonlocal before, joined
        while True:
            params: dict[str, Any] = {"limit": min(SYNC_PAGE_BLOCKS, MAX_BLOCKS_PER_REQUEST)}
            if before is not None:
                params["before"] = before
            page = get(client, params)
            if not page:
                return
            lowest = int(page[-1].get("height", -1))
            # Each page must pick up exactly where the last one stopped and go
            # down one height at a time, so the pages join into one chain.
            top = int(page[0].get("height", -1)) if before is None else before - 1
            if before is None and top > limit:
                raise HTTPException(400, f"peer claims height {top}; no valid chain is past {limit} yet")
            if [int(b.get("height", -1)) for b in page] != list(range(top, top - len(page), -1)) or lowest < 0:
                raise HTTPException(400, "peer's block pages don't go back one height at a time")
            for b in page:
                h = int(b["height"])
                if 0 < h < len(ours) and ours.hash_at(h) == b.get("hash"):
                    joined = h
                    return
                if file is None:
                    newest_first.append(b)
                    continue
                data = _log_bytes(b, True)
                newest_first.add_stored(b, Ref(file, spool.tell(), len(data)))
                spool.write(data)
            if spool is not None:
                spool.flush()
            if lowest <= 0:
                return
            before = lowest

    if http is None:
        with httpx.Client(timeout=30.0) as client:
            pages(client)
    else:
        pages(http)
    if spool is not None:
        spool.close()  # flushes; `file` keeps it readable
    return ours[:joined + 1] + newest_first.turned_round()


def _fork_work_from() -> int:
    """The first height whose work counts in fork choice: where signed work
    starts. Before it a job's work units are only the gateway's word, so a
    made-up entry could claim any amount; there only a chain that extends
    ours is ever taken (docs/BLOCKS-WITHOUT-JOBS.md)."""
    return SIGNED_WORK_FROM_HEIGHT


def _chain_work_since(chain: list[dict[str, Any]], common: int) -> int:
    """Work units fork choice weighs in the blocks of `chain` (indexed by
    height) above `common`: only from `_fork_work_from()` on."""
    start = max(common + 1, _fork_work_from())
    if isinstance(chain, BlockList):
        return sum(chain.digest_at(i).units for i in range(start, len(chain)))
    return sum(block_work_units(b) for b in chain[start:])


def _extend_locked(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """Check `blocks` (oldest first, starting right after our tip) against the
    live state and apply them in place: the same checks a full sync runs, on
    only the new blocks. Raises HTTPException(400) if any fails; then nothing
    changes."""
    chain = _blocks[:]  # indexed by height: the blocks before the one checked
    window, vwindow = _work_window.copy(), _vwindow.copy()
    seen, disputed, revealed = set(validator.seen_job_ids), set(_disputed), set(_revealed)
    anchor = checkpoint_anchor(chain + blocks)
    now = time.time()
    for block in blocks:
        if _dated_too_late(block, now):
            raise HTTPException(400, f"peer block {block.get('height')} is dated in the future")
        if not _link_ok(chain[-1], block, seen, window, vwindow, chain, disputed, revealed, anchor):
            raise HTTPException(400, f"peer chain broken at height {block.get('height')}")
        chain.append(block)
        window.push_block(block)
        vwindow.push_block(block)
    old = _blocks[:]
    held = dict(_held)  # running self-pay jobs keep their reservations if still valid
    pools = _pools_locked()
    for pool in (_mempool, _htlc_pool, _dispute_pool, _reveal_pool, _held):
        pool.clear()
    _pending_work.clear()
    try:
        for block in blocks:
            _blocks.append(block)
            _apply_block_locked(block)
    except ValueError as exc:  # checked above, so this is a bug; put everything back
        _blocks[:] = old
        _rebuild_state_locked()
        _requeue_locked(pools, [])
        _held.update(held)
        raise HTTPException(400, f"peer chain has an invalid transfer: {exc}") from exc
    requeued = _requeue_locked(pools, [])
    for txid, (tx, exp, gw) in sorted(held.items(), key=lambda kv: kv[1][0].nonce):
        try:
            _admit_tx_locked(tx)
        except ValueError:
            continue  # its job landed in one of the new blocks, or its nonce is used
        _mempool.pop(txid, None)
        _held[txid] = (tx, exp, gw)
    for i, block in enumerate(blocks, start=len(old)):
        _blocks.put_on_disk(i, _append_block_log(block))
    _lookup_locked("")  # index them while they are in memory
    return {"synced": True, "local_height": _blocks[-1]["height"], "blocks": len(_blocks),
            "replaced": 0, "added": len(blocks), "requeued": requeued, "incremental": True}


def _needs_later_checkpoint(blocks: list[dict[str, Any]]) -> bool:
    """Whether `blocks` holds pruned blocks that only a checkpoint past its
    end can vouch for: they can't be checked until the blocks up to it are here."""
    last = int(blocks[-1]["height"])
    covered = max((h for h in CHECKPOINTS if h <= last), default=0)
    if not any(h > last for h in CHECKPOINTS):
        return False
    try:
        return any(int(b["height"]) > covered and _has_pruned(b) for b in blocks)
    except (AttributeError, KeyError, TypeError):
        return False  # malformed: _link_ok refuses it


_extend_turn = threading.Lock()  # never taken while holding _chain_lock


def _extend_from(peer_url: str, http: Any = None) -> dict[str, Any] | None:
    """Adopt the blocks a peer has on top of our tip, fetching only those.
    None when the peer doesn't hold our tip (a fork: a full sync decides), or
    doesn't serve /blocks/after.

    Each page is checked and adopted before the next is fetched, so a first
    sync never holds the peer's whole chain twice. Pages are only gathered up
    while they hold pruned blocks whose checkpoint is still to come."""
    import httpx

    url = f"{peer_url.rstrip('/')}/blocks/after"
    limit = min(SYNC_PAGE_BLOCKS, MAX_BLOCKS_PER_REQUEST)
    added, result = 0, None
    waiting: list[dict[str, Any]] = []  # fetched on top of `tip`, not adopted yet
    more = True
    while more:
        # Syncs from several peers take turns, a page each, so they don't all
        # fetch the same blocks. A peer that stalls loses its turn, not ours.
        turn = _extend_turn.acquire(timeout=SYNC_TURN_S)
        try:
            with _chain_lock:
                if not waiting:
                    tip = _blocks[-1]
            last = waiting[-1] if waiting else tip
            params = {"height": last["height"], "hash": last["hash"], "limit": limit}
            try:
                if http is None:
                    with httpx.Client(timeout=30.0) as client:
                        resp = client.get(url, params=params)
                else:
                    resp = http.get(url, params=params, timeout=30.0)
                resp.raise_for_status()
                body = resp.json()
                found, blocks = bool(body["found"]), list(body.get("blocks") or [])
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                return result  # no incremental route there: the caller syncs in full
            del resp, body
            if not found:
                return result
            more = len(blocks) >= limit
            try:
                follows = [int(b["height"]) for b in blocks] == list(
                    range(last["height"] + 1, last["height"] + 1 + len(blocks)))
            except (KeyError, TypeError, ValueError):
                follows = False
            if not follows:
                raise HTTPException(400, "peer's blocks don't start after our tip, one height at a time")
            waiting += blocks
            if not waiting or (more and _needs_later_checkpoint(waiting)):
                continue
            with _chain_lock:
                if _blocks[-1]["hash"] == tip["hash"]:
                    result = _extend_locked(waiting)
                    added += len(waiting)
                else:
                    # Another peer's sync, or our own block, moved the tip: go on
                    # from there. If that is a fork, the peer says found = false.
                    more = True
            waiting = []
        finally:
            if turn:
                _extend_turn.release()
    if result is None:
        with _chain_lock:
            h = _blocks[-1]["height"]
        return {"synced": False, "reason": "local tip is equal or ahead", "local_height": h,
                "remote_height": h}
    if PRUNE_PROOFS:
        prune_proofs()
    return {**result, "added": added}


def _first_rank(chain: list[dict[str, Any]], common: int) -> tuple[float, str]:
    """(sealer rank, hash) of the first block after the split (chain/sealers.py),
    rank infinite for a block without one. The lower one wins a same-work fork.
    The hash settles two blocks of one rank (one sealer signed both), so every
    node picks the same one. Both are checked with the rest of the block
    before the chain is adopted, so a made-up rank only gets a fork refused."""
    block = chain[common + 1] if len(chain) > common + 1 and isinstance(chain[common + 1], dict) else {}
    sealer = block.get("sealer")
    rank = sealer.get("rank") if isinstance(sealer, dict) else None
    return (float(rank) if isinstance(rank, int) and rank >= 0 else float("inf"), str(block.get("hash", "")))


def _sync_from(peer_url: str, http: Any = None, upstream: bool = False) -> dict[str, Any]:
    """Fetch a peer's chain and adopt it if fork choice prefers it and it is
    fully valid (see /sync).

    Fork choice (docs/BLOCKS-WITHOUT-JOBS.md): the chain with more work units
    since the two split wins, however long either is. A chain that only adds
    blocks on top of ours (it holds our tip) is taken when it is longer, so a
    node keeps up with the blocks without jobs a sealer makes. A fork with the
    same work is refused: blocks without jobs cost nothing to make, so a
    longer run of them must never replace ours.

    From SEALERS_FROM_HEIGHT a same-work fork goes to the chain whose first
    block after the split has the lower sealer rank, while our side of it is
    at most RANK_REORG_BLOCKS long (docs/pouw.md "Who seals").
    Two sealers that sealed the same height converge on the next poll.

    `upstream`: the peer is this follower's UPSTREAM_URL, its one source of
    truth. A longer same-work fork from it is taken, so a follower can't be
    stranded when its upstream re-seals heights the follower already holds
    (a restored or re-synced upstream); past MAX_REORG_BLOCKS that would be
    for good. More work still wins either way, and a lighter chain never does.
    """
    # Most syncs only add blocks on top of ours: fetch and check just those.
    extended = _extend_from(peer_url, http)
    if extended is not None:  # the peer holds our tip: nothing of ours to replace
        return extended
    remote = _fetch_chain(peer_url, http)  # oldest → newest
    if not remote:
        raise HTTPException(400, "peer returned no blocks")

    with _chain_lock:
        local_height = _blocks[-1]["height"]
        remote_height = remote.height_at(-1)
        if remote.hash_at(0) != _blocks.hash_at(0):
            raise HTTPException(400, "genesis mismatch; refusing sync")
        common = 0
        while (common + 1 <= local_height and common + 1 < len(remote)
               and remote.hash_at(common + 1) == _blocks.hash_at(common + 1)):
            common += 1
        local_work = _chain_work_since(_blocks, common)
        try:
            remote_work = _chain_work_since(remote, common)
        except (TypeError, ValueError, AttributeError) as exc:
            raise HTTPException(400, "peer chain has a malformed work entry") from exc
        longer = remote_height > local_height
        extends = common == local_height and longer
        tie_to_upstream = upstream and longer and remote_work == local_work
        theirs, ours = _first_rank(remote, common), _first_rank(_blocks, common)
        if theirs[0] == ours[0] != float("inf") and len(remote) > common + 1:
            # One sealer, two blocks at one height: queue the evidence (phase 4).
            _file_double_seal_locked(_blocks[common + 1], remote[common + 1],
                                     _blocks.hash_at(common), remote.hash_at(common))
        better_rank = (remote_work == local_work and common < local_height and len(remote) > common + 1
                       and local_height - common <= RANK_REORG_BLOCKS
                       and ours[0] != float("inf") and theirs < ours)
        if not extends and not tie_to_upstream and not better_rank and remote_work <= local_work:
            return {
                "synced": False,
                "reason": "the local chain has as much work or more" if common < local_height
                          else "local tip is equal or ahead",
                "local_height": local_height,
                "remote_height": remote_height,
                "local_work": local_work,
                "remote_work": remote_work,
            }
        # Finality: never replace more than MAX_REORG_BLOCKS of our own chain.
        if local_height - common > MAX_REORG_BLOCKS:
            raise HTTPException(
                409, f"peer chain forks {local_height - common} blocks back; the limit is {MAX_REORG_BLOCKS}")
        seen: set[str] = set()
        window = WorkWindow(BURN_FLOOR_WINDOW_BLOCKS)
        vwindow = ValidatorWindow()
        vwindow.push_block(_genesis)
        disputed: set[str] = set()
        revealed: set[str] = set()
        prev_block = _genesis
        now = time.time()
        # A peer may have pruned old signatures. Those blocks are accepted only
        # under one of this node's own checkpoints, and the whole chain must
        # pass (a failure anywhere refuses it), so the anchor is safe to use here.
        anchor = checkpoint_anchor(remote)
        before = remote[:1]  # the peer's blocks before the one being checked
        for i in range(1, len(remote)):
            block = remote[i]
            if _dated_too_late(block, now):
                raise HTTPException(400, f"peer block {block.get('height')} is dated in the future")
            if not _link_ok(prev_block, block, seen, window, vwindow, before, disputed, revealed, anchor):
                if _has_pruned(block) and block.get("height", 0) > anchor:
                    raise HTTPException(
                        400, f"peer pruned the signatures at height {block.get('height')}, and this node has "
                             "no checkpoint at or above it: set CHECKPOINTS, or sync from a node that keeps them")
                raise HTTPException(400, f"peer chain broken at height {block.get('height')}")
            prev_block = block
            before.take(remote, i, block)
            window.push_block(block)
            vwindow.push_block(block)
        old = _blocks[:]
        held = dict(_held)  # running self-pay jobs keep their reservations
        pools = _pools_locked()
        _blocks.clear()
        _blocks.append(_genesis)
        _blocks.extend(remote[1:])
        try:
            _rebuild_state_locked()
        except ValueError as exc:
            _blocks[:] = old
            _rebuild_state_locked()
            _requeue_locked(pools, [])
            _held.update(held)
            raise HTTPException(400, f"peer chain has an invalid transfer: {exc}") from exc
        # Reorg: what was waiting, and what was in our replaced blocks, goes back if still valid.
        requeued = _requeue_locked(pools, old[common + 1:])
        for txid, (tx, exp, gw) in sorted(held.items(), key=lambda kv: kv[1][0].nonce):
            try:
                _admit_tx_locked(tx)  # still valid on the new chain?
            except ValueError:
                continue
            _mempool.pop(txid, None)
            _held[txid] = (tx, exp, gw)
        _rewrite_log_locked()
        _lookup_locked("")
    if PRUNE_PROOFS:
        prune_proofs()
    with _chain_lock:
        return {
            "synced": True,
            "local_height": _blocks[-1]["height"],
            "blocks": len(_blocks),
            "replaced": local_height - common,
            "requeued": requeued,
        }


def follow_once(http: Any = None) -> dict[str, Any]:
    """One follower step: adopt the upstream's chain if it is ahead."""
    import httpx

    if http is None:
        with httpx.Client(timeout=15.0) as client:
            h = client.get(f"{UPSTREAM_URL}/health")
    else:
        h = http.get(f"{UPSTREAM_URL}/health", timeout=15.0)
    h.raise_for_status()
    info = h.json()
    remote_height = int(info.get("height", -1))
    remote_work = int(info.get("chain_work", -1))
    _check_upstream_consensus(http)
    with _chain_lock:
        local_height = _blocks[-1]["height"]
        local_hash = _blocks[-1]["hash"]
        local_work = _work_window.total_work
    # Fetch only when the upstream may be ahead: longer, or carrying more work
    # (a shorter chain with more work wins fork choice).
    if info.get("bestblockhash") == local_hash or (remote_height <= local_height and remote_work <= local_work):
        return {"synced": False, "local_height": local_height, "remote_height": remote_height}
    return _sync_from(UPSTREAM_URL, http, upstream=True)


_consensus_checked = False


def _check_upstream_consensus(http: Any = None) -> None:
    """Once per run: refuse to follow an upstream whose consensus settings
    differ from ours (docs/FULL-NODE.md). An upstream without /consensus
    (older software) is followed with a warning."""
    global _consensus_checked
    if _consensus_checked:
        return
    import httpx

    if http is None:
        with httpx.Client(timeout=15.0) as client:
            r = client.get(f"{UPSTREAM_URL}/consensus")
    else:
        r = http.get(f"{UPSTREAM_URL}/consensus", timeout=15.0)
    if r.status_code == 404:
        print(f"[chain] {UPSTREAM_URL} doesn't publish /consensus; can't compare settings")
        _consensus_checked = True
        return
    r.raise_for_status()
    theirs = {str(k): str(v) for k, v in (r.json().get("settings") or {}).items()}
    mine = consensus_settings()
    diff = consensus_differences(mine, theirs)
    if diff:
        lines = "; ".join(f"{k}: ours {mine.get(k)!r}, upstream {theirs.get(k)!r}" for k in diff)
        raise HTTPException(409, "consensus settings differ from the upstream, not following "
                                 f"(run scripts/consensus_env.py): {lines}")
    _consensus_checked = True


def _follow_loop() -> None:
    last_error = ""
    while True:
        try:
            done = follow_once()
            if done.get("synced"):
                print(f"[chain] followed {UPSTREAM_URL} to height {done['local_height']}")
            last_error = ""
        except Exception as exc:  # noqa: BLE001 - upstream down or refused: keep the chain we have, retry
            detail = getattr(exc, "detail", None) or str(exc)
            if str(detail) != last_error:
                print(f"[chain] following {UPSTREAM_URL} failed: {detail}")
                last_error = str(detail)
        time.sleep(FOLLOW_INTERVAL_S)


def _advertised_port() -> int:
    """The port peers should dial: the router's external port once UPnP has
    mapped one (it may differ if the first choice was taken)."""
    st = _upnp_status()
    if st.get("state") == "mapped" and st.get("external_port"):
        return int(st["external_port"])
    return int(os.getenv("PORT", "8332"))


def _hello_peer(peer: str) -> dict[str, Any]:
    """Send our hello; record the peer and what it saw of us. Returns its hello."""
    import httpx

    with _chain_lock:
        tip = _blocks[-1]
        hello = peers.hello_payload(tip["height"], tip["hash"])
    hello["peer_url"] = f"http://{os.getenv('HOST', '127.0.0.1')}:{_advertised_port()}"

    with httpx.Client(timeout=30.0) as client:
        resp = client.post(f"{peer}/p2p/hello", json=hello)
        if resp.status_code >= 400:
            raise HTTPException(resp.status_code, resp.text)
        reply = resp.json()
        remote_hello = reply.get("self") or {}
        try:
            info = peers.accept_hello(remote_hello, peer, inbound=False)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        # We just reached them, so their port is open (to us, at least).
        peers.mark_reachability(info.peer_id, True, peer)
        peers.note_self_reachability(reply.get("you") or {}, info.peer_id)
    return remote_hello


@app.post("/connect")
def connect_peer(body: SyncRequest, x_admin_key: str | None = Header(default=None)) -> dict[str, Any]:
    """Outbound: hello a peer, then sync if they are ahead."""
    _require_admin(x_admin_key)
    peer = body.peer_url.rstrip("/")
    remote_hello = _hello_peer(peer)
    sync_result = sync_from_peer(SyncRequest(peer_url=peer), x_admin_key)
    return {"hello": remote_hello, "sync": sync_result}


# --- Peers: block push, polling and write gossip (docs/FULL-NODE.md "Peers") ---

_peer_sealing: dict[str, bool] = {}  # peer url -> did its last /health say it seals
_syncing: set[str] = set()  # peer urls with a sync running
_sync_errors: dict[str, str] = {}  # last error per peer url, so the log shows each once
_gossip_pool: Any = None


def _known_peer_urls() -> list[str]:
    """Peers this node trusts enough to fetch from: its seeds, its upstream,
    and peers whose port it reached (/connect, or a hello it dialed back).
    A URL someone merely claims is never fetched without the admin key."""
    urls = list(SEED_PEERS)
    if UPSTREAM_URL:
        urls.append(UPSTREAM_URL)
    urls += [p.url.rstrip("/") for p in list(peers.peers.values()) if p.reachable and p.url]
    out: list[str] = []
    for u in urls:
        if u and u != PUBLIC_URL and u not in out:
            out.append(u)
    return out


def _sealing_peer_urls() -> list[str]:
    """The peers that seal: where transactions and work must reach."""
    return [u for u in _known_peer_urls() if _peer_sealing.get(u) and u != UPSTREAM_URL]


def _queue_sync(url: str) -> bool:
    """Sync from a peer in the background, one run per peer at a time."""
    with _chain_lock:
        if url in _syncing:
            return False
        _syncing.add(url)

    def run() -> None:
        try:
            done = _sync_from(url, upstream=bool(UPSTREAM_URL) and url == UPSTREAM_URL)
            if done.get("synced"):
                print(f"[chain] synced from {url} to height {done.get('local_height')}")
            _sync_errors.pop(url, None)
        except Exception as exc:  # noqa: BLE001 - a bad peer must not stop the node
            detail = str(getattr(exc, "detail", None) or exc)
            if _sync_errors.get(url) != detail:
                print(f"[chain] sync from {url} failed: {detail}")
                _sync_errors[url] = detail
        finally:
            with _chain_lock:
                _syncing.discard(url)

    threading.Thread(target=run, daemon=True, name="peer-sync").start()
    return True


def poll_peers_once(http: Any = None) -> dict[str, Any]:
    """Ask each known peer for its tip; sync from those that may be ahead
    (longer, or carrying more work). Records which peers seal."""
    import httpx

    queued: list[str] = []
    for url in _known_peer_urls():
        try:
            if http is None:
                with httpx.Client(timeout=10.0) as client:
                    r = client.get(f"{url}/health")
            else:
                r = http.get(f"{url}/health", timeout=10.0)
            r.raise_for_status()
            info = r.json()
        except Exception:  # noqa: BLE001 - down or not a node: skip this round
            continue
        _peer_sealing[url] = bool(info.get("sealing")) and not info.get("follows")
        if url == UPSTREAM_URL:
            continue  # the follower loop keeps up with the upstream
        with _chain_lock:
            tip = _blocks[-1]
            local_work = _work_window.total_work
        remote_height = int(info.get("height", -1))
        ahead = remote_height > tip["height"] or int(info.get("chain_work", -1)) > local_work
        if info.get("bestblockhash") == tip["hash"]:
            continue
        # Same height, other tip: worth fetching only if its fork would win on rank.
        if (ahead or (remote_height == tip["height"] and _rank_fork_wins(url, http))) and _queue_sync(url):
            queued.append(url)
    return {"queued": queued}


def _rank_fork_wins(url: str, http: Any = None) -> bool:
    """From the peer's last few block summaries: does its fork split from ours
    within RANK_REORG_BLOCKS, with a better-ranked first block? Saves fetching
    a whole chain that fork choice would only refuse."""
    import httpx

    params = {"limit": RANK_REORG_BLOCKS + 1, "summary": True}
    try:
        if http is None:
            with httpx.Client(timeout=10.0) as client:
                r = client.get(f"{url}/blocks", params=params)
        else:
            r = http.get(f"{url}/blocks", params=params, timeout=10.0)
        r.raise_for_status()
        theirs = sorted((b for b in r.json().get("blocks") or [] if isinstance(b, dict)),
                        key=lambda b: int(b.get("height", -1)))
    except Exception:  # noqa: BLE001 - no answer: no reason to fetch
        return False
    with _chain_lock:
        def ours_at(h: int) -> str | None:
            return _blocks.hash_at(h) if 0 <= h < len(_blocks) else None

        split = next((b for b in theirs if b.get("hash") != ours_at(int(b.get("height", -1)))), None)
        if split is None:
            return False
        h = int(split.get("height", -1))
        # The block before the split must be one we both hold, and seen here
        # (or genesis): otherwise the fork goes back further than we fetched.
        joined = h - 1 == 0 or any(int(x.get("height", -1)) == h - 1 and x.get("hash") == ours_at(h - 1)
                                   for x in theirs)
        if not joined or not 1 <= h <= _blocks[-1]["height"]:
            return False
        rank, ours = split.get("sealer_rank"), _first_rank(_blocks, h - 1)
        if not isinstance(rank, int) or ours[0] == float("inf"):
            return False
        mine = _blocks[h].get("sealer") or {}
        tried = (url, str(mine.get("address")), h, str(split.get("hash")))
        if float(rank) == ours[0] and split.get("sealer_address") == mine.get("address") \
                and not _seal_disputed_locked(mine.get("address"), h) and tried not in _evidence_tried:
            _evidence_tried.add(tried)  # once: a peer can't make us fetch its chain every round
            return True  # the same sealer twice: fetch it, to file the evidence
        return (float(rank), str(split.get("hash"))) < ours


_evidence_tried: set[tuple[str, str, int, str]] = set()


def _seal_disputed_locked(address: Any, height: int) -> bool:
    """Whether a double-seal dispute for (`address`, `height`) is on chain or queued."""
    did = dispute_id({"kind": "double_seal", "job_height": height, "job_id": "", "address": address})
    return did in _disputed or did in _dispute_pool


def _peer_loop() -> None:
    for url in SEED_PEERS:  # introduce ourselves; best effort
        try:
            _hello_peer(url)
        except Exception:  # noqa: BLE001
            pass
    while True:
        try:
            poll_peers_once()
        except Exception as exc:  # noqa: BLE001
            print(f"[chain] peer poll failed: {exc}")
        finally:
            if not _peers_checked.is_set():
                _finish_first_round()
        time.sleep(PEER_POLL_S)


FIRST_SYNC_WAIT_S = 300.0  # how long a starting sealer waits for its first syncs


def _finish_first_round(wait_s: float | None = None) -> None:
    """End the first round of peer polls: wait for the syncs it queued (they
    run in the background), at most FIRST_SYNC_WAIT_S, then let the sealer go."""
    deadline = time.monotonic() + (FIRST_SYNC_WAIT_S if wait_s is None else wait_s)
    while time.monotonic() < deadline:
        with _chain_lock:
            if not _syncing:
                break
        time.sleep(0.2)
    _peers_checked.set()


def _gossip(path: str, body: bytes, urls: list[str]) -> None:
    """Pass one accepted write on to peers, marked so they don't pass it on
    again. Best effort: a peer that is down or refuses it is skipped."""
    import httpx

    for url in urls:
        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(f"{url}{path}", content=body,
                            headers={"content-type": "application/json", RELAYED_HEADER: "1"})
        except Exception:  # noqa: BLE001
            pass


def _submit_gossip(path: str, body: bytes, urls: list[str]) -> None:
    global _gossip_pool
    if not urls:
        return
    if _gossip_pool is None:
        from concurrent.futures import ThreadPoolExecutor

        _gossip_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="gossip")
    _gossip_pool.submit(_gossip, path, body, urls)


# Writes passed on to sealing peers, and the route each goes to there. The
# private /work/submit goes to the public /work/relay, which checks the
# signatures and payment itself. A job id fits in one block and a nonce is
# spent once, so a copy that arrives twice is refused, never applied twice.
_GOSSIP_POST = {
    "/tx/send": "/tx/send", "/bond/send": "/bond/send",
    "/work/submit": "/work/relay", "/work/relay": "/work/relay",
    "/work/hold": "/work/hold", "/work/release": "/work/release",
    "/work/reveal": "/work/reveal", "/work/dispute": "/work/dispute",
    "/htlc/lock": "/htlc/lock", "/htlc/claim": "/htlc/claim",
    "/htlc/release": "/htlc/release", "/htlc/refund": "/htlc/refund",
}


@app.middleware("http")
async def _gossip_writes(request: Request, call_next):
    target = _GOSSIP_POST.get(request.url.path) if request.method == "POST" else None
    if target is None or not GOSSIP or UPSTREAM_URL or request.headers.get(RELAYED_HEADER):
        return await call_next(request)
    body = await request.body()
    response = await call_next(request)
    if 200 <= response.status_code < 300:
        _submit_gossip(target, body, _sealing_peer_urls())
    return response


def _announce_block(block: dict[str, Any]) -> None:
    """Tell peers of a block we just sealed, so they fetch it now rather than
    at their next poll. Needs PUBLIC_URL: the peer fetches from there."""
    if not PUBLIC_URL or not GOSSIP:
        return
    msg = json.dumps({"height": block["height"], "hash": block["hash"], "peer_url": PUBLIC_URL}).encode()
    _submit_gossip("/blocks/announce", msg, _known_peer_urls())


class BlockAnnouncement(BaseModel):
    height: int
    hash: str
    peer_url: str


@app.post("/blocks/announce")
def blocks_announce(body: BlockAnnouncement) -> dict[str, Any]:
    """A peer sealed a block: fetch it from the peer, in the background, if we
    don't hold it. Only known peers are fetched from (seeds, the upstream,
    peers whose port we reached), so an announcement can't make this node
    fetch from any URL. Every block is checked and fork choice decides, so
    no key is needed."""
    url = body.peer_url.strip().rstrip("/")
    if url not in _known_peer_urls():
        raise HTTPException(403, "not a known peer: add it to SEED_PEERS or /connect to it first")
    with _chain_lock:
        have = 0 <= body.height < len(_blocks) and _blocks.hash_at(body.height) == body.hash
    if have:
        return {"queued": False, "reason": "already held"}
    return {"queued": _queue_sync(url)}


def main() -> None:
    import uvicorn

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8332"))
    os.environ["_POUW_UPNP_AUTO"] = "1"  # read by startup() in the imported app module
    uvicorn.run("chain.node:app", host=host, port=port, reload=False)


if __name__ == "__main__":
    main()