"""Blocks without jobs (docs/BLOCKS-WITHOUT-JOBS.md).

A quiet chain keeps sealing: blocks without jobs mint nothing, confirm
transactions and move every deadline that counts blocks, and leave the
economics (burn floor, emission, bootstrap, validator pool) where they were.
Fork choice compares work, so a run of them can't replace a chain with work.
"""

from __future__ import annotations

import copy
import hashlib
import secrets
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from chain import node as chain_node
from chain.burn_floor import WorkWindow
from chain.committee import ValidatorWindow
from chain.emission import reward_atoms
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer
from wallet.htlc import build_lock, build_refund

from test_block_rate import _reset, tip_time, work
from test_follower import _Resp

INTERVAL = chain_node.BLOCK_INTERVAL_S


def empty() -> dict:
    block = chain_node.seal_block(now=tip_time() + INTERVAL)
    assert block is not None and block["pouw"]["work"] == [], block
    return block


class _Env(unittest.TestCase):
    def setUp(self) -> None:
        _reset()
        chain_node.AUTO_SEAL = False
        self._saved = (chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.SEAL_EMPTY_BLOCKS,
                       chain_node.MAX_BLOCKS_PER_REQUEST)
        chain_node.SEAL_EMPTY_BLOCKS = True
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.alice = self.store.create("alice").address
        self.bob = self.store.create("bob").address

    def tearDown(self) -> None:
        (chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.SEAL_EMPTY_BLOCKS,
         chain_node.MAX_BLOCKS_PER_REQUEST) = self._saved
        _reset()
        self.tmp.cleanup()

    def worked(self, addr: str | None = None, units: int = 100) -> dict:
        chain_node.submit_work(work(addr or self.alice, units=units))
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        assert block is not None and block["pouw"]["work"], block
        return block

    def send(self, atoms: int, nonce: int, to: str | None = None) -> str:
        tx = build_signed_transfer(keypair=self.store.keypair("alice"), from_address=self.alice,
                                   to_address=to or self.bob, atoms=atoms, nonce=nonce, fee_atoms=1000)
        chain_node.tx_send(tx)
        return tx.txid

    def replays(self) -> bool:
        """Every block of the live chain passes the same checks a peer runs."""
        blocks = list(chain_node._blocks)
        return chain_node._replay(blocks[1:], 0)[-1]["hash"] == blocks[-1]["hash"]


class SealingTests(_Env):
    def test_a_transfer_confirms_without_any_job(self) -> None:
        self.worked()
        txid = self.send(5_000, nonce=0)
        block = empty()
        self.assertEqual(block["tx"][0]["value_atoms"], 0)
        self.assertEqual(block["tx"][0]["outputs"], [])
        self.assertEqual(block["tx"][1]["transfer"]["txid"], txid)
        self.assertEqual(chain_node._balances[self.bob], 5_000)
        self.assertTrue(self.replays())

    def test_a_heartbeat_seals_with_nothing_waiting(self) -> None:
        for _ in range(3):
            block = empty()
            self.assertEqual(len(block["tx"]), 1)  # the zero coinbase only
        self.assertEqual(chain_node._blocks[-1]["height"], 3)
        self.assertEqual(sum(chain_node._balances.values()), 0)
        self.assertTrue(self.replays())

    def test_still_one_block_per_interval(self) -> None:
        empty()
        self.assertIsNone(chain_node.seal_block(now=tip_time() + INTERVAL - 1))

    def test_a_block_without_jobs_that_mints_is_refused(self) -> None:
        self.worked()
        block = empty()
        prev = chain_node._blocks[-2]
        self.assertTrue(chain_node._link_ok(prev, block))
        forged = copy.deepcopy(block)
        forged["tx"][0]["value_atoms"] = reward_atoms(2)
        forged["tx"][0]["outputs"] = [{"address": self.alice, "value_atoms": reward_atoms(2), "work_units": 0}]
        forged["hash"] = chain_node._block_hash(forged["height"], prev["hash"], forged["pouw"]["work_root"],
                                                chain_node.tx_root(forged["tx"]), int(forged["time"]),
                                                forged.get("salt", ""))
        self.assertFalse(chain_node._link_ok(prev, forged))

    def test_a_swap_refund_comes_due_on_a_quiet_chain(self) -> None:
        """The reason for all this: a lock's expiry is a height, and heights keep coming."""
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 10**9
        self.worked()  # alice earns coins
        secret = secrets.token_bytes(32)
        lock = build_lock(keypair=self.store.keypair("alice"), from_address=self.alice, to_address=self.bob,
                          atoms=1_000_000, hash_hex=hashlib.sha256(secret).hexdigest(),
                          expiry_height=chain_node._blocks[-1]["height"] + 13, nonce=0, fee_atoms=1000)
        chain_node.htlc_lock(lock)
        empty()  # the lock confirms without a job
        self.assertEqual(chain_node._htlcs[lock.txid]["state"], "open")
        while chain_node._blocks[-1]["height"] + 1 < chain_node._htlcs[lock.txid]["expiry_height"]:
            empty()
        before = chain_node._balances[self.alice]
        chain_node.htlc_refund(build_refund(keypair=self.store.keypair("alice"), lock_id=lock.txid,
                                            fee_atoms=1000))
        empty()
        self.assertEqual(chain_node._htlcs[lock.txid]["state"], "refunded")
        self.assertEqual(chain_node._balances[self.alice], before + 1_000_000 - 1000)
        self.assertTrue(self.replays())


