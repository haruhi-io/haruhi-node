"""Clickwrap terms for self-pay jobs (docs/legal/TERMS.md).

When the gateway sets `TERMS_VERSION`, `POST /v1/jobs` needs the field
`accept_terms` equal to it, or answers 428 `terms_not_accepted` naming the
version and the URLs of the terms, privacy notice and risk notice. Wallets
show those to the person and ask them to type "I agree" before sending it
(wallet/terms.py). Empty `TERMS_VERSION` (the testnet default) asks for
nothing.

`TermsLog` keeps the evidence of assent: for each paying address and terms
version, the first time this gateway saw it accepted. Nothing else (no IP,
no prompt, no job id). With no path it lives in memory (tests, dev).
"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

TERMS_NOT_ACCEPTED = "terms_not_accepted"


def terms_info(version: str, terms_url: str, privacy_url: str, risk_url: str) -> dict[str, Any]:
    """The body of GET /v1/terms (and of a 428 refusal)."""
    return {
        "required": bool(version),
        "version": version or None,
        "terms_url": terms_url,
        "privacy_url": privacy_url,
        "risk_url": risk_url,
        "accept_field": "accept_terms",
    }


class TermsLog:
    def __init__(self, path: str = "") -> None:
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path or ":memory:", check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS acceptances ("
                " address TEXT NOT NULL, version TEXT NOT NULL, first_seen REAL NOT NULL,"
                " PRIMARY KEY (address, version))"
            )
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def record(self, address: str, version: str, now: float | None = None) -> bool:
        """Note that `address` accepted `version`. Only the first time counts:
        True if this was it, False if it was already on file."""
        with self._lock:
            n = self._db.execute(
                "INSERT OR IGNORE INTO acceptances (address, version, first_seen) VALUES (?, ?, ?)",
                (address, version, time.time() if now is None else now),
            ).rowcount
            self._db.commit()
        return n > 0

    def first_seen(self, address: str, version: str) -> float | None:
        with self._lock:
            row = self._db.execute(
                "SELECT first_seen FROM acceptances WHERE address = ? AND version = ?", (address, version)
            ).fetchone()
        return None if row is None else float(row[0])

    def count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM acceptances").fetchone()[0])
