"""The chain's own jobs: what they are, and what a miner signs to hand them in
(docs/DRAWN-JOBS.md). Miner, checker and chain all work from this file.

Job `i` of an address in a round follows from the round's seed, the address
and `i`: nothing can be prepared before the seed is known, and no two
addresses share a job."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Sequence

from haruhi_wallet.bip39 import wordlist
from proto.signing import _msg, sign_with, validator_address, verify
from proto.trace import Trace, challenge_positions, merkle_proof, merkle_root

JOB_TOKENS = 64  # every answer is exactly this long: the end-of-answer token is masked
JOB_TEMPERATURE = 1.0
JOB_WORDS = 12
MAX_JOBS = 2**20  # in one batch
POSITIONS = 4  # of an answer, revealed and compared
TOP_VALUES = 5  # what a checker shows of its own numbers, per pick
MATCH, MISMATCH, ABSTAIN = "m", "x", "-"
JOB_SYSTEM = "You are a storyteller."  # its own, so the network's system prompt can change without changing these jobs

# A round's timetable, in blocks from its start (chain/drawn.py).
ROUND_BLOCKS = 60
FIRST_BATCH = 11  # the round before stops taking batches at 10: only then is this round's stamp known
LAST_BATCH = FIRST_BATCH + ROUND_BLOCKS - 1
PICK_AT = 76  # a few blocks after the last batch, so other sealers add to the seed
REVEALS = (PICK_AT + 1, PICK_AT + 20)
SHEETS = (REVEALS[1] + 1, REVEALS[1] + 50)
OPENINGS = (SHEETS[1] + 1, SHEETS[1] + 10)
SETTLE_AT = 160


def job(seed: str, address: str, index: int) -> dict[str, Any]:
    """The prompt and sampling seed of one job. Part of the consensus rules:
    changing a character here changes every job."""
    h = hashlib.sha512(f"haruhi-drawn-job-v1|{seed}|{address}|{int(index)}".encode()).digest()
    words, n = wordlist(), int.from_bytes(h[:32], "big")
    picked = [words[(n >> (11 * k)) & 2047] for k in range(JOB_WORDS)]
    return {
        "prompt": "Write a long story that uses these words: " + ", ".join(picked) + ".",
        "sample_seed": int.from_bytes(h[32:40], "big") >> 2,
        "temperature": JOB_TEMPERATURE,
        "tokens": JOB_TOKENS,
    }


def job_messages(prompt: str) -> list[dict[str, str]]:
    """The chat a job's prompt stands for. Every miner and checker must feed the model the same."""
    return [{"role": "system", "content": JOB_SYSTEM}, {"role": "user", "content": prompt}]


def auth_message(address: str, pubkey: str, max_deposit_atoms: int, epoch: int) -> bytes:
    """Signed by the address's own key: "this mining key may hand in batches
    for me and put up at most this much of my coins per round". Not the miner
    authorisation of paid jobs, which never allowed spending. A higher `epoch`
    replaces the key, so an old key can't put itself back."""
    return _msg("haruhi-drawn-auth-v1", {"address": address, "pubkey": pubkey,
                                         "max_deposit_atoms": int(max_deposit_atoms), "epoch": int(epoch)})


def batch_message(batch: dict[str, Any], seed: str) -> bytes:
    """Signed by the mining key. It covers the round's seed, so a batch from
    another chain (a testnet before its reset) can't be handed in here."""
    return _msg("haruhi-drawn-batch-v1", {**{k: v for k, v in batch.items() if k != "sig"}, "seed": seed})


def registration(address_key: Any, mining_key: Any, max_deposit_atoms: int, epoch: int = 0) -> dict[str, Any]:
    pubkey = sign_with(mining_key, b"")[0]
    auth_pubkey = sign_with(address_key, b"")[0]
    sig = sign_with(address_key, auth_message(validator_address(auth_pubkey), pubkey, max_deposit_atoms, epoch))[1]
    return {"pubkey": pubkey, "max_deposit_atoms": int(max_deposit_atoms), "epoch": int(epoch),
            "auth_pubkey": auth_pubkey, "auth_sig": sig}


def registration_ok(address: str, reg: dict[str, Any]) -> bool:
    try:
        return (validator_address(reg["auth_pubkey"]) == address
                and verify(reg["auth_pubkey"],
                           auth_message(address, reg["pubkey"], reg["max_deposit_atoms"], reg["epoch"]), reg["auth_sig"]))
    except (TypeError, ValueError):
        return False