class EconomicsTests(_Env):
    def test_burn_floor_ignores_blocks_without_jobs(self) -> None:
        for units in (300, 500, 700):
            self.worked(units=units)
        median, floor = chain_node.median_work(), chain_node.burn_floor_per_unit(4)
        for _ in range(10):
            empty()
        self.assertEqual(chain_node.median_work(), median)
        self.assertEqual(chain_node.burn_floor_per_unit(chain_node._blocks[-1]["height"] + 1), floor)
        self.assertEqual(len(chain_node._work_window), 3)

    def test_emission_counts_blocks_with_jobs(self) -> None:
        self.worked()
        for _ in range(5):
            empty()
        block = self.worked()  # height 7, the second block with work
        self.assertEqual(block["height"], 7)
        self.assertEqual(block["tx"][0]["value_atoms"], reward_atoms(2))
        sup = chain_node.supply()
        self.assertEqual((sup["height"], sup["work_height"]), (7, 2))
        self.assertEqual(sup["scheduled_atoms"], reward_atoms(1) + reward_atoms(2))
        self.assertEqual(sup["minted_atoms"], sup["scheduled_atoms"])
        self.assertEqual(sup["next_block_reward_atoms"], reward_atoms(3))
        self.assertTrue(self.replays())

    def test_bootstrap_counts_blocks_with_jobs(self) -> None:
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 3  # the third block with work must be paid
        for _ in range(10):
            empty()  # a quiet launch: no free blocks used up
        self.assertFalse(chain_node.pending_work()["fees_required"])
        self.worked()
        self.worked()  # still free: work heights 1 and 2
        rules = chain_node.pending_work()
        self.assertEqual((rules["next_work_height"], rules["fees_required"]), (3, True))
        with self.assertRaises(chain_node.HTTPException) as cm:
            chain_node.submit_work(work(self.alice))
        self.assertEqual(cm.exception.status_code, 402)
        self.assertTrue(self.replays())

    def test_validators_do_not_age_out_on_a_quiet_chain(self) -> None:
        vw = ValidatorWindow(size=3)
        vw.push_block(chain_node._genesis)
        blocks = [self.worked(self.bob)] + [empty() for _ in range(10)]
        for b in blocks:
            vw.push_block(b)
        tip = blocks[-1]["height"]
        self.assertIn(self.bob, vw.weights_at(tip))
        for b in [self.worked() for _ in range(3)]:  # three blocks with work push it out
            vw.push_block(b)
        self.assertNotIn(self.bob, vw.weights_at(chain_node._blocks[-1]["height"]))

    def test_work_window_counts(self) -> None:
        w = WorkWindow(5)
        w.push_block({"height": 1, "pouw": {"work": []}})
        w.push_block({"height": 2, "pouw": {"work": [{"work_units": 40}, {"work_units": 2}]}})
        w.push_block({"height": 3, "pouw": {"work": []}})
        self.assertEqual((len(w), w.work_height, w.total_work), (1, 1, 42))
        c = w.copy()
        self.assertEqual((c.work_height, c.total_work), (1, 42))

    def test_a_replay_from_genesis_reads_its_own_window(self) -> None:
        """An empty replay window must not fall back to the live chain's."""
        for _ in range(3):
            empty()
        self.worked()
        blocks = list(chain_node._blocks)
        self.worked()
        self.worked()  # the live window is now ahead of the blocks replayed
        self.assertEqual(chain_node._replay(blocks[1:], 0)[-1]["hash"], blocks[-1]["hash"])

    def test_off_means_no_job_no_block(self) -> None:
        chain_node.SEAL_EMPTY_BLOCKS = False
        self.worked()
        self.send(5_000, nonce=0)
        self.assertIsNone(chain_node.seal_block(now=tip_time() + INTERVAL))
        self.assertIn(self.bob, {t.to_address for t in chain_node._mempool.values()})


