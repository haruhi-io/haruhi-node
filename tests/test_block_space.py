"""Fees by size and the room in a block (chain/space.py)."""

from __future__ import annotations

import copy
import hashlib
import secrets
import unittest
from unittest import mock

from fastapi import HTTPException

from chain import node as chain_node
from chain import space
from haruhi_wallet.tx import MAX_MEMO_CHARS, build_signed_transfer
from test_block_rate import _reset, tip_time, work
from test_selfpay import _ChainEnv, hold
from wallet.bond import build_signed_bond
from wallet.fees import fetch_transfer_fee, transfer_fee
from wallet.htlc import build_claim, build_lock, build_refund, build_release

INTERVAL = chain_node.BLOCK_INTERVAL_S
OLD = chain_node.MIN_TX_FEE_ATOMS
COIN = 10**8
OFF = 10**12


def seal(times: int = 1) -> dict:
    for _ in range(times):
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        assert block is not None
    return block


class SpaceEnv(_ChainEnv):
    """Rules from block 3. Block 2 gives `other` and `third` coins of their own."""

    FROM = 3

    def setUp(self) -> None:
        super().setUp()
        self.set(space, "BLOCK_SPACE_FROM_HEIGHT", self.FROM)
        self.set(chain_node, "SEAL_EMPTY_BLOCKS", True)
        self.other = self.store.create("other").address
        self.third = self.store.create("third").address
        for i, a in enumerate((self.other, self.third)):
            chain_node.tx_send(self.transfer("payer", a, atoms=20 * COIN, fee=OLD, nonce=i))
        seal()
        self.fee = chain_node.pending_work()["transfer_fee_atoms"]

    def set(self, target, name: str, value) -> None:
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def address(self, who: str) -> str:
        return self.store.get(label=who).address

    def nonce(self, who: str) -> int:
        return chain_node.wallet_nonce(self.address(who))["next_nonce"]

    def transfer(self, who: str, to: str, atoms: int = 1000, fee: int | None = None, nonce: int | None = None, **kw):
        return build_signed_transfer(
            keypair=self.store.keypair(who), from_address=self.address(who), to_address=to, atoms=atoms,
            fee_atoms=self.fee if fee is None else fee, nonce=self.nonce(who) if nonce is None else nonce, **kw)

    def send(self, who: str, **kw):
        tx = self.transfer(who, self.miner, **kw)
        chain_node.tx_send(tx)
        return tx

    def job(self, who: str = "payer", burn: int = 5_000, nonce: int | None = None):
        req = work(self.miner, units=100)
        req.payment = self.transfer(who, self.miner, atoms=20_000, fee=burn, nonce=nonce)
        chain_node.submit_work(req)
        return req

    def lock(self, atoms: int = COIN, fee: int | None = None, secret: bytes = b"s" * 32, blocks: int = 20):
        tx = build_lock(keypair=self.store.keypair("payer"), from_address=self.payer, to_address=self.other, atoms=atoms,
                        hash_hex=hashlib.sha256(secret).hexdigest(), nonce=self.nonce("payer"),
                        expiry_height=chain_node._blocks[-1]["height"] + 1 + blocks, fee_atoms=self.fee if fee is None else fee)
        chain_node.htlc_lock(tx)
        return tx

    def refused(self, call, *args, why: str = "fee") -> None:
        with self.assertRaises(HTTPException) as e:
            call(*args)
        self.assertIn(why, str(e.exception.detail))

    @staticmethod
    def txids(block: dict) -> list[str]:
        return [chain_node._entry_txid(t) for t in block["tx"][1:]]

    @staticmethod
    def jobs(block: dict) -> list[str]:
        return [e["job_id"] for e in block["pouw"]["work"]]

    def link_ok(self, block: dict) -> bool:
        return chain_node._link_ok(chain_node._blocks[block["height"] - 1], block)


