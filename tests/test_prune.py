"""Smaller blocks: the compressed block log, and dropping old signatures behind a checkpoint."""

from __future__ import annotations

import copy
import shutil
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

import chain.committee as committee_mod
from chain import node as chain_node
from chain.committee import is_pruned, proof_hash, prune_entry, pruned_entry_ok

from test_validator_econ import JUNK, EconEnv, _set


class PruneEnv(EconEnv):
    """EconEnv (blocks 1-3) plus signed work to height 12. Block 4 holds a junk job its committee
    approved, and block 6 settles the audit that slashes them. With short windows (3 blocks) and a
    checkpoint at 10, blocks up to 7 may be pruned."""

    def setUp(self) -> None:
        super().setUp()
        self.extra = (_set("DISPUTE_WINDOW_BLOCKS", 3) + _set("PAY_HOLD_BLOCKS", 3)
                      + _set("SPOT_REVEAL_BLOCKS", 1))
        for p in self.extra:
            p.start()
        self._data = chain_node.CHAIN_DATA
        self.log = Path(self.tmp.name) / "chain.jsonl.gz"
        chain_node.CHAIN_DATA = str(self.log)

        job, result, c = self.signed_job(text=JUNK)
        self.seal()  # 4
        self.signed_job()
        self.seal()  # 5
        info = chain_node.audit_committee(4, job.job_id, self.payer)
        votes = [self.judges[a].audit(job, result, self.payer) for a in info["panel"]["candidates"]]
        chain_node.submit_dispute({"kind": "audit", "job_height": 4, "job_id": job.job_id,
                                   "beneficiary": self.payer, "pool_height": info["pool_height"],
                                   "votes": committee_mod.compact_votes(votes)})
        self.slashed = sorted(c.candidates)
        for _ in range(7):  # 6 (settles the dispute) .. 12
            self.signed_job()
            self.seal()
        self.assertEqual(chain_node._blocks[-1]["height"], 12)
        self.assertTrue(any(t.get("dispute") for t in chain_node._blocks[6]["tx"]))
        with chain_node._chain_lock:
            chain_node._rewrite_log_locked()  # blocks 1-3 were sealed before the log was set
        self.checkpoint({10: chain_node._blocks[10]["hash"]})

    def tearDown(self) -> None:
        chain_node.CHAIN_DATA = self._data
        for p in reversed(self.extra):  # a setting patched twice unwinds to its real value
            p.stop()
        super().tearDown()

    def checkpoint(self, points: dict[int, str]) -> None:
        p = mock.patch.object(chain_node, "CHECKPOINTS", points)
        p.start()
        self.extra.append(p)

    def state(self) -> tuple:
        return (dict(chain_node._balances), dict(chain_node._bonds), list(chain_node._unbonding),
                [b["hash"] for b in chain_node._blocks])