class _Peer:
    """A node seen over HTTP: /health and /blocks with `limit` and `before`."""

    def __init__(self, blocks: list[dict], incremental: bool = False) -> None:
        self.blocks = blocks
        self.pages = 0  # full-chain pages served
        self.after_calls = 0
        self.incremental = incremental  # serves /blocks/after

    def get(self, url: str, params=None, timeout=None) -> _Resp:
        if url.endswith("/health"):
            work = WorkWindow(10, self.blocks[1:])
            return _Resp({"height": self.blocks[-1]["height"], "bestblockhash": self.blocks[-1]["hash"],
                          "chain_work": work.total_work})
        if url.endswith("/blocks/after") and self.incremental:
            self.after_calls += 1
            h, x = int(params["height"]), params["hash"]
            if not (0 <= h < len(self.blocks) and self.blocks[h]["hash"] == x):
                return _Resp({"found": False})
            return _Resp({"found": True, "blocks": self.blocks[h + 1:h + 1 + int(params["limit"])]})
        if url.endswith("/blocks"):
            self.pages += 1
            params = params or {}
            end = len(self.blocks) if params.get("before") is None else int(params["before"])
            picked = self.blocks[max(0, end - int(params.get("limit", 20))):end]
            return _Resp({"blocks": list(reversed(picked))})
        return _Resp({}, 404)


