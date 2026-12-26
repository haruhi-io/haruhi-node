#!/usr/bin/env python3
"""Which of your two machines the edge sends the public gateway's traffic to.

Runs on the edge VPS (haruhi-failover.service, set up by setup-failover.sh).
Every few seconds it asks the main machine and the standby for their gateway
and chain health, over the tunnel. The answer is one file: while
STATE_DIR/standby exists, Caddy sends everything to the standby
(write-caddyfile.sh). Caddy looks at it on each request, so nothing reloads.

To the standby: the main machine fails DOWN_CHECKS checks in a row, or its
chain stays more than MAX_BEHIND blocks behind, while the standby is fine.

Back to the main machine: only once it holds the standby's tip, seen on
BACK_CHECKS checks with no failure between, because its /health says ok while
its chain is still behind. Then it waits, up to DRAIN_S, for a moment when the
standby has no job running: a job lives on one gateway, so one running at the
switch fails (its payment is never taken). If the standby itself is down, the
main machine takes over as soon as it answers.

By hand: write `main` or `standby` to STATE_DIR/pin; delete it to go back to
automatic. Python 3.8, standard library only.
"""

import json
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import NamedTuple, Optional

INTERVAL_S = 5.0
TIMEOUT_S = 4.0
DOWN_CHECKS = 3
BACK_CHECKS = 12
BEHIND_CHECKS = 12
MAX_BEHIND = 5
DRAIN_S = 600.0


class Health(NamedTuple):
    height: int
    tip: str
    busy: int  # jobs and votes running on that gateway


class Decider:
    """The switching rule, without any I/O."""

    def __init__(self, active: str = "main") -> None:
        self.active = active
        self.down = self.behind = self.level = 0
        self.level_since: Optional[float] = None

    def _switch(self, to: str) -> str:
        self.active = to
        self.down = self.behind = self.level = 0
        self.level_since = None
        return to

    def step(self, main: Optional[Health], standby: Optional[Health], now: float, pin: str = "") -> str:
        if pin in ("main", "standby"):
            return self.active if pin == self.active else self._switch(pin)
        if self.active == "main":
            self.down = 0 if main else self.down + 1
            lagging = main and standby and standby.height - main.height > MAX_BEHIND
            self.behind = self.behind + 1 if lagging else 0
            if standby and (self.down >= DOWN_CHECKS or self.behind >= BEHIND_CHECKS):
                return self._switch("standby")
            return self.active
        if main is None:
            self.level, self.level_since = 0, None
            return self.active
        if standby is None:
            self.down += 1
            return self._switch("main") if self.down >= DOWN_CHECKS else self.active
        self.down = 0
        if main.tip == standby.tip:
            self.level += 1
        elif abs(main.height - standby.height) > 1:
            self.level, self.level_since = 0, None  # behind, or on another chain
        # One block apart (or two blocks for one height) is a block on its way: neither counts nor resets.
        if self.level < BACK_CHECKS:
            return self.active
        if self.level_since is None:
            self.level_since = now
        if main.tip == standby.tip and (standby.busy == 0 or now - self.level_since >= DRAIN_S):
            return self._switch("main")
        return self.active


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=TIMEOUT_S) as r:
        return json.loads(r.read(1 << 20))


def health(base: str) -> Optional[Health]:
    """None unless both the gateway and the chain node answer ok."""
    try:
        gw, chain = _get(base + "/health"), _get(base + "/chain/health")
        if gw.get("status") != "ok" or chain.get("status") != "ok":
            return None
        busy = int((gw.get("pull") or {}).get("pull_jobs_outstanding") or 0)
        busy += int((gw.get("validators") or {}).get("vote_tasks_outstanding") or 0)
        return Health(int(chain["height"]), str(chain["bestblockhash"]), busy)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def notify(title: str, text: str, priority: str) -> None:
    """The same ntfy topic as the uptime check, which can't see the main
    machine go down while the standby answers for it."""
    print(f"{title}: {text}", flush=True)
    topic, server = os.getenv("NTFY_TOPIC", ""), os.getenv("NTFY_SERVER", "https://ntfy.sh")
    if topic:
        subprocess.Popen(["curl", "-fsS", "-m", "15", "-o", "/dev/null", "-H", f"Title: {title}",
                          "-H", f"Priority: {priority}", "-H", "Tags: haruhi", "-d", text, f"{server}/{topic}"])


def main() -> None:
    urls = os.environ["MAIN_URL"].rstrip("/"), os.environ["STANDBY_URL"].rstrip("/")
    state = Path(os.getenv("STATE_DIR", "/var/lib/haruhi-edge"))
    flag, pin = state / "standby", state / "pin"
    d = Decider("standby" if flag.exists() else "main")
    print(f"watching {urls[0]} (main) and {urls[1]} (standby); traffic goes to {d.active}", flush=True)
    while True:
        a, b = health(urls[0]), health(urls[1])
        try:
            pinned = pin.read_text().strip()
        except OSError:
            pinned = ""
        before = d.active
        d.step(a, b, time.monotonic(), pinned)
        if d.active == "standby":
            flag.touch()
        else:
            try:
                flag.unlink()
            except FileNotFoundError:
                pass
        if d.active != before:
            why = "set by hand" if pinned else ("main machine down or behind" if d.active == "standby" else "caught up")
            tips = f"main {a.height if a else 'no answer'}, standby {b.height if b else 'no answer'}"
            notify(f"gateway traffic on {d.active}", f"{why} ({tips})", "urgent" if d.active == "standby" else "low")
        time.sleep(INTERVAL_S)


if __name__ == "__main__":
    main()
