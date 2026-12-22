"""wallet/proxy.py: the local OpenAI-compatible endpoint that pays from your own wallet."""

from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path

import httpx

from wallet.proxy import BadRequest, Proxy, ProxyConfig, messages_from, serve, stream_chunks

from test_gateway import HI, GatewayEnv

TOKEN = "hrh-local-test"


def _cfg(env: GatewayEnv, **over) -> ProxyConfig:
    base = dict(gateways=["http://testserver"], chain_url=None, keypair=env.store.keypair("payer"),
                address=env.payer, token=TOKEN, max_atoms=10**12, log=lambda m: None)
    return ProxyConfig(**{**base, **over})


class ProxyPaysFromWallet(GatewayEnv):
    """Against a real gateway and chain: each request is one self-paid job."""

    def test_chat_is_paid_and_verified(self) -> None:
        proxy = Proxy(_cfg(self), client=self.client)
        out = proxy.chat({"model": "pouw-mock", "messages": HI, "max_tokens": 50})
        self.assertEqual(out["object"], "chat.completion")
        self.assertTrue(out["choices"][0]["message"]["content"])
        self.assertEqual(out["pouw"]["paid_by"], self.payer)
        self.assertGreater(out["pouw"]["charged_atoms"], 0)
        self.assertEqual(proxy.spent_atoms, out["pouw"]["charged_atoms"])

    def test_unknown_model_falls_back(self) -> None:
        proxy = Proxy(_cfg(self, model="pouw-mock"), client=self.client)
        self.assertEqual(proxy.pick_model("gpt-4o"), "pouw-mock")
        self.assertEqual(proxy.pick_model("pouw-mock"), "pouw-mock")
        out = proxy.chat({"model": "gpt-4o", "messages": HI, "max_tokens": 50})
        self.assertEqual(out["model"], "pouw-mock")

    def test_price_cap_refuses_to_sign(self) -> None:
        proxy = Proxy(_cfg(self, max_atoms=1), client=self.client)
        with self.assertRaises(BadRequest) as ctx:
            proxy.chat({"model": "pouw-mock", "messages": HI, "max_tokens": 50})
        self.assertEqual(ctx.exception.status, 402)
        self.assertEqual(proxy.spent_atoms, 0)

    def test_budget_runs_out(self) -> None:
        proxy = Proxy(_cfg(self), client=self.client)
        first = proxy.chat({"model": "pouw-mock", "messages": HI, "max_tokens": 50})
        proxy.cfg.budget_atoms = first["pouw"]["charged_atoms"]
        with self.assertRaises(BadRequest) as ctx:
            proxy.chat({"model": "pouw-mock", "messages": HI, "max_tokens": 50})
        self.assertEqual((ctx.exception.status, ctx.exception.code), (402, "insufficient_quota"))

    def test_saves_records_for_disputes(self) -> None:
        save = Path(self.tmp.name) / "jobs"
        proxy = Proxy(_cfg(self, save_dir=save), client=self.client)
        proxy.chat({"model": "pouw-mock", "messages": HI, "max_tokens": 50})
        [rec] = list(save.glob("*.json"))
        self.assertIn("output_text", json.loads(rec.read_text()))


