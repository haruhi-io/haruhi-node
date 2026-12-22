"""Who may seal a block, in what order, and the seed nobody can grind
(docs/pouw.md "Who seals"). Consensus from SEALERS_FROM_HEIGHT.

* The **sealer set** for height h is the validator pool at h - L
  (L = COMMITTEE_SEED_MAX_AGE), with the bootstrap validators filling in
  below three members, as for committees. It is ranked by the same weighted
  draw, seeded by the previous block's seed. A sealer of rank r may seal once
  `time >= prev.time + BLOCK_INTERVAL_S + r * SEAL_BACKOFF_S`.
* A sealer signs with a **sealer key**. The pool address authorises it once
  (`proto.signing.sealer_auth_message`), so the sealing node never holds the
  address's own key. The key is registered on chain in the sealer's block.
* The **seed chain**: with its registration a sealer commits an anchor
  `SHA256^n(secret)`. Each block it seals after ANCHOR_DELAY_BLOCKS reveals
  the next preimage, and `seed(h) = SHA256(seed(h-1) | reveal)`. Exactly one
  value passes, so a sealer can only seal or not seal. The delay stops a
  sealer from picking a fresh secret after it has seen the seed it will mix
  into. Every draw (committees, spot checks, audit panels, these ranks) uses
  the seed instead of the block hash.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from dataclasses import dataclass, replace
from typing import Any

SEALERS_FROM_HEIGHT = int(os.getenv("SEALERS_FROM_HEIGHT", str(10**12)))
SEAL_BACKOFF_S = int(os.getenv("SEAL_BACKOFF_S", "20"))
ANCHOR_DELAY_BLOCKS = int(os.getenv("ANCHOR_DELAY_BLOCKS", os.getenv("COMMITTEE_SEED_MAX_AGE", "20")))
MAX_SEAL_CHAIN = 10**6  # longest hash chain one registration may commit to
# A same-work fork is settled by the rank of its first block only while our
# side of it is this short: a sealer that held a block back can't use its
# better rank to replace a long run of blocks later.
RANK_REORG_BLOCKS = int(os.getenv("RANK_REORG_BLOCKS", "2"))
# A registration replaces a live hash chain only by revealing its due value,
# or once the old registration is this old. Otherwise registering again would
# be a second way to pick the seed (reveal, or mix in nothing). The age limit
# lets a node that lost its sealer key start over within a day.
SEAL_ROTATE_AFTER_BLOCKS = int(os.getenv("SEAL_ROTATE_AFTER_BLOCKS", "1440"))

_HEX64 = re.compile(r"[0-9a-f]{64}")
SEALER_KEYS = ("address", "rank", "reveal", "seed", "reg")
REG_KEYS = ("pubkey", "auth_pubkey", "auth_sig", "anchor", "n", "epoch")


def draw_seed(block: dict[str, Any]) -> str:
    """What draws are seeded by: the block's seed once sealers sign, else its hash."""
    return str((block.get("sealer") or {}).get("seed") or block["hash"])


def next_seed(prev_seed: str, reveal: str) -> str:
    return hashlib.sha256(f"haruhi-seed-v1|{prev_seed}|{reveal}".encode()).hexdigest()


def hash_steps(value: str, steps: int) -> str:
    """SHA-256 applied `steps` times to the 32 bytes `value` names in hex."""
    x = bytes.fromhex(value)
    for _ in range(int(steps)):
        x = hashlib.sha256(x).digest()
    return x.hex()


def chain_secret(private_key: bytes, address: str, epoch: int) -> str:
    """A sealer's secret for one registration, derived from its key, so a
    node that restarts can carry on revealing without a state file."""
    return hmac.new(private_key, f"haruhi-seal-chain|{address}|{int(epoch)}".encode(), hashlib.sha256).hexdigest()


