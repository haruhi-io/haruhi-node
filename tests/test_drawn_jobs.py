"""The chain's own jobs, rounds, batches, checks and pay (docs/DRAWN-JOBS.md)."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

from chain import drawn
from chain import node as chain_node
from chain.emission import reward_atoms
from haruhi_wallet.store import WalletStore
from haruhi_wallet.tx import build_signed_transfer
from proto import drawn as jobs
from proto import trace as trace_mod
from test_block_rate import _reset, tip_time, work

INTERVAL = chain_node.BLOCK_INTERVAL_S
FEE = chain_node.MIN_TX_FEE_ATOMS
ROOT = "ab" * 32
SHA = "cd" * 32


def seal(times: int = 1) -> dict:
    for _ in range(times):
        block = chain_node.seal_block(now=tip_time() + INTERVAL)
        assert block is not None
    return block


def seal_to(height: int) -> dict:
    return seal(height - chain_node._blocks[-1]["height"])


class JobTests(unittest.TestCase):
    def test_the_jobs_are_pinned(self) -> None:
        j = jobs.job("ab" * 32, "someone", 7)
        self.assertEqual(j, jobs.job("ab" * 32, "someone", 7))
        self.assertEqual(hashlib.sha256(repr(sorted(j.items())).encode()).hexdigest()[:16], PINNED_JOB)

    def test_no_two_jobs_are_alike(self) -> None:
        seen = {jobs.job(s, a, i)["prompt"] for s in ("s1", "s2") for a in ("a", "b") for i in range(200)}
        self.assertEqual(len(seen), 800)

    def test_the_sampling_seed_can_go_in_a_reveal(self) -> None:
        self.assertTrue(all(0 <= jobs.job("s", "a", i)["sample_seed"] < 2**62 for i in range(500)))


class RoundTests(unittest.TestCase):
    def setUp(self) -> None:
        p = mock.patch.object(drawn, "DRAWN_JOBS_FROM_HEIGHT", 5)
        p.start()
        self.addCleanup(p.stop)

    def test_every_block_from_the_first_batch_on_takes_exactly_one_round(self) -> None:
        self.assertIsNone(drawn.open_round(15))
        self.assertEqual([drawn.open_round(h) for h in (16, 75, 76, 135, 136)], [0, 0, 1, 1, 2])
        self.assertEqual(drawn.round_at(75, drawn.LAST_BATCH), 0)
        self.assertIsNone(drawn.round_at(74, drawn.LAST_BATCH))
        self.assertEqual(drawn.round_at(5 + 60 + 76, drawn.PICK_AT), 1)

    def test_a_round_pays_the_share_set(self) -> None:
        self.assertEqual(drawn.pick_atoms(0), reward_atoms(5) * 10 * 60 // (100 * 120))
        self.assertAlmostEqual(drawn.pick_atoms(0) / 10**8, 2.5, places=3)
        self.assertAlmostEqual(drawn.pick_atoms(3500) / drawn.pick_atoms(0), 0.5, places=3)  # after a halving

    def test_models(self) -> None:
        with mock.patch.object(drawn, "DRAWN_JOBS_MODEL", f"0|tiny={SHA};100|sha256:x={ROOT}"):
            self.assertEqual(drawn.model_at(99), ("tiny", SHA))
            self.assertEqual(drawn.model_at(100), ("sha256:x", ROOT))
        for bad in ("tiny", f"tiny={SHA}", "0|tiny", "0|tiny=xyz", f"0|={SHA}", f"5|a={SHA};5|b={SHA}", f"-1|a={SHA}"):
            with self.assertRaises(ValueError, msg=bad):
                drawn.parse_models(bad)

    def test_a_node_without_a_model_does_not_start(self) -> None:
        def start(**env: str) -> int:
            return subprocess.run([sys.executable, "-c", "import chain.drawn"], env={**os.environ, **env},
                                  capture_output=True).returncode
        self.assertNotEqual(start(DRAWN_JOBS_FROM_HEIGHT="1"), 0)
        self.assertNotEqual(start(DRAWN_JOBS_FROM_HEIGHT="0", DRAWN_JOBS_MODEL=f"0|a={SHA}"), 0)
        self.assertEqual(start(DRAWN_JOBS_FROM_HEIGHT="1", DRAWN_JOBS_MODEL=f"0|a={SHA}"), 0)


class DrawTests(unittest.TestCase):
    @staticmethod
    def batch(n: int, stakes: int = 0) -> dict:
        return {"n": n, "root": ROOT, "stakes": stakes}

    def test_nobody_gets_more_than_staked_nor_a_job_twice(self) -> None:
        batches = {"big": self.batch(10**6, 5), "one": self.batch(1, 1), "all": self.batch(7, 7), "open": self.batch(9)}
        for seed in "abcdef":
            picks = drawn.draw(batches, seed)
            self.assertEqual(Counter(a for a, _ in picks), {"big": 5, "one": 1, "all": 7, "open": 1})
            self.assertEqual(len(set(picks)), len(picks))
            self.assertTrue(all(0 <= i < batches[a]["n"] for a, i in picks))

    def test_the_chance_goes_by_the_jobs_computed(self) -> None:
        batches = {"a": self.batch(100, 120), "b": self.batch(300, 120)}
        got = Counter(a for s in range(60) for a, _ in drawn.draw(batches, str(s)))
        self.assertEqual(sum(got.values()), 60 * 120)
        self.assertAlmostEqual(got["b"] / 7200, 0.75, delta=0.03)

    def test_a_full_draw_keeps_a_few_picks_for_those_without_coins(self) -> None:
        stamped = {f"s{i}": self.batch(1) for i in range(200)}
        rich = {f"r{i}": self.batch(500, 100) for i in range(3)}
        kinds = Counter(a[0] for a, _ in drawn.draw({**stamped, **rich}, "x"))
        self.assertEqual(kinds, {"s": drawn.DRAWN_OPEN_PICKS, "r": drawn.DRAWN_PICKS - drawn.DRAWN_OPEN_PICKS})
        self.assertEqual(len(drawn.draw(rich, "x")), drawn.DRAWN_PICKS)
        self.assertEqual(len(drawn.draw(stamped, "x")), drawn.DRAWN_PICKS)
        self.assertEqual(drawn.draw({}, "x"), [])

    def test_the_order_batches_came_in_changes_nothing(self) -> None:
        b = {**{f"r{i}": self.batch(50 + i, 9) for i in range(20)}, **{f"s{i}": self.batch(3) for i in range(20)}}
        self.assertEqual(drawn.draw(b, "x"), drawn.draw(dict(reversed(b.items())), "x"))
        self.assertNotEqual(drawn.draw(b, "x"), drawn.draw(b, "y"))


class DrawnEnv(unittest.TestCase):
    """Rounds from block 5; block 1 gives `rich` a whole reward."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        for target, name, value in [
            (drawn, "DRAWN_JOBS_FROM_HEIGHT", 5), (drawn, "DRAWN_JOBS_MODEL", f"0|tiny={SHA}"),
            (drawn, "DRAWN_STAMP_N", 16), (drawn, "DRAWN_STAMP_MIN_TRIES", 2), (drawn, "DRAWN_STAMP_MAX_TRIES", 6),
            (chain_node, "AUTO_SEAL", False), (chain_node, "BURN_FLOOR_WORK_TARGET", 100),
        ]:
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        _reset()
        self.addCleanup(_reset)
        self.store = WalletStore(Path(self.tmp.name) / "w.json")
        self.rich = self.store.create("rich").address
        self.poor = self.store.create("poor").address
        self.mining = self.store.create("mining")
        chain_node.submit_work(work(self.rich, units=100))
        seal()
        self.funded = self.balance(self.rich)
        self.unit = drawn.stake_atoms(0)
        self.fee = drawn.pick_atoms(0) // 100
        self.assertGreater(self.funded, 10 * self.unit)

    def balance(self, address: str) -> int:
        return chain_node._balances.get(address, 0)

    def key(self, label: str):
        return self.store.keypair(label)

    def reg(self, who: str, most: int = 10**10, epoch: int = 0, mining: str = "mining") -> dict:
        return jobs.registration(self.key(who), self.key(mining), most, epoch)

    def batch(self, who: str, stakes: int = 0, n: int = 50, mining: str = "mining", **kw) -> dict:
        now = chain_node.drawn_now()
        address = getattr(self, who)
        if not stakes and "stamp" not in kw:
            kw["stamp"] = jobs.make_stamp(now["seed"], address, now["stamp"]["tries"], now["stamp"]["n"])
        if "reg" not in kw:
            kw["reg"] = None if address in chain_node._drawn.keys else self.reg(who)
        return jobs.sign_batch(self.key(mining), kw.pop("seed", now["seed"]), address=address,
                               round=kw.pop("round", now["round"]), n=n, root=ROOT, stakes=stakes, **kw)

    def refused(self, batch: dict, why: str) -> None:
        with self.assertRaises(HTTPException) as e:
            chain_node.submit_batch(batch)
        self.assertIn(why, e.exception.detail)

    def replays(self) -> None:
        """The chain as it is passes every rule from the start and gives the same state."""
        blocks = [copy.deepcopy(chain_node._blocks[i]) for i in range(len(chain_node._blocks))]
        def state():
            d = chain_node._drawn
            return (dict(chain_node._balances), vars(d), chain_node._exists_locked())
        before = copy.deepcopy(state())
        _reset()
        chain_node._extend_locked(blocks[1:])
        self.assertEqual(state(), before)
        chain_node._rebuild_state_locked()
        self.assertEqual(state(), before)
        # And as a node that starts again from its file reads it: block by block.
        log = Path(self.tmp.name) / "again.jsonl"
        log.write_text("".join(json.dumps(b) + "\n" for b in blocks[1:]))
        _reset()
        self.assertEqual(chain_node.load_chain(log), {"height": len(blocks) - 1, "dropped": 0})
        self.assertEqual(state(), before)


