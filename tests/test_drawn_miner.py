"""The miner and checker of the chain's own jobs (miner/drawn.py), against a
real chain node, with the toy model."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from chain import drawn
from chain import node as chain_node
from haruhi_wallet.store import WalletStore
from miner import drawn as md
from miner.launch import _start_drawn
from proto import drawn as jobs
from proto import trace as trace_mod
from shard.transport import NodeIdentity
from test_block_rate import tip_time, work
from test_drawn_jobs import SHA, DrawnEnv, seal, seal_to
from wallet import cli

START = 5  # DrawnEnv: rounds from block 5


class ToyRunner:
    ready, parallel, n_vocab = True, 1, 512

    def __init__(self, model: str = "", sha: str = SHA) -> None:
        self.model, self.sha, self.replays = model, sha, 0

    def holds(self, sha256: str) -> bool:
        return sha256 == self.sha

    def run(self, prompt: str, sample_seed: int) -> trace_mod.Trace:
        return trace_mod.toy_trace(self.model + prompt, jobs.JOB_TOKENS, jobs.JOB_TEMPERATURE, sample_seed)

    def logits(self, prompt: str, answer, positions):
        self.replays += 1
        return {p: trace_mod.toy_logits(self.model + prompt, answer[:p]) for p in positions}

    def tolerances(self, model_id: str) -> tuple[float, float]:
        return 1.5, 0.4


class MinerEnv(DrawnEnv):
    def setUp(self) -> None:
        super().setUp()
        self.boss = self.store.create("boss").address
        self.cheat = self.store.create("cheat").address
        p = mock.patch.object(drawn, "DRAWN_START_CHECKERS", self.boss)
        p.start()
        self.addCleanup(p.stop)
        chain_node.submit_work(work(self.cheat, units=100))
        seal()
        self.http = TestClient(chain_node.app)
        self.ids: dict[str, NodeIdentity] = {}
        self.lines: list[str] = []

    def miner(self, who: str, runner: ToyRunner | None = None, **kw) -> md.DrawnWork:
        key = self.ids.setdefault(who, NodeIdentity.generate())
        kw.setdefault("address_key", self.key(who))
        kw.setdefault("chains", ["http://node"])
        kw.setdefault("http", Rooted(self.http))
        kw.setdefault("deposit_percent", 50)
        m = md.DrawnWork(runner or ToyRunner(), self.address(who), key, folder=Path(self.tmp.name) / who,
                         log=self.lines.append, **kw)
        self.addCleanup(lambda: [r.traces.close() for r in m.rounds.values()])
        return m

    def address(self, who: str) -> str:
        return self.store.get(label=who).address

    @staticmethod
    def compute(m: md.DrawnWork, n: int) -> None:
        for _ in range(n):
            if not m.compute_one():
                break

    def go(self, height: int, *miners: md.DrawnWork, jobs_each: int = 0) -> None:
        """Block by block, every miner taking its steps in between."""
        while chain_node._blocks[-1]["height"] < height:
            for m in miners:
                m.step()
                self.stamp_done(m)
                self.compute(m, jobs_each)
                while m.check_one():
                    pass
            seal()

    @staticmethod
    def stamp_done(m: md.DrawnWork) -> None:
        for t in threading.enumerate():
            if t.name == "stamp":
                t.join(10)

    def paid(self) -> dict:
        return next(t["drawn_pay"] for b in reversed(list(chain_node._blocks)) for t in b["tx"] if "drawn_pay" in t)


class Rooted:
    """The test client under a base URL, as the miner calls it. `down`: paths this node fails on."""

    def __init__(self, client: TestClient, down: tuple[str, ...] = ()) -> None:
        self.client, self.down, self.posts = client, down, []

    def _path(self, url: str) -> str:
        path = url.removeprefix("http://node")
        if url.startswith("http://dead") or any(d in path for d in self.down):
            raise OSError("unreachable")
        return path

    def get(self, url: str):
        return self.client.get(self._path(url))

    def post(self, url: str, json):
        self.posts.append((url, json))
        return self.client.post(self._path(url), json=json)


class RoundTripTests(MinerEnv):
    def test_a_whole_round(self) -> None:
        """An honest miner and a newcomer are paid, a miner on another model isn't."""
        rich, poor = self.miner("rich"), self.miner("poor")
        cheat, boss = self.miner("cheat", ToyRunner("smaller:")), self.miner("boss")
        everyone = (rich, poor, cheat, boss)
        self.go(START + drawn.LAST_BATCH, *everyone, jobs_each=1)
        batches = chain_node.drawn_round(0)["batches"]
        self.assertEqual(set(batches), {self.rich, self.poor, self.cheat})  # the start checker doesn't mine
        self.assertGreater(batches[self.rich]["stakes"], 1)
        self.assertEqual(batches[self.poor]["stakes"], 0)
        self.assertLess(batches[self.poor]["n"], batches[self.rich]["n"])  # more jobs would win it nothing
        poor_before = self.balance(self.poor)
        self.assertEqual(poor_before, 0)
        self.go(START + drawn.SETTLE_AT, *everyone, jobs_each=1)
        pay = self.paid()
        won = dict(map(tuple, pay["pay"]))
        picked = {a: b for a, b in batches.items()}
        self.assertEqual(pay["silent"] + pay["undecided"], 0)
        self.assertEqual(pay["failed"], picked[self.cheat]["stakes"] if picked[self.cheat]["stakes"] else 1)
        self.assertNotIn(self.cheat, won)
        self.assertGreater(won[self.rich], won[self.poor])
        self.assertGreater(won[self.boss], 0)
        self.assertGreater(pay["burned_atoms"], 0)
        # Its first pay is enough for a deposit in the next round.
        self.go(START + 3 * 60 + drawn.LAST_BATCH, *everyone, jobs_each=1)
        self.assertEqual(chain_node.drawn_round(3)["batches"][self.poor]["stakes"], 1)

    def test_nothing_happens_while_no_round_is_open(self) -> None:
        with mock.patch.object(drawn, "DRAWN_JOBS_FROM_HEIGHT", 10**12):
            m = self.miner("rich")
            m.step()
            self.assertFalse(m.compute_one() or m.check_one())
            self.assertEqual((m.pending(), m.rounds, self.lines), (0, {}, []))

    def test_no_coins_are_locked_unless_the_owner_says_so(self) -> None:
        m = md.DrawnWork(ToyRunner(), self.rich, NodeIdentity.generate(), ["http://node"], Path(self.tmp.name) / "d",
                         address_key=self.key("rich"), http=Rooted(self.http), log=self.lines.append)
        self.addCleanup(lambda: [r.traces.close() for r in m.rounds.values()])
        self.go(START + drawn.LAST_BATCH, m, jobs_each=1)
        self.assertEqual(chain_node.drawn_round(0)["batches"][self.rich]["stakes"], 0)
        self.assertEqual(self.balance(self.rich), self.funded)
        self.assertEqual(sum("DRAWN_DEPOSIT_PERCENT" in x for x in self.lines), 1)

    def test_another_model_is_left_alone(self) -> None:
        m = self.miner("rich", ToyRunner(sha="ee" * 32))
        seal_to(20)
        m.step()
        m.step()
        self.assertFalse(m.compute_one())
        self.assertEqual(len(self.lines), 1)
        self.assertIn("doesn't run", self.lines[0])

    def test_a_checker_that_runs_out_of_time_abstains_on_the_rest(self) -> None:
        rich, boss = self.miner("rich"), self.miner("boss")
        self.go(START + drawn.LAST_BATCH, rich, jobs_each=1)
        while chain_node._blocks[-1]["height"] < START + drawn.OPENINGS[1]:
            rich.step()
            boss.step()
            if boss.checks and len(next(iter(boss.checks.values())).found) < 2:
                boss.check_one()
            seal()
        opened = chain_node._drawn.checks[0]["opened"][self.boss]
        self.assertEqual(len(opened), 2)


    def test_which_picks_a_slow_checker_leaves_out_is_chance(self) -> None:
        """In address order, a cheat whose address sorts last would never be checked in time."""
        boss = self.miner("boss")
        picks = [(f"a{k:02}", 0) for k in range(20)]
        first = set()
        with mock.patch.object(md, "check_pick", lambda *a: ("m", [])), \
                mock.patch.object(boss, "_get", lambda chain, path: {}):
            for t in range(40):
                c = md.Check(Path(self.tmp.name) / "none.json", t, {
                    "chain": "", "model_sha256": SHA, "job_seed": "", "pick_seed": "", "model_id": "tiny"})
                c.picks = list(picks)
                boss.checks = {(t, "s"): c}
                self.assertTrue(boss.check_one())
                first |= set(c.found)
                while boss.check_one():
                    pass
                self.assertEqual(sorted(c.found), picks)  # each once, none forgotten
        self.assertGreater(len(first), 8)


