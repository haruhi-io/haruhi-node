"""Per-key rate limits at the gateway."""

from __future__ import annotations

import unittest

from gateway.ratelimit import KeyedLimiter, RateLimited, retry_after_header


class KeyedLimiterTests(unittest.TestCase):
    def test_allows_up_to_the_limit_then_refuses(self) -> None:
        lim = KeyedLimiter(3, window_s=60)
        for t in (0.0, 1.0, 2.0):
            lim.check("k", now=t)
        with self.assertRaises(RateLimited) as cm:
            lim.check("k", now=3.0)
        # The oldest request (t=0) leaves the window at t=60.
        self.assertAlmostEqual(cm.exception.retry_after_s, 57.0)
        self.assertEqual(retry_after_header(cm.exception), {"Retry-After": "57"})

    def test_keys_are_independent(self) -> None:
        lim = KeyedLimiter(1, window_s=60)
        lim.check("a", now=0.0)
        lim.check("b", now=0.0)
        with self.assertRaises(RateLimited):
            lim.check("a", now=1.0)

    def test_window_slides(self) -> None:
        lim = KeyedLimiter(2, window_s=10)
        lim.check("k", now=0.0)
        lim.check("k", now=5.0)
        with self.assertRaises(RateLimited):
            lim.check("k", now=9.0)
        lim.check("k", now=10.5)  # t=0 has left the window
        with self.assertRaises(RateLimited):
            lim.check("k", now=11.0)

    def test_refused_requests_are_not_counted(self) -> None:
        lim = KeyedLimiter(1, window_s=10)
        lim.check("k", now=0.0)
        for t in range(1, 10):
            with self.assertRaises(RateLimited):
                lim.check("k", now=float(t))
        lim.check("k", now=10.5)  # hammering while refused doesn't extend the wait

    def test_zero_turns_it_off(self) -> None:
        lim = KeyedLimiter(0)
        self.assertFalse(lim.enabled)
        for _ in range(1000):
            lim.check("k", now=0.0)
        self.assertEqual(len(lim), 0)

    def test_idle_keys_are_forgotten(self) -> None:
        lim = KeyedLimiter(5, window_s=10)
        for i in range(100):
            lim.check(f"k{i}", now=0.0)
        self.assertEqual(len(lim), 100)
        lim.check("late", now=25.0)
        self.assertEqual(len(lim), 1)

    def test_retry_after_is_at_least_one_second(self) -> None:
        lim = KeyedLimiter(1, window_s=10)
        lim.check("k", now=0.0)
        with self.assertRaises(RateLimited) as cm:
            lim.check("k", now=9.99)
        self.assertEqual(cm.exception.retry_after_s, 1.0)


if __name__ == "__main__":
    unittest.main()
