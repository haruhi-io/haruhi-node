"""A price that follows the supply (docs/SUPPLY-SIM.md)."""

from __future__ import annotations

import copy
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from chain import node as chain_node
from chain.burn_floor import WorkWindow, supply_reward
from chain.emission import ATOMS_PER_COIN, reward_atoms
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer
from test_block_rate import _reset, tip_time, work

INTERVAL = chain_node.BLOCK_INTERVAL_S
HALF = 43_200


def quiet(height: int, exists=None) -> dict:
    coinbase = {"coinbase": True}
    if exists is not None:
        coinbase["exists_atoms"] = exists
    return {"height": height, "tx": [coinbase], "pouw": {"work": []}}


def busy(height: int, units: int) -> dict:
    return {**quiet(height), "pouw": {"work": [{"work_units": units}]}}


class ReferenceTests(unittest.TestCase):
    def window(self, units: int = 1000, fall_half: int = HALF) -> WorkWindow:
        w = WorkWindow(3, fall_half=fall_half)
        for h in range(1, 4):
            w.push_block(busy(h, units))
        return w

    def test_it_falls_by_half_in_the_time_set_and_no_faster(self) -> None:
        w = self.window()
        for h in range(4, 7):
            w.push_block(busy(h, 10))
        self.assertEqual(w.median(1), 10)
        self.assertAlmostEqual(w.reference(1), 1000, delta=1)
        for h in range(7, 7 + HALF):
            w.push_block(quiet(h))  # time passes without jobs too
        self.assertAlmostEqual(w.reference(1), 500, delta=2)

    def test_a_small_reference_falls_too(self) -> None:
        w = self.window(units=20)
        for h in range(4, 4 + 3):
            w.push_block(busy(h, 1))
        for h in range(7, 7 + 2 * HALF):
            w.push_block(quiet(h))
        self.assertIn(w.reference(1), (4, 5))

    def test_it_rises_at_once(self) -> None:
        w = self.window()
        for h in range(4, 7):
            w.push_block(busy(h, 5000))
        self.assertEqual(w.reference(1), 5000)

    def test_the_bootstrap_value_does_not_linger(self) -> None:
        w = WorkWindow(5, fall_half=HALF)
        w.push_block(busy(1, 10))
        self.assertEqual(w.reference(1000), 1000)
        for h in range(2, 6):
            w.push_block(busy(h, 10))
        self.assertEqual(w.reference(1000), 10)

    def test_one_large_block_does_not_set_the_price(self) -> None:
        w = WorkWindow(5, fall_half=HALF)
        w.push_block(busy(1, 5000))
        self.assertEqual(w.reference(1000), 1000)

    def test_without_a_slow_fall_it_is_the_median(self) -> None:
        w = self.window(fall_half=0)
        for h in range(4, 7):
            w.push_block(busy(h, 10))
        self.assertEqual(w.reference(1), w.median(1))

    def test_a_copy_goes_its_own_way(self) -> None:
        w = self.window()
        for h in range(4, 7):
            w.push_block(busy(h, 10))
        w.push_block(quiet(7, exists=7))
        c = w.copy()
        self.assertGreater(c.reference(1), 990)
        self.assertEqual((c.exists, c.reference(1), c.fall_half), (7, w.reference(1), HALF))
        c.push_block(quiet(5, exists=9))
        self.assertEqual(w.exists, 7)

    def test_junk_in_the_field_changes_nothing(self) -> None:
        w = self.window()
        w.push_block(quiet(4, exists=7))
        for junk in ("x", None, -1, 1.5, True, [], {}):
            w.push_block(quiet(5, exists=junk))
        self.assertEqual(w.exists, 7)