class Messages(unittest.TestCase):
    def test_text_parts_and_developer_role(self) -> None:
        got = messages_from({"messages": [
            {"role": "developer", "content": "Be brief."},
            {"role": "user", "content": [{"type": "text", "text": "Hi "}, {"type": "text", "text": "there"}]}]})
        self.assertEqual(got, [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi there"}])

    def test_refusals(self) -> None:
        for body in ({"messages": []},
                     {"messages": [{"role": "tool", "content": "x"}]},
                     {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]}):
            with self.assertRaises(BadRequest):
                messages_from(body)

    def test_stream_chunks(self) -> None:
        out = {"id": "c1", "created": 1, "model": "m", "usage": {"total_tokens": 3},
               "choices": [{"message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}]}
        chunks = stream_chunks(out, include_usage=True)
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "hello")
        self.assertEqual(chunks[1]["choices"][0]["finish_reason"], "stop")
        self.assertEqual(chunks[2]["usage"], {"total_tokens": 3})
        # After "hel" was streamed, only the rest is sent.
        rest = stream_chunks(out, include_usage=False, streamed="hel")
        self.assertEqual(rest[0]["choices"][0]["delta"], {"content": "lo"})
        self.assertEqual(len(rest), 2)


class _FakeProxy(Proxy):
    """HTTP-layer tests: no gateway, a canned answer."""

    def __init__(self) -> None:
        self.cfg = ProxyConfig(gateways=["http://gw"], chain_url=None, keypair=None, address="testhrh1x",
                               token=TOKEN, max_atoms=1, log=lambda m: None)
        self.spent_atoms = 0
        self.asked: list[dict] = []

    def models(self):
        return {"object": "list", "data": [{"id": "pouw-mock", "object": "model"}]}

    def chat(self, body, on_text=None):
        if body.get("tools"):
            raise BadRequest("tools and function calls are not supported by this network")
        self.asked.append(body)
        if on_text is not None:
            on_text("h")
            on_text("i")
        return {"id": "c1", "object": "chat.completion", "created": 1, "model": "pouw-mock",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"},
                             "finish_reason": "stop"}],
                "pouw": {"verified": {"ok": True, "problems": []}}}


class HTTPLayer(unittest.TestCase):
    def setUp(self) -> None:
        self.proxy = _FakeProxy()
        self.server = serve(self.proxy, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.auth = {"Authorization": f"Bearer {TOKEN}"}

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def post(self, body, headers=None):
        return httpx.post(f"{self.base}/v1/chat/completions", json=body, headers=headers or self.auth)

    def test_needs_the_token(self) -> None:
        self.assertEqual(self.post(HI, {"Authorization": "Bearer nope"}).status_code, 401)
        r = httpx.get(f"{self.base}/v1/models")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.json()["error"]["code"], "invalid_api_key")

    def test_web_pages_are_refused(self) -> None:
        r = self.post({"messages": HI}, {**self.auth, "Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(httpx.options(f"{self.base}/v1/chat/completions").status_code, 403)
        self.assertEqual(self.proxy.asked, [])

    def test_chat_and_models(self) -> None:
        r = self.post({"model": "pouw-mock", "messages": HI})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["choices"][0]["message"]["content"], "hi")
        self.assertEqual(r.headers["X-Haruhi-Verified"], "yes")
        self.assertEqual(httpx.get(f"{self.base}/v1/models", headers=self.auth).json()["data"][0]["id"], "pouw-mock")

    def test_stream(self) -> None:
        r = self.post({"messages": HI, "stream": True, "stream_options": {"include_usage": True}})
        self.assertEqual(r.headers["content-type"], "text/event-stream")
        events = [line[6:] for line in r.text.splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        chunks = [json.loads(e) for e in events[:-1]]
        self.assertEqual(chunks[0]["choices"][0]["delta"], {"role": "assistant", "content": "h"})
        self.assertEqual(chunks[1]["choices"][0]["delta"], {"content": "i"})
        self.assertEqual(chunks[2]["choices"][0]["finish_reason"], "stop")
        self.assertTrue(chunks[2]["pouw"]["verified"]["ok"])
        self.assertEqual(chunks[3]["usage"]["total_tokens"], 2)

    def test_stream_error_before_any_text_is_a_status(self) -> None:
        r = self.post({"messages": HI, "stream": True, "tools": [{"type": "function"}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("tools", r.json()["error"]["message"])

    def test_errors_look_like_openai(self) -> None:
        r = self.post({"messages": HI, "tools": [{"type": "function"}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("tools", r.json()["error"]["message"])
        self.assertEqual(httpx.post(f"{self.base}/v1/chat/completions", content=b"{", headers={
            **self.auth, "Content-Type": "application/json"}).status_code, 400)
        self.assertEqual(httpx.post(f"{self.base}/v1/embeddings", json={}, headers=self.auth).status_code, 400)
        self.assertEqual(httpx.post(f"{self.base}/v1/images", json={}, headers=self.auth).status_code, 404)


if __name__ == "__main__":
    unittest.main()
