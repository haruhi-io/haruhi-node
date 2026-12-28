"""Read routes the block explorer uses: /blocks paging and summaries, /block/{ref}, /tx/{txid}."""

from __future__ import annotations

import hashlib
import unittest

from fastapi.testclient import TestClient

from chain import node as chain_node


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _block(height: int, prev: str = "") -> dict:
    work = [{"job_id": f"job-{height}", "work_units": 6, "tokens_generated": 2, "model_id": "pouw-cpu-8b"}]
    return {
        "hash": _h(f"block:{height}:{prev}"),
        "height": height,
        "time": 1_700_000_000 + height,
        "size": 512,
        "tx": [
            {"txid": _h(f"coinbase:{height}"), "coinbase": True, "value_atoms": 5_000_000_000, "outputs": []},
            {"coinbase": False, "transfer": {"txid": _h(f"transfer:{height}:{prev}"), "from_address": "a",
                                             "to_address": "b", "atoms": 7, "fee_atoms": 1, "nonce": height}},
            {"coinbase": False, "reveal": {"job_id": f"job-{height - 1}"}},
        ],
        "pouw": {"work_root": "0" * 64, "work": work},
    }


class ExplorerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old = list(chain_node._blocks)
        self._old_mempool = dict(chain_node._mempool)
        chain_node._blocks[:] = [chain_node._genesis] + [_block(h) for h in range(1, 31)]
        chain_node._mempool.clear()
        self.client = TestClient(chain_node.app)

    def tearDown(self) -> None:
        chain_node._blocks[:] = self._old
        chain_node._mempool.clear()
        chain_node._mempool.update(self._old_mempool)

    def test_blocks_default_is_unchanged(self) -> None:
        blocks = chain_node.list_blocks(3)["blocks"]
        self.assertEqual([b["height"] for b in blocks], [30, 29, 28])
        self.assertIn("tx", blocks[0])  # peers sync from this shape

    def test_blocks_before_pages_back(self) -> None:
        self.assertEqual([b["height"] for b in chain_node.list_blocks(3, before=10)["blocks"]], [9, 8, 7])
        self.assertEqual([b["height"] for b in chain_node.list_blocks(5, before=2)["blocks"]], [1, 0])
        self.assertEqual(chain_node.list_blocks(5, before=0)["blocks"], [])
        self.assertEqual(chain_node.list_blocks(2, before=10**9)["blocks"][0]["height"], 30)

    def test_summary_is_small_and_counts(self) -> None:
        out = chain_node.list_blocks(2, summary=True)
        self.assertEqual(out["height"], 30)
        s = out["blocks"][0]
        self.assertEqual(s["height"], 30)
        self.assertNotIn("tx", s)
        self.assertEqual(s["tx_count"], 3)
        self.assertEqual(s["tx_kinds"], {"transfer": 1, "reveal": 1})
        self.assertEqual((s["work_count"], s["work_units"], s["tokens_generated"]), (1, 6, 2))
        self.assertEqual(s["models"], ["pouw-cpu-8b"])
        self.assertEqual(s["reward_atoms"], 5_000_000_000)
        self.assertEqual(len(chain_node.list_blocks(10**6, summary=True)["blocks"]), 31)

    def test_summary_limit_is_capped(self) -> None:
        chain_node._blocks[:] = [{"height": h, "hash": _h(str(h))} for h in range(500)]
        self.assertEqual(len(chain_node.list_blocks(10**6, summary=True)["blocks"]),
                         chain_node.MAX_SUMMARIES_PER_REQUEST)

    def test_block_by_height_and_hash(self) -> None:
        b = chain_node._blocks[12]
        for ref in ("12", b["hash"], b["hash"].upper()):
            r = self.client.get(f"/block/{ref}")
            self.assertEqual(r.status_code, 200, ref)
            self.assertEqual(r.json()["block"]["hash"], b["hash"])
            self.assertEqual(r.json()["tip_height"], 30)
        self.assertEqual(r.json()["txids"], [_h("coinbase:12"), _h("transfer:12:"), _h("reveal:job-11")])
        self.assertEqual(self.client.get("/block/0").json()["block"]["height"], 0)
        self.assertEqual(self.client.get("/block/31").status_code, 404)
        self.assertEqual(self.client.get(f"/block/{_h('nope')}").status_code, 404)
        self.assertEqual(self.client.get("/block/xyz").status_code, 400)
        self.assertEqual(self.client.get("/block/²").status_code, 400)

    def test_lookup_follows_a_reorg(self) -> None:
        old = chain_node._blocks[20]["hash"]
        self.assertEqual(self.client.get(f"/block/{old}").status_code, 200)
        # Replace blocks 20.. with a different branch of the same length.
        chain_node._blocks[20:] = [_block(h, prev="fork") for h in range(20, 31)]
        self.assertEqual(self.client.get(f"/block/{old}").status_code, 404)
        new = chain_node._blocks[25]["hash"]
        self.assertEqual(self.client.get(f"/block/{new}").json()["block"]["height"], 25)

    def test_tx_lookup_finds_every_kind(self) -> None:
        cb = self.client.get(f"/tx/{_h('coinbase:7')}").json()
        self.assertEqual((cb["status"], cb["kind"], cb["height"], cb["index"]), ("confirmed", "coinbase", 7, 0))
        tr = self.client.get(f"/tx/{_h('transfer:8:')}").json()
        self.assertEqual((tr["kind"], tr["height"], tr["entry"]["transfer"]["atoms"]), ("transfer", 8, 7))
        # Work events use the id the address history gives them.
        rv = self.client.get(f"/tx/{_h('reveal:job-8')}").json()
        self.assertEqual((rv["kind"], rv["height"]), ("reveal", 9))
        self.assertEqual(self.client.get(f"/tx/{_h('nope')}").status_code, 404)
        self.assertEqual(self.client.get("/tx/abc").status_code, 400)

    def test_mempool_route_is_not_shadowed(self) -> None:
        r = self.client.get("/tx/mempool")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"txs": [], "queued": 0, "bytes": 0,
                                    "max_bytes": chain_node.MAX_MEMPOOL_BYTES})


if __name__ == "__main__":
    unittest.main()
