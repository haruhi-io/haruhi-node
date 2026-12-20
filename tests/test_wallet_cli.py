"""Wallet CLI argument handling."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from wallet import cli


def run(*argv: str) -> str:
    out = io.StringIO()
    with redirect_stdout(out):
        cli.main(list(argv))
    return out.getvalue()


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload, self.status_code, self.text = payload, status, json.dumps(payload)

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        pass


class FakeClient:
    sent: list[dict] = []

    def __init__(self, *a, **kw) -> None:
        pass

    def __enter__(self) -> "FakeClient":
        return self

    def __exit__(self, *exc) -> None:
        pass

    def get(self, url: str) -> FakeResponse:
        # As the chain answers: `nonce` counts confirmed transfers, `next_nonce` the mempool too.
        return FakeResponse({"nonce": 0, "next_nonce": len(FakeClient.sent)})

    def post(self, url: str, json: dict) -> FakeResponse:
        FakeClient.sent.append(json)
        return FakeResponse({"accepted": True})


class WalletCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = str(Path(self.tmp.name) / "w.json")
        run("create", "--wallet", self.path, "--label", "a")
        run("create", "--wallet", self.path, "--label", "b")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_wallet_path_before_subcommand_is_kept(self) -> None:
        labels = [a["label"] for a in json.loads(run("--wallet", self.path, "list"))]
        self.assertEqual(sorted(labels), ["a", "b"])

    def test_send_defaults_to_the_chain_minimum_fee(self) -> None:
        FakeClient.sent = []
        with mock.patch.object(cli.httpx, "Client", FakeClient):
            run("send", "--wallet", self.path, "--label", "a", "--to", "b", "--coins", "1")
        self.assertEqual(FakeClient.sent[0]["fee_atoms"], cli.DEFAULT_FEE_ATOMS)

    def test_explicit_fee_wins(self) -> None:
        FakeClient.sent = []
        with mock.patch.object(cli.httpx, "Client", FakeClient):
            run("--wallet", self.path, "send", "--label", "a", "--to", "b", "--coins", "1",
                "--fee-atoms", "5000")
        self.assertEqual(FakeClient.sent[0]["fee_atoms"], 5000)

    def test_second_send_before_the_next_block_takes_the_next_nonce(self) -> None:
        FakeClient.sent = []
        with mock.patch.object(cli.httpx, "Client", FakeClient):
            for _ in range(2):
                run("send", "--wallet", self.path, "--label", "a", "--to", "b", "--coins", "1")
        self.assertEqual([t["nonce"] for t in FakeClient.sent], [0, 1])



if __name__ == "__main__":
    unittest.main()
