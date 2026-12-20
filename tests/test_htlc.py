"""Hash time-locks on chain: lock, claim, refund, and every way to cheat them."""

from __future__ import annotations

import hashlib
import json
import secrets
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from chain import node as chain_node
from wallet.htlc import build_claim, build_lock, build_refund, build_release
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer

from test_block_rate import _reset, tip_time, work

INTERVAL = chain_node.BLOCK_INTERVAL_S


class HtlcTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        chain_node.AUTO_SEAL = False
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.seller = self.store.create("seller").address
        self.buyer = self.store.create("buyer").address
        self.thief = self.store.create("thief").address
        self.secret = secrets.token_bytes(32)
        self.h = hashlib.sha256(self.secret).hexdigest()
        self._old_fee_height = chain_node.FEE_REQUIRED_FROM_HEIGHT
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9  # blocks below need no job payments here
        self.block(addr=self.seller)  # seller earns coins at height 1

    def tearDown(self) -> None:
        chain_node.FEE_REQUIRED_FROM_HEIGHT = self._old_fee_height
        _reset()
        self.tmp.cleanup()

    def block(self, addr: str | None = None):
        chain_node.submit_work(work(addr or self.thief, units=10))
        b = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertIsNotNone(b)
        return b

    def height(self) -> int:
        return chain_node._blocks[-1]["height"]

    def lock(self, atoms=1_000_000, expiry_blocks=20, nonce=0, to=None, fee=1000):
        tx = build_lock(
            keypair=self.store.keypair("seller"), from_address=self.seller, to_address=to or self.buyer,
            atoms=atoms, hash_hex=self.h, expiry_height=self.height() + 1 + expiry_blocks, nonce=nonce,
            fee_atoms=fee,
        )
        chain_node.htlc_lock(tx)
        self.block()
        return tx

    # ---------------------------------------------------------------- happy

    def test_lock_then_claim(self) -> None:
        before = chain_node._balances[self.seller]
        tx = self.lock()
        rec = chain_node.htlc_get(tx.txid)
        self.assertEqual((rec["state"], rec["confirmed"]), ("open", True))
        self.assertEqual(chain_node._balances[self.seller], before - 1_000_000 - 1000)

        claim = build_claim(keypair=self.store.keypair("buyer"), lock_id=tx.txid, preimage=self.secret, fee_atoms=1000)
        chain_node.htlc_claim(claim)
        self.block()
        rec = chain_node.htlc_get(tx.txid)
        self.assertEqual(rec["state"], "claimed")
        self.assertEqual(rec["preimage_hex"], self.secret.hex())  # secret now public
        self.assertEqual(chain_node._balances[self.buyer], 1_000_000 - 1000)

    def test_uppercase_hash_lock_is_refused(self) -> None:
        # Claims compare sha256(secret).hexdigest() to the stored hash, so an
        # uppercase lock could never be claimed: the seller would refund it after
        # taking the buyer's BTC with the same secret (2026-12-12 review).
        tx = build_lock(
            keypair=self.store.keypair("seller"), from_address=self.seller, to_address=self.buyer,
            atoms=1_000_000, hash_hex=self.h.upper(), expiry_height=self.height() + 21, nonce=0, fee_atoms=1000,
        )
        with self.assertRaises(HTTPException) as ctx:
            chain_node.htlc_lock(tx)
        self.assertIn("lowercase", str(ctx.exception.detail))

    def test_uppercase_address_is_not_a_second_account(self) -> None:
        # Round-2 review: a lock to the buyer's address in capitals was claimable, and the coins
        # landed under the capitalised string, a balance no wallet shows. Locks and transfers to it are refused.
        up = self.buyer.upper()
        lock = build_lock(keypair=self.store.keypair("seller"), from_address=self.seller, to_address=up,
                          atoms=1_000_000, hash_hex=self.h, expiry_height=self.height() + 21, nonce=0, fee_atoms=1000)
        with self.assertRaises(HTTPException):
            chain_node.htlc_lock(lock)
        self_lock = build_lock(keypair=self.store.keypair("seller"), from_address=self.seller,
                               to_address=self.seller.upper(), atoms=1_000_000, hash_hex=self.h,
                               expiry_height=self.height() + 21, nonce=0, fee_atoms=1000)
        with self.assertRaises(HTTPException):
            chain_node.htlc_lock(self_lock)
        # The wallet's builder already refuses it; the chain must too, whatever a client sends.
        transfer = build_signed_transfer(keypair=self.store.keypair("seller"), from_address=self.seller,
                                         to_address=self.buyer, atoms=1000, nonce=0, fee_atoms=1000)
        with self.assertRaises(HTTPException) as ctx:
            chain_node.tx_send(transfer.model_copy(update={"to_address": up}))
        self.assertIn("address", str(ctx.exception.detail))

    def test_lock_too_small_to_settle_is_refused(self) -> None:
        # Settling pays at least MIN_TX_FEE_ATOMS out of the lock and must leave something.
        for atoms in (1, chain_node.MIN_TX_FEE_ATOMS):
            tx = build_lock(keypair=self.store.keypair("seller"), from_address=self.seller, to_address=self.buyer,
                            atoms=atoms, hash_hex=self.h, expiry_height=self.height() + 21, nonce=0, fee_atoms=1000)
            with self.assertRaises(HTTPException):
                chain_node.htlc_lock(tx)
        self.lock(atoms=chain_node.MIN_TX_FEE_ATOMS + 1)  # the smallest that can be claimed

    def test_kind_is_fixed_per_transaction_type(self) -> None:
        from pydantic import ValidationError

        from wallet.htlc import HtlcRefundTx

        release = build_release(keypair=self.store.keypair("buyer"), lock_id="ab" * 32, fee_atoms=1000)
        with self.assertRaises(ValidationError):
            HtlcRefundTx(**release.model_dump())  # a release cannot be read as a refund

    def test_refund_only_after_expiry(self) -> None:
        tx = self.lock(expiry_blocks=12)
        refund = build_refund(keypair=self.store.keypair("seller"), lock_id=tx.txid, fee_atoms=1000)
        with self.assertRaises(HTTPException):
            chain_node.htlc_refund(refund)  # far too early
        while self.height() + 1 < chain_node._htlcs[tx.txid]["expiry_height"]:
            self.block()
        before = chain_node._balances[self.seller]
        chain_node.htlc_refund(refund)
        self.block()
        self.assertEqual(chain_node._htlcs[tx.txid]["state"], "refunded")
        self.assertEqual(chain_node._balances[self.seller], before + 1_000_000 - 1000)

    # -------------------------------------------------------------- attacks

    def test_wrong_secret_rejected(self) -> None:
        tx = self.lock()
        bad = build_claim(keypair=self.store.keypair("buyer"), lock_id=tx.txid,
                          preimage=secrets.token_bytes(32), fee_atoms=1000)
        with self.assertRaises(HTTPException):
            chain_node.htlc_claim(bad)

    def test_someone_who_saw_the_secret_cannot_steal(self) -> None:
        """Front-running: the secret is public, but the claim must be signed by the recipient."""
        tx = self.lock()
        stolen = build_claim(keypair=self.store.keypair("thief"), lock_id=tx.txid, preimage=self.secret, fee_atoms=1000)
        with self.assertRaises(HTTPException):
            chain_node.htlc_claim(stolen)

    def test_only_sender_can_refund(self) -> None:
        tx = self.lock(expiry_blocks=10)
        while self.height() + 1 < chain_node._htlcs[tx.txid]["expiry_height"]:
            self.block()
        stolen = build_refund(keypair=self.store.keypair("thief"), lock_id=tx.txid, fee_atoms=1000)
        with self.assertRaises(HTTPException):
            chain_node.htlc_refund(stolen)

    def test_no_double_settle(self) -> None:
        tx = self.lock(expiry_blocks=10)
        claim = build_claim(keypair=self.store.keypair("buyer"), lock_id=tx.txid, preimage=self.secret, fee_atoms=1000)
        chain_node.htlc_claim(claim)
        self.block()
        with self.assertRaises(HTTPException):
            chain_node.htlc_claim(claim)
        while self.height() + 1 < chain_node._htlcs[tx.txid]["expiry_height"]:
            self.block()
        refund = build_refund(keypair=self.store.keypair("seller"), lock_id=tx.txid, fee_atoms=1000)
        with self.assertRaises(HTTPException):
            chain_node.htlc_refund(refund)

    def test_claim_beats_refund_in_the_same_block(self) -> None:
        tx = self.lock(expiry_blocks=10)
        while self.height() + 1 < chain_node._htlcs[tx.txid]["expiry_height"]:
            self.block()
        refund = build_refund(keypair=self.store.keypair("seller"), lock_id=tx.txid, fee_atoms=1000)
        claim = build_claim(keypair=self.store.keypair("buyer"), lock_id=tx.txid, preimage=self.secret, fee_atoms=1000)
        chain_node.htlc_refund(refund)
        chain_node.htlc_claim(claim)
        self.block()
        self.assertEqual(chain_node._htlcs[tx.txid]["state"], "claimed")

    def test_lock_window_and_fees_enforced(self) -> None:
        def attempt(**kw):
            base = dict(keypair=self.store.keypair("seller"), from_address=self.seller, to_address=self.buyer,
                        atoms=1000, hash_hex=self.h, expiry_height=self.height() + 50, nonce=0, fee_atoms=1000)
            base.update(kw)
            with self.assertRaises(HTTPException):
                chain_node.htlc_lock(build_lock(**base))

        attempt(expiry_height=self.height() + 3)  # too short
        attempt(expiry_height=self.height() + 10**6)  # locks coins for years
        attempt(fee_atoms=0)  # spam
        attempt(atoms=10**18)  # more than the balance
        attempt(to_address=self.seller)  # to yourself

    def test_lock_and_transfer_share_the_balance(self) -> None:
        bal = chain_node._balances[self.seller]
        self.lock(atoms=bal - 2_000)  # leaves 1,000 after the 1,000 fee
        tx = build_signed_transfer(keypair=self.store.keypair("seller"), from_address=self.seller,
                                   to_address=self.buyer, atoms=500, fee_atoms=1000, nonce=1)
        with self.assertRaises(HTTPException):
            chain_node.tx_send(tx)

    def test_release_returns_coins_now(self) -> None:
        before = chain_node._balances[self.seller]
        tx = self.lock(expiry_blocks=500)
        rel = build_release(keypair=self.store.keypair("buyer"), lock_id=tx.txid, fee_atoms=1000)
        chain_node.htlc_release(rel)
        self.block()
        self.assertEqual(chain_node._htlcs[tx.txid]["state"], "released")
        # lock fee + release fee burned; the rest is back long before expiry
        self.assertEqual(chain_node._balances[self.seller], before - 1000 - 1000)

    def test_only_recipient_can_release_and_it_settles_once(self) -> None:
        tx = self.lock()
        for label in ("seller", "thief"):
            bad = build_release(keypair=self.store.keypair(label), lock_id=tx.txid, fee_atoms=1000)
            with self.subTest(label), self.assertRaises(HTTPException):
                chain_node.htlc_release(bad)
        chain_node.htlc_release(build_release(keypair=self.store.keypair("buyer"), lock_id=tx.txid, fee_atoms=1000))
        self.block()
        claim = build_claim(keypair=self.store.keypair("buyer"), lock_id=tx.txid, preimage=self.secret, fee_atoms=1000)
        with self.assertRaises(HTTPException):
            chain_node.htlc_claim(claim)  # released locks can't be claimed afterwards

    def test_claim_beats_release_in_the_same_block(self) -> None:
        tx = self.lock()
        chain_node.htlc_release(build_release(keypair=self.store.keypair("buyer"), lock_id=tx.txid, fee_atoms=1000))
        chain_node.htlc_claim(build_claim(keypair=self.store.keypair("buyer"), lock_id=tx.txid,
                                          preimage=self.secret, fee_atoms=1000))
        self.block()
        self.assertEqual(chain_node._htlcs[tx.txid]["state"], "claimed")

    def test_doctored_lock_block_rejected_on_load(self) -> None:
        log = Path(self.tmp.name) / "chain.jsonl"
        chain_node._rewrite_log_locked(log)
        tx = self.lock()
        claim = build_claim(keypair=self.store.keypair("buyer"), lock_id=tx.txid, preimage=self.secret, fee_atoms=1000)
        chain_node.htlc_claim(claim)
        self.block()
        chain_node._rewrite_log_locked(log)
        _reset()
        self.assertEqual(chain_node.load_chain(log)["dropped"], 0)
        self.assertEqual(chain_node._htlcs[tx.txid]["state"], "claimed")

        lines = log.read_text().splitlines()
        b = json.loads(lines[-1])
        b["tx"][-1]["htlc_claim"]["preimage_hex"] = "00" * 32  # forge, keep the hash
        lines[-1] = json.dumps(b)
        log.write_text("\n".join(lines) + "\n")
        _reset()
        self.assertGreaterEqual(chain_node.load_chain(log)["dropped"], 1)


if __name__ == "__main__":
    unittest.main()
