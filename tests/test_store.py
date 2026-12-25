"""Old blocks live in the block log, not in memory (chain/store.py)."""

from __future__ import annotations

import copy
import gc
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from chain import node as chain_node
from chain.store import CAN_SPILL, BlockList, LogFile, scan_log

from test_blocks_without_jobs import _Env, _Peer, empty

KEEP = 4


def in_memory(blocks: BlockList) -> list[int]:
    return [i for i, s in enumerate(blocks._slots) if s.block is not None]


@unittest.skipUnless(CAN_SPILL, "blocks stay in memory on this system")
class _Spilled(_Env):
    log_name = "chain.jsonl.gz"

    def setUp(self) -> None:
        super().setUp()
        self.log = Path(self.tmp.name) / self.log_name
        for patch in (mock.patch.object(chain_node, "CHAIN_DATA", str(self.log)),
                      mock.patch.object(chain_node, "BLOCKS_IN_MEMORY", KEEP),
                      mock.patch.object(chain_node._blocks, "keep", KEEP)):
            patch.start()
            self.addCleanup(patch.stop)

    def build(self, n: int = 12) -> list[dict]:
        """A chain of `n` blocks, every third with a job; a full copy of it."""
        out = [chain_node._genesis]
        for h in range(1, n + 1):
            out.append(json.loads(json.dumps(self.worked() if h % 3 == 1 else empty())))
        return out

    def back_to(self, height: int) -> None:
        with chain_node._chain_lock:
            chain_node._blocks[:] = chain_node._blocks[:height + 1]
            chain_node._rebuild_state_locked()
            chain_node._rewrite_log_locked()


class OldBlocksTests(_Spilled):
    def test_only_the_first_and_the_recent_blocks_stay_in_memory(self) -> None:
        full = self.build()
        self.assertEqual(in_memory(chain_node._blocks), [0, 1, 9, 10, 11, 12])
        self.assertEqual(list(chain_node._blocks), full)  # and the rest read back the same
        self.assertEqual(chain_node._blocks[5], full[5])
        self.assertEqual(in_memory(chain_node._blocks), [0, 1, 9, 10, 11, 12])  # reading keeps nothing

    def test_without_a_log_every_block_stays(self) -> None:
        with mock.patch.object(chain_node, "CHAIN_DATA", ""):
            self.build()
        self.assertEqual(len(in_memory(chain_node._blocks)), 13)

    def test_reload_reads_the_same_chain(self) -> None:
        full = self.build()
        balances = dict(chain_node._balances)
        self.assertEqual(chain_node.load_chain(self.log), {"height": 12, "dropped": 0})
        self.assertLessEqual(len(in_memory(chain_node._blocks)), KEEP + 2)
        self.assertEqual((list(chain_node._blocks), dict(chain_node._balances)), (full, balances))
        self.worked()  # and it goes on
        self.assertEqual(chain_node.load_chain(self.log), {"height": 13, "dropped": 0})

    def test_a_bad_old_block_cuts_the_chain_there_and_keeps_the_original(self) -> None:
        full = self.build()
        bad = json.loads(json.dumps(full))
        bad[6]["time"] += 1
        self.log.write_bytes(b"".join(chain_node._log_bytes(b, chain_node._is_gz(self.log)) for b in bad[1:]))
        before = self.log.read_bytes()
        self.assertEqual(chain_node.load_chain(self.log), {"height": 5, "dropped": 7})
        self.assertEqual(list(chain_node._blocks), full[:6])
        self.assertEqual([p.read_bytes() for p in Path(self.tmp.name).glob("*rejected*")], [before])
        self.assertEqual(chain_node.load_chain(self.log), {"height": 5, "dropped": 0})

    def test_whole_chain_figures_read_nothing_back(self) -> None:
        full = self.build()
        minted = sum(t["value_atoms"] for b in full[1:] for t in b["tx"] if t.get("coinbase"))
        with mock.patch("os.pread", side_effect=AssertionError("read a block back")):
            self.assertEqual(chain_node.supply()["minted_atoms"], minted)
            self.assertEqual(chain_node.work_judging(100)["blocks"], 13)
            with mock.patch.object(chain_node, "_fork_work_from", return_value=0):
                self.assertEqual(chain_node._chain_work_since(chain_node._blocks, 0), 4 * 100)
            self.assertEqual(chain_node._lookup_locked(full[4]["hash"]), 4)
            self.assertIsNone(chain_node._block_at_locked(99))

    def test_judging_counts_the_votes_of_blocks_on_disk(self) -> None:
        self.build()
        block = chain_node._blocks[4]
        block["pouw"]["work"][0]["votes"] = [{"validator_id": v} for v in ("a", "b", "a")]
        chain_node._blocks[4] = block
        chain_node._rewrite_log_locked()
        self.assertNotIn(4, in_memory(chain_node._blocks))
        with mock.patch("os.pread", side_effect=AssertionError("read a block back")):
            got = chain_node.work_judging(100)
        self.assertEqual((got["votes"], got["outside_votes"], got["outside_validators"]), (3, 3, 2))

    def test_a_deep_copy_does_not_close_the_log(self) -> None:
        full = self.build()
        copied = copy.deepcopy(chain_node._blocks)
        self.assertEqual(list(copied), full)
        del copied
        gc.collect()
        self.assertEqual(list(chain_node._blocks), full)

    def test_a_snapshot_outlives_the_log_it_points_into(self) -> None:
        full = self.build()
        snapshot = chain_node._blocks[:]
        self.back_to(3)
        self.build(9)
        gc.collect()
        self.assertEqual(list(snapshot), full)

    def test_pruning_reaches_blocks_on_disk(self) -> None:
        self.build()
        entry = {"job_id": "j", "seed_height": 3}
        old = chain_node._blocks[4]
        old["pouw"]["work"].append(entry)
        chain_node._blocks[4] = old
        chain_node._rewrite_log_locked()
        self.assertNotIn(4, in_memory(chain_node._blocks))
        self.assertTrue(chain_node._blocks.digest_at(4).prunable)
        with mock.patch.object(chain_node, "prune_limit_locked", return_value=8), \
                mock.patch.object(chain_node, "prune_entry", lambda e: {**e, "proof_hash": "ab" * 32}), \
                mock.patch.object(chain_node, "is_pruned", lambda e: "proof_hash" in e):
            self.assertEqual(chain_node.prune_proofs()["pruned_jobs"], 1)
            self.assertNotIn(4, in_memory(chain_node._blocks))
            self.assertIn("proof_hash", chain_node._blocks[4]["pouw"]["work"][-1])
            self.assertEqual(chain_node.prune_proofs()["pruned_jobs"], 0)