class SafetyTests(MinerEnv):
    def test_a_restart_after_handing_in_still_reveals(self) -> None:
        m = self.miner("rich")
        self.go(START + drawn.LAST_BATCH, m, jobs_each=1)
        self.assertEqual(m.pending(), 1)
        again = self.miner("rich", compute=False)  # stopped from the dashboard: no model
        self.assertEqual(again.pending(), 1)
        self.go(START + drawn.PICK_AT + 3, again)
        self.assertTrue(all(p["revealed"] for p in chain_node.drawn_round(0)["picks"]))
        again.step()
        self.assertEqual(again.pending(), 0)

    def test_a_restart_before_handing_in_keeps_what_was_computed(self) -> None:
        seal_to(20)
        m = self.miner("rich")
        m.step()
        self.compute(m, 5)
        r = m.target
        r.traces.sync()
        with r.traces.path.open("r+b") as f:  # a crash while writing job 3
            f.seek(3 * md.RECORD + 100)
            f.write(b"\xff" * 8)
        runner = ToyRunner()
        again = self.miner("rich", runner)
        again.step()
        self.assertEqual(set(again.target.traces.roots), {0, 1, 2, 4})
        self.assertEqual(again.target.traces.count(), 3)
        self.compute(again, 1)
        self.assertEqual(again.target.traces.count(), 5)
        self.assertEqual(again.target.traces.roots, r.traces.roots)

    def test_a_signed_batch_is_saved_first_and_never_replaced(self) -> None:
        http = Rooted(self.http, down=("/drawn/batch",))
        m = self.miner("rich", http=http)
        self.go(START + drawn.LAST_BATCH - 2, m, jobs_each=1)
        sent = [b for u, b in http.posts if u.endswith("/drawn/batch")]
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(b == sent[0] for b in sent))
        again = self.miner("rich")
        again.step()
        seal()
        self.assertEqual(chain_node.drawn_round(0)["batches"][self.rich]["root"], sent[0]["root"])

    def test_a_node_that_is_down_or_drops_things_costs_nothing(self) -> None:
        m = self.miner("rich", chains=["http://dead", "http://node"])
        self.go(START + drawn.PICK_AT + 3, m, jobs_each=1)
        picks = chain_node.drawn_round(0)["picks"]
        self.assertTrue(picks and all(p["revealed"] for p in picks))
        m.chains = ["http://node", "http://dead"]  # one that says yes and forgets is not enough either
        m.http.posts.clear()
        m._post("/drawn/batch", {})
        self.assertEqual(len(m.http.posts), 2)

    def test_an_unreadable_balance_is_not_an_empty_one(self) -> None:
        m = self.miner("rich", http=Rooted(self.http, down=("/wallet/balance",)))
        seal_to(20)
        m.step()
        self.assertIsNone(m.target.by_stamp)

    def test_an_opening_survives_a_restart(self) -> None:
        rich, boss = self.miner("rich"), self.miner("boss")
        self.go(START + drawn.SHEETS[0] + 2, rich, boss, jobs_each=1)
        self.assertTrue(chain_node.drawn_checker(0, self.boss)["sheet_in"])
        self.assertEqual(boss.pending(), 1)
        again = self.miner("boss", compute=False)
        self.go(START + drawn.OPENINGS[0] + 2, rich, again)
        self.assertTrue(chain_node.drawn_checker(0, self.boss)["opened"])

    def test_a_key_registered_by_a_sheet_meanwhile(self) -> None:
        m = self.miner("rich", http=Rooted(self.http, down=("/drawn/batch",)))
        self.go(START + drawn.LAST_BATCH - 2, m, jobs_each=1)
        r = next(r for r in m.rounds.values() if r.batch)
        self.assertIsNotNone(r.batch["reg"])
        reg = r.batch["reg"]
        chain_node._drawn.keys[self.rich] = (reg["pubkey"], reg["max_deposit_atoms"], 0)
        m.http = Rooted(self.http)
        m.step()
        self.assertIn(self.rich, chain_node._batch_pool)
        self.assertIsNone(chain_node._batch_pool[self.rich]["reg"])

    def test_two_miners_on_one_address(self) -> None:
        a = self.miner("rich")
        self.go(START + drawn.LAST_BATCH, a, jobs_each=1)
        b = self.miner("rich")
        r = next(r for r in b.rounds.values() if r.batch)
        r.batch = {**r.batch, "root": "00" * 32}
        b.step()
        self.assertTrue(any("address of its own" in x for x in self.lines))


