"""Paying addresses this gateway refuses after an abuse report.

The operator blocks an address with `POST /v1/blocked` (admin key). It only
stops this gateway preparing self-pay jobs for that address; the chain and
other gateways are unaffected. With no path the list lives in memory
(tests, dev).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path


class Blocklist:
    def __init__(self, path: str = "") -> None:
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path or ":memory:", check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS blocked_payers ("
                " address TEXT PRIMARY KEY, reason TEXT NOT NULL, blocked_at REAL NOT NULL)"
            )
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def block(self, address: str, reason: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO blocked_payers (address, reason, blocked_at) VALUES (?, ?, ?)",
                (address, reason, time.time()),
            )
            self._db.commit()

    def unblock(self, address: str) -> bool:
        with self._lock:
            n = self._db.execute("DELETE FROM blocked_payers WHERE address = ?", (address,)).rowcount
            self._db.commit()
        return n > 0

    def is_blocked(self, address: str) -> bool:
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM blocked_payers WHERE address = ?", (address,)
            ).fetchone() is not None

    def list(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT address, reason, blocked_at FROM blocked_payers ORDER BY blocked_at DESC"
            ).fetchall()
        return [{"address": a, "reason": r, "blocked_at": t} for a, r, t in rows]