class RewardTests(unittest.TestCase):
    def test_a_day_of_full_blocks_costs_the_share_set(self) -> None:
        full = reward_atoms(1)
        for coins in (1_000, 6_600, 200_000):
            r = supply_reward(full, coins * ATOMS_PER_COIN, 200, 1440)
            self.assertAlmostEqual(r * 1440 / ATOMS_PER_COIN, 0.02 * coins, places=2)
        self.assertEqual(supply_reward(full, 10**9 * ATOMS_PER_COIN, 200, 1440), full)
        self.assertGreater(supply_reward(full, 0, 200, 1440), 0)

    @unittest.skipUnless((Path(__file__).resolve().parent.parent / "scripts" / "sim_supply.py").exists(),
                         "the supply model is not in this copy")
    def test_it_is_the_rule_the_model_ran(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
        import sim_supply as sim

        r = next(x for x in sim.RULES if x.name == "2%, slow fall, 7 d")
        self.assertEqual((r.day_costs * 10_000, r.fall_days * 1440, r.window_steps * sim.STEP_BLOCKS),
                         (chain_node.SUPPLY_PRICE_DAY_BPS, chain_node.PRICE_FALL_HALF_BLOCKS, 10_080))
        for coins in (0, 6_600, 500_000, 5_000_000):
            self.assertAlmostEqual(supply_reward(50 * ATOMS_PER_COIN, coins * ATOMS_PER_COIN, 200, 1440) / ATOMS_PER_COIN,
                                   50 * r.scale(coins, 50.0), places=6)


class AtomsTests(unittest.TestCase):
    def test_the_sum_is_always_right(self) -> None:
        rng, d = random.Random(3), chain_node._Atoms()
        for i in range(3000):
            k = str(rng.randrange(20))
            op = rng.randrange(20)
            if op == 0:
                d.clear()
            elif op == 1:
                d.pop(k, 0)
            elif op == 2:
                d.update({k: 5, "z": 6})
            elif op == 3 and k in d:
                del d[k]
            else:
                d[k] = rng.randrange(1000)
            self.assertEqual(d.total, sum(d.values()))
        with self.assertRaises(KeyError):
            d.pop("nobody")
        self.assertEqual(d.total, sum(d.values()))
        for sneaky in (lambda: d.setdefault("q", 5), d.popitem, lambda: d.__ior__({"q": 5})):
            self.assertRaises(TypeError, sneaky)


class ChainTests(unittest.TestCase):
    """On from block 2: block 3 is the first whose price follows the supply."""

    SETTINGS = {"FEE_REQUIRED_FROM_HEIGHT": 2, "BURN_FLOOR_WORK_TARGET": 1_000, "BURN_FLOOR_WINDOW_BLOCKS": 3,
                "REWARD_BY_WORK_FROM_HEIGHT": 0, "AUTO_SEAL": False, "SUPPLY_PRICE_FROM_HEIGHT": 2}

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.log = Path(self.tmp.name) / "chain.jsonl"
        for k, v in {**self.SETTINGS, "CHAIN_DATA": str(self.log)}.items():
            p = mock.patch.object(chain_node, k, v)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(_reset)
        _reset()
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.payer = self.store.create("payer").address
        self.miner = self.store.create("miner").address
        self.nonce = 0
        chain_node.submit_work(work(self.payer, units=1_000))
        self.seal()

    def seal(self) -> dict:
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        self.assertIsNotNone(block)
        return block

    def floor(self) -> int:
        return chain_node.pending_work()["min_burn_atoms_per_unit"]

    def job(self, units: int, burn: int | None = None) -> dict:
        req = work(self.miner, units=units)
        burn = max(self.floor() * units, 1000) if burn is None else burn
        req.payment = build_signed_transfer(
            keypair=self.store.keypair("payer"), from_address=self.payer, to_address=self.miner,
            atoms=1_000, fee_atoms=burn, nonce=self.nonce)
        chain_node.submit_work(req)
        self.nonce += 1
        return self.seal()

    def test_every_block_states_the_coins_and_the_next_price_follows(self) -> None:
        self.assertNotIn("exists_atoms", chain_node._blocks[1]["tx"][0])
        self.assertGreater(self.floor(), reward_atoms(2) // 1_001)  # block 2 still has the old price
        self.job(100)
        for units in (100, 1_000, 5_000):
            tip = chain_node._blocks[-1]["tx"][0]
            self.assertEqual(tip["exists_atoms"], chain_node.supply()["exists_atoms"])
            day = chain_node.paid_reward_atoms(tip_height() + 1) * 1440
            self.assertAlmostEqual(day / tip["exists_atoms"], 0.02, places=4)
            burn = self.floor() * units
            block = self.job(units)
            self.assertLessEqual(block["tx"][0]["value_atoms"], burn)  # paying yourself never gains
        self.assertEqual(self.seal()["tx"][0]["exists_atoms"], chain_node.supply()["exists_atoms"])  # no jobs

    def test_a_replay_and_a_sync_reach_the_same_state(self) -> None:
        for units in (100, 700, 40):
            self.job(units)
        self.seal()
        before = (chain_node.supply(), self.floor(), chain_node.price_work(6))
        blocks = chain_node._blocks[:]
        blocks = [blocks[i] for i in range(len(blocks))]
        _reset()
        self.assertEqual(chain_node.load_chain(self.log), {"height": 5, "dropped": 0})
        self.assertEqual((chain_node.supply(), self.floor(), chain_node.price_work(6)), before)
        _reset()
        with mock.patch.object(chain_node, "CHAIN_DATA", ""):
            chain_node._extend_locked(blocks[1:])
        self.assertEqual((chain_node.supply(), self.floor(), chain_node.price_work(6)), before)

    def forged(self, change) -> dict:
        """The next block with its coinbase changed and its hash made right again."""
        block = copy.deepcopy(self.job(100))
        parent = chain_node._blocks[-2]
        chain_node._blocks[:] = chain_node._blocks[:-1]
        chain_node._rebuild_state_locked()
        change(block["tx"][0])
        block["hash"] = chain_node._block_hash(block["height"], parent["hash"], block["pouw"]["work_root"],
                                               chain_node.tx_root(block["tx"]), block["time"], "", "")
        return block

    def refused(self, change) -> None:
        self.job(100)
        block = self.forged(change)
        state = (chain_node.supply(), tip_height())
        with mock.patch.object(chain_node, "CHAIN_DATA", ""), self.assertRaises(HTTPException):
            chain_node._extend_locked([block])
        self.assertEqual((chain_node.supply(), tip_height()), state)

    def test_the_forging_itself_is_sound(self) -> None:
        self.job(100)
        block = self.forged(lambda c: None)
        with mock.patch.object(chain_node, "CHAIN_DATA", ""):
            chain_node._extend_locked([block])
        self.assertEqual(tip_height(), 3)

    def test_a_block_that_misstates_the_coins_is_refused(self) -> None:
        self.refused(lambda c: c.update(exists_atoms=c["exists_atoms"] + 1))

    def test_a_block_that_states_nothing_or_junk_is_refused(self) -> None:
        for junk in ("9", 1.0, True, -1, None):
            with self.subTest(junk):
                self.setUp()
                self.refused(lambda c, j=junk: c.update(exists_atoms=j))
        self.setUp()
        self.refused(lambda c: c.pop("exists_atoms"))
        self.setUp()
        self.refused(lambda c: c.update(exists_atoms=float(c["exists_atoms"])))  # right, but not a whole number

    def test_the_full_reward_is_refused_once_the_rule_is_on(self) -> None:
        self.refused(lambda c: c.update(value_atoms=reward_atoms(3)))

    def test_too_small_a_burn_is_refused(self) -> None:
        self.job(100)
        with self.assertRaises(HTTPException) as e:
            self.job(100, burn=self.floor() * 100 - 1)
        self.assertEqual(e.exception.status_code, 402)

    def test_people_running_short_does_not_raise_the_price(self) -> None:
        self.job(10)  # still at the old price, which the payer could not afford for more
        for _ in range(3):
            self.job(1_000)
        before = self.floor()
        for _ in range(3):
            self.job(10)
        self.assertEqual(chain_node.median_work(), 10)
        self.assertAlmostEqual(self.floor() / before, 1.0, places=2)
        self.assertGreater(chain_node.pending_work()["burn_floor_median_work"], 990)

    def test_it_waits_for_paid_jobs_and_the_reward_by_work(self) -> None:
        self.job(100)
        full = reward_atoms(chain_node.next_work_height())
        self.assertLess(chain_node.paid_reward_atoms(3), full)
        for name in ("FEE_REQUIRED_FROM_HEIGHT", "REWARD_BY_WORK_FROM_HEIGHT", "BURN_FLOOR_ADAPTIVE_FROM_HEIGHT"):
            with self.subTest(name), mock.patch.object(chain_node, name, 100):
                self.assertEqual(chain_node.paid_reward_atoms(3), full)


class OffTests(ChainTests):
    """Switched off, nothing changes: not the blocks, the price or the published settings."""

    SETTINGS = {**ChainTests.SETTINGS, "SUPPLY_PRICE_FROM_HEIGHT": 10**12}
    for _name in [n for n in dir(ChainTests) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def test_blocks_and_prices_are_the_old_ones(self) -> None:
        for units in (100, 300, 40):
            window = chain_node._work_window
            self.assertEqual(self.floor(), -(-reward_atoms(window.work_height + 1) // window.median(1_000)))
            self.assertEqual(set(self.job(units)["tx"][0]), {"txid", "coinbase", "value_atoms", "outputs"})

    def test_settings_are_published_only_once_set(self) -> None:
        names = {"SUPPLY_PRICE_FROM_HEIGHT", "SUPPLY_PRICE_DAY_BPS", "PRICE_FALL_HALF_BLOCKS"}
        self.assertFalse(names & set(chain_node.consensus_settings()))
        with mock.patch.object(chain_node, "SUPPLY_PRICE_FROM_HEIGHT", 0):
            s = chain_node.consensus_settings()
        self.assertEqual({k: s[k] for k in names}, {"SUPPLY_PRICE_FROM_HEIGHT": "0", "SUPPLY_PRICE_DAY_BPS": "200",
                                                    "PRICE_FALL_HALF_BLOCKS": "43200"})

    def test_a_junk_field_from_a_peer_does_not_stop_the_node(self) -> None:
        self.job(100)
        block = self.forged(lambda c: c.update(exists_atoms="junk"))
        with mock.patch.object(chain_node, "CHAIN_DATA", ""):
            chain_node._extend_locked([block])
        self.assertEqual(tip_height(), 3)


def tip_height() -> int:
    return chain_node._blocks[-1]["height"]


if __name__ == "__main__":
    unittest.main()
