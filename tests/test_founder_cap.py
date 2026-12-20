"""Founder cap: from FOUNDER_CAP_FROM_HEIGHT the founder's addresses together
hold at most FOUNDER_CAP_PERCENT of the committee draw weight (chain/committee.py)."""

from __future__ import annotations

import os
import unittest
from unittest import mock

import chain.committee as committee_mod
from chain.committee import draw_committee, founder_addresses, founder_cap

FROM = 100
FOUNDERS = {"f1", "f2", "f3"}


def _pool(outsiders: int = 9, outside_w: int = 100, founder_w: int = 1000) -> dict[str, int]:
    pool = {f"o{i}": outside_w for i in range(outsiders)}
    pool.update({f: founder_w for f in sorted(FOUNDERS)})
    return pool


def _founder_seats(pool: dict[str, int], height: int, draws: int = 1500) -> tuple[float, float]:
    """(share of first seats, share of all seats) the founders win over `draws` jobs."""
    first = seats = total = 0
    for i in range(draws):
        c = draw_committee(pool, height, f"{i:064x}", "cd" * 32, bootstrap=[], founders=FOUNDERS)
        first += c.candidates[0] in FOUNDERS
        seats += sum(a in FOUNDERS for a in c.candidates)
        total += len(c.candidates)
    return first / draws, seats / total


