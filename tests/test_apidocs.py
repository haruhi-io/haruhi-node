"""The /docs API reference is generated from the live OpenAPI schema."""

from __future__ import annotations

import re
import unittest
from unittest import mock

from fastapi.testclient import TestClient

import gateway.app as gateway_app
from gateway import apidocs


class ApiDocsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.page = TestClient(gateway_app.app).get("/docs")

    def test_served_as_html(self) -> None:
        self.assertEqual(self.page.status_code, 200)
        self.assertIn("text/html", self.page.headers["content-type"])

    def test_every_public_route_is_documented(self) -> None:
        spec = gateway_app.app.openapi()
        for path, item in spec["paths"].items():
            for method in item:
                anchor = apidocs._slug(f"{method}-{path}")
                self.assertIn(f'id="{anchor}"', self.page.text, f"{method} {path}")

    def test_examples_in_three_languages(self) -> None:
        for lang in ("bash", "python", "javascript"):
            self.assertIn(f"lang-{lang}", self.page.text)
        self.assertIn("curl -X POST &quot;http://testserver/v1/jobs&quot;", self.page.text)
        self.assertIn("payer_address", self.page.text)  # the body example came from the schema

    def test_as_is_notice_shown(self) -> None:
        self.assertIn('class="asis"', self.page.text)
        self.assertIn("provided as-is, with no warranty", self.page.text)
        self.assertIn("earns nothing on mainnet", self.page.text)

    def test_self_pay_guide_and_no_leftover_placeholders(self) -> None:
        self.assertIn('id="paying-with-your-own-coins"', self.page.text)
        self.assertNotIn("{base}", self.page.text)
        self.assertIsNone(re.search(r"%[A-Z]+%", self.page.text))

    def test_public_base_url_overrides_the_request_host(self) -> None:
        from unittest import mock
        with mock.patch.dict("os.environ", {"PUBLIC_BASE_URL": "https://gateway.example"}):
            text = TestClient(gateway_app.app).get("/docs").text
        self.assertIn("https://gateway.example/v1/jobs", text)

    def test_swagger_still_available(self) -> None:
        self.assertEqual(TestClient(gateway_app.app).get("/swagger").status_code, 200)

    def test_links_the_privacy_and_abuse_page(self) -> None:
        self.assertIn('href="https://haruhi.io/abuse"', self.page.text)
        with mock.patch.object(apidocs, "POLICY_URL", ""):
            self.assertNotIn("Privacy and abuse", apidocs.render(gateway_app.app.openapi(), "https://x"))

    def test_markdown_escapes_html(self) -> None:
        out = apidocs.markdown("Use `<b>` and **bold** <script>alert(1)</script>")
        self.assertIn("<code>&lt;b&gt;</code>", out)
        self.assertIn("<strong>bold</strong>", out)
        self.assertNotIn("<script>", out)

    def test_markdown_lists_and_code(self) -> None:
        out = apidocs.markdown("Steps:\n\n1. one\n   still one\n2. two\n\n```\nx = 1\n```")
        self.assertIn("<ol><li>one still one</li><li>two</li></ol>", out)
        self.assertIn("<pre class=\"inline-code\"><code>x = 1</code></pre>", out)

    def test_example_built_from_schema(self) -> None:
        spec = gateway_app.app.openapi()
        schema = apidocs._resolve(spec, spec["components"]["schemas"]["QuoteRequest"])
        ex = apidocs.example_for(spec, schema)
        self.assertEqual(ex["model"], "string")
        self.assertNotIn("max_tokens", ex)  # optional fields with defaults are left out

    def test_static_export(self) -> None:
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            out = Path(d) / "api.html"
            apidocs.main(["--base-url", "https://gateway.haruhi.io", "--out", str(out)])
            self.assertIn("https://gateway.haruhi.io/v1/models", out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
