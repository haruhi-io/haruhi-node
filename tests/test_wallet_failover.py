"""The wallet moves to the next gateway when one is down, but never after signing."""

from __future__ import annotations

import argparse
import os
import unittest
from unittest import mock

import httpx

from wallet import cli
from wallet.proxy import Proxy
from wallet.selfpay import GatewayError, SelfPayRefused, default_model, pay_and_run

from test_gateway import HI, GatewayEnv
from test_wallet_proxy import _cfg

DOWN, LIVE = "http://down", "http://testserver"


class Net:
    """The test gateway at LIVE; `down` hosts refuse connections or answer like our edge (503, plain text)."""

    def __init__(self, client, tip, edge: bool = False) -> None:
        self.client, self.tip, self.edge = client, tip, edge
        self.down = {DOWN}
        self.fail_run = False
        self.calls: list[tuple[str, str]] = []

    def _do(self, method: str, url: str, **kw):
        host = "/".join(url.split("/")[:3])
        self.calls.append((host, url[len(host):]))
        if host in self.down:
            if self.edge:
                return httpx.Response(503, text="temporarily unreachable")
            raise httpx.ConnectError("refused")
        if url.endswith("/chain/health"):
            return httpx.Response(200, json={"height": self.tip()})
        if "/chain/" in url:
            return httpx.Response(404, json={})
        if self.fail_run and url.endswith("/run"):
            return httpx.Response(502, json={"detail": "died"})
        return getattr(self.client, method)(LIVE + url[len(host):], **kw)

    def get(self, url, **kw):
        return self._do("get", url, **kw)

    def post(self, url, **kw):
        return self._do("post", url, **kw)

    def hosts(self, path_end: str) -> list[str]:
        return [h for h, p in self.calls if p.endswith(path_end)]


class FailoverTests(GatewayEnv):
    def net(self, **kw) -> Net:
        from chain import node

        return Net(self.client, lambda: node._blocks[-1]["height"], **kw)

    def pay(self, net: Net, gateways: list[str], **kw):
        args = dict(keypair=self.store.keypair("payer"), address=self.payer, messages=HI, max_atoms=10**12,
                    model="pouw-mock", max_tokens=50, client=net, chain_url=[g + "/chain" for g in gateways])
        return pay_and_run(gateways, **{**args, **kw})

    def test_pays_through_the_next_gateway(self) -> None:
        for edge in (False, True):
            with self.subTest(edge=edge):
                net = self.net(edge=edge)
                out = self.pay(net, [DOWN, LIVE])
                self.assertEqual(out["pouw"]["record"]["gateway"], LIVE)
                self.assertEqual(net.hosts("/run"), [LIVE])
                # The gateway whose chain answered is asked first: nothing waits on the dead one twice.
                self.assertEqual(net.hosts("/v1/jobs"), [LIVE])

    def test_the_first_gateway_is_kept_when_it_works(self) -> None:
        net = self.net()
        self.pay(net, [LIVE, "http://second"])
        self.assertEqual({h for h, _ in net.calls}, {LIVE})

    def test_the_callers_list_is_not_reordered(self) -> None:
        gateways = [DOWN, LIVE]
        self.pay(self.net(), gateways)
        self.assertEqual(gateways, [DOWN, LIVE])

    def test_never_moves_on_after_signing(self) -> None:
        net = self.net()
        net.fail_run = True
        with self.assertRaises(GatewayError):
            self.pay(net, [LIVE, "http://second"])
        self.assertEqual(net.hosts("/run"), [LIVE])
        self.assertNotIn("http://second", {h for h, _ in net.calls})

    def test_all_down_signs_nothing(self) -> None:
        net = self.net()
        net.down.add(LIVE)
        with self.assertRaises(SelfPayRefused) as cm:
            self.pay(net, [DOWN, LIVE])
        self.assertIn(DOWN, str(cm.exception))
        self.assertIn(LIVE, str(cm.exception))
        self.assertEqual(net.hosts("/run"), [])

    def test_an_explicit_chain_is_never_swapped(self) -> None:
        with self.assertRaises(SelfPayRefused):
            self.pay(self.net(), [LIVE], chain_url=DOWN + "/chain")

    def test_default_model_skips_a_dead_gateway(self) -> None:
        for edge in (False, True):
            self.assertEqual(default_model([DOWN, LIVE], self.net(edge=edge)),
                             self.client.get(LIVE + "/v1/models").json()["default_model"])

    def test_a_running_proxy_follows(self) -> None:
        net = self.net()
        net.down = set()
        first = "http://first"
        cfg = _cfg(self, gateways=[first, LIVE], chain_url=[first + "/chain", LIVE + "/chain"])
        proxy = Proxy(cfg, client=net)
        body = {"model": "pouw-mock", "messages": HI, "max_tokens": 50}
        self.assertEqual(proxy.chat(body)["pouw"]["record"]["gateway"], first)
        net.down = {first}
        self.assertEqual(proxy.chat(body)["pouw"]["record"]["gateway"], LIVE)


class CliGatewayTests(unittest.TestCase):
    def test_default_env_and_flag(self) -> None:
        none = argparse.Namespace(gateway=None)
        with mock.patch.dict(os.environ):
            os.environ.pop("GATEWAY_URL", None)
            self.assertEqual(cli._gateways(none), ["https://gateway.haruhi.io", "https://gateway2.haruhi.io"])
            os.environ["GATEWAY_URL"] = "http://a/, http://b"
            self.assertEqual(cli._gateways(none), ["http://a", "http://b"])
            self.assertEqual(cli._gateways(argparse.Namespace(gateway="http://c")), ["http://c"])

    def test_terms_come_from_the_first_that_answers(self) -> None:
        terms = {"http://b": {"required": False}, "http://c": {"required": True}}
        with mock.patch.object(cli, "_gateway_terms", terms.get):
            self.assertEqual(cli._first_terms(["http://a", "http://b", "http://c"]), {"required": False})
            self.assertIsNone(cli._first_terms(["http://a"]))


if __name__ == "__main__":
    unittest.main()
