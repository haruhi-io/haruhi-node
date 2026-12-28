"""A job's own judges start its spot check, without its gateway (validator/watch.py)."""

from __future__ import annotations

import json
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_spot_checks as spot_tests
from fastapi.testclient import TestClient

import gateway.app as gateway_app
from chain import node as chain_node
from gateway.orchestrator import Orchestrator
from ledger.rewards import RewardLedger
from proto.schemas import InferenceJob, JobResult
from test_selfpay import InProcessChain
from validator import watch as watch_mod
from validator.watch import JobWatch

GW, GW2 = "http://gw1", "http://gw2"


class Net:
    """Chain node and gateways, called in-process the way a validator's HTTP client would."""

    def __init__(self, dead: tuple[str, ...] = ()) -> None:
        self.chain = spot_tests.ChainHttp()
        self.gateway = TestClient(gateway_app.app)
        self.dead = dead
        self.sent: list[tuple[str, bytes]] = []
        self.fake_job = None  # what the node "http://liar" answers

    def get(self, url, timeout=0):
        if url.startswith("http://liar"):
            return mock.Mock(status_code=200, json=lambda: self.fake_job, text="")
        return self.chain.get(url)

    def post(self, url, json=None, content=None, headers=None, timeout=0):
        if url.startswith("http://chain"):
            return self.chain.post(url, json=json)
        self.sent.append((url, content))
        if any(url.startswith(d) for d in self.dead):
            raise ConnectionError("down")
        return self.gateway.post("/" + url.split("/", 3)[3], content=content, headers=headers)