def sealer_digest(sealer: dict[str, Any]) -> str:
    import json

    return hashlib.sha256(json.dumps(sealer, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class SealerState:
    pubkey: str
    target: str  # the last value revealed (the anchor at first)
    active_from: int  # first height at which a reveal is due
    n: int  # reveals the registration committed to
    used: int  # reveals made
    epoch: int
    reg_height: int = 0  # height of the registration

    def due(self, height: int) -> bool:
        """Whether a block this sealer makes at `height` owes a reveal."""
        return height >= self.active_from and self.used < self.n


class SealerBook:
    """Each sealing address's registered key and where its hash chain stands,
    after the blocks applied so far."""

    def __init__(self) -> None:
        self.state: dict[str, SealerState] = {}

    def copy(self) -> "SealerBook":
        b = SealerBook()
        b.state = dict(self.state)
        return b

    def get(self, address: str) -> SealerState | None:
        return self.state.get(address)

    def apply(self, block: dict[str, Any]) -> None:
        s = block.get("sealer")
        if not isinstance(s, dict):
            return
        a, reg, reveal = s["address"], s.get("reg"), s.get("reveal") or ""
        if reg:
            self.state[a] = SealerState(pubkey=reg["pubkey"], target=reg["anchor"],
                                        active_from=int(block["height"]) + ANCHOR_DELAY_BLOCKS,
                                        n=int(reg["n"]), used=0, epoch=int(reg["epoch"]),
                                        reg_height=int(block["height"]))
        elif reveal:
            st = self.state[a]
            self.state[a] = replace(st, target=reveal, used=st.used + 1)


def ranking_pool(vw: Any, height: int) -> dict[str, int]:
    """Who may seal at `height`, by weight: the validator pool at height - L,
    the bootstrap validators filling in below three members, and the
    per-address cap from ten members on, as for committees. The founder cap
    is not applied: it decides who judges the founder's work, while here it
    would only put a sealer that may not be running ahead of one that is."""
    from chain.committee import MIN_COMMITTEE, SEED_MAX_AGE, _cap, bootstrap_validators

    pool = {a: int(w) for a, w in (vw.pool_at(max(0, height - SEED_MAX_AGE)) or {}).items() if int(w) > 0}
    if len(pool) < MIN_COMMITTEE:
        for a in bootstrap_validators(height):
            pool.setdefault(a, 1)
    if len(pool) >= 10:
        cap = _cap(pool)
        pool = {a: min(w, cap) for a, w in pool.items()}
    return pool


def rank_of(pool: dict[str, int], prev_seed: str, height: int, address: str) -> int | None:
    """`address`'s place in the sealer order for `height` (0 = first), or
    None if it may not seal."""
    from proto.draw import rank_key

    if pool.get(address, 0) <= 0:
        return None
    seed = f"sealer|{prev_seed}|{int(height)}"
    mine = (rank_key(seed, address, pool[address]), address)
    return sum(1 for a, w in pool.items() if a != address and w > 0 and (rank_key(seed, a, w), a) < mine)


def check_sealer(block: dict[str, Any], prev: dict[str, Any], vw: Any, interval_s: int) -> str:
    """Why `block` (at SEALERS_FROM_HEIGHT or above) breaks the sealer rules
    given the chain up to `prev` (`vw`: its validator window), or ""."""
    from haruhi_wallet.keys import is_public_key_hex
    from proto.signing import seal_message, sealer_auth_ok, validator_address, verify

    s = block.get("sealer")
    if not isinstance(s, dict) or set(s) != set(SEALER_KEYS):
        return "block has no well-formed sealer"
    height = int(block["height"])
    address, rank, reveal, reg = s["address"], s["rank"], s["reveal"], s["reg"]
    if not isinstance(address, str) or not isinstance(rank, int) or not isinstance(reveal, str):
        return "malformed sealer"
    want = rank_of(ranking_pool(vw, height), draw_seed(prev), height, address)
    if want is None:
        return "sealer is not in the sealer set"
    if rank != want:
        return f"sealer rank is {want}, not {rank}"
    if int(block["time"]) < int(prev["time"]) + interval_s + rank * SEAL_BACKOFF_S:
        return "sealed before this rank's slot"
    st = vw.sealers.get(address)
    if reg is not None:
        if not isinstance(reg, dict) or set(reg) != set(REG_KEYS):
            return "malformed registration"
        pub = reg["pubkey"]
        if not isinstance(pub, str) or not is_public_key_hex(pub):
            return "registration has no valid sealer key"
        if validator_address(pub) == address:
            if reg["auth_pubkey"] or reg["auth_sig"]:
                return "the address's own key needs no authorisation"
        elif not sealer_auth_ok(pub, address, str(reg["auth_pubkey"]), str(reg["auth_sig"])):
            return "the address did not authorise this sealer key"
        if not isinstance(reg["anchor"], str) or not _HEX64.fullmatch(reg["anchor"]):
            return "malformed anchor"
        if not isinstance(reg["n"], int) or not 1 <= reg["n"] <= MAX_SEAL_CHAIN:
            return "hash chain length out of range"
        if not isinstance(reg["epoch"], int) or reg["epoch"] < 0:
            return "malformed epoch"
        if st is not None and reg["epoch"] <= st.epoch:
            return "a new registration needs a higher epoch"
        if st is not None and st.due(height):
            # It replaces a live chain: with that chain's due reveal, or after the rotation age.
            if reveal:
                if not _HEX64.fullmatch(reveal) or hash_steps(reveal, 1) != st.target:
                    return "wrong reveal"
            elif height < st.reg_height + SEAL_ROTATE_AFTER_BLOCKS:
                return "a reveal is due: register again with it, or once the old registration is old enough"
        elif reveal:
            return "nothing to reveal"
        signer = pub
    else:
        if st is None:
            return "sealer has no registered key"
        signer = st.pubkey
        if height >= st.active_from:
            if st.used >= st.n:
                return "hash chain used up: register a new one"
            if not _HEX64.fullmatch(reveal) or hash_steps(reveal, 1) != st.target:
                return "wrong reveal"
        elif reveal:
            return "no reveal is due yet"
    if s["seed"] != next_seed(draw_seed(prev), reveal):
        return "wrong seed"
    if not verify(signer, seal_message(block["hash"]), str(block.get("sealer_sig") or "")):
        return "bad sealer signature"
    return ""