class FounderCapTests(unittest.TestCase):
    def setUp(self) -> None:
        for name, value in (("FOUNDER_CAP_FROM_HEIGHT", FROM), ("FOUNDER_CAP_PERCENT", 10)):
            p = mock.patch.object(committee_mod, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_scaling_is_exact_integer_arithmetic(self) -> None:
        pool = {"f1": 900, "f2": 100, **{f"o{i}": 100 for i in range(9)}}
        out = founder_cap(pool, {"f1", "f2"}, frozenset(), 5)
        # Others hold 900, so the founders may hold 900 * 10 / 90 = 100: 10% of 1000.
        self.assertEqual((out["f1"], out["f2"]), (90, 10))
        self.assertEqual({a: w for a, w in out.items() if a.startswith("o")},
                         {a: w for a, w in pool.items() if a.startswith("o")})
        self.assertLessEqual((out["f1"] + out["f2"]) * 100, sum(out.values()) * 10)

    def test_already_under_the_cap_changes_nothing(self) -> None:
        pool = {"f1": 5, **{f"o{i}": 100 for i in range(9)}}
        self.assertEqual(founder_cap(pool, {"f1"}, frozenset(), 5), pool)

    def test_founder_rounding_to_zero_sits_out(self) -> None:
        pool = {"f1": 1000, "f2": 30, **{f"o{i}": 2 for i in range(9)}}
        out = founder_cap(pool, {"f1", "f2"}, frozenset(), 5)
        # T = 18 * 10 // 90 = 2: f1 gets 1000 * 2 // 1030 = 1, f2 gets 30 * 2 // 1030 = 0.
        self.assertEqual(out["f1"], 1)
        self.assertNotIn("f2", out)

    def test_off_before_the_height(self) -> None:
        pool = _pool()
        for i in range(50):
            seed = f"{i:064x}"
            capped_off = draw_committee(pool, FROM - 1, seed, "ab" * 32, bootstrap=[], founders=FOUNDERS)
            plain = draw_committee(pool, FROM - 1, seed, "ab" * 32, bootstrap=[], founders=set())
            self.assertEqual(capped_off.candidates, plain.candidates)
        first, _ = _founder_seats(pool, FROM - 1, 400)
        # The per-address cap holds each to ~10%, but together they keep ~30%.
        self.assertGreater(first, 0.2)

    def test_applied_from_the_height(self) -> None:
        first, seats = _founder_seats(_pool(), FROM)
        # Their weight is 10% of the drawable total, so they win ~10% of first seats.
        self.assertLess(abs(first - 0.10), 0.03, first)
        # Later seats are drawn without replacement, so the seat share runs a little higher.
        self.assertLess(seats, 0.15, seats)
        before_first, before_seats = _founder_seats(_pool(), FROM - 1, 400)
        self.assertGreater(before_seats, 2 * seats)

    def test_no_effect_when_outsiders_cannot_fill_the_committee(self) -> None:
        # 12 members (k = 5) but only 4 outsiders: the founders are needed for seats.
        pool = {**{f"o{i}": 100 for i in range(4)}, **{f"f{i}": 1000 for i in range(8)}}
        founders = {f"f{i}" for i in range(8)}
        self.assertEqual(founder_cap(pool, founders, frozenset(), 5), pool)
        c_on = draw_committee(pool, FROM, "ee" * 32, "ab" * 32, bootstrap=[], founders=founders)
        c_off = draw_committee(pool, FROM - 1, "ee" * 32, "ab" * 32, bootstrap=[], founders=founders)
        self.assertEqual(c_on.candidates, c_off.candidates)

    def test_bootstrap_fill_is_never_capped(self) -> None:
        # Two outsiders with work, three bootstrap validators fill in: k = 3 > 2 outsiders.
        c = draw_committee({"o1": 50, "o2": 50}, FROM, "aa" * 32, "bb" * 32, bootstrap=["b1", "b2", "b3"])
        self.assertEqual(c.k, 3)
        self.assertEqual(len(c.candidates), 3)

    def test_excluded_addresses(self) -> None:
        pool = {"f1": 10**6, "f2": 10, **{f"o{i}": 100 for i in range(9)}}
        # The excluded founder can't be drawn, so its weight counts for nothing:
        # f2 alone (10) is already under 10% of 910.
        self.assertEqual(founder_cap(pool, {"f1", "f2"}, {"f1"}, 5), pool)
        # Excluded outsiders don't count toward filling the committee.
        pool = {"f1": 1000, **{f"o{i}": 100 for i in range(5)}}
        self.assertEqual(founder_cap(pool, {"f1"}, {"o0"}, 5), pool)  # 4 drawable outsiders < k
        out = founder_cap(pool, {"f1"}, frozenset(), 5)
        self.assertEqual(out["f1"], 500 * 10 // 90)
        # Nor do their weights: only the 4 drawable outsiders' 400 set the founder's ceiling.
        out = founder_cap(pool, {"f1"}, {"o0"}, 4)
        self.assertEqual(out["f1"], 400 * 10 // 90)
        # A miner excluded from its own job is never drawn, capped or not.
        pool = _pool()
        c = draw_committee(pool, FROM, "ab" * 32, "cd" * 32, exclude={"o1", "f1"}, bootstrap=[],
                           founders=FOUNDERS)
        self.assertNotIn("o1", c.candidates)
        self.assertNotIn("f1", c.candidates)

    def test_audit_panel_needs_outsiders_for_every_seat(self) -> None:
        # Audit panel: k = min(n, 2 * 5 + 1) = 11 of 12 drawable; only 9 outsiders, so no cap.
        pool = _pool()
        self.assertEqual(founder_cap(pool, FOUNDERS, frozenset(), 11), pool)
        c_on = draw_committee(pool, FROM, "ab" * 32, "cd" * 32, bootstrap=[], founders=FOUNDERS, audit=True)
        c_off = draw_committee(pool, FROM - 1, "ab" * 32, "cd" * 32, bootstrap=[], founders=FOUNDERS, audit=True)
        self.assertEqual(c_on.candidates, c_off.candidates)

    def test_founder_addresses_setting(self) -> None:
        env = {"FOUNDER_ADDRESSES": "a1,a2;500:a3", "BOOTSTRAP_VALIDATORS": "0:b1,b2;300:b3"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(founder_addresses(0), {"a1", "a2", "b1", "b2"})
            # A rotated-out bootstrap key stays the founder's; FOUNDER_ADDRESSES lists add up.
            self.assertEqual(founder_addresses(600), {"a1", "a2", "a3", "b1", "b2", "b3"})
        with mock.patch.dict(os.environ, {"FOUNDER_ADDRESSES": "", "BOOTSTRAP_VALIDATORS": ""}):
            self.assertEqual(founder_addresses(10), set())


if __name__ == "__main__":
    unittest.main()