class CompressedLogTests(PruneEnv):
    def test_a_gz_log_reloads_and_is_about_half_the_size(self) -> None:
        before = self.state()
        plain = sum(len(chain_node._log_bytes(b, False)) for b in chain_node._blocks[1:])
        self.assertLess(self.log.stat().st_size, plain * 0.6)
        self.signed_job()
        self.seal()  # appended as one more gzip member
        self.assertEqual(chain_node.load_chain(self.log), {"height": 13, "dropped": 0})
        self.assertEqual(self.state()[3][:13], before[3])

    def test_a_torn_tail_is_cut_and_the_log_stays_appendable(self) -> None:
        whole = self.log.read_bytes()
        last = chain_node._log_bytes(chain_node._blocks[-1], True)
        self.assertTrue(whole.endswith(last))
        self.log.write_bytes(whole[: -len(last) // 2])  # block 12 half written
        self.assertEqual(chain_node.load_chain(self.log), {"height": 11, "dropped": 1})
        self.assertEqual(len(list(self.log.parent.glob("chain.jsonl.rejected-*.gz"))), 1)
        self.signed_job()
        self.seal()
        self.assertEqual(chain_node.load_chain(self.log), {"height": 12, "dropped": 0})

    def test_a_plain_log_still_works(self) -> None:
        plain = Path(self.tmp.name) / "chain.jsonl"
        chain_node.CHAIN_DATA = str(plain)
        with chain_node._chain_lock:
            chain_node._rewrite_log_locked()
        self.assertEqual(len(plain.read_text(encoding="utf-8").splitlines()), 12)
        self.assertEqual(chain_node.load_chain(plain), {"height": 12, "dropped": 0})


class PruneTests(PruneEnv):
    def test_pruning_an_entry_keeps_its_proof_hash(self) -> None:
        entry = chain_node._blocks[8]["pouw"]["work"][0]
        small = prune_entry(entry)
        self.assertTrue(is_pruned(small) and pruned_entry_ok(small))
        self.assertEqual(proof_hash(small), proof_hash(entry))
        self.assertEqual(small["job_kind"], "text")
        self.assertNotIn("miner_sig", small)
        self.assertEqual([sorted(v) for v in small["votes"]], [["accept", "validator_id"]] * 3)
        self.assertLess(len(str(small)), len(str(entry)) // 20)
        # Anything left of a signature next to the hash would be covered by nothing.
        self.assertFalse(pruned_entry_ok({**small, "miner_sig": entry["miner_sig"]}))
        self.assertFalse(pruned_entry_ok({**small, "sigs_hash": "zz"}))
        # The hash still covers who voted and how.
        flipped = copy.deepcopy(small)
        flipped["votes"][0]["accept"] = False
        self.assertNotEqual(proof_hash(flipped), proof_hash(small))

    def test_nothing_is_pruned_without_a_checkpoint(self) -> None:
        self.checkpoint({})
        self.assertEqual(chain_node.prune_proofs(), {"pruned_jobs": 0, "upto": 0})
        self.assertFalse(any(chain_node._has_pruned(b) for b in chain_node._blocks[1:]))

    def test_pruned_chain_keeps_hashes_and_balances_and_reloads(self) -> None:
        before = self.state()
        size = self.log.stat().st_size
        done = chain_node.prune_proofs()
        self.assertEqual(done, {"pruned_jobs": 4, "upto": 7})  # blocks 4-7; 1-3 hold unsigned work
        self.assertEqual(chain_node.prune_proofs()["pruned_jobs"], 0)
        self.assertLess(self.log.stat().st_size, size * 0.75)
        for b in chain_node._blocks[4:8]:
            self.assertTrue(all(is_pruned(e) for e in b["pouw"]["work"]))
            self.assertTrue(all(e.get("job_kind") == "text" for e in b["pouw"]["work"]))
        for b in chain_node._blocks[8:]:
            self.assertTrue(all("miner_sig" in e for e in b["pouw"]["work"]))
        self.assertEqual(chain_node.load_chain(self.log), {"height": 12, "dropped": 0})
        self.assertEqual(self.state(), before)  # the dispute in block 6 still slashed the same three
        for a in self.slashed:
            self.assertNotIn(a, chain_node._bonds)
        # New work still seals on top, and a dispute can't cite a pruned job.
        self.signed_job()
        self.seal()
        job_id = chain_node._blocks[7]["pouw"]["work"][0]["job_id"]
        err, _ = chain_node._check_dispute(
            {"kind": "audit", "job_height": 7, "job_id": job_id, "beneficiary": self.payer, "pool_height": 12,
             "votes": []}, 9)
        self.assertIn("pruned", err)

    def test_pruned_blocks_are_refused_without_the_checkpoint(self) -> None:
        chain_node.prune_proofs()
        kept = Path(self.tmp.name) / "kept.gz"
        shutil.copy2(self.log, kept)
        hash5 = chain_node._blocks[5]["hash"]
        self.checkpoint({})  # a node that pins nothing
        self.assertEqual(chain_node.load_chain(self.log), {"height": 3, "dropped": 9})
        # A checkpoint below some of the pruned blocks covers only those up to it.
        shutil.copy2(kept, self.log)
        self.checkpoint({5: hash5})
        self.assertEqual(chain_node.load_chain(self.log), {"height": 5, "dropped": 7})

    def test_a_changed_pruned_block_is_refused(self) -> None:
        chain_node.prune_proofs()
        blocks = copy.deepcopy(chain_node._blocks[1:])
        self.assertEqual(chain_node._replay_anchored(blocks)[-1]["height"], 12)
        voted = {v["validator_id"] for v in blocks[4]["pouw"]["work"][0]["votes"]}
        other = next(a for a in self.judges if a not in voted)
        blocks[4]["pouw"]["work"][0]["votes"][0]["validator_id"] = other  # block 5: someone else "voted"
        self.assertEqual(chain_node._replay_anchored(blocks)[-1]["height"], 3)  # and block 4 has no anchor now
        # A chain cut before its checkpoint: the pruned blocks it holds are not trusted either.
        short = copy.deepcopy(chain_node._blocks[1:9])
        self.assertEqual(chain_node._replay_anchored(short)[-1]["height"], 3)

    def test_paged_sync_waits_for_the_checkpoint_that_covers_pruned_blocks(self) -> None:
        from test_blocks_without_jobs import _Peer

        before = self.state()
        chain_node.prune_proofs()
        peer = _Peer(copy.deepcopy(chain_node._blocks), incremental=True)
        chain_node.CHAIN_DATA = ""

        def restart_at_3() -> None:
            with chain_node._chain_lock:
                chain_node._blocks[:] = chain_node._blocks[:4]
                chain_node._rebuild_state_locked()

        with mock.patch.object(chain_node, "SYNC_PAGE_BLOCKS", 2):
            restart_at_3()
            self.assertTrue(chain_node._sync_from("http://peer", peer)["synced"])
            self.assertEqual(self.state(), before)
            self.assertEqual(peer.pages, 0)  # page by page, not the whole chain
            restart_at_3()
            self.checkpoint({})  # nothing vouches for the pruned blocks now
            with self.assertRaises(HTTPException):
                chain_node._sync_from("http://peer", peer)
            self.assertEqual(chain_node._blocks[-1]["height"], 3)

    def test_sync_takes_a_pruned_chain_only_under_a_checkpoint(self) -> None:
        before = self.state()
        chain_node.prune_proofs()
        peer = copy.deepcopy(chain_node._blocks)
        chain_node.CHAIN_DATA = ""

        class Resp:
            def raise_for_status(self) -> None: ...
            def json(self) -> dict:
                return {"blocks": list(reversed(peer))}

        class Client:
            def __init__(self, **_): ...
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def get(self, *_a, **_k): return Resp()

        def restart_at_3() -> None:
            with chain_node._chain_lock:
                chain_node._blocks[:] = chain_node._blocks[:4]
                chain_node._rebuild_state_locked()

        restart_at_3()
        with mock.patch("httpx.Client", Client), mock.patch.object(chain_node, "CHAIN_ADMIN_KEY", "op"):
            self.assertTrue(chain_node.sync_from_peer(chain_node.SyncRequest(peer_url="http://peer"), "op")["synced"])
            self.assertEqual(self.state(), before)
            restart_at_3()
            self.checkpoint({})
            with self.assertRaises(HTTPException) as cm:
                chain_node.sync_from_peer(chain_node.SyncRequest(peer_url="http://peer"), "op")
            self.assertIn("pruned the signatures at height 4", cm.exception.detail)
            self.assertEqual(chain_node._blocks[-1]["height"], 3)
