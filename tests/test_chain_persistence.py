"""Chain survives a restart, a torn write, and refuses tampered blocks."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import httpx

from chain import node as chain_node
from chain.burn_floor import WorkWindow
from gateway.chain_client import ChainClient
from gateway.orchestrator import Orchestrator
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.schemas import InferenceJob
from validator.judge import JudgeValidator
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer

from test_transfers import _Server


def _reset_memory() -> None:
    chain_node._blocks[:] = [chain_node._genesis]
    chain_node._work_window = WorkWindow(chain_node.BURN_FLOOR_WINDOW_BLOCKS)
    chain_node._balances.clear()
    chain_node._nonces.clear()
    chain_node._mempool.clear()
    chain_node._tx_index.clear()
    chain_node.validator.seen_job_ids = set()
    chain_node._pending_work.clear()


class ChainPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        _reset_memory()
        chain_node.AUTO_SEAL = False  # tests seal explicitly
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.log = Path(self.tmp.name) / "chain.jsonl"
        self._old_data = chain_node.CHAIN_DATA
        chain_node.CHAIN_DATA = str(self.log)
        self._old_addr = os.environ.get("MINER_ADDRESS")
        self.port = 18334
        self.base = f"http://127.0.0.1:{self.port}"
        self.srv = _Server(chain_node.app, self.port)
        self.srv.start()
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.alice = self.store.create("alice")
        self.bob = self.store.create("bob")
        self.ledger = RewardLedger(Path(self.tmp.name) / "rewards.db")
        self.orch = Orchestrator(
            ledger=self.ledger,
            miner=MinerWorker(miner_id="miner-p"),
            local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(1, 4)],
            chain_client=ChainClient(self.base),
        )

    def tearDown(self) -> None:
        self.srv.stop()
        self.ledger.close()
        chain_node.CHAIN_DATA = self._old_data
        if self._old_addr is None:
            os.environ.pop("MINER_ADDRESS", None)
        else:
            os.environ["MINER_ADDRESS"] = self._old_addr
        _reset_memory()
        self.tmp.cleanup()

    def _mine_to(self, address: str) -> None:
        os.environ["MINER_ADDRESS"] = address
        self.orch.chain = ChainClient(self.base)
        _, att = self.orch.execute(InferenceJob(model_id="pouw-mock", prompt="persist me"))
        self.assertTrue(att.quorum_passed)
        self.assertTrue(self.orch.last_chain_submit.get("accepted"), self.orch.last_chain_submit)
        self.assertIsNotNone(
            chain_node.seal_block(now=chain_node._blocks[-1]["time"] + chain_node.BLOCK_INTERVAL_S)
        )

    def _build_history(self) -> dict:
        self._mine_to(self.alice.address)
        tx = build_signed_transfer(
            keypair=self.store.keypair("alice"),
            from_address=self.alice.address,
            to_address=self.bob.address,
            atoms=1_000_000,
            nonce=0,
            fee_atoms=1000,
        )
        r = httpx.post(f"{self.base}/tx/send", json=tx.model_dump(), timeout=5)
        self.assertEqual(r.status_code, 200, r.text)
        self._mine_to(self.alice.address)
        self._mine_to(self.bob.address)
        return {
            "height": chain_node._blocks[-1]["height"],
            "tip": chain_node._blocks[-1]["hash"],
            "balances": dict(chain_node._balances),
            "nonces": dict(chain_node._nonces),
            "history": [dict(r) for r in chain_node._tx_index],
            "jobs": set(chain_node.validator.seen_job_ids),
        }

    def test_restart_restores_everything(self) -> None:
        before = self._build_history()
        self.assertEqual(before["height"], 3)
        self.assertEqual(len(self.log.read_text().splitlines()), 3)

        _reset_memory()  # simulate the process dying
        info = chain_node.load_chain(self.log)
        self.assertEqual(info, {"height": 3, "dropped": 0})
        self.assertEqual(chain_node._blocks[-1]["hash"], before["tip"])
        self.assertEqual(chain_node._balances, before["balances"])
        self.assertEqual(chain_node._nonces, before["nonces"])
        self.assertEqual(chain_node._tx_index, before["history"])
        self.assertEqual(chain_node.validator.seen_job_ids, before["jobs"])
        # The one transfer stays labelled with the block that included it.
        self.assertEqual(chain_node._tx_index[0]["height"], 2)

        self._mine_to(self.bob.address)  # keeps extending after restart
        self.assertEqual(chain_node.load_chain(self.log)["height"], 4)

    def test_torn_tail_is_cut(self) -> None:
        self._build_history()
        with self.log.open("a", encoding="utf-8") as f:
            f.write('{"height": 4, "hash": "ab')  # power cut mid-write
        _reset_memory()
        self.assertEqual(chain_node.load_chain(self.log), {"height": 3, "dropped": 1})
        self.assertEqual(len(self.log.read_text().splitlines()), 3)
        # The original, including the dropped line, is kept rather than destroyed.
        backups = list(self.log.parent.glob("chain.rejected-*.jsonl"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(len(backups[0].read_text().splitlines()), 4)

    def test_tampered_coinbase_is_rejected(self) -> None:
        self._build_history()
        lines = self.log.read_text().splitlines()
        b = json.loads(lines[1])
        b["tx"][0]["value_atoms"] *= 1000  # inflate the reward, keep the hash
        lines[1] = json.dumps(b)
        self.log.write_text("\n".join(lines) + "\n")
        _reset_memory()
        info = chain_node.load_chain(self.log)
        self.assertEqual(info["height"], 1)  # stops before the forged block
        self.assertEqual(info["dropped"], 2)

    def test_dropped_transfer_is_rejected(self) -> None:
        self._build_history()
        lines = self.log.read_text().splitlines()
        b = json.loads(lines[1])
        self.assertEqual(len(b["tx"]), 2)
        b["tx"] = b["tx"][:1]  # remove the transfer, keep the hash
        lines[1] = json.dumps(b)
        self.log.write_text("\n".join(lines) + "\n")
        _reset_memory()
        self.assertEqual(chain_node.load_chain(self.log)["height"], 1)


if __name__ == "__main__":
    unittest.main()
