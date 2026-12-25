"""Signed transfers: mempool → PoUW block inclusion."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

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
from haruhi_wallet.tx import build_signed_transfer


class _Server:
    def __init__(self, app, port: int) -> None:
        self.config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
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


class TransferTests(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(os.environ)  # _mine_to sets MINER_ADDRESS: put it back after each test
        env.start()
        self.addCleanup(env.stop)
        chain_node._blocks[:] = [chain_node._genesis.copy()]
        chain_node._balances.clear()
        chain_node._nonces.clear()
        chain_node._mempool.clear()
        chain_node._tx_index.clear()
        chain_node.validator.seen_job_ids = set()
        chain_node._pending_work.clear()
        chain_node._work_window = chain_node.WorkWindow(chain_node.BURN_FLOOR_WINDOW_BLOCKS)
        chain_node._vwindow = chain_node.ValidatorWindow()
        chain_node._vwindow.push_block(chain_node._genesis)
        chain_node.AUTO_SEAL = False  # tests seal explicitly
        self.port = 18333
        self.srv = _Server(chain_node.app, self.port)
        self.srv.start()
        self.base = f"http://127.0.0.1:{self.port}"
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.wallet_path = Path(self.tmp.name) / "w.json"
        self.store = WalletStore(self.wallet_path)
        self.alice = self.store.create("alice")
        self.bob = self.store.create("bob")
        self.ledger = RewardLedger(Path(self.tmp.name) / "rewards.db")
        self.orch = Orchestrator(
            ledger=self.ledger,
            miner=MinerWorker(miner_id="miner-tx"),
            local_validators=[JudgeValidator(validator_id=f"v{i}") for i in range(1, 4)],
            chain_client=ChainClient(self.base),
        )

    def tearDown(self) -> None:
        self.ledger.close()
        self.tmp.cleanup()
        self.srv.stop()

    def _mine_to(self, address: str) -> None:
        os.environ["MINER_ADDRESS"] = address
        # refresh client env pickup
        self.orch.chain = ChainClient(self.base)
        job = InferenceJob(model_id="pouw-cpu-8b", prompt="Mine a block paying the miner address.")
        _, att = self.orch.execute(job)
        self.assertTrue(att.quorum_passed)
        chain_node.seal_block(now=chain_node._blocks[-1]["time"] + chain_node.BLOCK_INTERVAL_S)

    def test_send_after_mine(self) -> None:
        self._mine_to(self.alice.address)
        bal = httpx.get(f"{self.base}/wallet/balance/{self.alice.address}", timeout=5).json()
        self.assertGreater(bal["atoms"], 0)

        kp = self.store.keypair("alice")
        tx = build_signed_transfer(
            keypair=kp,
            from_address=self.alice.address,
            to_address=self.bob.address,
            atoms=1_000_000,
            nonce=0,
            fee_atoms=1000,
        )
        resp = httpx.post(f"{self.base}/tx/send", json=tx.model_dump(), timeout=5)
        self.assertEqual(resp.status_code, 200, resp.text)

        # Include mempool via next PoUW block
        self._mine_to(self.alice.address)
        bob = httpx.get(f"{self.base}/wallet/balance/{self.bob.address}", timeout=5).json()
        self.assertEqual(bob["atoms"], 1_000_000)
        hist = httpx.get(f"{self.base}/wallet/history/{self.bob.address}", timeout=5).json()
        self.assertEqual(len(hist["txs"]), 1)

    def test_memo_confirmations_and_supply(self) -> None:
        self._mine_to(self.alice.address)
        kp = self.store.keypair("alice")
        tx = build_signed_transfer(keypair=kp, from_address=self.alice.address, to_address=self.bob.address,
                                   atoms=2_000_000, nonce=0, fee_atoms=1000, memo="deposit 4471")
        plain = build_signed_transfer(keypair=kp, from_address=self.alice.address, to_address=self.bob.address,
                                      atoms=2_000_000, nonce=0, fee_atoms=1000)
        self.assertNotIn(b"memo", plain.signing_payload())  # no memo: same payload as before memos
        self.assertEqual(httpx.post(f"{self.base}/tx/send", json=tx.model_dump(), timeout=5).status_code, 200)
        self.assertEqual(httpx.get(f"{self.base}/tx/{tx.txid}", timeout=5).json()["confirmations"], 0)
        self._mine_to(self.alice.address)
        self._mine_to(self.alice.address)
        row = httpx.get(f"{self.base}/wallet/history/{self.bob.address}", timeout=5).json()["txs"][0]
        self.assertEqual(row["memo"], "deposit 4471")
        got = httpx.get(f"{self.base}/tx/{tx.txid}", timeout=5).json()
        self.assertEqual((got["status"], got["confirmations"], got["entry"]["transfer"]["memo"]), ("confirmed", 2, "deposit 4471"))
        blk = httpx.get(f"{self.base}/block/1", timeout=5).json()
        self.assertEqual(blk["confirmations"], blk["tip_height"])

        sup = httpx.get(f"{self.base}/supply", timeout=5).json()
        self.assertEqual(sup["height"], 3)
        self.assertEqual(sup["scheduled_atoms"], sum(chain_node.reward_atoms(h) for h in (1, 2, 3)))
        self.assertEqual(sup["exists_atoms"] + sup["removed_atoms"], sup["scheduled_atoms"])
        self.assertEqual(sup["removed_atoms"], 1000)  # the transfer's burned fee: jobs are free before FEE_HEIGHT

    def test_bad_memo_refused(self) -> None:
        self._mine_to(self.alice.address)
        kp = self.store.keypair("alice")
        for memo in ("x" * 65, "tab\there", "caf\u00e9"):
            with self.assertRaises(ValueError):
                build_signed_transfer(keypair=kp, from_address=self.alice.address, to_address=self.bob.address,
                                      atoms=1, nonce=0, fee_atoms=1000, memo=memo)
        tx = build_signed_transfer(keypair=kp, from_address=self.alice.address, to_address=self.bob.address,
                                   atoms=1, nonce=0, fee_atoms=1000)
        body = tx.model_dump()
        body["memo"] = "added after signing"
        self.assertEqual(httpx.post(f"{self.base}/tx/send", json=body, timeout=5).status_code, 400)

    def test_rejects_bad_signature(self) -> None:
        self._mine_to(self.alice.address)
        kp = self.store.keypair("alice")
        tx = build_signed_transfer(
            keypair=kp,
            from_address=self.alice.address,
            to_address=self.bob.address,
            atoms=1000,
            nonce=0,
        )
        tx.signature_hex = "00" * 64
        resp = httpx.post(f"{self.base}/tx/send", json=tx.model_dump(), timeout=5)
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()