class JudgeCheckTests(spot_tests.ChainSpotTests):
    # Only the set-up is wanted from there, not its tests.
    for _name in [n for n in dir(spot_tests.ChainSpotTests) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def setUp(self) -> None:
        super().setUp()
        ledger = RewardLedger(Path(self.tmp.name) / "judge.db")
        self.addCleanup(ledger.close)
        self.orch = Orchestrator(ledger=ledger, chain_client=InProcessChain(), miner=self.worker,
                                 local_validators=list(self.judges.values()))
        p = mock.patch.object(gateway_app, "orchestrator", self.orch)
        p.start()
        self.addCleanup(p.stop)
        self.net = Net()

    def watcher(self, address: str, gateways=(GW,), chains=("http://chain",)) -> JobWatch:
        return JobWatch(self.judges[address], list(gateways), list(chains), self.net, log=lambda *_: None)

    def judged(self, cheat: bool = False, tweak_shown=None):
        """A selected job whose reveal is on chain: (job, answer as its judges saw it, its judges)."""
        shown = {}
        real = {a: j.evaluate for a, j in self.judges.items()}

        def seen_by(a):
            def ev(job, result):
                shown[a] = tweak_shown(job, result) if tweak_shown else result
                return real[a](job, shown[a])
            return ev

        for a, j in self.judges.items():
            j.evaluate = seen_by(a)
        try:
            job, result = self.record(cheat=cheat)
        finally:
            for a, j in self.judges.items():
                j.evaluate = real[a]
        self.seal()
        self.filler()
        self.worker.post_due_reveals("http://chain", self.http)
        self.filler()
        voters = [v["validator_id"] for v in chain_node.work_job(job.job_id)["entry"]["votes"]]
        return job, next(iter(shown.values())), voters

    def settle(self, w: JobWatch, seconds: float = 20.0) -> None:
        """Step until the watcher has nothing left (the panel runs in a thread)."""
        end = time.monotonic() + seconds
        while len(w) and time.monotonic() < end:
            w.step()
            time.sleep(0.02)
        self.assertEqual(len(w), 0)

    def convicted(self, address: str) -> bool:
        block = self.filler()
        self.assertTrue(self.valid(block))
        return any(address in t["dispute"]["slashed"] for t in block["tx"] if t.get("dispute"))

    def test_a_judge_convicts_a_cheat_its_gateway_never_reported(self) -> None:
        job, result, voters = self.judged(cheat=True)
        before = chain_node._bonds[self.miner_addr]
        w = self.watcher(voters[0])
        self.assertTrue(w.remember(job, result))
        self.settle(w)
        self.assertEqual((w.stats["mismatched"], w.stats["asked"], w.stats["convicted"]), (1, 1, 1))
        self.assertTrue(self.convicted(self.miner_addr))
        self.assertLess(chain_node._bonds.get(self.miner_addr, 0), before)

    def test_an_honest_job_ends_with_the_judges_own_replay(self) -> None:
        job, result, voters = self.judged()
        w = self.watcher(voters[0])
        w.remember(job, result)
        self.settle(w)
        self.assertEqual((w.stats["matched"], w.stats["asked"]), (1, 0))
        self.assertEqual(self.net.sent, [])  # nobody else saw the prompt

    def test_a_receipt_swapped_after_the_vote_doesnt_help(self) -> None:
        def swap(job, result):
            other = result.model_copy(update={"trace_root": "ab" * 32})
            return other.sign(self.worker.identity, job.commitment())

        job, shown, voters = self.judged(cheat=True, tweak_shown=swap)
        self.assertNotEqual(chain_node.work_job(job.job_id)["entry"]["trace_root"], shown.trace_root)
        w = self.watcher(voters[0])
        w.remember(job, shown)
        self.settle(w)
        self.assertEqual(w.stats["convicted"], 1)

    def test_the_prompt_never_reaches_the_gateway_in_the_clear(self) -> None:
        job, result, voters = self.judged(cheat=True)
        w = self.watcher(voters[0])
        w.remember(job, result)
        self.settle(w)
        self.assertGreaterEqual(len(self.net.sent), 2)
        for _, body in self.net.sent:
            payload = json.loads(body)
            self.assertIn(job.prompt, payload.pop("output_text"))  # the mock miner's answers quote the prompt
            self.assertNotIn(job.prompt, json.dumps(payload))

    def test_a_dead_gateway_is_skipped(self) -> None:
        self.net.dead = (GW,)
        job, result, voters = self.judged(cheat=True)
        w = self.watcher(voters[0], gateways=(GW, GW2))
        w.remember(job, result)
        self.settle(w)
        self.assertEqual(w.stats["convicted"], 1)

    def test_a_gateway_that_only_claims_a_verdict_is_not_believed(self) -> None:
        job, result, voters = self.judged(cheat=True)
        w = self.watcher(voters[0], gateways=("http://fake", GW))
        w.remember(job, result)
        real = w._post
        with mock.patch.object(w, "_post", side_effect=lambda g, p: (
                {"state": "done", "upheld": False, "matches": 9, "needed": 1, "votes": [{"accept": True}]}
                if g == "http://fake" else real(g, p))):
            self.settle(w)
        self.assertEqual(w.stats["convicted"], 1)

    def test_a_node_that_denies_the_selection_cannot_end_the_check(self) -> None:
        job, result, voters = self.judged(cheat=True)
        info = chain_node.work_job(job.job_id)
        self.net.fake_job = {**info, "spot": {"known": True, "selected": False}}
        w = self.watcher(voters[0], chains=("http://liar", "http://chain"))
        w.remember(job, result)
        self.settle(w)
        self.assertEqual(w.stats["convicted"], 1)

    def test_a_gateway_refuses_strangers_and_other_answers(self) -> None:
        job, result, voters = self.judged(cheat=True)
        sealed = job.model_copy(update={"prompt": "", "prompt_sha256": job.public_params()["prompt_sha256"]})
        ask = self.orch.judge_check
        stranger = next(a for a in list(self.judges) + [self.payer] if a not in voters)
        for status, args in ((403, (stranger, sealed, result.output_text, {})),
                             (400, (voters[0], job, result.output_text, {})),  # the prompt in the clear
                             (400, (voters[0], sealed, "another answer", {})),
                             (400, (voters[0], sealed.model_copy(update={"max_tokens": 7}), result.output_text, {}))):
            with self.assertRaises(gateway_app.CheckRefused) as e:
                ask(*args)
            self.assertEqual(e.exception.status, status)
        self.assertEqual(ask(voters[0], sealed, result.output_text, {})["state"], "keys")

    def test_an_unsigned_request_is_refused(self) -> None:
        r = TestClient(gateway_app.app).post("/v1/validator/check", json={"job": {}, "output_text": ""})
        self.assertEqual(r.status_code, 401)

    def test_a_false_alarm_convicts_nobody_and_is_decided_once(self) -> None:
        job, result, voters = self.judged()
        a, b = voters[:2]
        runs = []
        real = self.orch.spot_check
        self.orch.spot_check = lambda *x, **k: (runs.append(1), real(*x, **k))[1]
        for addr in (a, b):  # both judges' own replay is wrong; the panel's isn't
            honest = self.judges[addr].checker
            w = self.watcher(addr)
            w.remember(job, result)
            self.judges[addr]._verdicts.clear()  # b said "match" on a's panel, and would stand by it
            self.judges[addr].checker = lambda *_: (False, "broken machine")
            w.step()
            self.judges[addr].checker = honest
            self.judges[addr]._verdicts.clear()
            self.settle(w)
            self.assertEqual((w.stats["mismatched"], w.stats["convicted"]), (1, 0))
        self.assertEqual(len(runs), 1)
        self.assertFalse(any(t.get("dispute") for t in self.filler()["tx"]))

    def test_without_the_model_judges_take_turns(self) -> None:
        for j in self.judges.values():
            j.holds, j.checker = j.checker, None
        job, result, voters = self.judged(cheat=True)
        first, last = self.watcher(voters[0]), self.watcher(voters[-1])
        for w in (first, last):
            w.remember(job, result)
        last.step()
        self.assertEqual((len(last), self.net.sent), (1, []))  # not its turn yet
        for a, j in self.judges.items():  # the panel does hold the model
            j.checker = None if a == voters[0] else j.holds
        self.settle(first)
        self.assertEqual((first.stats["mismatched"], first.stats["convicted"]), (0, 1))

    def test_without_the_model_it_is_left_to_judges_that_hold_it(self) -> None:
        job, result, voters = self.judged(cheat=True)
        self.judges[voters[0]].checker = None
        w = self.watcher(voters[0])
        w.remember(job, result)
        with mock.patch.object(chain_node, "_model_holders_locked", return_value=voters[1:3]):
            self.settle(w)
        self.assertEqual(self.net.sent, [])

    def test_an_unscreened_sealed_prompt_is_not_passed_on(self) -> None:
        job, result, voters = self.judged(cheat=True)
        self.judges[voters[0]].checker = None
        sealed = job.model_copy(update={"prompt_sha256": job.public_params()["prompt_sha256"]})
        self.assertEqual(sealed.commitment(), job.commitment())
        w = self.watcher(voters[0])
        w.remember(sealed, result)
        self.settle(w)
        self.assertEqual(self.net.sent, [])

    def test_a_sealed_prompt_is_opened_and_checked_by_a_judge_with_the_model(self) -> None:
        from proto.sealing import encrypt_prompt, seal

        job, result, voters = self.judged(cheat=True)
        ciphertext, k = encrypt_prompt(job.prompt)
        judge = self.judges[voters[0]]
        sealed = job.model_copy(update={"prompt": "", "sealed_prompt": ciphertext,
                                        "prompt_sha256": job.public_params()["prompt_sha256"]})
        shown = result.model_copy(update={"sealed_keys": {voters[0]: seal(judge.enc_key()["enc_pubkey"], k)}})
        w = self.watcher(voters[0])
        self.assertTrue(w.remember(sealed, shown))
        self.settle(w)
        self.assertEqual(w.stats["convicted"], 1)

    def test_nothing_is_kept_once_the_pay_is_released(self) -> None:
        job, result, voters = self.judged(cheat=True)
        w = self.watcher(voters[0], gateways=())
        w.remember(job, result)
        for _ in range(4):
            self.filler()
        w.step()
        self.assertEqual((len(w), w._bytes), (0, 0))

    def test_an_unselected_job_is_forgotten(self) -> None:
        with mock.patch.object(spot_tests.committee_mod, "SPOT_CHECK_FROM_HEIGHT", 10**9), \
                mock.patch.object(chain_node, "SPOT_CHECK_FROM_HEIGHT", 10**9):
            job, result = self.record()
            w = self.watcher(next(iter(self.judges)))
            w.remember(job, result)
            w.step()
            self.assertEqual(len(w), 1)  # not on chain yet
            self.seal()
            w.step()
            self.assertEqual(len(w), 1)  # the next block decides
            self.filler()
            w.step()
        self.assertEqual((len(w), self.net.sent), (0, []))


class KeepTests(unittest.TestCase):
    def watch(self) -> JobWatch:
        return JobWatch(mock.Mock(validator_id="a"), [], [], mock.Mock(), log=lambda *_: None)

    @staticmethod
    def job(text: str = "q", seed: int = 1, root: str = "ab"):
        job = InferenceJob(model_id="m", prompt=text, sample_seed=seed)
        return job, JobResult.from_output(job_id=job.job_id, miner_id="x", model_id="m", output_text="a",
                                          tokens_generated=1, latency_ms=1.0).model_copy(update={"trace_root": root})

    def test_untraced_jobs_are_not_kept(self) -> None:
        w = self.watch()
        self.assertFalse(w.remember(*self.job(seed=-1)))
        self.assertFalse(w.remember(*self.job(root="")))
        self.assertEqual(len(w), 0)

    def test_memory_is_bounded_by_count_and_size(self) -> None:
        w = self.watch()
        with mock.patch.object(watch_mod, "KEEP_JOBS", 3):
            for _ in range(5):
                w.remember(*self.job())
        self.assertEqual(len(w), 3)
        with mock.patch.object(watch_mod, "KEEP_BYTES", 100):
            w.remember(*self.job("x" * 90))
            w.remember(*self.job("y" * 90))  # the oldest go until it fits
        self.assertEqual((len(w), w._bytes), (1, 91))

    def test_the_loop_stops(self) -> None:
        w, stop = self.watch(), threading.Event()
        t = threading.Thread(target=w.run, args=(stop, 0.01))
        t.start()
        stop.set()
        t.join(5)
        self.assertFalse(t.is_alive())


if __name__ == "__main__":
    unittest.main()