class FeeTests(SpaceEnv):
    def test_a_transfer_pays_for_its_size(self) -> None:
        tx = self.transfer("payer", self.miner)
        due = space.fee_for(space.size(tx.model_dump()))
        self.assertGreater(due, 1_000_000)
        self.assertLess(due, self.fee)
        self.refused(chain_node.tx_send, self.transfer("payer", self.miner, fee=due - 1000))
        self.refused(chain_node.tx_send, self.transfer("payer", self.miner, fee=OLD))
        ok = self.send("payer", fee=due + 1000)  # its size varies by a few bytes with the time
        self.assertEqual(self.txids(seal()), [ok.txid])

    def test_the_stated_fee_is_enough_for_the_largest_of_every_kind(self) -> None:
        key, big = self.store.keypair("payer"), 2**53
        h = "ab" * 32
        for tx in (
            self.transfer("payer", self.miner, atoms=big, fee=big, nonce=big, memo='"' * MAX_MEMO_CHARS, job_commitment=h),
            build_lock(keypair=key, from_address=self.payer, to_address=self.miner, atoms=big, hash_hex=h,
                       expiry_height=big, nonce=big, fee_atoms=big),
            build_signed_bond(keypair=key, from_address=self.payer, kind="unbond", atoms=big, nonce=big, fee_atoms=big),
            build_claim(keypair=key, lock_id=h, preimage=secrets.token_bytes(32), fee_atoms=big),
            build_release(keypair=key, lock_id=h, fee_atoms=big),
            build_refund(keypair=key, lock_id=h, fee_atoms=big),
        ):
            self.assertLessEqual(space.size(tx.model_dump()), space.USUAL_BYTES, type(tx).__name__)
        self.assertEqual(self.fee, space.fee_for(space.USUAL_BYTES))

    def test_deposits_and_swaps_pay_it_too(self) -> None:
        bond = lambda fee: build_signed_bond(keypair=self.store.keypair("payer"), from_address=self.payer,  # noqa: E731
                                             kind="bond", atoms=COIN, nonce=self.nonce("payer"), fee_atoms=fee)
        self.refused(chain_node.bond_send, bond(OLD))
        chain_node.bond_send(bond(self.fee))
        with self.assertRaises(HTTPException):
            self.lock(fee=OLD)
        with self.assertRaises(HTTPException) as e:
            self.lock(atoms=self.fee)  # nothing would be left after settling
        self.assertIn("to settle it", str(e.exception.detail))
        lock = self.lock(atoms=self.fee + 1)
        self.assertEqual(len(self.txids(seal())), 2)
        claim = lambda fee: build_claim(keypair=self.store.keypair("other"), lock_id=lock.txid,  # noqa: E731
                                        preimage=b"s" * 32, fee_atoms=fee)
        self.refused(chain_node.htlc_claim, claim(OLD))
        chain_node.htlc_claim(claim(self.fee))
        seal()
        self.assertEqual(chain_node._htlcs[lock.txid]["state"], "claimed")

    def test_a_jobs_payment_burns_for_its_job_only(self) -> None:
        self.assertLess(5_000, self.fee)
        req = self.job(burn=5_000)
        self.assertEqual(self.jobs(seal()), [req.commitment.job_id])

    def test_a_payment_held_for_a_running_job_is_exempt_as_well(self) -> None:
        pay = self.bound(self.miner, nonce=self.nonce("payer"))
        hold(pay)
        self.assertIn(pay.txid, chain_node._held)

    def test_a_block_with_a_cheap_spend_is_refused(self) -> None:
        key, n = self.store.keypair("payer"), self.nonce("payer")
        block = seal()
        chain_node._blocks[:] = [chain_node._blocks[i] for i in range(3)]
        for name, tx in {
            "transfer": self.transfer("payer", self.miner, fee=OLD, nonce=n),
            "bond": build_signed_bond(keypair=key, from_address=self.payer, kind="bond", atoms=COIN, nonce=n, fee_atoms=OLD),
            "htlc_lock": build_lock(keypair=key, from_address=self.payer, to_address=self.other, atoms=COIN,
                                    hash_hex="ab" * 32, expiry_height=30, nonce=n, fee_atoms=OLD),
        }.items():
            forged = {**copy.deepcopy(block), "tx": [block["tx"][0], {"coinbase": False, name: tx.model_dump()}]}
            with chain_node._chain_lock:
                chain_node._rebuild_state_locked()
                with self.assertRaises(ValueError) as e:
                    chain_node._apply_block_locked(copy.deepcopy(forged))
                self.assertIn("below minimum", str(e.exception), name)
                chain_node._rebuild_state_locked()
                with mock.patch.object(space, "BLOCK_SPACE_FROM_HEIGHT", OFF):
                    chain_node._apply_block_locked(copy.deepcopy(forged))

    def test_a_block_with_a_lock_too_small_to_settle_is_refused(self) -> None:
        for atoms, ok in ((self.fee, False), (self.fee + 1, True)):
            tx = build_lock(keypair=self.store.keypair("payer"), from_address=self.payer, to_address=self.other,
                            atoms=atoms, hash_hex="ab" * 32, expiry_height=30, nonce=2, fee_atoms=self.fee)
            if ok:
                chain_node._apply_lock_locked(tx, 3)
            else:
                with self.assertRaisesRegex(ValueError, "to settle it"):
                    chain_node._apply_lock_locked(tx, 3)

    def test_a_cheap_transfer_queued_before_the_start_is_dropped(self) -> None:
        with mock.patch.object(space, "BLOCK_SPACE_FROM_HEIGHT", OFF):
            self.send("payer", fee=OLD)
        self.assertEqual(self.txids(seal()), [])
        self.assertFalse(chain_node._mempool)

    def test_a_small_lock_from_before_the_start_can_still_be_settled(self) -> None:
        self.set(space, "BLOCK_SPACE_FROM_HEIGHT", 5)
        early = self.lock(atoms=OLD + 1, fee=OLD)
        seal(2)
        claim = build_claim(keypair=self.store.keypair("other"), lock_id=early.txid, preimage=b"s" * 32, fee_atoms=OLD)
        chain_node.htlc_claim(claim)
        self.assertEqual(self.txids(seal()), [claim.txid])