class DepositTests(MinerEnv):
    INFO = {"stake_atoms": 100, "picks": 120, "claimed": 0}

    def stakes(self, n: int, free: int, claimed: int = 0, most: int = 10**9, **kw) -> int:
        m = self.miner("poor", **kw)
        return m._stakes({**self.INFO, "claimed": claimed}, n, free, most, 1)

    def test_no_more_than_it_expects_to_win(self) -> None:
        self.assertEqual(self.stakes(50, 10**9), 50)  # alone: every job may be picked
        self.assertEqual(self.stakes(1000, 10**9), 120)
        few = self.stakes(100, 10**9, claimed=9900)  # expects 1.2
        self.assertTrue(2 <= few <= 6, few)

    def test_no_more_coins_than_allowed(self) -> None:
        self.assertEqual(self.stakes(1000, 10_000), 50)  # half
        self.assertEqual(self.stakes(1000, 10_000, deposit_percent=10), 10)
        self.assertEqual(self.stakes(1000, 10_000, most=700), 7)
        self.assertEqual(self.stakes(1000, 101), 1)  # one pick's pay is enough for the next
        self.assertEqual(self.stakes(1000, 100), 0)  # the fee isn't covered
        self.assertEqual(self.stakes(1000, 10_000, deposit_percent=0), 0)

    def test_a_key_kept_elsewhere(self) -> None:
        node = self.ids.setdefault("rich", NodeIdentity.generate())
        out = io.StringIO()
        with redirect_stdout(out):
            cli.main(["authorize-drawn", "--wallet", str(Path(self.tmp.name) / "w.json"), "--label", "rich",
                      "--node-key", node.node_id, "--max-deposit", "5"])
        reg = json.loads(out.getvalue().split("DRAWN_AUTH=")[1])
        self.assertTrue(jobs.registration_ok(self.rich, reg))
        m = self.miner("rich", address_key=None, reg=reg)
        self.go(START + drawn.LAST_BATCH, m, jobs_each=1)
        self.assertEqual(chain_node.drawn_round(0)["batches"][self.rich]["stakes"], 2)  # 2 x 2.25 of 5 HRH
        none = self.miner("cheat", address_key=None)
        none.step()
        seal_to(START + 60 + 20)
        none.step()
        self.assertTrue(any("DRAWN_AUTH" in x for x in self.lines))


