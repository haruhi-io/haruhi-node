"""Print a node's consensus settings as an env file (docs/FULL-NODE.md).

    python scripts/consensus_env.py https://gateway.haruhi.io/chain > consensus.env

Reads GET /consensus from a chain node and prints one NAME=value line per
setting, so a follower started with these settings accepts the same chain.
Standard library only. Read the output before you use it: a setting you were
not told about is worth asking about.
"""

from __future__ import annotations

import json
import shlex
import sys
import urllib.request


def render(body: dict) -> str:
    settings = body.get("settings") or {}
    lines = [f"# consensus settings from GET /consensus (sha256 {body.get('sha256', '?')})"]
    for name in sorted(settings):
        value = str(settings[name])
        if "\n" in value or "\r" in value or not name.replace("_", "").isalnum():
            raise ValueError(f"refusing odd setting {name!r}")
        lines.append(f"{name}={shlex.quote(value) if value else ''}")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    url = argv[1].rstrip("/") + "/consensus"
    # A named client: the public gateway's edge refuses Python's default user agent.
    req = urllib.request.Request(url, headers={"User-Agent": "haruhi-consensus-env"})
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 - URL given by the operator
        body = json.load(r)
    sys.stdout.write(render(body))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
