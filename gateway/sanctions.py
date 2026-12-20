"""OFAC SDN address screening.

OFAC's SDN list names digital-currency addresses in each entry's remarks
("Digital Currency Address - XBT 1abc...;"). This module keeps those
addresses, of every currency, in a local file and answers whether an address
is on it. The gateway checks paying addresses and miners' payout addresses.
HRH addresses aren't on the list today; the check is there so that a listed
address, of any currency that ever matches, is refused the day it appears.

The list is refreshed from OFAC every `refresh_hours` in a background thread.
A failed or implausibly small download keeps the last good copy, which is
saved to `path` so a restart doesn't start empty. `stats()` reports the
list's age for /health, and `stale` once a refresh hasn't succeeded for
`stale_hours`.

Not covered: addresses *linked* to listed ones (that needs chain analytics),
and names (the gateway collects none). Geo-blocking is done at the edge, not
here (deploy/edge/write-caddyfile.sh).
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

SDN_CSV_URL = "https://sanctionslistservice.ofac.treas.gov/api/PublicationPreview/exports/SDN.CSV"
# The SDN list has carried hundreds of addresses for years (about 530 in
# 2026-12); fewer than this means a broken or truncated download.
MIN_PLAUSIBLE = 100
_ADDRESS = re.compile(r"Digital Currency Address - ([A-Za-z0-9]+) ([A-Za-z0-9]+)")


def parse_sdn_csv(text: str) -> dict[str, str]:
    """Address (lower-cased) -> currency code, from the SDN CSV's remarks."""
    return {addr.lower(): cur for cur, addr in _ADDRESS.findall(text)}


class SanctionsList:
    def __init__(self, path: str = "", url: str = SDN_CSV_URL, refresh_hours: float = 0,
                 stale_hours: float = 72) -> None:
        self.path = Path(path) if path else None
        self.url = url
        self.refresh_hours = refresh_hours
        self.stale_hours = stale_hours
        self._lock = threading.Lock()
        self._addresses: dict[str, str] = {}
        self._fetched_at: float | None = None
        self._last_error = ""
        self._thread: threading.Thread | None = None
        self._load()

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text())
            with self._lock:
                self._addresses = {a.lower(): c for a, c in data["addresses"].items()}
                self._fetched_at = float(data["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self._last_error = f"saved list unreadable: {exc}"

    def replace(self, addresses: dict[str, str], fetched_at: float | None = None) -> None:
        """Install a new list and save it. Used by refresh() and by tests."""
        fetched_at = time.time() if fetched_at is None else fetched_at
        with self._lock:
            self._addresses = {a.lower(): c for a, c in addresses.items()}
            self._fetched_at = fetched_at
            self._last_error = ""
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"source": self.url, "fetched_at": fetched_at,
                                       "addresses": addresses}))
            os.replace(tmp, self.path)

    def refresh(self) -> bool:
        """Download and install the list. False (old list kept) on any failure."""
        try:
            with urllib.request.urlopen(self.url, timeout=60) as resp:  # noqa: S310 (fixed https URL)
                text = resp.read().decode("utf-8", errors="replace")
            found = parse_sdn_csv(text)
            if len(found) < MIN_PLAUSIBLE:
                raise ValueError(f"only {len(found)} addresses in the download; keeping the old list")
            self.replace(found)
            return True
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._last_error = str(exc)[:300]
            return False

    def start(self) -> None:
        """Refresh now (if the saved copy is due) and then every refresh_hours."""
        if self.refresh_hours <= 0 or self._thread is not None:
            return

        def loop() -> None:
            while True:
                wait = (self._fetched_at or 0) + self.refresh_hours * 3600 - time.time()
                if wait > 0:
                    time.sleep(wait)
                elif not self.refresh():
                    time.sleep(min(3600, self.refresh_hours * 3600))  # retry hourly on failure

        self._thread = threading.Thread(target=loop, name="sanctions-refresh", daemon=True)
        self._thread.start()

    def is_listed(self, address: str) -> bool:
        with self._lock:
            return bool(address) and address.lower() in self._addresses

    def listed_currency(self, address: str) -> str | None:
        """The currency code the SDN list gives a listed address (e.g. XBT), else None."""
        with self._lock:
            return self._addresses.get(address.lower()) if address else None

    def stats(self) -> dict[str, Any]:
        with self._lock:
            n, fetched, err = len(self._addresses), self._fetched_at, self._last_error
        age_h = None if fetched is None else round((time.time() - fetched) / 3600, 1)
        return {
            "addresses": n,
            "fetched_at": fetched,
            "age_hours": age_h,
            "refreshing": self.refresh_hours > 0,
            "stale": self.refresh_hours > 0 and (age_h is None or age_h > self.stale_hours),
            "last_error": err or None,
        }
