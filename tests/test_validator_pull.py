"""validator/pull.py: a validator on its own, judging by pulling from gateways."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from validator import pull


def _wallet(path: str, label: str = "validator") -> str:
    from haruhi_wallet.store import WalletStore

    return WalletStore(path).create(label).address


class LoadKeypairsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.a = os.path.join(self.dir.name, "a.json")
        self.b = os.path.join(self.dir.name, "b.json")

    def test_one_key_per_wallet_file(self) -> None:
        from proto.signing import validator_address

        addrs = [_wallet(self.a), _wallet(self.b)]
        kps = pull.load_keypairs([self.a, self.b], "validator")
        self.assertEqual([validator_address(k.public_key_hex) for k in kps], addrs)

    def test_a_file_can_name_its_own_label(self) -> None:
        from proto.signing import validator_address

        v, m = _wallet(self.a), _wallet(self.b, "miner")
        kps = pull.load_keypairs([self.a, f"{self.b}#miner"], "validator")
        self.assertEqual([validator_address(k.public_key_hex) for k in kps], [v, m])
        with self.assertRaisesRegex(SystemExit, "no key labelled 'validator'"):
            pull.load_keypairs([self.b], "validator")

    def test_a_missing_file_is_an_error_not_a_new_key(self) -> None:
        with self.assertRaisesRegex(SystemExit, "no wallet file"):
            pull.load_keypairs([self.a], "validator")
        self.assertFalse(os.path.exists(self.a))

    def test_a_missing_label_is_an_error_not_a_new_key(self) -> None:
        _wallet(self.a, "other")
        with self.assertRaisesRegex(SystemExit, "no key labelled"):
            pull.load_keypairs([self.a], "validator")

    def test_the_same_key_twice_is_refused(self) -> None:
        _wallet(self.a)
        with self.assertRaisesRegex(SystemExit, "twice"):
            pull.load_keypairs([self.a, self.a], "validator")

    def test_no_wallet_at_all_is_refused(self) -> None:
        with self.assertRaisesRegex(SystemExit, "VALIDATOR_WALLET"):
            pull.load_keypairs([], "validator")


class MainTests(unittest.TestCase):
    def test_gateways_are_required(self) -> None:
        with mock.patch.dict(os.environ, {"GATEWAY_URL": " , "}), self.assertRaisesRegex(SystemExit, "GATEWAY_URL"):
            pull.main()

    def test_every_key_polls_every_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a.json"), os.path.join(d, "b.json")
            _wallet(a), _wallet(b)
            env = {"GATEWAY_URL": "http://g1:8080,https://g2/", "VALIDATOR_WALLET": f"{a},{b}"}
            made = []

            class FakeClient:
                def __init__(self, kp, gateways, chains=None):
                    made.append(gateways)

                def start(self, stop):
                    stop.set()  # end main() at once

            with mock.patch.dict(os.environ, env), mock.patch("validator.pull_client.ValidatorClient", FakeClient), \
                    mock.patch("signal.signal"):
                pull.main()
        self.assertEqual(made, [["http://g1:8080", "https://g2/"]] * 2)


if __name__ == "__main__":
    unittest.main()
