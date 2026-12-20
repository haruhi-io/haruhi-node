"""Gateway attestation → reference chain block."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx
import uvicorn

from chain import node as chain_node
from gateway.chain_client import ChainClient
from gateway.orchestrator import Orchestrator
from ledger.rewards import RewardLedger
from miner.worker import MinerWorker
from proto.schemas import InferenceJob
from validator.judge import JudgeValidator
from haruhi_wallet.store import WalletStore


class _Server:
    def __init__(self, app, host: str, port: int) -> None:
        self.config = uvicorn.Config(app, host=host, port=port, log_level="error")
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                httpx.get(f"http://127.0.0.1:{self.config.port}/health", timeout=0.2)
                return
            except Exception:  # noqa: BLE001
                time.sleep(0.05)
        raise RuntimeError("server failed to start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


class E2EChainTests(unittest.TestCase):
    def setUp(self) -> None:
        # Reset in-memory chain to genesis only
        chain_node._blocks[:] = [chain_node._genesis.copy()]
        chain_node._balances.clear()
        chain_node._nonces.clear()
        chain_node._mempool.clear()
        chain_node._tx_index.clear()
        chain_node.validator.seen_job_ids = set()
        chain_node._pending_work.clear()
        chain_node.AUTO_SEAL = False  # tests seal explicitly
        self.srv = _Server(chain_node.app, "127.0.0.1", 18332)
        self.srv.start()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.ledger = RewardLedger(Path(self.tmp.name) / "rewards.db")
        self.orch = Orchestrator(
            ledger=self.ledger,
            miner=MinerWorker(miner_id="miner-e2e",
                              payout_address=WalletStore(Path(self.tmp.name) / "w.json").create("miner").address),
            local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(1, 4)],
            chain_client=ChainClient("http://127.0.0.1:18332"),
        )

    def tearDown(self) -> None:
        self.ledger.close()
        self.tmp.cleanup()
        self.srv.stop()

    def test_submit_creates_block(self) -> None:
        job = InferenceJob(
            model_id="pouw-cpu-8b",
            prompt="Explain why PoUW blocks require validator quorum.",
        )
        result, attestation = self.orch.execute(job)
        self.assertTrue(attestation.quorum_passed)
        self.assertIsNotNone(self.orch.last_chain_submit)
        self.assertTrue(self.orch.last_chain_submit.get("accepted"))
        chain_node.seal_block(now=chain_node._blocks[-1]["time"] + chain_node.BLOCK_INTERVAL_S)
        tip = httpx.get("http://127.0.0.1:18332/health", timeout=5).json()
        self.assertEqual(tip["height"], 1)
        self.assertEqual(result.miner_id, "miner-e2e")


if __name__ == "__main__":
    unittest.main()