class ChainTests(DrawnEnv):
    def test_a_round_from_batch_to_deposit_back(self) -> None:
        seal_to(14)
        self.assertFalse(chain_node.drawn_now()["open"])
        seal()  # the next block is the first that takes batches
        exists = chain_node._exists_locked()
        self.assertTrue(chain_node.submit_batch(self.batch("rich", stakes=4))["accepted"])
        self.assertTrue(chain_node.submit_batch(self.batch("poor"))["accepted"])
        block = seal()
        self.assertEqual(sum("drawn_batch" in t for t in block["tx"]), 2)
        self.assertEqual(self.balance(self.rich), self.funded - 4 * self.unit - 3 * self.fee)
        self.assertEqual(chain_node._exists_locked(), exists - 3 * self.fee)
        self.assertEqual(chain_node.supply()["locked_atoms"]["drawn_job_deposits"], 4 * self.unit)
        self.assertEqual(chain_node.drawn_address(self.rich)["deposit_atoms"], 4 * self.unit)
        self.assertEqual(chain_node.wallet_history(self.rich)["txs"][0]["kind"], "drawn_batch")
        self.replays()
        seal_to(5 + drawn.PICK_AT - 1)
        self.assertIsNone(chain_node.drawn_round(0)["picks"])
        picked = seal()
        picks = chain_node.drawn_round(0)["picks"]
        self.assertEqual(Counter(p["address"] for p in picks), {self.rich: 4, self.poor: 1})
        self.assertEqual([(p["address"], p["job"]) for p in picks],
                         drawn.draw(chain_node._drawn.rounds[0], chain_node.draw_seed(picked)))
        self.replays()
        seal_to(5 + drawn.SETTLE_AT - 1)
        self.assertEqual(self.balance(self.rich), self.funded - 4 * self.unit - 3 * self.fee)
        seal()  # nobody revealed the four picks: their deposits are burned
        self.assertEqual(self.balance(self.rich), self.funded - 4 * self.unit - 3 * self.fee)
        self.assertEqual((chain_node._drawn.rounds, chain_node._drawn.picks, chain_node._drawn.locked_atoms()),
                         ({}, {1: []}, 0))  # round 1 had no batches
        self.replays()

    def test_what_a_batch_is_refused_for(self) -> None:
        seal_to(15)
        good = self.batch("rich", stakes=2)
        self.refused({**good, "n": 51}, "bad signature")
        self.refused({**good, "extra": 1}, "exactly the fields")
        self.refused({**good, "stakes": True}, "bad round")
        self.refused({**good, "stakes": 51}, "more picks staked")
        self.refused({**good, "stakes": 0}, "either a deposit or a stamp")
        self.refused(self.batch("rich", stakes=2, round=1), "takes no batches")
        self.refused(self.batch("rich", stakes=2, seed="00" * 32), "bad signature")  # signed for another chain
        self.refused(self.batch("rich", stakes=2, mining="poor"), "bad signature")
        self.refused(self.batch("rich", stakes=2, reg=None), "no mining key")
        self.refused(self.batch("rich", stakes=2, reg=self.reg("poor")), "did not authorise")
        self.refused(self.batch("rich", stakes=2, reg=self.reg("rich", most=2 * self.unit - 1)), "larger deposit")
        self.refused(self.batch("rich", stakes=30), "insufficient balance")
        self.refused(self.batch("poor", stakes=1), "insufficient balance")
        chain_node.submit_batch(good)
        with self.assertRaises(HTTPException):
            chain_node.submit_batch(good)  # waiting already
        seal()
        self.refused(self.batch("rich", stakes=1), "already handed in")

    def test_a_stamp_has_to_be_worth_what_the_round_asks(self) -> None:
        seal_to(15)
        seed = chain_node.drawn_now()["seed"]
        bad = next(k for k in range(1000) if not jobs.stamp_ok(seed, self.poor, {"nonce": k, "tries": 2}, 16))
        self.refused(self.batch("poor", stamp={"nonce": bad, "tries": 2}), "isn't worth")
        self.refused(self.batch("poor", stamp=jobs.make_stamp(seed, self.poor, 1, 16)), "must be worth 2")
        self.assertFalse(chain_node._batch_pool)

    def test_coins_promised_elsewhere_are_not_put_up(self) -> None:
        seal_to(15)
        chain_node.tx_send(build_signed_transfer(keypair=self.key("rich"), from_address=self.rich, to_address=self.poor,
                                                 atoms=self.funded - self.unit - self.fee, fee_atoms=FEE, nonce=0))
        self.refused(self.batch("rich", stakes=1), "insufficient balance")

    def test_coins_reserved_for_a_running_job_are_not_put_up(self) -> None:
        seal_to(15)
        batch = self.batch("rich", stakes=1)
        held = build_signed_transfer(keypair=self.key("rich"), from_address=self.rich, to_address=self.poor,
                                     atoms=self.funded - self.unit - self.fee, fee_atoms=FEE, nonce=0)
        chain_node._held[held.txid] = (held, 1e12, "")
        self.refused(batch, "insufficient balance")
        chain_node._held.clear()
        self.assertTrue(chain_node.submit_batch(batch)["accepted"])

    def test_undoing_a_block_brings_back_batches_and_deposits(self) -> None:
        seal_to(15)
        chain_node.submit_batch(self.batch("rich", stakes=1))
        seal()
        chain_node.submit_batch(self.batch("poor"))
        def state():
            return copy.deepcopy((vars(chain_node._drawn), chain_node._batch_pool, dict(chain_node._balances)))
        before, snap = state(), chain_node._snapshot_locked()
        with chain_node._chain_lock:
            chain_node._drain_mempool_locked(17)
        self.assertNotEqual(state(), before)
        chain_node._restore_locked(snap)
        self.assertEqual(state(), before)
        self.assertIn(self.rich, chain_node._drawn.rounds[0])

    def test_a_batch_whose_coins_are_gone_is_dropped_not_sealed(self) -> None:
        seal_to(15)
        chain_node.submit_batch(self.batch("rich", stakes=1))
        chain_node.tx_send(build_signed_transfer(keypair=self.key("rich"), from_address=self.rich, to_address=self.poor,
                                                 atoms=self.funded - self.unit - self.fee, fee_atoms=FEE, nonce=0))
        block = seal()
        self.assertEqual([k for t in block["tx"] for k in t if k in ("transfer", "drawn_batch")], ["transfer"])
        self.assertFalse(chain_node._batch_pool)
        self.replays()

    def test_a_batch_burns_a_fee_by_its_size(self) -> None:
        seal_to(15)
        chain_node.submit_batch(self.batch("rich", stakes=1))
        seal_to(75)
        chain_node.submit_batch(self.batch("rich", stakes=1))
        seal()
        fees = [r["fee_atoms"] for r in chain_node.wallet_history(self.rich)["txs"] if r.get("kind") == "drawn_batch"]
        later = drawn.pick_atoms(1) // 100
        self.assertEqual(sorted(fees), [later, 3 * self.fee])  # the first one registered the key
        self.assertEqual(chain_node.drawn_now()["fee_atoms"], later)

    def test_the_largest_deposits_go_in_first(self) -> None:
        seal_to(15)
        self.poor = next(a for k in range(99) if (a := self.store.create(f"p{k}").address) < self.rich)
        self.reg = lambda who, **kw: jobs.registration(
            self.key(who if who == "rich" else next(k for k in map("p{}".format, range(99))
                                                    if self.store.keypair(k).public_key_hex
                                                    and jobs.validator_address(self.store.keypair(k).public_key_hex) == self.poor)),
            self.key("mining"), 10**10, 0)
        with mock.patch.object(drawn, "MAX_BATCHES_PER_BLOCK", 1):
            chain_node.submit_batch(self.batch("poor"))
            chain_node.submit_batch(self.batch("rich", stakes=2))
            self.assertEqual([t["drawn_batch"]["address"] for t in seal()["tx"][1:]], [self.rich])
            self.assertEqual(list(chain_node._batch_pool), [self.poor])

    def test_only_a_higher_epoch_replaces_a_mining_key(self) -> None:
        seal_to(15)
        chain_node.submit_batch(self.batch("rich", stakes=1))
        seal_to(75)
        self.refused(self.batch("rich", stakes=1, mining="poor", reg=self.reg("rich", mining="poor")), "higher epoch")
        chain_node.submit_batch(self.batch("rich", stakes=1, mining="poor", reg=self.reg("rich", mining="poor", epoch=1)))
        seal_to(135)
        self.refused(self.batch("rich", stakes=1), "bad signature")  # the old key
        self.refused(self.batch("rich", stakes=1, reg=self.reg("rich")), "higher epoch")
        self.replays()

    def test_stamps_get_dearer_while_the_seats_are_full(self) -> None:
        asked = []
        with mock.patch.object(drawn, "DRAWN_OPEN_SEATS", 1):
            for close in (75, 135, 195):
                seal_to(close - 1)
                asked.append(chain_node.drawn_now()["stamp"]["tries"])
                chain_node.submit_batch(self.batch("poor"))
                seal()
            self.replays()
            self.assertEqual(asked, [2, 4, 6])
            seal_to(255)
            self.assertEqual(chain_node.drawn_now()["stamp"]["tries"], 3)
            chain_node.submit_batch(self.batch("poor"))
            seal()
            self.refused(self.batch("rich"), "every seat")

    def test_a_block_holds_only_so_many_stamps(self) -> None:
        seal_to(15)
        with mock.patch.object(drawn, "MAX_STAMPS_PER_BLOCK", 1):
            chain_node.submit_batch(self.batch("poor"))
            chain_node.submit_batch(self.batch("rich"))
            for left in (1, 0):
                self.assertEqual(sum("drawn_batch" in t for t in seal()["tx"]), 1)
                self.assertEqual(len(chain_node._batch_pool), left)
            self.replays()

    def test_a_forged_block_is_refused(self) -> None:
        seal_to(15)
        chain_node.submit_batch(self.batch("rich", stakes=1))
        chain_node.submit_batch(self.batch("poor"))
        good = copy.deepcopy(seal())
        blocks = [chain_node._blocks[i] for i in range(16)]
        rich = next(i for i, t in enumerate(good["tx"]) if t.get("drawn_batch", {}).get("stakes"))
        poor = next(i for i, t in enumerate(good["tx"]) if t.get("drawn_batch", {}).get("stamp"))

        def with_change(change) -> dict:
            b = copy.deepcopy(good)
            change(b["tx"])
            b["hash"] = chain_node._block_hash(b["height"], blocks[-1]["hash"], b["pouw"]["work_root"],
                                               chain_node.tx_root(b["tx"]), b["time"])
            return b

        seed = chain_node.drawn_now()["seed"]
        bad = next(k for k in range(1000) if not jobs.stamp_ok(seed, self.poor, {"nonce": k, "tries": 2}, 16))
        changes = {
            "unchanged": lambda tx: None,
            "more jobs": lambda tx: tx[rich]["drawn_batch"].update(n=51),
            "no deposit": lambda tx: tx[rich]["drawn_batch"].update(stakes=0),
            "twice": lambda tx: tx.append(tx[rich]),
            "no stamp": lambda tx: tx[poor]["drawn_batch"]["stamp"].update(nonce=bad),
            "an extra field": lambda tx: tx[poor]["drawn_batch"].update(x=1),
            "other round": lambda tx: tx[rich]["drawn_batch"].update(round=1),
        }
        for name, change in changes.items():
            block = with_change(change)
            _reset()
            chain_node._extend_locked(copy.deepcopy(blocks[1:]))
            if name == "unchanged":
                chain_node._extend_locked([block])
                continue
            with self.assertRaises(HTTPException, msg=name):
                chain_node._extend_locked([block])
            self.assertEqual((chain_node._blocks[-1]["height"], chain_node._drawn.rounds), (15, {}), name)

    def test_a_restart_does_not_check_its_own_stamps_again_but_a_peer_does(self) -> None:
        log = Path(self.tmp.name) / "chain.jsonl"
        seal_to(15)
        chain_node.submit_batch(self.batch("poor"))
        seal()
        blocks = [copy.deepcopy(chain_node._blocks[i]) for i in range(17)]
        log.write_text("".join(json.dumps(b) + "\n" for b in blocks[1:]))
        with mock.patch.object(drawn, "stamp_ok", side_effect=AssertionError("checked")) as check:
            _reset()
            self.assertEqual(chain_node.load_chain(log)["height"], 16)
            self.assertIn(self.poor, chain_node._drawn.rounds[0])
            check.assert_not_called()
            _reset()
            with self.assertRaises(AssertionError):
                chain_node._extend_locked(blocks[1:])
            check.assert_called()

    def test_a_batch_in_a_replaced_block_is_queued_again(self) -> None:
        seal_to(15)
        chain_node.submit_batch(self.batch("poor"))
        pools = chain_node._pools_locked()
        gone = copy.deepcopy(seal())
        blocks = [copy.deepcopy(chain_node._blocks[i]) for i in range(16)]
        for waiting, replaced in ((pools, []), (({}, {}, {}, {}, [], ({}, {})), [gone])):
            _reset()
            chain_node._extend_locked(copy.deepcopy(blocks[1:]))
            self.assertEqual(chain_node._requeue_locked(waiting, replaced)["batches"], 1)
            self.assertIn(self.poor, chain_node._batch_pool)
            seal()
            self.assertIn(self.poor, chain_node._drawn.rounds[0])

    def test_the_stated_supply_counts_the_deposits(self) -> None:
        with mock.patch.object(chain_node, "SUPPLY_PRICE_FROM_HEIGHT", 2):
            seal_to(15)
            chain_node.submit_batch(self.batch("rich", stakes=3))
            block = seal()
            self.assertEqual(block["tx"][0]["exists_atoms"], self.funded - 3 * self.fee)
            seal_to(5 + drawn.SETTLE_AT)
            self.assertEqual(chain_node._blocks[-1]["tx"][0]["exists_atoms"], self.balance(self.rich))
            self.replays()