def sign_batch(mining_key: Any, seed: str, *, address: str, round: int, n: int, root: str, stakes: int = 0,
               stamp: dict[str, int] | None = None, reg: dict[str, Any] | None = None) -> dict[str, Any]:
    """`stakes`: how many picks it can take, each with a deposit; 0 with a `stamp`."""
    batch = {"address": address, "round": int(round), "n": int(n), "root": root, "stakes": int(stakes),
             "stamp": stamp, "reg": reg}
    return {**batch, "sig": sign_with(mining_key, batch_message(batch, seed))[1]}


def stamp_value(seed: str, address: str, nonce: int, memory_n: int) -> int:
    """One try at a stamp: scrypt over 1 KiB x memory_n of memory."""
    return int.from_bytes(hashlib.scrypt(f"{seed}|{address}|{int(nonce)}".encode(), salt=b"haruhi-drawn-stamp-v1",
                                         n=int(memory_n), r=8, p=1, maxmem=2048 * int(memory_n), dklen=32), "big")


def stamp_ok(seed: str, address: str, stamp: dict[str, int], memory_n: int) -> bool:
    """Whether it is worth `tries` tries on average."""
    return stamp_value(seed, address, stamp["nonce"], memory_n) < 2**256 // stamp["tries"]


def make_stamp(seed: str, address: str, tries: int, memory_n: int) -> dict[str, int]:
    nonce = 0
    while not stamp_ok(seed, address, {"nonce": nonce, "tries": tries}, memory_n):
        nonce += 1
    return {"nonce": nonce, "tries": int(tries)}


def positions(seed: str, address: str, index: int) -> tuple[list[int], int]:
    """(the positions a picked job's miner reveals, the one it must not: there
    each checker shows its own numbers, to prove it replayed the answer).
    `seed`: the one that drew the picks."""
    name = f"drawn:{address}:{int(index)}"
    drawn = challenge_positions(seed, name, JOB_TOKENS, POSITIONS + 1)
    own = int.from_bytes(hashlib.sha256(f"{seed}|{name}|own".encode()).digest(), "big") % len(drawn)
    return drawn[:own] + drawn[own + 1:], drawn[own]


def batch_root(trace_roots: Sequence[str]) -> str:
    """What a batch commits to: the traces of its jobs, in order."""
    return merkle_root(trace_roots)


def make_reveal(rnd: int, address: str, index: int, trace: Trace, trace_roots: Sequence[str],
                pick_seed: str) -> dict[str, Any]:
    """It opens the signed batch root, so it needs no signature of its own."""
    shown = trace.reveal(positions(pick_seed, address, index)[0])
    return {"round": int(rnd), "address": address, "job": int(index), "tokens": shown["tokens"],
            "leaves": [{k: leaf[k] for k in ("ids", "logits", "proof")} for leaf in shown["leaves"]],
            "leaves_root": shown["leaves_root"], "proof": merkle_proof(trace_roots, index)}


def own_values(logits: Sequence[float]) -> list[list[int]]:
    """A checker's highest logits at its own position: [token ids, hundredths]."""
    top = sorted(range(len(logits)), key=lambda i: (-logits[i], i))[:TOP_VALUES]
    return [top, [round(float(logits[i]) * 100) for i in top]]


def sheet_commit(opening: dict[str, Any], pick_seed: str) -> str:
    """What a checker signs before anyone shows theirs: its verdicts and its
    own numbers, bound to its address, so a copied commitment opens to nothing."""
    body = json.dumps({**opening, "seed": pick_seed}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"haruhi-drawn-sheet-v1|{body}".encode()).hexdigest()


def sheet_message(sheet: dict[str, Any], pick_seed: str) -> bytes:
    return _msg("haruhi-drawn-sheet-v1", {**{k: v for k, v in sheet.items() if k != "sig"}, "seed": pick_seed})


def sign_sheet(mining_key: Any, opening: dict[str, Any], pick_seed: str,
               reg: dict[str, Any] | None = None) -> dict[str, Any]:
    sheet = {"address": opening["address"], "round": opening["round"], "commit": sheet_commit(opening, pick_seed),
             "reg": reg}
    return {**sheet, "sig": sign_with(mining_key, sheet_message(sheet, pick_seed))[1]}


def opening(address: str, rnd: int, verdicts: str, values: list[list[list[int]]], salt: str) -> dict[str, Any]:
    """`verdicts`: one letter per assigned pick, in order; `values`: `own_values` for each that isn't `-`."""
    return {"address": address, "round": int(rnd), "verdicts": verdicts, "values": values, "salt": salt}