class RoomTests(SpaceEnv):
    def fit(self, name: str, tx_bytes: int) -> None:
        self.set(space, name, tx_bytes)

    def test_whoever_pays_most_goes_first_and_the_rest_wait(self) -> None:
        self.fit("MAX_SPEND_BYTES", 23_000)  # two transfers
        low = self.send("payer")
        high = self.send("other", fee=3 * self.fee)
        mid = self.send("third", fee=2 * self.fee)
        self.assertEqual(self.txids(seal()), [high.txid, mid.txid])
        self.assertEqual(self.txids(seal()), [low.txid])

    def test_an_address_own_spends_stay_in_order(self) -> None:
        self.fit("MAX_SPEND_BYTES", 23_000)
        first = self.send("payer")
        second = self.send("payer", fee=9 * self.fee)
        other = self.send("other", fee=2 * self.fee)
        self.assertEqual(self.txids(seal()), [other.txid, first.txid])
        self.assertEqual(self.txids(seal()), [second.txid])

    def test_a_full_block_of_transfers_leaves_room_for_jobs(self) -> None:
        self.fit("MAX_SPEND_BYTES", 12_000)
        plain = [self.send("other", fee=5 * self.fee), self.send("third", fee=5 * self.fee)]
        req = self.job()
        block = seal()
        self.assertEqual(self.jobs(block), [req.commitment.job_id])
        self.assertEqual(len(self.txids(block)), 2)
        self.assertIn(self.txids(seal())[0], [t.txid for t in plain])

    def test_what_a_job_payment_waits_for_goes_first(self) -> None:
        self.fit("MAX_SPEND_BYTES", 12_000)  # one transfer
        ahead = self.send("payer")
        rich = self.send("other", fee=9 * self.fee)
        req = self.job("payer")
        block = seal()
        self.assertEqual(self.txids(block), [ahead.txid, req.payment.txid])
        self.assertEqual(self.jobs(block), [req.commitment.job_id])
        self.assertEqual(self.txids(seal()), [rich.txid])

    def test_unpaid_jobs_that_do_not_fit_wait_too(self) -> None:
        self.set(chain_node, "FEE_REQUIRED_FROM_HEIGHT", OFF)
        ids = []
        for _ in range(2):
            req = work(self.miner, units=100)
            chain_node.submit_work(req)
            ids.append(req.commitment.job_id)
        self.fit("MAX_JOB_BYTES", space.size(chain_node._pending_work[0]) + 100)
        self.assertEqual([self.jobs(seal()), self.jobs(seal())], [ids[:1], ids[1:]])

    def test_a_job_that_does_not_fit_waits_with_its_payment(self) -> None:
        one = self.job("payer", burn=5_000)
        size = space.size(chain_node._pending_work[0]) + space.size(one.payment.model_dump())
        self.fit("MAX_JOB_BYTES", size + 2_000)
        after = self.send("payer")  # its nonce follows the waiting payment's
        two = self.job("other", burn=50_000)
        before = chain_node._balances[self.payer]
        block = seal()
        self.assertEqual(self.jobs(block), [two.commitment.job_id])
        self.assertEqual(self.txids(block), [two.payment.txid])
        self.assertEqual(chain_node._balances[self.payer], before)
        block = seal()
        self.assertEqual(self.jobs(block), [one.commitment.job_id])
        self.assertEqual(self.txids(block), [one.payment.txid, after.txid])
        self.assertFalse(chain_node._pending_work or chain_node._mempool)

    def test_settlements_have_room_of_their_own_and_claims_go_first(self) -> None:
        locks = [self.lock(secret=bytes([i]) * 32) for i in range(3)]
        seal()
        self.fit("MAX_SETTLE_BYTES", 23_000)
        self.fit("MAX_SPEND_BYTES", 12_000)
        key = self.store.keypair("other")
        free = build_release(keypair=key, lock_id=locks[0].txid, fee_atoms=9 * self.fee)
        chain_node.htlc_release(free)
        claims = [build_claim(keypair=key, lock_id=locks[i].txid, preimage=bytes([i]) * 32, fee_atoms=i * self.fee) for i in (1, 2)]
        for c in claims:
            chain_node.htlc_claim(c)
        plain = self.send("third")
        self.assertEqual(self.txids(seal()), [plain.txid, claims[1].txid, claims[0].txid])
        self.assertEqual(self.txids(seal()), [free.txid])

    def test_an_overfull_block_is_refused(self) -> None:
        lock = self.lock()
        seal()
        self.send("other")
        self.job()
        chain_node.htlc_claim(build_claim(keypair=self.store.keypair("other"), lock_id=lock.txid,
                                          preimage=b"s" * 32, fee_atoms=self.fee))
        block = seal()
        self.assertTrue(self.link_ok(block))
        sizes = [space.size(next(iter(v for k, v in t.items() if k != "coinbase"))) for t in block["tx"][1:]]
        rooms = {"MAX_SPEND_BYTES": space.size(next(t["transfer"] for t in block["tx"][1:] if t.get("transfer", {}).get("from_address") == self.other)),
                 "MAX_SETTLE_BYTES": space.size(next(t["htlc_claim"] for t in block["tx"][1:] if "htlc_claim" in t))}
        rooms["MAX_JOB_BYTES"] = sum(sizes) - sum(rooms.values()) + sum(map(space.size, block["pouw"]["work"]))
        for name, used in rooms.items():
            with mock.patch.object(space, name, used):
                self.assertTrue(self.link_ok(block), name)
            with mock.patch.object(space, name, used - 1):
                self.assertFalse(self.link_ok(block), name)
                with mock.patch.object(space, "BLOCK_SPACE_FROM_HEIGHT", OFF):
                    self.assertTrue(self.link_ok(block), name)

    def test_junk_in_a_transfer_is_refused(self) -> None:
        self.send("other")
        block = copy.deepcopy(seal())
        block["tx"][1]["transfer"]["junk"] = "x" * 1000
        block["hash"] = chain_node._block_hash(block["height"], chain_node._blocks[block["height"] - 1]["hash"],
                                               block["pouw"]["work_root"], chain_node.tx_root(block["tx"]), block["time"])
        self.assertFalse(self.link_ok(block))
        with mock.patch.object(space, "BLOCK_SPACE_FROM_HEIGHT", OFF):
            self.assertTrue(self.link_ok(block))

    def test_a_replay_a_sync_and_a_reorg(self) -> None:
        self.fit("MAX_SPEND_BYTES", 23_000)
        lock = self.lock()
        for i in range(3):
            self.send("other", fee=self.fee + i)
        self.job("third")
        seal(2)
        chain_node.htlc_claim(build_claim(keypair=self.store.keypair("other"), lock_id=lock.txid,
                                          preimage=b"s" * 32, fee_atoms=self.fee))
        seal(2)
        state = (dict(chain_node._balances), dict(chain_node._nonces))
        blocks = [copy.deepcopy(chain_node._blocks[i]) for i in range(len(chain_node._blocks))]
        with chain_node._chain_lock:
            chain_node._rebuild_state_locked()
        self.assertEqual((dict(chain_node._balances), dict(chain_node._nonces)), state)
        _reset()
        chain_node._extend_locked(blocks[1:])
        self.assertEqual((dict(chain_node._balances), dict(chain_node._nonces)), state)

    def test_a_job_and_its_cheap_payment_come_back_after_a_reorg(self) -> None:
        req = self.job()
        block = copy.deepcopy(seal())
        with chain_node._chain_lock:
            pools = chain_node._pools_locked()
            chain_node._blocks[:] = [chain_node._blocks[i] for i in range(3)]
            chain_node._rebuild_state_locked()
            chain_node.validator.seen_job_ids.discard(req.commitment.job_id)
            chain_node._requeue_locked(pools, [block])
        self.assertIn(req.payment.txid, chain_node._mempool)