def toy(address: str, i: int, seed: str, model: str = "") -> trace_mod.Trace:
    j = jobs.job(seed, address, i)
    return trace_mod.toy_trace(model + j["prompt"], jobs.JOB_TOKENS, j["temperature"], j["sample_seed"])


class CheckedEnv(DrawnEnv):
    """`boss` is the start checker. Traces and replays come from the toy model."""

    def setUp(self) -> None:
        super().setUp()
        self.boss = self.store.create("boss").address
        self.cheat = self.store.create("cheat").address
        self.gone = self.store.create("gone").address
        p = mock.patch.object(drawn, "DRAWN_START_CHECKERS", self.boss)
        p.start()
        self.addCleanup(p.stop)
        for who in (self.cheat, self.gone):
            chain_node.submit_work(work(who, units=100))
            seal()
        self.each = drawn.pick_atoms(0)
        self.roots: dict = {}

    def hand_in(self, who: str, stakes: int, n: int = 5, model: str = "") -> None:
        address, seed = getattr(self, who), chain_node.drawn_now()["seed"]
        traces = [toy(address, i, seed, model) for i in range(n)]
        self.roots[address] = (traces, [t.root() for t in traces])
        now = chain_node.drawn_now()
        stamp = None if stakes else jobs.make_stamp(seed, address, now["stamp"]["tries"], now["stamp"]["n"])
        reg = None if address in chain_node._drawn.keys else self.reg(who)
        chain_node.submit_batch(jobs.sign_batch(
            self.key("mining"), seed, address=address, round=now["round"], n=n, stakes=stakes, stamp=stamp, reg=reg,
            root=jobs.batch_root(self.roots[address][1])))

    def reveals(self, rnd: int, skip: tuple = ()) -> list[dict]:
        r = chain_node.drawn_round(rnd)
        return [jobs.make_reveal(rnd, p["address"], p["job"], self.roots[p["address"]][0][p["job"]],
                                 self.roots[p["address"]][1], r["pick_seed"])
                for p in r["picks"] if p["address"] not in skip]

    def check(self, rnd: int, address: str) -> dict:
        """What an honest checker finds, by replaying each answer."""
        r, verdicts, values = chain_node.drawn_round(rnd), "", []
        seed = chain_node.draw_seed(chain_node._blocks[r["start_height"]])
        for p in chain_node.drawn_checker(rnd, address)["picks"]:
            shown = chain_node.drawn_reveal(rnd, p["address"], p["job"])
            prompt = jobs.job(seed, p["address"], p["job"])["prompt"]
            at, own = jobs.positions(r["pick_seed"], p["address"], p["job"])
            off = [trace_mod.compare_logits(x["ids"], x["logits"], trace_mod.toy_logits(prompt, shown["tokens"][:k]))
                   for x, k in zip(shown["leaves"], at)]
            verdicts += "x" if any(off) else "m"
            values.append(jobs.own_values(trace_mod.toy_logits(prompt, shown["tokens"][:own])))
        return jobs.opening(address, rnd, verdicts, values, "0a" * 16)

    def sheet(self, who: str, opening: dict, **kw) -> dict:
        address = getattr(self, who)
        kw.setdefault("reg", None if address in chain_node._drawn.keys else self.reg(who, most=0))
        return jobs.sign_sheet(self.key("mining"), opening, chain_node.drawn_round(opening["round"])["pick_seed"], **kw)

    def send(self, kind: str, t: dict) -> None:
        chain_node.submit_proof({kind: t})

    def not_taken(self, kind: str, t: dict, why: str) -> None:
        with self.assertRaises(HTTPException) as e:
            self.send(kind, t)
        self.assertIn(why, e.exception.detail)