class PlainLogTests(OldBlocksTests):
    """The same, with a log that isn't compressed."""

    log_name = "chain.jsonl"


class SyncTests(_Spilled):
    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.object(chain_node, "_fork_work_from", return_value=0)  # the work here is unsigned
        patch.start()
        self.addCleanup(patch.stop)

    def test_first_sync_keeps_only_recent_blocks(self) -> None:
        full = self.build()
        self.back_to(0)
        with mock.patch.object(chain_node, "SYNC_PAGE_BLOCKS", 5):
            self.assertTrue(chain_node._sync_from("http://peer", _Peer(full, incremental=True))["synced"])
        self.assertLessEqual(len(in_memory(chain_node._blocks)), KEEP + 2)
        self.assertEqual(list(chain_node._blocks), full)
        self.assertEqual(chain_node.load_chain(self.log), {"height": 12, "dropped": 0})

    def fork(self) -> tuple[list[dict], _Peer]:
        """Ours: blocks 11 and 12 without jobs. Theirs: the same 10 blocks, then two with jobs."""
        self.build(10)
        self.worked(self.bob)
        self.worked(self.bob)
        theirs = json.loads(json.dumps(list(chain_node._blocks)))
        self.back_to(10)
        empty()
        empty()
        return theirs, _Peer(theirs)

    def test_a_short_fork_fetches_only_down_to_the_block_both_hold(self) -> None:
        theirs, peer = self.fork()
        with mock.patch.object(chain_node, "SYNC_PAGE_BLOCKS", 3):
            done = chain_node._sync_from("http://peer", peer)
        self.assertEqual((done["synced"], done["replaced"], peer.pages), (True, 2, 1))
        self.assertEqual(list(chain_node._blocks), theirs)
        self.assertLessEqual(len(in_memory(chain_node._blocks)), KEEP + 2)
        self.assertEqual(chain_node.load_chain(self.log), {"height": 12, "dropped": 0})
        self.assertEqual(sorted(p.name for p in Path(self.tmp.name).iterdir()), [self.log.name, "w.json"])

    def test_a_bad_fork_changes_nothing(self) -> None:
        theirs, _ = self.fork()
        ours, log = list(chain_node._blocks), self.log.read_bytes()
        theirs[12]["time"] += 1
        with self.assertRaises(chain_node.HTTPException):
            chain_node._sync_from("http://peer", _Peer(theirs))
        self.assertEqual((list(chain_node._blocks), self.log.read_bytes()), (ours, log))


class RouteTests(_Spilled):
    def test_blocks_are_served_from_disk_as_they_were(self) -> None:
        full = self.build()
        client = TestClient(chain_node.app)  # not entered: no startup, no sealing thread
        self.assertEqual(client.get("/blocks", params={"limit": 50}).json(), {"blocks": full[::-1]})
        self.assertEqual(client.get("/blocks", params={"limit": 2, "before": 6}).json(), {"blocks": [full[5], full[4]]})
        got = client.get("/blocks/after", params={"height": 3, "hash": full[3]["hash"], "limit": 5}).json()
        self.assertEqual(got, {"found": True, "tip_height": 12, "tip_hash": full[12]["hash"], "blocks": full[4:9]})
        self.assertFalse(client.get("/blocks/after", params={"height": 3, "hash": "00" * 32}).json()["found"])
        self.assertEqual(client.get("/block/5").json()["block"], full[5])
        self.assertEqual(client.get(f"/block/{full[5]['hash']}").json()["block"], full[5])
        self.assertEqual(client.get(f"/rest/block/{full[5]['hash']}.json").json(), full[5])
        self.assertEqual(client.get("/block/99").status_code, 404)
        self.assertEqual([b["height"] for b in client.get("/blocks", params={"summary": True}).json()["blocks"]],
                         list(range(12, -1, -1)))


class ScanTests(unittest.TestCase):
    def test_members_across_chunks_and_a_torn_tail(self) -> None:
        import zlib

        with tempfile.TemporaryDirectory() as d, mock.patch("chain.store._CHUNK", 37):
            p = Path(d) / "x.gz"
            texts = [os.urandom(n).hex().encode() + b"\n" for n in (3, 200, 1, 90)]
            members = [zlib.compress(t, 6, wbits=31) for t in texts]
            p.write_bytes(b"".join(members))
            parts = list(scan_log(p, True))
            self.assertEqual([t for _, _, t in parts], texts)
            f = LogFile.open(p, True)
            self.assertEqual([os.pread(f.fd, n, at) for at, n, _ in parts], members)
            p.write_bytes(b"".join(members)[:-5])
            parts = list(scan_log(p, True))
            self.assertEqual(([x[2] for x in parts[:-1]], parts[-1]), (texts[:3], None))


if __name__ == "__main__":
    unittest.main()
