"""Adaptive burn floor: faking work must never pay."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from chain import node as chain_node
from chain.burn_floor import WorkWindow, floor_per_unit
from chain.emission import reward_atoms
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer

from test_block_rate import _reset, tip_time, work

INTERVAL = chain_node.BLOCK_INTERVAL_S
R = reward_atoms(1)


class WindowTests(unittest.TestCase):
    def test_empty_slots_count_as_bootstrap(self) -> None:
        w = WorkWindow(5)
        self.assertEqual(w.median(1000), 1000)
        w.push(10)
        w.push(20)
        self.assertEqual(w.median(1000), 1000)  # [10, 20, B, B, B]
        w.push(30)
        self.assertEqual(w.median(1000), 30)  # [10, 20, 30, B, B]

    def test_full_window_evicts_oldest(self) -> None:
        w = WorkWindow(3)
        for u in (100, 200, 300, 400):
            w.push(u)
        self.assertEqual(len(w), 3)
        self.assertEqual(w.median(0), 300)  # [200, 300, 400]

    def test_one_giant_block_does_not_move_the_median(self) -> None:
        w = WorkWindow(9)
        for _ in range(9):
            w.push(500)
        w.push(10**12)
        self.assertEqual(w.median(1), 500)

    def test_genesis_carries_no_work(self) -> None:
        w = WorkWindow(3)
        w.push_block({"height": 0, "pouw": {"work": [{"work_units": 99}]}})
        self.assertEqual(len(w), 0)


class SelfDealingTests(unittest.TestCase):
    """A faker adds A units of its own paid jobs to every block on top of
    honest work W. Its profit per block is reward share minus burn."""

    def profit(self, floor: int, honest: int, fake: int) -> float:
        return R * fake / (honest + fake) - fake * floor

    def test_old_fixed_target_was_farmable(self) -> None:
        old_floor = floor_per_unit(R, 1_000_000)
        self.assertGreater(self.profit(old_floor, honest=500, fake=10_000), 0.9 * R)

    def test_adaptive_floor_breaks_even_at_best(self) -> None:
        honest = 500
        for fake in (10, 500, 10_000, 1_000_000):
            w = WorkWindow(100)
            for _ in range(100):  # a full window with the faker in every block
                w.push(honest + fake)
            floor = floor_per_unit(R, w.median(1000))
            self.assertLessEqual(self.profit(floor, honest, fake), 0, fake)

    def test_a_lone_tiny_job_took_the_whole_reward_before_reward_by_work(self) -> None:
        """A quiet minute with no honest work: one tiny self-paid job makes the
        block alone. With a full reward it collects R for a few units of burn."""
        median = 500
        floor = floor_per_unit(R, median)
        self.assertGreater(R - 10 * floor, 0.95 * R)

    def test_reward_by_work_makes_any_block_break_even_at_best(self) -> None:
        """Self-dealing in a block of its own: mint reward-by-work, burn the floor."""
        old = chain_node.REWARD_BY_WORK_FROM_HEIGHT
        h = max(chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.BURN_FLOOR_ADAPTIVE_FROM_HEIGHT) + 1
        try:
            chain_node.REWARD_BY_WORK_FROM_HEIGHT = 0
            for median in (1, 7, 500, 1_000, 123_457):
                w = WorkWindow(10)
                for _ in range(10):
                    w.push(median)
                w.work_height = h - 1  # the block checked is the h-th with work
                floor = floor_per_unit(reward_atoms(h), median)
                for units in (1, 3, median // 2 or 1, median, median + 1, 10 * median):
                    minted = chain_node.block_reward_atoms(h, units, w)
                    self.assertLessEqual(minted, reward_atoms(h))
                    self.assertLessEqual(minted - floor * units, 0, (median, units))
                self.assertEqual(chain_node.block_reward_atoms(h, median, w), reward_atoms(h))
                self.assertEqual(chain_node.block_reward_atoms(h, 10 * median, w), reward_atoms(h))
        finally:
            chain_node.REWARD_BY_WORK_FROM_HEIGHT = old

    def test_faking_half_the_window_is_needed_to_move_it(self) -> None:
        w = WorkWindow(100)
        for i in range(100):
            w.push(500 + (10**9 if i < 49 else 0))  # 49 huge blocks: median unmoved
        self.assertEqual(w.median(1000), 500)


class ChainFloorTests(unittest.TestCase):
    """The live floor moves with sealed blocks, and a replay of the block log
    reaches the same verdicts."""

    def setUp(self) -> None:
        self._old = (chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.BURN_FLOOR_WORK_TARGET,
                     chain_node.BURN_FLOOR_WINDOW_BLOCKS, chain_node.CHAIN_DATA, chain_node.AUTO_SEAL)
        chain_node.FEE_REQUIRED_FROM_HEIGHT = 2
        chain_node.BURN_FLOOR_WORK_TARGET = 1_000_000  # floor 5,000 atoms/unit at the start
        chain_node.BURN_FLOOR_WINDOW_BLOCKS = 3
        chain_node.AUTO_SEAL = False
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.log = Path(self.tmp.name) / "chain.jsonl"
        chain_node.CHAIN_DATA = str(self.log)
        _reset()
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.payer = self.store.create("payer").address
        self.miner = self.store.create("miner").address
        self.nonce = 0
        # Block 1 (bootstrap, unpaid) funds the payer; its 1,000,000 units match the bootstrap.
        chain_node.submit_work(work(self.payer, units=1_000_000))
        chain_node.seal_block(now=tip_time() + INTERVAL)

    def tearDown(self) -> None:
        (chain_node.FEE_REQUIRED_FROM_HEIGHT, chain_node.BURN_FLOOR_WORK_TARGET,
         chain_node.BURN_FLOOR_WINDOW_BLOCKS, chain_node.CHAIN_DATA, chain_node.AUTO_SEAL) = self._old
        _reset()
        self.tmp.cleanup()

    def paid(self, units: int, burn: int):
        req = work(self.miner, units=units)
        req.payment = build_signed_transfer(
            keypair=self.store.keypair("payer"), from_address=self.payer, to_address=self.miner,
            atoms=1_000, fee_atoms=burn, nonce=self.nonce)
        chain_node.submit_work(req)
        self.nonce += 1

    def floor(self) -> int:
        return chain_node.pending_work()["min_burn_atoms_per_unit"]

    def test_floor_follows_sealed_work_and_replays_identically(self) -> None:
        self.assertEqual(self.floor(), 5_000)
        for _ in range(2):  # two quieter blocks of 1,000 units
            self.paid(1_000, burn=self.floor() * 1_000)
            chain_node.seal_block(now=tip_time() + INTERVAL)
        # Window [1,000,000, 1,000, 1,000]: median 1,000, so the floor is 1,000x higher.
        rules = chain_node.pending_work()
        self.assertEqual(rules["burn_floor_median_work"], 1_000)
        self.assertEqual(rules["burn_floor_window_filled"], 3)
        self.assertEqual(self.floor(), floor_per_unit(reward_atoms(4), 1_000))

        with self.assertRaises(HTTPException) as cm:  # the old floor no longer covers it
            self.paid(100, burn=5_000 * 100)
        self.assertEqual(cm.exception.status_code, 402)
        self.paid(100, burn=self.floor() * 100)
        chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(chain_node._blocks[-1]["height"], 4)

        # A node replaying the log measures each block's floor from the blocks
        # before it, and accepts every one.
        floor_now = self.floor()
        _reset()
        result = chain_node.load_chain(self.log)
        self.assertEqual(result, {"height": 4, "dropped": 0})
        self.assertEqual(self.floor(), floor_now)

    def test_activation_height_keeps_old_blocks_valid(self) -> None:
        """A chain from before the fork replays: blocks under the activation
        height are checked against the old fixed floor (reward / 1,000,000)."""
        old = (chain_node.BURN_FLOOR_ADAPTIVE_FROM_HEIGHT, chain_node.BURN_FLOOR_WORK_TARGET)
        try:
            chain_node.BURN_FLOOR_WORK_TARGET = 1_000  # adaptive floor would be 5,000,000/unit
            chain_node.BURN_FLOOR_ADAPTIVE_FROM_HEIGHT = 3
            self.assertEqual(self.floor(), 5_000)  # height 2: legacy floor
            self.paid(100, burn=5_000 * 100)
            chain_node.seal_block(now=tip_time() + INTERVAL)
            self.assertGreater(self.floor(), 5_000)  # height 3: adaptive from here
            self.paid(10, burn=self.floor() * 10)
            chain_node.seal_block(now=tip_time() + INTERVAL)
            _reset()
            self.assertEqual(chain_node.load_chain(self.log), {"height": 3, "dropped": 0})
            # Without the switch, block 2's legacy burn is too low and the replay stops there.
            chain_node.BURN_FLOOR_ADAPTIVE_FROM_HEIGHT = 0
            _reset()
            self.assertEqual(chain_node.load_chain(self.log)["height"], 1)
        finally:
            chain_node.BURN_FLOOR_ADAPTIVE_FROM_HEIGHT, chain_node.BURN_FLOOR_WORK_TARGET = old

    def test_replay_rejects_a_block_that_underpaid_its_floor(self) -> None:
        for _ in range(2):
            self.paid(1_000, burn=self.floor() * 1_000)
            chain_node.seal_block(now=tip_time() + INTERVAL)
        # Forge block 4 paying only the stale 5,000/unit floor, bypassing submit_work.
        old = chain_node.BURN_FLOOR_WORK_TARGET
        chain_node._work_window = WorkWindow(3)  # make the live node think the window is empty
        chain_node.BURN_FLOOR_WORK_TARGET = 1_000_000
        self.paid(100, burn=5_000 * 100)
        chain_node.seal_block(now=tip_time() + INTERVAL)
        chain_node.BURN_FLOOR_WORK_TARGET = old
        _reset()
        result = chain_node.load_chain(self.log)
        self.assertEqual(result["height"], 3)  # block 4 dropped on replay
        self.assertEqual(result["dropped"], 1)


class RewardByWorkTests(ChainFloorTests):
    """From REWARD_BY_WORK_FROM_HEIGHT a block mints reward * min(work, median) / median."""

    def setUp(self) -> None:
        super().setUp()
        self._old_rbw = chain_node.REWARD_BY_WORK_FROM_HEIGHT
        chain_node.REWARD_BY_WORK_FROM_HEIGHT = 0

    def tearDown(self) -> None:
        chain_node.REWARD_BY_WORK_FROM_HEIGHT = self._old_rbw
        super().tearDown()

    def coinbase(self, block) -> int:
        return block["tx"][0]["value_atoms"]

    def test_a_light_block_mints_its_share_and_replays(self) -> None:
        # Window [1,000,000]; empty slots count as the 1,000,000 bootstrap: median 1,000,000.
        self.paid(250_000, burn=self.floor() * 250_000)
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(self.coinbase(block), reward_atoms(2) // 4)
        self.assertEqual(sum(o["value_atoms"] for o in block["tx"][0]["outputs"]), reward_atoms(2) // 4)
        _reset()
        self.assertEqual(chain_node.load_chain(self.log), {"height": 2, "dropped": 0})

    def test_bootstrap_blocks_still_mint_the_full_reward(self) -> None:
        # Block 1 (before FEE_REQUIRED_FROM_HEIGHT) carried no burn at all.
        self.assertEqual(self.coinbase(chain_node._blocks[1]), reward_atoms(1))
        self.assertEqual(chain_node.block_reward_atoms(1, 1, WorkWindow(10)), reward_atoms(1))

    def test_a_full_coinbase_on_a_light_block_is_refused(self) -> None:
        """A block sealed by a node without the rule mints the whole reward for
        little work; a node with the rule drops it on replay."""
        chain_node.REWARD_BY_WORK_FROM_HEIGHT = 10**12
        self.paid(10, burn=self.floor() * 10)
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertEqual(self.coinbase(block), reward_atoms(2))
        chain_node.REWARD_BY_WORK_FROM_HEIGHT = 0
        _reset()
        self.assertEqual(chain_node.load_chain(self.log), {"height": 1, "dropped": 1})

    def test_activation_height_keeps_old_blocks_valid(self) -> None:
        chain_node.REWARD_BY_WORK_FROM_HEIGHT = 3
        self.paid(10, burn=self.floor() * 10)
        self.assertEqual(self.coinbase(chain_node.seal_block(now=tip_time() + INTERVAL)), reward_atoms(2))
        self.paid(10, burn=self.floor() * 10)
        light = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertLess(self.coinbase(light), reward_atoms(3))
        _reset()
        self.assertEqual(chain_node.load_chain(self.log), {"height": 3, "dropped": 0})
        self.assertEqual(chain_node.consensus_settings()["REWARD_BY_WORK_FROM_HEIGHT"], "3")

    def test_supply_separates_unminted_from_burned(self) -> None:
        burn = self.floor() * 250_000
        self.paid(250_000, burn=burn)
        chain_node.seal_block(now=tip_time() + INTERVAL)
        sup = chain_node.supply()
        self.assertEqual(sup["scheduled_atoms"], reward_atoms(1) + reward_atoms(2))
        self.assertEqual(sup["minted_atoms"], reward_atoms(1) + reward_atoms(2) // 4)
        self.assertEqual(sup["unminted_atoms"], reward_atoms(2) - reward_atoms(2) // 4)
        self.assertEqual(sup["removed_atoms"], burn)
        self.assertEqual(sup["exists_atoms"] + sup["removed_atoms"], sup["minted_atoms"])


if __name__ == "__main__":
    unittest.main()