class PayTests(CheckedEnv):
    def test_a_round_from_batch_to_pay(self) -> None:
        seal_to(15)
        before = {a: self.balance(a) for a in (self.rich, self.cheat, self.gone, self.poor, self.boss)}
        self.hand_in("rich", 3)
        self.hand_in("cheat", 3, model="smaller")
        self.hand_in("gone", 2)
        self.hand_in("poor", 0)
        seal_to(5 + drawn.PICK_AT)
        exists = chain_node._exists_locked()
        minted = chain_node.supply()["minted_atoms"]
        reveals = self.reveals(0, skip=(self.gone,))
        self.assertEqual(len(reveals), 7)
        for r in reveals:
            self.send("drawn_reveal", r)
        seal()
        self.replays()
        seal_to(5 + drawn.SHEETS[0] - 1)
        o = self.check(0, self.boss)
        self.assertEqual(sorted(o["verdicts"]), list("mmmmxxx"))
        self.send("drawn_sheet", self.sheet("boss", o))
        seal_to(5 + drawn.OPENINGS[0] - 1)
        self.send("drawn_open", o)
        seal()
        self.replays()
        block = seal_to(5 + drawn.SETTLE_AT)
        entry = block["tx"][-1]["drawn_pay"]
        self.assertEqual([entry[k] for k in ("paid", "failed", "silent", "undecided")], [4, 3, 2, 0])
        self.assertEqual(entry["burned_atoms"], 5 * self.unit)
        part = self.each * 5 // 100
        after = {a: self.balance(a) - before[a] for a in before}
        self.assertEqual(after, {self.rich: 3 * (self.each - part) - 3 * self.fee,
                                 self.cheat: -3 * self.unit - 3 * self.fee, self.gone: -2 * self.unit - 3 * self.fee,
                                 self.poor: self.each - part, self.boss: 7 * part})
        made = sum(x for _, x in entry["pay"])
        self.assertEqual(chain_node._exists_locked(), exists + made - 5 * self.unit)
        s = chain_node.supply()
        self.assertEqual(s["minted_atoms"], minted + made)
        self.assertGreaterEqual(s["unminted_atoms"], 0)
        self.assertEqual(chain_node.wallet_history(self.poor)["txs"][0]["kind"], "drawn_pay")
        self.assertEqual(chain_node._drawn.passed, {0: {self.rich: 3, self.poor: 1}})
        self.assertGreater(self.balance(self.poor), self.unit + self.fee)  # one pick pays for the next deposit
        self.replays()
        # From now on those whose picks passed check too, and never their own.
        self.hand_in("rich", 3)
        self.hand_in("poor", 1)
        seal_to(5 + 120 + drawn.PICK_AT)
        seated = [(p["address"], set(p["checkers"])) for p in chain_node.drawn_round(2)["picks"]]
        self.assertEqual(len(seated), 4)
        for a, checkers in seated:
            self.assertEqual(checkers, {self.boss, self.rich, self.poor} - {a})
        self.replays()

    def test_without_a_verdict_nobody_wins_or_loses(self) -> None:
        seal_to(15)
        before = self.balance(self.rich)
        self.hand_in("rich", 3)
        seal_to(5 + drawn.PICK_AT)
        for r in self.reveals(0):
            self.send("drawn_reveal", r)
        entry = seal_to(5 + drawn.SETTLE_AT)["tx"][-1]["drawn_pay"]
        self.assertEqual((entry["undecided"], entry["pay"], entry["burned_atoms"]), (3, [], 0))
        self.assertEqual(self.balance(self.rich), before - 3 * self.fee)

    def test_what_reveals_sheets_and_openings_are_refused_for(self) -> None:
        seal_to(15)
        self.hand_in("rich", 2)
        self.hand_in("poor", 0)
        seal_to(5 + drawn.PICK_AT)
        good = next(r for r in self.reveals(0) if r["address"] == self.rich)
        picked = [i for a, i in chain_node._drawn.picks[0] if a == self.rich]
        other = next(i for i in range(5) if i not in picked)
        seed = chain_node.drawn_round(0)["pick_seed"]
        t, roots = self.roots[self.rich]
        self.not_taken("drawn_reveal", jobs.make_reveal(0, self.rich, other, t[other], roots, seed), "wasn't picked")
        self.not_taken("drawn_reveal", jobs.make_reveal(0, self.rich, good["job"], t[other], roots, seed), "committed to")
        self.not_taken("drawn_reveal", {**good, "tokens": [0] + good["tokens"][1:]}, "committed to")
        bad = copy.deepcopy(good)
        bad["leaves"][0]["logits"][0] += 1.0
        self.not_taken("drawn_reveal", bad, "not in the committed trace")
        bad["leaves"][0]["logits"][0] = 7
        self.not_taken("drawn_reveal", bad, "malformed")
        self.not_taken("drawn_reveal", {**good, "x": 1}, "exactly the fields")
        self.not_taken("drawn_reveal", {**good, "round": 1}, "doesn't take")
        for r in self.reveals(0):
            self.send("drawn_reveal", r)
        seal()
        self.not_taken("drawn_reveal", good, "already revealed")
        o = self.check(0, self.boss)
        self.not_taken("drawn_sheet", self.sheet("boss", o), "doesn't take")
        seal_to(5 + drawn.SHEETS[0] - 1)
        self.not_taken("drawn_sheet", self.sheet("cheat", {**o, "address": self.cheat}), "nothing to check")
        self.not_taken("drawn_sheet", self.sheet("boss", o, reg=None), "no mining key")
        self.not_taken("drawn_sheet", {**self.sheet("boss", o), "commit": ROOT}, "bad signature")
        self.send("drawn_sheet", self.sheet("boss", o))
        seal()
        self.not_taken("drawn_sheet", self.sheet("boss", o), "already handed in")
        self.not_taken("drawn_open", o, "doesn't take")
        seal_to(5 + drawn.OPENINGS[0] - 1)
        self.not_taken("drawn_open", {**o, "verdicts": "x" * 3}, "committed to")
        self.not_taken("drawn_open", {**o, "address": self.rich}, "committed to")
        self.send("drawn_open", o)
        seal()
        self.not_taken("drawn_open", o, "already opened")

    def test_an_opening_needs_a_verdict_for_each_pick(self) -> None:
        seal_to(15)
        self.hand_in("rich", 2)
        seal_to(5 + drawn.PICK_AT)
        for r in self.reveals(0):
            self.send("drawn_reveal", r)
        seal_to(5 + drawn.SHEETS[0] - 1)
        o = self.check(0, self.boss)
        short = {**o, "verdicts": "m", "values": o["values"][:1]}
        self.send("drawn_sheet", self.sheet("boss", short))
        seal_to(5 + drawn.OPENINGS[0] - 1)
        self.not_taken("drawn_open", short, "one verdict per")

    def test_a_block_that_pays_something_else_is_refused(self) -> None:
        seal_to(15)
        self.hand_in("rich", 1)
        good = copy.deepcopy(seal_to(5 + drawn.SETTLE_AT))
        blocks = [copy.deepcopy(chain_node._blocks[i]) for i in range(len(chain_node._blocks) - 1)]
        changes = {"unchanged": lambda tx: None, "left out": lambda tx: tx.pop(),
                   "more": lambda tx: tx[-1]["drawn_pay"].update(pay=[[self.rich, 5]]), "twice": lambda tx: tx.append(tx[-1])}
        for name, change in changes.items():
            b = copy.deepcopy(good)
            change(b["tx"])
            b["hash"] = chain_node._block_hash(b["height"], blocks[-1]["hash"], b["pouw"]["work_root"],
                                               chain_node.tx_root(b["tx"]), b["time"])
            _reset()
            chain_node._extend_locked(copy.deepcopy(blocks[1:]))
            if name == "unchanged":
                chain_node._extend_locked([b])
                continue
            with self.assertRaises(HTTPException, msg=name):
                chain_node._extend_locked([b])

    def test_proofs_in_a_replaced_block_are_queued_again(self) -> None:
        seal_to(15)
        self.hand_in("rich", 2)
        seal_to(5 + drawn.PICK_AT)
        blocks = [copy.deepcopy(chain_node._blocks[i]) for i in range(len(chain_node._blocks))]
        for r in self.reveals(0):
            self.send("drawn_reveal", r)
        gone = copy.deepcopy(seal())
        _reset()
        chain_node._extend_locked(blocks[1:])
        self.assertEqual(chain_node._requeue_locked(({}, {}, {}, {}, [], ({}, {})), [gone])["proofs"], 2)
        seal()
        self.assertEqual(len(chain_node._drawn.checks[0]["reveals"]), 2)

    def test_undoing_a_block_forgets_its_reveals(self) -> None:
        seal_to(15)
        self.hand_in("rich", 2)
        seal_to(5 + drawn.PICK_AT)
        for r in self.reveals(0):
            self.send("drawn_reveal", r)
        snap = chain_node._snapshot_locked()
        with chain_node._chain_lock:
            chain_node._drain_mempool_locked(chain_node._blocks[-1]["height"] + 1)
        self.assertEqual((len(chain_node._drawn.checks[0]["reveals"]), len(chain_node._proof_pool)), (2, 0))
        chain_node._restore_locked(snap)
        self.assertEqual((len(chain_node._drawn.checks[0]["reveals"]), len(chain_node._proof_pool)), (0, 2))

    def test_paid_jobs_leave_a_tenth_of_the_reward(self) -> None:
        full = reward_atoms(chain_node.next_work_height())
        self.assertEqual(chain_node.paid_reward_atoms(4), full)
        self.assertEqual(chain_node.paid_reward_atoms(5), full - full // 10)
        with mock.patch.object(chain_node, "SUPPLY_PRICE_FROM_HEIGHT", 0):
            chain_node._work_window.exists = 10**17
            self.assertEqual(chain_node.paid_reward_atoms(5), full - full // 10)


class OutcomeTests(unittest.TestCase):
    """Who decides, on a hand-made round with one pick."""

    NUMBERS = [[1, 2, 3, 4, 5], [900, 800, 700, 600, 500]]

    def outcome(self, votes: dict, start: tuple = ("boss",), values: dict | None = None, revealed: bool = True):
        book = drawn.DrawnBook()
        book.picks[0] = [("miner", 0)]
        opened = {a: {0: (v, (values or {}).get(a, self.NUMBERS))} for a, v in votes.items() if v in ("m", "x")}
        book.checks[0] = {"start": list(start), "seats": [list(votes)], "reveals": {0: {}} if revealed else {},
                          "opened": opened, "sheets": {}}
        return book.outcome(0, 0)

    def test_two_thirds_decide(self) -> None:
        self.assertEqual([drawn.needed(k) for k in (1, 2, 3, 4, 5)], [1, 2, 2, 3, 4])
        for votes, want in (("mmmm-", "paid"), ("mmm--", "undecided"), ("xxxxm", "failed"), ("mmmxx", "undecided"),
                            ("-----", "undecided")):
            got = self.outcome(dict(zip(("boss", "a", "b", "c", "d"), votes)))
            self.assertEqual(got[0], want, votes)
        self.assertEqual(self.outcome({"boss": "m"}), ("paid", ["boss"]))
        self.assertEqual(self.outcome({"boss": "m"}, revealed=False), ("silent", []))

    def test_newcomers_together_cannot_decide_without_a_start_checker(self) -> None:
        for v in "mx":
            for boss in ("-", "x" if v == "m" else "m"):
                self.assertEqual(self.outcome({"boss": boss, "a": v, "b": v, "c": v, "d": v})[0], "undecided")
        self.assertEqual(self.outcome({"a": "m", "b": "m", "c": "m"})[0], "undecided")  # the miner is the start checker
        self.assertEqual(self.outcome({"a": "m", "b": "m", "c": "m"}, start=())[0], "paid")
        self.assertEqual(self.outcome({"a": "m", "b": "m"}, start=())[0], "undecided")

    def test_a_checker_that_did_not_replay_earns_nothing(self) -> None:
        near = [[1, 2, 3, 4, 9], [950, 850, 650, 600, 480]]
        guess = [[7, 8, 9, 10, 11], [900, 800, 700, 600, 500]]
        far = [[1, 2, 3, 4, 5], [1200, 1100, 1000, 900, 800]]
        votes = dict(zip(("boss", "a", "b", "c", "d"), "mmmmx"))
        self.assertEqual(self.outcome(votes, values={"a": near, "b": guess, "c": near})[1], ["boss", "a", "c"])
        self.assertEqual(self.outcome(votes, values={"a": near, "b": far, "c": near})[1], ["boss", "a", "c"])

    def test_the_start_list_can_end(self) -> None:
        with mock.patch.object(drawn, "DRAWN_START_CHECKERS", "0:a,b;100:"):
            self.assertEqual((drawn.start_checkers(99), drawn.start_checkers(100)), (["a", "b"], []))


class OffTests(unittest.TestCase):
    def test_off_nothing_shows_and_nothing_goes_in(self) -> None:
        self.assertGreaterEqual(drawn.DRAWN_JOBS_FROM_HEIGHT, 10**12)
        self.assertFalse([k for k in chain_node.consensus_settings() if k.startswith("DRAWN")])
        self.assertFalse(chain_node.drawn_now()["open"])
        self.assertEqual(drawn.check_in_block([{}], 100, lambda h: ""), "no round takes batches")
        with mock.patch.object(drawn, "DRAWN_JOBS_FROM_HEIGHT", 9):
            shown = {k for k in chain_node.consensus_settings() if k.startswith("DRAWN")}
        self.assertEqual(shown, {"DRAWN_JOBS_FROM_HEIGHT", *drawn.SETTINGS})


PINNED_JOB = "358c530667b38975"

if __name__ == "__main__":
    unittest.main()
