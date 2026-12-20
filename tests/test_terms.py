"""Clickwrap terms: the gateway's gate and log (gateway/terms.py) and the
clients that ask for `I agree` (wallet/terms.py, wallet cli, proxy, Ask page)."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import gateway.app as gateway_app
from gateway.terms import TermsLog
from miner import ask
from wallet import cli
from wallet import terms as tos
from wallet.proxy import BadRequest, Proxy, ProxyConfig
from wallet.selfpay import GatewayError
from haruhi_wallet.store import WalletStore

from test_ask import CHAIN, GW, FakeNetwork
from test_gateway import HI, GatewayEnv

V1, V2 = "2027-01-01", "2027-06-01"
TERMS_V1 = {"required": True, "version": V1, "terms_url": "https://haruhi.io/terms",
            "privacy_url": "https://haruhi.io/abuse", "risk_url": "https://haruhi.io/risk"}
TERMS_V2 = {**TERMS_V1, "version": V2}


class TermsLogTests(unittest.TestCase):
    def test_only_the_first_acceptance_per_address_and_version_is_kept(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            path = str(Path(d) / "sub" / "terms.db")
            log = TermsLog(path)
            self.assertTrue(log.record("addr1", V1, now=100.0))
            self.assertFalse(log.record("addr1", V1, now=200.0))
            self.assertTrue(log.record("addr1", V2, now=300.0))
            self.assertTrue(log.record("addr2", V1, now=400.0))
            log.close()
            log = TermsLog(path)  # survives a restart
            self.assertEqual(log.first_seen("addr1", V1), 100.0)
            self.assertEqual(log.first_seen("addr1", V2), 300.0)
            self.assertIsNone(log.first_seen("addr3", V1))
            self.assertEqual(log.count(), 3)
            log.close()


class GatewayGateTests(GatewayEnv):
    def setUp(self) -> None:
        super().setUp()
        self.log = TermsLog()
        self.patches += [mock.patch.object(gateway_app, "terms_log", self.log)]
        self.patches[-1].start()

    def require(self, version: str = V1):
        p = mock.patch.object(gateway_app, "TERMS_VERSION", version)
        p.start()
        self.addCleanup(p.stop)

    def test_not_required_by_default(self) -> None:
        t = self.client.get("/v1/terms").json()
        self.assertFalse(t["required"])
        self.assertIsNone(t["version"])
        self.assertEqual(t["terms_url"], "https://haruhi.io/terms")
        self.assertEqual(t["privacy_url"], "https://haruhi.io/abuse")
        self.assertEqual(t["risk_url"], "https://haruhi.io/risk")
        self.assertEqual(self.client.get("/health").json()["terms"], {"required": False, "version": None})
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.log.count(), 0)

    def test_required_terms_refuse_with_428_and_name_the_terms(self) -> None:
        self.require()
        t = self.client.get("/v1/terms").json()
        self.assertTrue(t["required"])
        self.assertEqual(t["version"], V1)
        self.assertEqual(self.client.get("/health").json()["terms"], {"required": True, "version": V1})
        for extra in ({}, {"accept_terms": "2026-01-01"}):
            r = self.prepare(model="pouw-mock", **extra)
            self.assertEqual(r.status_code, 428, r.text)
            d = r.json()["detail"]
            self.assertEqual(d["error"], "terms_not_accepted")
            self.assertEqual(d["version"], V1)
            for k in ("terms_url", "privacy_url", "risk_url"):
                self.assertIn(d[k], d["message"])
        self.assertEqual(self.log.count(), 0)

    def test_accepted_terms_run_and_the_first_acceptance_is_logged(self) -> None:
        self.require()
        self.assertEqual(self.ask(accept_terms=V1).status_code, 200)
        first = self.log.first_seen(self.payer, V1)
        self.assertIsNotNone(first)
        self.assertEqual(self.prepare(model="pouw-mock", accept_terms=V1).status_code, 200)
        self.assertEqual(self.log.first_seen(self.payer, V1), first)
        self.assertEqual(self.log.count(), 1)

    def test_proxy_needs_an_accepted_version(self) -> None:
        self.require()
        cfg = dict(gateways=["http://testserver"], chain_url=None, keypair=self.store.keypair("payer"),
                   address=self.payer, token="t", max_atoms=10**12, log=lambda m: None)
        with self.assertRaises(BadRequest) as cm:
            Proxy(ProxyConfig(**cfg), client=self.client).chat({"model": "pouw-mock", "messages": HI})
        self.assertEqual(cm.exception.status, 428)
        self.assertEqual(cm.exception.code, "terms_not_accepted")
        self.assertIn(f"--accept-terms {V1}", str(cm.exception))
        out = Proxy(ProxyConfig(**cfg, accept_terms=V1), client=self.client).chat(
            {"model": "pouw-mock", "messages": HI, "max_tokens": 50})
        self.assertTrue(out["choices"][0]["message"]["content"])
        self.assertIsNotNone(self.log.first_seen(self.payer, V1))


class ResolveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.store = tos.TermsStore(tos.store_path_for(Path(self.tmp.name) / "wallet.json"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_store_lives_next_to_the_wallet(self) -> None:
        self.assertEqual(tos.store_path_for("/x/wallet.json"), Path("/x/wallet.json.terms.json"))

    def test_not_required_sends_nothing(self) -> None:
        self.assertEqual(tos.resolve({"required": False}, self.store, "", lambda t: 1 / 0), "")
        self.assertEqual(tos.resolve(None, self.store, "", lambda t: 1 / 0), "")

    def test_asks_once_per_version(self) -> None:
        asked = []
        yes = lambda t: asked.append(t["version"]) or True  # noqa: E731
        self.assertEqual(tos.resolve(TERMS_V1, self.store, "", yes), V1)
        self.assertEqual(tos.resolve(TERMS_V1, self.store, "", yes), V1)
        self.assertEqual(asked, [V1])
        self.assertEqual(tos.resolve(TERMS_V2, self.store, "", yes), V2)
        self.assertEqual(asked, [V1, V2])

    def test_refusal_and_non_interactive(self) -> None:
        with self.assertRaises(tos.TermsNotAccepted):
            tos.resolve(TERMS_V1, self.store, "", lambda t: False)
        with self.assertRaises(tos.TermsNotAccepted) as cm:
            tos.resolve(TERMS_V1, self.store, "", None)
        self.assertIn(f"--accept-terms {V1}", str(cm.exception))
        self.assertEqual(self.store.accepted(TERMS_V1["terms_url"]), "")

    def test_flag_must_match_and_is_remembered(self) -> None:
        with self.assertRaises(tos.TermsNotAccepted):
            tos.resolve(TERMS_V1, self.store, V2, None)
        self.assertEqual(tos.resolve(TERMS_V1, self.store, V1, None), V1)
        self.assertEqual(tos.resolve(TERMS_V1, self.store, "", None), V1)

    def test_terminal_prompt_wants_exactly_i_agree(self) -> None:
        out = io.StringIO()
        self.assertTrue(tos.ask_on_terminal(TERMS_V1, lambda p: "  i agree ", out))
        for answer in ("yes", "y", "I agree to nothing", ""):
            self.assertFalse(tos.ask_on_terminal(TERMS_V1, lambda p, a=answer: a, out))
        self.assertIn("https://haruhi.io/risk", out.getvalue())
        self.assertIn(V1, out.getvalue())

    def test_terms_from_a_428(self) -> None:
        body = {"detail": {"error": "terms_not_accepted", **TERMS_V1}}
        self.assertEqual(tos.terms_from_error(GatewayError(428, body))["version"], V1)
        self.assertIsNone(tos.terms_from_error(GatewayError(402, body)))


ANSWER = {"choices": [{"message": {"content": "ok"}}], "pouw": {"record": {}, "charged_atoms": 0}}


class _CliBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.wallet = str(Path(self.tmp.name) / "wallet.json")
        WalletStore(self.wallet).create("default")
        self.terms = TERMS_V1
        self.calls: list[str] = []
        self.fail_first: Exception | None = None

        def fake_pay(*a, **kw):
            self.calls.append(kw.get("accept_terms", ""))
            if self.fail_first is not None:
                exc, self.fail_first = self.fail_first, None
                raise exc
            return ANSWER

        self.patches = [mock.patch.object(cli, "_gateway_terms", lambda gw: self.terms),
                        mock.patch("wallet.selfpay.pay_and_run", fake_pay),
                        mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO())]
        for p in self.patches:
            p.start()

    def tearDown(self) -> None:
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def pay(self, *extra: str, answers=()):
        replies = iter(answers)

        def fake_input(prompt=""):
            try:
                return next(replies)
            except StopIteration:
                raise AssertionError(f"unexpected prompt {prompt!r}") from None

        with mock.patch("builtins.input", fake_input):
            cli.main(["--wallet", self.wallet, "pay", "hi", "--chain", "http://chain", *extra])


class CliPayTests(_CliBase):

    def test_anything_but_i_agree_pays_nothing(self) -> None:
        with self.assertRaises(SystemExit):
            self.pay(answers=["yes"])
        self.assertEqual(self.calls, [])

    def test_i_agree_is_remembered_until_the_version_changes(self) -> None:
        self.pay(answers=["I agree"])
        self.assertEqual(self.calls, [V1])
        self.pay()  # no prompt this time
        self.assertEqual(self.calls, [V1, V1])
        self.terms = TERMS_V2
        self.pay(answers=["I agree"])
        self.assertEqual(self.calls[-1], V2)

    def test_flag_for_scripts(self) -> None:
        self.pay("--accept-terms", V1, "--yes", "--max-coins", "1")
        self.assertEqual(self.calls, [V1])
        with self.assertRaises(SystemExit):
            self.pay("--accept-terms", V2)
        self.assertEqual(len(self.calls), 1)

    def test_yes_without_acceptance_fails_clearly(self) -> None:
        with self.assertRaises(SystemExit) as cm:
            self.pay("--yes", "--max-coins", "1")
        self.assertIn("--accept-terms", str(cm.exception))
        self.assertEqual(self.calls, [])

    def test_428_from_the_gateway_asks_and_retries(self) -> None:
        self.terms = None  # /v1/terms couldn't be read
        self.fail_first = GatewayError(428, {"detail": {"error": "terms_not_accepted", **TERMS_V2}})
        self.pay(answers=["I agree"])
        self.assertEqual(self.calls, ["", V2])

    def test_no_terms_no_prompt(self) -> None:
        self.terms = {"required": False}
        self.pay()
        self.assertEqual(self.calls, [""])


class CliProxyTests(_CliBase):
    def proxy(self, *extra: str):
        seen = {}

        class Server:
            def serve_forever(self):
                raise KeyboardInterrupt

            def server_close(self):
                pass

        def fake_serve(proxy, host, port):
            seen["cfg"] = proxy.cfg
            return Server()

        with mock.patch("wallet.proxy.serve", fake_serve):
            cli.main(["--wallet", self.wallet, "proxy", "--max-coins", "1", "--chain", "http://chain",
                      "--token", "t", *extra])
        return seen["cfg"]

    def test_proxy_refuses_to_start_without_acceptance(self) -> None:
        with self.assertRaises(SystemExit) as cm:
            self.proxy()
        self.assertIn(f"--accept-terms {V1}", str(cm.exception))

    def test_proxy_takes_the_flag_or_a_stored_acceptance(self) -> None:
        self.assertEqual(self.proxy("--accept-terms", V1).accept_terms, V1)
        self.assertEqual(self.proxy().accept_terms, V1)  # remembered
        self.terms = TERMS_V2
        with self.assertRaises(SystemExit):
            self.proxy()


class AskPageTermsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.dir = Path(self.tmp.name)
        store = WalletStore(self.dir / "wallet.json")
        store.init_seed()
        self.addr = store.create("miner").address
        other = WalletStore(self.dir / "other.json")
        other.init_seed()
        self.net = FakeNetwork(other.create("m").address)
        self.net.terms_version = V1

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def svc(self, **kw) -> ask.AskService:
        return ask.AskService(gateway=GW, chain_url=CHAIN, payout_address=self.addr,
                              wallet_path=self.dir / "wallet.json", data_dir=self.dir,
                              client_factory=self.net, **kw)

    def quote(self, svc):
        return svc.quote({"prompt": "What is PoUW?", "model": "pouw-cpu-8b", "max_tokens": 250})

    def test_page_asks_before_the_first_price(self) -> None:
        svc = self.svc()
        st = svc.status()["terms"]
        self.assertTrue(st["required"])
        self.assertFalse(st["accepted"])
        with self.assertRaises(ask.AskError) as cm:
            self.quote(svc)
        self.assertEqual(cm.exception.status, 428)
        self.assertEqual(self.net.prepared_with, [])
        with self.assertRaises(ask.AskError):
            svc.accept_terms({"version": V1, "text": "ok"})
        with self.assertRaises(ask.AskError):
            svc.accept_terms({"version": "old", "text": "I agree"})
        self.assertTrue(svc.accept_terms({"version": V1, "text": "I agree"})["accepted"])
        self.assertTrue((self.dir / "wallet.json.terms.json").is_file())
        self.quote(svc)
        self.assertEqual(self.net.prepared_with[-1]["accept_terms"], V1)

    def test_new_version_asks_again(self) -> None:
        svc = self.svc(accept_terms=V1)  # ASK_ACCEPT_TERMS
        self.quote(svc)
        self.net.terms_version = V2
        with self.assertRaises(ask.AskError) as cm:
            self.quote(svc)  # cached terms say V1; the gateway says 428
        self.assertEqual(cm.exception.status, 428)
        self.assertFalse(svc.status()["terms"]["accepted"])

    def test_no_terms_needed(self) -> None:
        self.net.terms_version = ""
        svc = self.svc()
        self.assertEqual(svc.status()["terms"], {"required": False})
        self.quote(svc)
        self.assertNotIn("accept_terms", self.net.prepared_with[-1])


class JobgenTermsTests(unittest.TestCase):
    def test_jobgen_passes_the_configured_version(self) -> None:
        from gateway.jobgen import Config

        with mock.patch.dict(os.environ, {"NETWORK": "testnet", "JOBGEN_ACCEPT_TERMS": V1}):
            self.assertEqual(Config.from_env().accept_terms, V1)
        with mock.patch.dict(os.environ, {"NETWORK": "testnet"}):
            os.environ.pop("JOBGEN_ACCEPT_TERMS", None)
            self.assertEqual(Config.from_env().accept_terms, "")


if __name__ == "__main__":
    unittest.main()
