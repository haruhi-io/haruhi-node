"""/rpc requires HTTP Basic auth and is disabled when no password is set."""

from __future__ import annotations

import unittest
from unittest import mock

from fastapi.testclient import TestClient

from chain import node as chain_node

BODY = {"method": "getblockcount", "params": [], "id": 1}


class RpcAuthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(chain_node.app)

    def test_disabled_without_password(self) -> None:
        with mock.patch.object(chain_node, "RPC_PASSWORD", ""):
            r = self.client.post("/rpc", json=BODY, auth=("pouw", ""))
        self.assertEqual(r.status_code, 503)

    def test_old_default_password_rejected(self) -> None:
        with mock.patch.object(chain_node, "RPC_PASSWORD", "s3cret-value"):
            r = self.client.post("/rpc", json=BODY, auth=("pouw", "pouwpass"))
        self.assertEqual(r.status_code, 401)

    def test_missing_credentials_rejected(self) -> None:
        with mock.patch.object(chain_node, "RPC_PASSWORD", "s3cret-value"):
            r = self.client.post("/rpc", json=BODY)
        self.assertEqual(r.status_code, 401)

    def test_wrong_user_rejected(self) -> None:
        with mock.patch.object(chain_node, "RPC_PASSWORD", "s3cret-value"):
            r = self.client.post("/rpc", json=BODY, auth=("someone", "s3cret-value"))
        self.assertEqual(r.status_code, 401)

    def test_correct_credentials_accepted(self) -> None:
        with mock.patch.object(chain_node, "RPC_PASSWORD", "s3cret-value"):
            r = self.client.post("/rpc", json=BODY, auth=(chain_node.RPC_USER, "s3cret-value"))
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.json()["error"])
        self.assertIsInstance(r.json()["result"], int)


if __name__ == "__main__":
    unittest.main()