class OffTests(SpaceEnv):
    FROM = OFF

    def test_off_nothing_changes_and_nothing_shows(self) -> None:
        names = {"BLOCK_SPACE_FROM_HEIGHT", *space.SETTINGS}
        self.assertFalse(names & set(chain_node.consensus_settings()))
        self.assertEqual(self.fee, OLD)
        self.set(space, "MAX_SPEND_BYTES", 1)
        self.set(space, "MAX_JOB_BYTES", 1)
        self.send("other", fee=OLD)
        self.job()
        self.assertEqual(len(self.txids(seal())), 2)

    def test_published_once_set(self) -> None:
        with mock.patch.object(space, "BLOCK_SPACE_FROM_HEIGHT", 9):
            shown = chain_node.consensus_settings()
        self.assertEqual(shown["BLOCK_SPACE_FROM_HEIGHT"], "9")
        self.assertLessEqual(set(space.SETTINGS), set(shown))


class SenderTests(unittest.TestCase):
    def test_the_fee_a_wallet_uses(self) -> None:
        self.assertEqual(transfer_fee({"transfer_fee_atoms": 7, "min_tx_fee_atoms": 5}), 7)
        self.assertEqual(transfer_fee({"min_tx_fee_atoms": 5}), 5)  # a node from before
        self.assertEqual(transfer_fee({}), OLD)
        client = mock.Mock()
        client.get.return_value.json.return_value = {"transfer_fee_atoms": 7}
        self.assertEqual(fetch_transfer_fee(client, "http://c"), 7)
        client.get.side_effect = OSError
        self.assertEqual(fetch_transfer_fee(client, "http://c"), OLD)


if __name__ == "__main__":
    unittest.main()