class ForkChoiceTests(_Env):
    """Two histories from one common block 1: whichever is built second is `remote`.

    The work here is unsigned, so fork choice is told to weigh it from height 0
    (on a real chain it counts from SIGNED_WORK_FROM_HEIGHT)."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(chain_node, "_fork_work_from", lambda: 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fork(self, build_local, build_remote) -> tuple[list[dict], list[dict]]:
        self.worked()
        common = list(chain_node._blocks)
        build_remote()
        remote = list(chain_node._blocks)
        chain_node._blocks[:] = common
        chain_node._rebuild_state_locked()
        build_local()
        return list(chain_node._blocks), remote

    def test_a_longer_run_of_empty_blocks_cannot_replace_work(self) -> None:
        local, remote = self.fork(lambda: (self.worked(), empty()),
                                  lambda: [empty() for _ in range(8)])
        done = chain_node._sync_from("http://peer", _Peer(remote))
        self.assertFalse(done["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], local[-1]["hash"])

    def test_equal_work_keeps_our_chain_however_long_theirs_is(self) -> None:
        """Blocks without jobs cost nothing: a longer run of them must not
        replace ours, or anyone could undo a transfer in one."""
        local, remote = self.fork(lambda: (self.send(5_000, 0), empty()),
                                  lambda: [empty() for _ in range(5)])
        self.assertEqual(chain_node._balances[self.bob], 5_000)
        self.assertFalse(chain_node._sync_from("http://peer", _Peer(remote))["synced"])
        self.assertEqual(chain_node._balances[self.bob], 5_000)

    def test_more_work_wins_even_when_shorter(self) -> None:
        local, remote = self.fork(lambda: [empty() for _ in range(6)], lambda: self.worked(self.bob))
        self.assertLess(len(remote), len(local))
        done = chain_node._sync_from("http://peer", _Peer(remote))
        self.assertTrue(done["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], remote[-1]["hash"])
        self.assertEqual(done["replaced"], 6)

    def test_a_chain_that_only_adds_empty_blocks_is_followed(self) -> None:
        self.worked()
        local = list(chain_node._blocks)
        for _ in range(4):
            empty()
        remote = list(chain_node._blocks)
        chain_node._blocks[:] = local
        chain_node._rebuild_state_locked()
        self.assertTrue(chain_node._sync_from("http://peer", _Peer(remote))["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], remote[-1]["hash"])

    def test_a_replaced_transfer_goes_back_to_the_mempool(self) -> None:
        txid = None

        def local() -> None:
            nonlocal txid
            txid = self.send(5_000, 0)
            empty()

        _, remote = self.fork(local, lambda: self.worked(self.bob))
        self.assertTrue(chain_node._sync_from("http://peer", _Peer(remote))["synced"])
        self.assertIn(txid, chain_node._mempool)
        empty()
        self.assertEqual(chain_node._balances[self.bob], reward_atoms(2) + 5_000)

    def test_sync_pages_back_past_one_request(self) -> None:
        self.worked()
        for _ in range(11):
            empty()
        remote = list(chain_node._blocks)
        _reset()
        chain_node.MAX_BLOCKS_PER_REQUEST = 5
        peer = _Peer(remote)
        self.assertTrue(chain_node._sync_from("http://peer", peer)["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], remote[-1]["hash"])
        self.assertEqual(peer.pages, 3)  # 13 blocks with genesis, 5 at a time

    def test_pages_with_a_gap_are_refused(self) -> None:
        self.worked()
        for _ in range(11):
            empty()
        remote = list(chain_node._blocks)
        _reset()
        chain_node.MAX_BLOCKS_PER_REQUEST = 5
        holed = _Peer(remote[:6] + remote[8:])  # heights 6 and 7 left out
        with self.assertRaises(chain_node.HTTPException) as cm:
            chain_node._sync_from("http://peer", holed)
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(chain_node._blocks[-1]["height"], 0)

    def test_follower_fetches_a_shorter_chain_with_more_work(self) -> None:
        local, remote = self.fork(lambda: [empty() for _ in range(6)], lambda: self.worked(self.bob))
        self.assertTrue(self.follow(remote)["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], remote[-1]["hash"])

    def follow(self, remote: list[dict]) -> dict:
        old = chain_node.UPSTREAM_URL, chain_node._consensus_checked
        chain_node.UPSTREAM_URL, chain_node._consensus_checked = "http://upstream", True
        try:
            return chain_node.follow_once(_Peer(remote))
        finally:
            chain_node.UPSTREAM_URL, chain_node._consensus_checked = old

    def test_a_follower_takes_its_upstreams_longer_same_work_fork(self) -> None:
        """The upstream lost its last blocks and sealed those heights again:
        its follower must not stay on the old ones (a 409 for good past the
        reorg limit)."""
        # A transfer makes ours differ (two empty blocks at one height and time hash the same).
        local, remote = self.fork(lambda: (self.send(5_000, 0), empty(), empty()),
                                  lambda: [empty() for _ in range(4)])
        self.assertNotEqual(local[2]["hash"], remote[2]["hash"])
        self.assertFalse(chain_node._sync_from("http://peer", _Peer(remote))["synced"])  # any other peer: no
        self.assertTrue(self.follow(remote)["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], remote[-1]["hash"])

    def test_a_follower_never_takes_a_lighter_chain_from_its_upstream(self) -> None:
        local, remote = self.fork(lambda: self.worked(), lambda: [empty() for _ in range(4)])
        self.assertFalse(self.follow(remote)["synced"])
        self.assertEqual(chain_node._blocks[-1]["hash"], local[-1]["hash"])

    def test_a_malformed_work_entry_is_a_400(self) -> None:
        local, remote = self.fork(lambda: empty(), lambda: self.worked(self.bob))
        bad = copy.deepcopy(remote)
        bad[-1]["pouw"]["work"][0]["work_units"] = "lots"
        with self.assertRaises(chain_node.HTTPException) as cm:
            chain_node._sync_from("http://peer", _Peer(bad))
        self.assertEqual(cm.exception.status_code, 400)

    def test_unsigned_work_carries_no_weight(self) -> None:
        """Before signed work, a job's units are unchecked: a made-up block
        claiming a huge amount must not outweigh anything."""
        local, remote = self.fork(lambda: (self.send(5_000, 0), empty(), empty()),
                                  lambda: self.worked(self.bob, units=10**9))
        with mock.patch.object(chain_node, "_fork_work_from", lambda: 10**12):
            self.assertFalse(chain_node._sync_from("http://peer", _Peer(remote))["synced"])
            self.assertEqual(chain_node._blocks[-1]["hash"], local[-1]["hash"])
            more = list(chain_node._blocks)
            empty()
            longer = list(chain_node._blocks)
            chain_node._blocks[:] = more
            chain_node._rebuild_state_locked()
            self.assertTrue(chain_node._sync_from("http://peer", _Peer(longer))["synced"])  # extending still works

    def test_health_publishes_work(self) -> None:
        self.worked(units=30)
        empty()
        h = chain_node.health()
        self.assertEqual((h["height"], h["work_height"], h["chain_work"]), (2, 1, 30))


if __name__ == "__main__":
    unittest.main()


class IncrementalSyncTests(ForkChoiceTests.__bases__[0]):
    """/blocks/after: a node that only falls behind fetches and checks just the new blocks."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(chain_node, "_fork_work_from", lambda: 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ahead(self, build) -> tuple[list[dict], list[dict]]:
        """(our chain, a peer's chain that adds `build()` on top of it)."""
        self.worked()
        ours = list(chain_node._blocks)
        build()
        theirs = list(chain_node._blocks)
        chain_node._blocks[:] = ours
        chain_node._rebuild_state_locked()
        return ours, theirs

    def state(self) -> tuple:
        return (dict(chain_node._balances), dict(chain_node._nonces), chain_node._work_window.work_height,
                chain_node._work_window.total_work, chain_node.median_work(),
                sorted(chain_node.validator.seen_job_ids))

    def test_only_the_new_blocks_are_fetched_and_the_state_matches_a_rebuild(self) -> None:
        _, theirs = self.ahead(lambda: (self.send(5_000, 0), empty(), self.worked(self.bob), empty()))
        peer = _Peer(theirs, incremental=True)
        done = chain_node._sync_from("http://peer", peer)
        self.assertTrue(done["synced"] and done["incremental"])
        self.assertEqual((done["added"], peer.pages), (3, 0))  # no full-chain page fetched
        self.assertEqual(chain_node._blocks[-1]["hash"], theirs[-1]["hash"])
        live = self.state()
        chain_node._rebuild_state_locked()
        self.assertEqual(self.state(), live)
        self.assertEqual(chain_node._balances[self.bob], reward_atoms(2) + 5_000)

    def test_a_transfer_the_new_blocks_hold_leaves_the_mempool(self) -> None:
        tx = build_signed_transfer(keypair=self.store.keypair("alice"), from_address=self.alice,
                                   to_address=self.bob, atoms=5_000, nonce=0, fee_atoms=1000)
        _, theirs = self.ahead(lambda: (chain_node.tx_send(tx), empty()))
        chain_node.tx_send(tx)  # it reached us too, still waiting here
        self.assertIn(tx.txid, chain_node._mempool)
        self.assertTrue(chain_node._sync_from("http://peer", _Peer(theirs, incremental=True))["synced"])
        self.assertNotIn(tx.txid, chain_node._mempool)
        empty()  # and the next block doesn't try to spend the nonce again
        self.assertEqual(chain_node._balances[self.bob], 5_000)

    def test_a_bad_new_block_changes_nothing(self) -> None:
        ours, theirs = self.ahead(lambda: (empty(), self.worked(self.bob)))
        theirs = copy.deepcopy(theirs)
        theirs[-1]["tx"][0]["value_atoms"] += 1  # mints one atom too many
        before = self.state()
        with self.assertRaises(chain_node.HTTPException) as cm:
            chain_node._sync_from("http://peer", _Peer(theirs, incremental=True))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(chain_node._blocks[-1]["hash"], ours[-1]["hash"])
        self.assertEqual(self.state(), before)

    def test_pages_of_new_blocks(self) -> None:
        _, theirs = self.ahead(lambda: [empty() for _ in range(12)])
        chain_node.MAX_BLOCKS_PER_REQUEST = 5
        peer = _Peer(theirs, incremental=True)
        done = chain_node._sync_from("http://peer", peer)
        self.assertEqual((done["added"], peer.after_calls, peer.pages), (12, 3, 0))  # 5 + 5 + 2
        self.assertEqual(chain_node._blocks[-1]["hash"], theirs[-1]["hash"])

    def test_a_first_sync_asks_for_small_pages(self) -> None:
        _, theirs = self.ahead(lambda: [empty() for _ in range(12)])
        asked: list[int] = []

        class Peer(_Peer):
            def get(self, url, params=None, **kw):
                asked.append(params["limit"])
                return super().get(url, params=params, **kw)

        with mock.patch.object(chain_node, "SYNC_PAGE_BLOCKS", 5):
            chain_node._sync_from("http://peer", Peer(theirs, incremental=True))
        self.assertEqual(asked, [5, 5, 5])
        self.assertLessEqual(chain_node.SYNC_PAGE_BLOCKS, 200)

    def test_a_tip_moved_by_another_sync_never_refetches_the_whole_chain(self) -> None:
        _, theirs = self.ahead(lambda: [empty() for _ in range(12)])

        class Peer(_Peer):
            moved = False

            def get(self, url, params=None, **kw):
                got = super().get(url, params=params, **kw)
                if not self.moved:  # another peer's sync lands while this page is on its way
                    self.moved = True
                    with chain_node._chain_lock:
                        chain_node._extend_locked(theirs[len(chain_node._blocks):][:3])
                return got

        peer = Peer(theirs, incremental=True)
        done = chain_node._sync_from("http://peer", peer)
        self.assertEqual((done["added"], peer.pages), (9, 0))
        self.assertEqual(chain_node._blocks[-1]["hash"], theirs[-1]["hash"])

    def test_two_syncs_fetch_each_block_once(self) -> None:
        _, theirs = self.ahead(lambda: [empty() for _ in range(12)])
        peers = [_Peer(theirs, incremental=True) for _ in range(2)]
        with mock.patch.object(chain_node, "SYNC_PAGE_BLOCKS", 3):
            threads = [threading.Thread(target=chain_node._sync_from, args=(f"http://p{i}", p))
                       for i, p in enumerate(peers)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)
        self.assertEqual(chain_node._blocks[-1]["hash"], theirs[-1]["hash"])
        self.assertEqual(sum(p.pages for p in peers), 0)
        # 4 full pages, and one empty answer each to learn there is no more
        self.assertLessEqual(sum(p.after_calls for p in peers), 6)

    def test_a_stalled_peer_does_not_hold_up_another(self) -> None:
        _, theirs = self.ahead(lambda: [empty() for _ in range(4)])
        with mock.patch.object(chain_node, "SYNC_TURN_S", 0.05), chain_node._extend_turn:
            done = chain_node._sync_from("http://peer", _Peer(theirs, incremental=True))
        self.assertEqual(done["added"], 4)
        self.assertFalse(chain_node._extend_turn.locked())

    def test_a_fork_falls_back_to_the_full_sync(self) -> None:
        self.worked()
        common = list(chain_node._blocks)
        self.worked(self.bob)
        theirs = list(chain_node._blocks)
        chain_node._blocks[:] = common
        chain_node._rebuild_state_locked()
        self.send(5_000, 0)
        empty()  # ours: no work since the split; theirs has some
        peer = _Peer(theirs, incremental=True)
        done = chain_node._sync_from("http://peer", peer)
        self.assertTrue(done["synced"])
        self.assertNotIn("incremental", done)
        self.assertGreater(peer.pages, 0)
        self.assertEqual(chain_node._blocks[-1]["hash"], theirs[-1]["hash"])

    def test_served_route(self) -> None:
        self.worked()
        empty()
        tip = chain_node._blocks[1]
        got = chain_node.blocks_after(height=1, hash=tip["hash"], limit=10)
        self.assertEqual((got["found"], [b["height"] for b in got["blocks"]]), (True, [2]))
        self.assertFalse(chain_node.blocks_after(height=1, hash="00" * 32)["found"])
        self.assertFalse(chain_node.blocks_after(height=99, hash=tip["hash"])["found"])

    def test_the_log_holds_the_new_blocks(self) -> None:
        _, theirs = self.ahead(lambda: [empty() for _ in range(3)])
        log = Path(self.tmp.name) / "chain.jsonl"
        chain_node._rewrite_log_locked(log)
        with mock.patch.object(chain_node, "CHAIN_DATA", str(log)):
            chain_node._sync_from("http://peer", _Peer(theirs, incremental=True))
            _reset()
            self.assertEqual(chain_node.load_chain(log)["height"], theirs[-1]["height"])
