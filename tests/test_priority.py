"""Jump the queue: pay extra, burned in full, to be served first."""

from __future__ import annotations

import unittest
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from gateway.payer import split_charge
from gateway.pull import PullMiners, _Pending
from proto.schemas import InferenceJob

from test_gateway import GatewayEnv


def job(name: str, priority: int) -> InferenceJob:
    return InferenceJob(job_id=name, model_id="m", prompt="hi", priority_atoms=priority)


class QueueOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pm = PullMiners(market=SimpleNamespace(offers={}))
        self.pm._queues["m-1"] = deque()

    def queue(self, *jobs: InferenceJob) -> None:
        for j in jobs:
            p = _Pending(job=j, miner_id="m-1")
            self.pm._queues["m-1"].append(p)
            self.pm._jobs[j.job_id] = p

    def order(self) -> list[str]:
        out = []
        while (p := self.pm._take("m-1")) is not None:
            out.append(p.job.job_id)
        return out

    def test_highest_priority_first_then_first_come(self) -> None:
        self.queue(job("a", 0), job("b", 500), job("c", 100), job("d", 500), job("e", 0))
        self.assertEqual(self.order(), ["b", "d", "c", "a", "e"])

    def test_no_priority_is_plain_first_come(self) -> None:
        self.queue(job("a", 0), job("b", 0), job("c", 0))
        self.assertEqual(self.order(), ["a", "b", "c"])

    def test_jobs_given_up_on_are_skipped(self) -> None:
        self.queue(job("a", 900), job("b", 0))
        del self.pm._jobs["a"]  # dispatch timed out on it
        self.assertEqual(self.order(), ["b"])


class SplitTests(unittest.TestCase):
    def test_priority_is_burned_in_full(self) -> None:
        to_miner, burn = split_charge(1_000_300, 10, 5_000, 0.5, extra_burn=300)
        self.assertEqual((to_miner, burn), (500_000, 500_300))  # the miner's share is unchanged
        self.assertEqual(split_charge(1_000_000, 10, 5_000, 0.5), (500_000, 500_000))


class GatewayPriorityTests(GatewayEnv):
    """Priority on a self-pay job: charged on top of the price and burned in full."""

    def price(self, **extra):
        # 500 tokens: the burn is over the chain's minimum transfer fee, which
        # would otherwise absorb part of a small priority.
        r = self.prepare(model="pouw-mock", max_tokens=500, **extra)
        return r, (r.json().get("price") if r.status_code == 200 else None)

    def test_priority_is_charged_on_top_and_burned(self) -> None:
        _, base = self.price()
        r, p = self.price(priority_atoms=40_000)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(p["total_atoms"], base["total_atoms"] + 40_000)
        self.assertEqual(p["burn_atoms"], base["burn_atoms"] + 40_000)
        self.assertEqual(p["to_miner_atoms"], base["to_miner_atoms"])
        self.assertEqual(p["priority_atoms"], 40_000)
        # ...and the run goes through with it.
        self.assertEqual(self.ask(priority_atoms=40_000).json()["pouw"]["priority_atoms"], 40_000)

    def test_priority_in_coins(self) -> None:
        self.assertEqual(self.price(priority_coins=0.001)[1]["priority_atoms"], 100_000)

    def test_priority_counts_against_the_budget(self) -> None:
        _, base = self.price()
        r, _ = self.price(priority_atoms=1_000, max_price_atoms=base["total_atoms"] + 999)
        self.assertEqual((r.status_code, r.json()["detail"]["error"]), (402, "over_budget"))
        r, _ = self.price(priority_atoms=1_000, max_price_atoms=base["total_atoms"] + 1_000)
        self.assertEqual(r.status_code, 200, r.text)

    def test_negative_priority_refused(self) -> None:
        self.assertEqual(self.prepare(model="pouw-mock", priority_atoms=-5).status_code, 422)


if __name__ == "__main__":
    unittest.main()