class CheckTests(unittest.TestCase):
    def shown(self, model: str = "", address: str = "a", job: int = 3) -> dict:
        j = jobs.job("s", address, job)
        t = trace_mod.toy_trace(model + j["prompt"], jobs.JOB_TOKENS, 1.0, j["sample_seed"])
        return jobs.make_reveal(0, address, job, t, ["00" * 32] * 3 + [t.root()], "p")

    def test_verdicts(self) -> None:
        good, own = md.check_pick(ToyRunner(), "s", "p", "a", 3, self.shown(), "tiny")
        self.assertEqual((good, len(own[0])), ("m", jobs.TOP_VALUES))
        self.assertEqual(md.check_pick(ToyRunner(), "s", "p", "a", 3, self.shown("x"), "tiny")[0], "x")

    def test_an_impossible_token_is_a_mismatch_not_a_crash(self) -> None:
        for token in (2**31 - 1, 512):
            r = self.shown()
            at, own = jobs.positions("p", "a", 3)
            k = next(i for i in range(63, -1, -1) if i > max(*at, own)) if max(*at, own) < 63 else 0
            r["tokens"][k] = token
            first, second = (md.check_pick(ToyRunner(), "s", "p", "a", 3, r, "tiny") for _ in range(2))
            self.assertEqual(first[0], "x")
            self.assertEqual(first, second)


class CheckerOnlyTests(MinerEnv):
    """miner/checker.py: what a network's start checker runs."""

    def test_it_checks_and_never_mines(self) -> None:
        rich, only = self.miner("rich"), self.miner("boss", mine=False)
        self.go(START + drawn.SETTLE_AT, rich, only, jobs_each=1)
        won = dict(map(tuple, self.paid()["pay"]))
        self.assertGreater(won[self.rich], 0)
        self.assertGreater(won[self.boss], 0)
        self.assertEqual(only.jobs_done, 0)

    def test_it_does_not_mine_even_when_nobody_lists_it(self) -> None:
        only = self.miner("rich", mine=False)
        self.go(START + 20, only, jobs_each=3)
        self.assertEqual((only.jobs_done, only.rounds), (0, {}))

    def test_timing_itself_says_whether_it_agrees_with_itself(self) -> None:
        from miner.checker import time_checks

        said: list[str] = []
        self.assertGreaterEqual(time_checks(ToyRunner(), "tiny", 2, said.append), 0.0)
        self.assertEqual(sum("s, match" in s for s in said), 2)


class LaunchTests(unittest.TestCase):
    def test_turned_off_it_computes_nothing_but_still_reveals(self) -> None:
        for value, compute in (("0", False), ("1", True)):
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d, mock.patch.dict("os.environ", DRAWN_JOBS=value), \
                    mock.patch.object(md.DrawnWork, "start") as start:
                address = WalletStore(Path(d) / "wallet.json").create("miner").address
                worker = mock.Mock(identity=NodeIdentity.generate())
                _start_drawn(worker, address, Path(d), ["http://node"], threading.Event())
                self.assertEqual(worker.drawn.compute, compute)
                self.assertIsNotNone(worker.drawn.address_key)
                start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
