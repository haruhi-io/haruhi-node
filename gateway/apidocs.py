"""API reference page, generated from the gateway's OpenAPI schema.

Laid out like Laravel's Scribe docs: prose and parameter tables on the left,
example requests (curl / Python / JavaScript) and responses on a dark column
on the right, and a "Try it out" panel per endpoint. Served live at /docs, so
it always matches the running code. Static copy for a website:

    python -m gateway.apidocs --base-url https://gateway.haruhi.io --out api.html
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
from typing import Any

# ------------------------------------------------------------ examples
# Used by the route decorators (responses=...) and shown on the page.

PAYER_EXAMPLE = _PAYER = "testhrh1pgwjf3qkxc8s26sh5ad8zdzstnsfs66e8fltzdxm6t25rlq8ekdds4r50ex"
_MINER = "testhrh1pxqg4ptpkuvfa7s2sx7cgwuk0wnxghgwq4kxgpem4g9sc0ecdugpqjpnqap"
_COMMIT = "9f2c4e7a1b3d5f6e8a0c2b4d6f8e0a1c3b5d7f9e1a3c5b7d9f1e3a5c7b9d1f3e"

EX_HEALTH = {
    "status": "ok", "height": 1412, "chain_height": 1412, "chain_work_height": 1388, "chain_url": "http://127.0.0.1:8332",
    "capacity_market": True, "pays_on_chain": True,
    "network": {"miners": 2, "total_ram_gb": 256.0, "models_available": {"pouw-cpu-8b": 2},
                "registry_size": 6},
    "pull": {"pull_miners_live": 2, "pull_jobs_outstanding": 0},
    "sanctions": {"addresses": 521, "fetched_at": 1797200000.0, "age_hours": 3.2, "refreshing": True,
                  "stale": False, "last_error": None},
    "terms": {"required": True, "version": "2027-01-01"},
}

EX_TERMS = {
    "required": True, "version": "2027-01-01", "terms_url": "https://haruhi.io/terms",
    "privacy_url": "https://haruhi.io/abuse", "risk_url": "https://haruhi.io/risk",
    "accept_field": "accept_terms",
}

EX_MODELS = {
    "object": "list",
    "default_model": "pouw-cpu-8b",
    "data": [
        {"id": "pouw-auto", "object": "model", "owned_by": "pouw",
         "pouw": {"available": True, "resolves_to": "gpt-oss-120b",
                  "description": "Largest model live right now that fits your max price."}},
        {"id": "pouw-cpu-8b", "object": "model", "owned_by": "pouw",
         "pouw": {"available": True, "catalogued": True, "nodes": 2, "min_price_atoms_per_1k": 50000,
                  "suggested_price_atoms_per_1k": 50000, "size_class": "8b", "min_ram_gb": 8,
                  "sharding": None, "description": "Qwen3-8B, Q4_K_M", "work_weight": 3,
                  "min_price_atoms_per_1k_tokens": 840000000}},
        {"id": "sha256:9c1e…", "object": "model", "owned_by": "pouw",
         "pouw": {"available": True, "catalogued": False, "nodes": 1, "min_price_atoms_per_1k": 50000,
                  "suggested_price_atoms_per_1k": None, "names": ["my-finetune-7b"],
                  "size_class": "unknown", "min_ram_gb": 0, "sharding": None,
                  "description": "Not in this gateway's catalog. Named by its file hash; names are miners' labels.",
                  "work_weight": 1, "min_price_atoms_per_1k_tokens": 280000000}},
    ],
}

EX_QUOTE = {
    "model_id": "pouw-cpu-8b", "requested_model": "pouw-cpu-8b", "max_tokens": 64,
    "miner_id": "m-3f9a1c2e", "endpoint": "pull:m-3f9a1c2e", "price_atoms_per_1k_tokens": 50000,
    "quote_atoms": 50000, "ram_gb": 128.0, "matched": True, "reason": "cheapest live offer",
    "error": "", "work_weight": 3, "payout_address": _MINER,
}

EX_PREPARED = {
    "object": "pouw.prepared_job",
    "job_id": "5b0c1f8e-4a7d-4c1e-9f0a-2d3b4c5d6e7f",
    "expires_at": 1795862520,
    "job": {"job_id": "5b0c1f8e-4a7d-4c1e-9f0a-2d3b4c5d6e7f", "job_kind": "text", "params": {},
            "model_id": "pouw-cpu-8b",
            "prompt": "user: What is proof of useful work?", "temperature": 0.7, "max_tokens": 64},
    "job_commitment": _COMMIT,
    "miner_id": "m-3f9a1c2e",
    "price": {"total_atoms": 5376000000, "to_miner_atoms": 2688000000, "burn_atoms": 2688000000,
              "priority_atoms": 0, "work_units_max": 192, "burn_floor_per_unit": 14000000},
    "payment": {"from_address": _PAYER, "to_address": _MINER, "atoms": 2688000000,
                "fee_atoms": 2688000000, "nonce": 7, "job_commitment": _COMMIT},
    "quote": EX_QUOTE,
}

EX_SIGNED_PAYMENT = {
    **EX_PREPARED["payment"],
    "public_key_hex": "fe261c7cd2460e63d6be9c0813de6e63…(3968 hex: an Ed25519 key, then an ML-DSA-65 key)",
    "created_at": 1795862401.52,
    "signature_hex": "e5564300c360ac72…(6746 hex)",
    "txid": "a1f3…(64 hex)",
}

_COMPLETION_BASE = {
    "id": "chatcmpl-1a2b3c4d5e6f",
    "object": "chat.completion",
    "created": 1795862410,
    "model": "pouw-cpu-8b",
    "choices": [{"index": 0, "finish_reason": "stop", "message": {
        "role": "assistant",
        "content": "Proof of useful work rewards miners for computation someone needs, "
                   "here running language models, instead of hashing."}}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 41, "total_tokens": 48},
}
_POUW_BASE = {
    "job_id": "5b0c1f8e-4a7d-4c1e-9f0a-2d3b4c5d6e7f", "requested_model": "pouw-cpu-8b",
    "work_root": "7c1e…", "miner_id": "m-3f9a1c2e", "quorum_passed": True, "accept_ratio": 1.0,
    "output_hash": "d4f0…",
}
_CHAIN = {"accepted": True, "queued": True, "next_height": 1413, "pending_jobs": 1, "seals_in_s": 41}

EX_COMPLETION_SELF = {**_COMPLETION_BASE, "pouw": {
    **_POUW_BASE, "paid_by": _PAYER, "payment_txid": "a1f3…", "charged_atoms": 5376000000, "returned_atoms": 0,
    "fee_burned_atoms": 2688000000, "fee_to_miner_atoms": 2688000000, "priority_atoms": 0,
    "quote": EX_QUOTE, "chain": _CHAIN}}

PREPARE_ERRORS = {
    400: "`bad_address`: the payer address is not valid on this network. "
         "`job_kind_refused`: this network only accepts text jobs.",
    402: "`over_budget` or `insufficient_funds`.",
    404: "`unknown_model`: the name is not in this gateway's catalog. Any other weights are "
         "asked for by file hash, `sha256:<64 hex>`.",
    403: "`payer_blocked`: this gateway no longer serves the paying address (abuse policy). "
         "`payer_sanctioned`: the paying address is on OFAC's SDN list.",
    409: "`self_transfer`: the only miner available pays out to your own address. "
         "`duplicate_job`: that `job_id` is already waiting.",
    413: "`prompt_too_long`: over the gateway's prompt limit (`MAX_PROMPT_CHARS`).",
    428: "`terms_not_accepted`: this gateway requires its terms and `accept_terms` is missing or "
         "not the current version. The body names the version and the terms, privacy and risk URLs "
         "(the same as `GET /v1/terms`).",
    503: "`no_capacity` (also when the miner you named isn't available), `chain_unreachable`, "
         "`busy`, `self_pay_unavailable`, or `outside_validators_needed` (paid jobs wait until "
         "enough validators outside the founder's addresses judge on the chain).",
}
RUN_ERRORS = {
    400: "`payment_mismatch` or `bad_payment`: not the transfer that was asked for, or a bad signature.",
    402: "`insufficient_funds`, `payment_failed`, or `chain_refused`. Nothing was spent.",
    404: "`unknown_job`: expired or never prepared. Prepare again.",
    409: "`already_running`, `payer_busy`, `price_moved`, or `stale_nonce`. Prepare again.",
    422: "`rejected`: validators rejected the answer. Nothing was spent.",
    502: "`model_mismatch`, `bad_receipt` or `miner_error`. Nothing was spent.",
    503: "`miner_busy`, `validators_unavailable` or `chain_unreachable`. Nothing was spent.",
}


def example(body: dict[str, Any], errors: dict[int, str] | None = None) -> dict[int | str, Any]:
    """A route's `responses=`: a 200 example plus documented error codes."""
    out: dict[int | str, Any] = {200: {"content": {"application/json": {"example": body}}}}
    for code, text in (errors or {}).items():
        out[code] = {"description": text}
    return out


# ------------------------------------------------------------- guides

# The operator's privacy and abuse page. Another operator
# running a gateway sets POLICY_URL to theirs, or to "" to leave it out.
POLICY_URL = os.getenv("POLICY_URL", "https://haruhi.io/abuse")

POLICY = """
**Privacy and abuse.** This gateway doesn't keep your prompts or answers;
miners do see the prompts of the jobs they run. What is kept, for how long,
and how to report abuse: [{policy}]({policy}).
"""

INTRO = """
This is the API of a Haruhi inference gateway. Miners run the models,
validators judge every answer, and each answer is paid for in **HRH** on
the Haruhi chain.

Answers come back in the OpenAI chat completion format, and requests use
its fields (`messages`, `max_tokens`, `temperature`).

**Amounts** are in atoms: 1 HRH = 100,000,000 atoms. Fields ending in
`_coins` take HRH instead.

**You pay with your own coins.** Your wallet signs a payment to the miner
for each request (*Pay with your own coins*). The gateway holds no coins
and has no accounts or API keys: nobody can top up a balance here, and
nobody pays on your behalf. Coins come from mining: the **Ask** box on a
miner's dashboard pays from the wallet that miner earns into.

**Using OpenAI tools and libraries.** They can't sign payments, so run the
wallet's local endpoint, `python -m wallet proxy --max-coins 5`, and point
them at `http://localhost:8402/v1` with the key it prints. It signs each
request from your own wallet on your machine. Setup and examples:
[haruhi-miner, "Use Haruhi from your own code and apps"](https://github.com/haruhi-io/haruhi-miner#use-haruhi-from-your-own-code-and-apps).
"""

AUTH = """
**Self-pay** requests (`/v1/jobs`) need no key or account. The signed
payment is the authorisation, and it can only pay for the one job it names.
Everything else a user calls (`/v1/models`, `/v1/quote`, `/health`, ...) is
public.

**Miner** endpoints are signed with the miner's node key by the mining
software (`X-Node-Id`, `X-Ts`, `X-Sig`). **Validator** endpoints are signed
with the validator's wallet key (`X-Validator-Key`, `X-Ts`, `X-Sig`). You
won't call either by hand. **Operator** endpoints need the gateway's admin
key (`X-Admin-Key`).
"""

SELF_PAY = """
Spend HRH straight from your wallet. Each request is two calls:

1. `POST /v1/jobs` with your messages and your address. The gateway picks a
   miner and returns the exact transfer to sign: `atoms` to the miner,
   `fee_atoms` burned, and a `job_commitment` that ties it to this job.
2. Your wallet checks the request, signs it, and sends it to
   `POST /v1/jobs/{job_id}/run`. You get the answer back.

**Why your coins are safe:**

- The gateway never holds them. The payment goes from your address
  straight to the miner, and the burn is destroyed.
- The chain accepts a job-bound payment only as the payment for that job,
  in the same block that records the work. It can't be sent on its own,
  replayed, or moved to another job.
- The gateway submits it only after validators accept the answer. If
  anything fails, it is never submitted and the coins don't move.
- While the miner works, the chain holds the payment, so it can't be
  spent from under the miner. A failed job releases it at once.
- Your wallet signs only after checking the request: the payment comes from
  your address, the job is the prompt you wrote, and the total is under
  your limit.

**What you no longer trust the gateway for** (once the network turns on
signed work): the miner signs its answer, the chain draws the validators
for your job from a block and a job id the gateway doesn't choose, and
they sign their votes. Your wallet checks all of it and the chain refuses
work without it. Add `--seal` and the gateway can't read your prompt, and
your wallet picks the miner itself, by work on chain.

**If validators pass junk,** keep the record (`pay --save`) and run
`python -m wallet dispute`: an audit panel re-judges it, and validators
that approved it lose half their deposit, half of that to you. The same
command has validators that hold the model recompute one position of the
miner's logits, which catches a miner that ran something cheaper.

**The easy way** is the wallet CLI, which does all of this:

```
python -m wallet pay --gateway {base} --label default \\
  --model pouw-cpu-8b --max-coins 100 "What is proof of useful work?"
```

One job per paying address runs at a time. To run several at once, pay
from several addresses.

**Terms.** A gateway may require you to accept its terms of service,
privacy notice and risk notice before your first job. `GET /v1/terms` says
whether it does (`required`), which `version`, and where to read them.
Send `accept_terms` with that version in every `POST /v1/jobs`; without it
the gateway answers 428 `terms_not_accepted`. The wallet shows the links
and asks you to type `I agree` once per version, and remembers it;
scripts pass `--accept-terms VERSION`.
"""

SELF_PAY_CODE = """# Python, using this repo's wallet package
from wallet.selfpay import pay_and_run
from haruhi_wallet.store import WalletStore

store = WalletStore("data/wallet.json")
answer = pay_and_run(
    gateway="{base}",
    keypair=store.keypair("default"),
    address=store.get(label="default").address,
    messages=[{{"role": "user", "content": "What is proof of useful work?"}}],
    model="pouw-cpu-8b",
    max_tokens=64,
    max_atoms=100 * 100_000_000,   # refuse to sign above 100 HRH
)
print(answer["choices"][0]["message"]["content"])"""

ERRORS = """
Errors come back with an HTTP status and a JSON body:

```
{"detail": {"error": "over_budget", "message": "this request costs 53.76 HRH; your budget is 1 HRH"}}
```

`error` is a stable code to branch on; `message` is for people. Each
endpoint lists the codes it returns. A failed request is never charged:
the signed payment is simply not submitted.
"""

INTRO_CODE = """# What's live and what it costs
curl {base}/v1/models

# Ask, paying from your own wallet (the haruhi-miner repo's wallet)
python -m wallet pay --gateway {base} \\
  --model pouw-cpu-8b --max-coins 100 'What is proof of useful work?'"""


# --------------------------------------------------------- markdown-ish

def _inline(text: str) -> str:
    s = html.escape(text, quote=False)
    parts = re.split(r"(`[^`]+`)", s)
    out = []
    for p in parts:
        if len(p) > 1 and p.startswith("`") and p.endswith("`"):
            out.append(f"<code>{p[1:-1]}</code>")
            continue
        p = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", p)
        p = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"<em>\1</em>", p)
        p = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', p)
        out.append(p)
    return "".join(out)


def markdown(text: str) -> str:
    """Paragraphs, lists, fenced code, `code`, **bold**, *em*, [links](https://...)."""
    lines = text.strip("\n").split("\n")
    out: list[str] = []
    para: list[str] = []
    items: list[str] = []
    list_tag = ""

    def flush_para() -> None:
        if para:
            out.append(f"<p>{_inline(' '.join(para))}</p>")
            para.clear()

    def flush_list() -> None:
        nonlocal list_tag
        if items:
            out.append(f"<{list_tag}>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + f"</{list_tag}>")
            items.clear()
        list_tag = ""

    i = 0
    while i < len(lines):
        raw = lines[i]
        line = raw.strip()
        if line.startswith("```"):
            flush_para()
            flush_list()
            block = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                block.append(lines[i])
                i += 1
            out.append(f'<pre class="inline-code"><code>{html.escape(chr(10).join(block))}</code></pre>')
        elif not line:
            flush_para()
            flush_list()
        elif m := re.match(r"^(-|\d+\.)\s+(.*)$", line):
            flush_para()
            tag = "ul" if m.group(1) == "-" else "ol"
            if list_tag and tag != list_tag:
                flush_list()
            list_tag = tag
            items.append(m.group(2))
        elif items and raw.startswith("  "):
            items[-1] += " " + line  # wrapped list item
        else:
            flush_list()
            para.append(line)
        i += 1
    flush_para()
    flush_list()
    return "\n".join(out)


# ---------------------------------------------------------- schema walk

def _resolve(spec: dict[str, Any], schema: dict[str, Any] | None) -> dict[str, Any]:
    schema = schema or {}
    seen = 0
    while "$ref" in schema and seen < 20:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = spec.get("components", {}).get("schemas", {}).get(name, {})
        seen += 1
    if "allOf" in schema and len(schema["allOf"]) == 1:
        return _resolve(spec, schema["allOf"][0])
    return schema


def _nullable_inner(spec: dict[str, Any], schema: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """anyOf [X, null] -> (X, True)."""
    opts = schema.get("anyOf")
    if opts:
        real = [o for o in opts if o.get("type") != "null"]
        if len(real) == 1:
            return _resolve(spec, real[0]), True
    return _resolve(spec, schema), False


def _type_name(spec: dict[str, Any], schema: dict[str, Any]) -> str:
    inner, _ = _nullable_inner(spec, schema)
    t = inner.get("type")
    if t == "array":
        t = _type_name(spec, inner.get("items", {})) + "[]"
    elif not t:
        t = "object" if inner.get("properties") else "any"
    return t


def _fields(spec: dict[str, Any], schema: dict[str, Any], prefix: str = "", depth: int = 0) -> list[dict[str, Any]]:
    """Flatten an object schema to rows: name, type, required, description, default."""
    schema = _resolve(spec, schema)
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    rows: list[dict[str, Any]] = []
    for name, prop in props.items():
        inner, _ = _nullable_inner(spec, prop)
        full = f"{prefix}{name}"
        rows.append({
            "name": full,
            "type": _type_name(spec, prop),
            "required": name in required,
            "description": prop.get("description") or inner.get("description") or "",
            "default": prop.get("default"),
        })
        if depth < 2:
            if inner.get("type") == "array":
                item = _resolve(spec, inner.get("items", {}))
                if item.get("properties"):
                    rows.extend(_fields(spec, item, f"{full}[].", depth + 1))
            elif inner.get("properties"):
                rows.extend(_fields(spec, inner, f"{full}.", depth + 1))
    return rows


_PLACEHOLDER = {"string": "string", "integer": 0, "number": 0, "boolean": False}


def example_for(spec: dict[str, Any], schema: dict[str, Any], depth: int = 0) -> Any:
    """An example value for a schema: its own example, else built from fields."""
    raw = schema
    schema, _ = _nullable_inner(spec, schema)
    for src in (raw, schema):
        if src.get("examples"):
            return src["examples"][0]
        if "example" in src:
            return src["example"]
    if depth > 4:
        return None
    t = schema.get("type")
    if t == "array":
        return [example_for(spec, schema.get("items", {}), depth + 1)]
    if t == "object" or schema.get("properties"):
        out = {}
        required = set(schema.get("required") or [])
        for name, prop in (schema.get("properties") or {}).items():
            if name in required or "default" not in prop:
                out[name] = example_for(spec, prop, depth + 1)
        return out
    if "default" in raw and raw["default"] is not None:
        return raw["default"]
    if schema.get("enum"):
        return schema["enum"][0]
    return _PLACEHOLDER.get(t, None)


# ------------------------------------------------------------- render

_HEADER_VALUES = {"authorization": "Bearer sk-YOURKEY", "x-admin-key": "YOUR_ADMIN_KEY"}


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _code_samples(method: str, url: str, headers: dict[str, str], body: Any) -> dict[str, str]:
    m = method.upper()
    bash = [f'curl -X {m} "{url}"']
    for k, v in headers.items():
        bash.append(f'  -H "{k}: {v}"')
    if body is not None:
        bash.append('  -H "Content-Type: application/json"')
        pretty = json.dumps(body, indent=2).replace("'", "'\\''")
        bash.append(f"  -d '{pretty}'")
    py = ["import requests", ""]
    args = [f'"{url}"']
    if headers:
        args.append("headers=" + json.dumps(headers))
    if body is not None:
        args.append("json=" + json.dumps(body, indent=4).replace("true", "True")
                    .replace("false", "False").replace("null", "None"))
    py.append(f"resp = requests.{method.lower()}(" + ", ".join(args) + ")")
    py.append("print(resp.status_code, resp.json())")
    js_headers = dict(headers)
    if body is not None:
        js_headers["Content-Type"] = "application/json"
    js_opts = [f'  method: "{m}"']
    if js_headers:
        js_opts.append("  headers: " + json.dumps(js_headers, indent=2).replace("\n", "\n  "))
    if body is not None:
        js_opts.append("  body: JSON.stringify(" + json.dumps(body, indent=2).replace("\n", "\n  ") + ")")
    js = [f'const resp = await fetch("{url}", {{', ",\n".join(js_opts), "});",
          "console.log(resp.status, await resp.json());"]
    return {"bash": " \\\n".join(bash), "python": "\n".join(py), "javascript": "\n".join(js)}


def _table(title: str, rows: list[dict[str, Any]]) -> str:
    if not rows:
        return ""
    body = []
    for r in rows:
        req = '<span class="req">required</span>' if r.get("required") else '<span class="opt">optional</span>'
        default = r.get("default")
        dflt = (f'<div class="dflt">Default: <code>{html.escape(json.dumps(default))}</code></div>'
                if default not in (None, "", [], {}) else "")
        body.append(
            f'<div class="param"><div class="param-head"><code class="pname">{html.escape(r["name"])}</code>'
            f' <span class="ptype">{html.escape(r["type"])}</span> {req}</div>'
            f'<div class="pdesc">{_inline(r.get("description") or "")}{dflt}</div></div>'
        )
    return f'<h4 class="ptitle">{html.escape(title)}</h4>' + "".join(body)


def _code_panel(samples: dict[str, str]) -> str:
    tabs = "".join(
        f'<pre class="code lang-{lang}"{"" if lang == "bash" else " hidden"}><button class="copy" type="button">Copy</button>'
        f"<code>{html.escape(src)}</code></pre>"
        for lang, src in samples.items()
    )
    return f'<div class="sample"><div class="sample-label">Example request</div>{tabs}</div>'


def _endpoint(spec: dict[str, Any], base: str, path: str, method: str, op: dict[str, Any]) -> tuple[str, str, str]:
    summary = op.get("summary") or f"{method.upper()} {path}"
    anchor = _slug(f"{method}-{path}")
    params = op.get("parameters") or []
    by_in: dict[str, list[dict[str, Any]]] = {"header": [], "path": [], "query": []}
    headers: dict[str, str] = {}
    path_example = path
    query_parts = []
    for p in params:
        loc = p.get("in")
        if loc not in by_in:
            continue
        schema = p.get("schema") or {}
        name = p["name"]
        display = "-".join(w.capitalize() for w in name.split("-")) if loc == "header" else name
        by_in[loc].append({
            "name": display, "type": _type_name(spec, schema), "required": p.get("required", False),
            "description": p.get("description") or schema.get("description") or "",
            "default": schema.get("default"),
        })
        if loc == "header":
            headers[display] = _HEADER_VALUES.get(name.lower(), "…")
        elif loc == "path":
            path_example = path_example.replace("{" + name + "}", name.upper().replace("_", "-"))
        elif loc == "query" and schema.get("default") is not None:
            query_parts.append(f"{name}={schema['default']}")

    body_schema = None
    body_rows: list[dict[str, Any]] = []
    body_example = None
    rb = op.get("requestBody")
    if rb:
        body_schema = (rb.get("content", {}).get("application/json") or {}).get("schema")
        if body_schema:
            body_rows = _fields(spec, body_schema)
            body_example = example_for(spec, _resolve(spec, body_schema))

    url = base + path_example + (("?" + "&".join(query_parts)) if query_parts else "")
    samples = _code_samples(method, url, headers, body_example)

    responses = op.get("responses") or {}
    resp_html = []
    status_rows = []
    for code, r in sorted(responses.items()):
        ex = ((r.get("content") or {}).get("application/json") or {}).get("example")
        if ex is not None:
            resp_html.append(
                f'<div class="sample"><div class="sample-label">Example response '
                f'<span class="status s{str(code)[0]}">{code}</span></div>'
                f'<pre class="code"><button class="copy" type="button">Copy</button>'
                f"<code>{html.escape(json.dumps(ex, indent=2))}</code></pre></div>"
            )
        desc = r.get("description") or ""
        if str(code) == "422" and desc == "Validation Error":
            desc = "The request body or parameters failed validation (FastAPI's `detail` list says which)."
        status_rows.append(f'<li><span class="status s{str(code)[0]}">{code}</span> {_inline(desc)}</li>')

    try_headers = "".join(
        f'<label>{html.escape(h)}<input data-h="{html.escape(h)}" value="{html.escape(v)}"></label>'
        for h, v in headers.items()
    )
    try_path = "".join(
        f'<label>{html.escape(p["name"])}<input data-p="{html.escape(p["name"])}" placeholder="{html.escape(p["name"])}"></label>'
        for p in by_in["path"]
    )
    try_query = "".join(
        f'<label>{html.escape(p["name"])}<input data-q="{html.escape(p["name"])}" '
        f'value="{html.escape(str(p["default"]) if p["default"] is not None else "")}"></label>'
        for p in by_in["query"]
    )
    try_body = (f'<label>Body<textarea data-body rows="10">{html.escape(json.dumps(body_example, indent=2))}</textarea></label>'
                if body_example is not None else "")

    left = (
        f'<h3 id="{anchor}">{html.escape(summary)}</h3>'
        f'<p class="route"><span class="method m-{method}">{method.upper()}</span> <code>{html.escape(path)}</code></p>'
        + markdown(op.get("description") or "")
        + _table("Headers", by_in["header"])
        + _table("URL parameters", by_in["path"])
        + _table("Query parameters", by_in["query"])
        + _table("Body parameters", body_rows)
        + (f'<h4 class="ptitle">Responses</h4><ul class="statuses">{"".join(status_rows)}</ul>' if status_rows else "")
        + f'<details class="try" data-method="{method.upper()}" data-path="{html.escape(path)}">'
        f'<summary>Try it out</summary><div class="try-body">{try_headers}{try_path}{try_query}{try_body}'
        f'<button class="send" type="button">Send request</button><pre class="try-out" hidden></pre></div></details>'
    )
    right = _code_panel(samples) + "".join(resp_html)
    section = f'<section class="row"><div class="prose">{left}</div><div class="dark">{right}</div></section>'
    nav = (f'<a class="nav-ep" href="#{anchor}"><span class="method m-{method}">{method.upper()}</span>'
           f"{html.escape(summary)}</a>")
    return section, nav, summary


def _guide(anchor: str, title: str, prose_md: str, code: str = "") -> str:
    right = ""
    if code:
        right = (f'<div class="sample"><pre class="code"><button class="copy" type="button">Copy</button>'
                 f"<code>{html.escape(code)}</code></pre></div>")
    return (f'<section class="row"><div class="prose"><h2 id="{anchor}">{html.escape(title)}</h2>'
            f'{markdown(prose_md)}</div><div class="dark">{right}</div></section>')


def render(spec: dict[str, Any], base_url: str) -> str:
    base = base_url.rstrip("/")
    info = spec.get("info", {})
    tag_info = {t["name"]: t.get("description", "") for t in spec.get("tags", [])}
    groups: dict[str, list[tuple[str, str, dict[str, Any]]]] = {t: [] for t in tag_info}
    for path, item in spec.get("paths", {}).items():
        for method, op in item.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue
            tag = (op.get("tags") or ["Other"])[0]
            groups.setdefault(tag, []).append((path, method, op))

    fmt = lambda s: s.replace("{base}", base)  # noqa: E731
    intro = INTRO + (POLICY.replace("{policy}", POLICY_URL) if POLICY_URL else "")
    sections = [
        _guide("introduction", "Introduction", fmt(intro), fmt(INTRO_CODE)),
        _guide("authenticating-requests", "Authenticating requests", AUTH),
        _guide("paying-with-your-own-coins", "Paying with your own coins", fmt(SELF_PAY),
               fmt(SELF_PAY_CODE.replace("{{", "{").replace("}}", "}"))),
        _guide("errors", "Errors", ERRORS),
    ]
    nav = [
        '<a class="nav-top" href="#introduction">Introduction</a>',
        '<a class="nav-top" href="#authenticating-requests">Authenticating requests</a>',
        '<a class="nav-top" href="#paying-with-your-own-coins">Paying with your own coins</a>',
        '<a class="nav-top" href="#errors">Errors</a>',
    ]
    for tag, ops in groups.items():
        if not ops:
            continue
        anchor = _slug("group-" + tag)
        sections.append(
            f'<section class="row group"><div class="prose"><h2 id="{anchor}">{html.escape(tag)}</h2>'
            f"{markdown(tag_info.get(tag, ''))}</div><div class=\"dark\"></div></section>"
        )
        nav.append(f'<div class="nav-group"><a class="nav-top" href="#{anchor}">{html.escape(tag)}</a>')
        for path, method, op in ops:
            sec, link, _ = _endpoint(spec, base, path, method, op)
            sections.append(sec)
            nav.append(link)
        nav.append("</div>")

    title = html.escape(info.get("title", "API"))
    return (
        _PAGE.replace("%TITLE%", title)
        .replace("%VERSION%", html.escape(str(info.get("version", ""))))
        .replace("%BASE%", html.escape(base))
        .replace("%NAV%", "\n".join(nav))
        .replace("%SECTIONS%", "\n".join(sections))
    )


_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%TITLE% · Reference</title>
<style>
:root {
  --bg: #ffffff; --fg: #1f2430; --muted: #5d6576; --line: #e6e8ee; --side: #f6f7f9;
  --accent: #c2410c; --accent-soft: #fff1e8; --code-bg: #f1f3f6;
  --dark: #1d2129; --dark-2: #262b35; --dark-fg: #e3e6ec; --dark-muted: #9aa3b2;
  --get: #15803d; --post: #1d4ed8; --put: #a16207; --delete: #b91c1c; --patch: #7c3aed;
  color-scheme: light;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #15181e; --fg: #e3e6ec; --muted: #9aa3b2; --line: #2b313c; --side: #1a1e25;
    --accent: #fb923c; --accent-soft: #2a1d14; --code-bg: #232833;
    --dark: #0f1115; --dark-2: #1a1d24;
    --get: #4ade80; --post: #60a5fa; --put: #facc15; --delete: #f87171; --patch: #c084fc;
    color-scheme: dark;
  }
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; scroll-padding-top: 16px; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.6 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif; }
code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 13px; }
a { color: var(--accent); }

.side { position: fixed; inset: 0 auto 0 0; width: 270px; background: var(--side);
  border-right: 1px solid var(--line); overflow-y: auto; padding: 20px 14px 40px; }
.brand { font-weight: 700; font-size: 17px; padding: 0 8px; }
.brand small { display: block; color: var(--muted); font-weight: 400; font-size: 12px; }
.search { width: 100%; margin: 14px 0 10px; padding: 7px 10px; border: 1px solid var(--line);
  border-radius: 6px; background: var(--bg); color: var(--fg); font: inherit; font-size: 14px; }
.side a { display: block; text-decoration: none; color: var(--fg); padding: 4px 8px; border-radius: 5px;
  font-size: 14px; }
.side a:hover, .side a.active { background: var(--accent-soft); color: var(--accent); }
.nav-top { font-weight: 600; margin-top: 6px; }
.nav-group { margin-top: 8px; }
.nav-ep { display: flex !important; gap: 8px; align-items: baseline; padding-left: 14px !important;
  color: var(--muted) !important; font-size: 13.5px !important; }
.nav-ep .method { font-size: 9.5px; min-width: 34px; }
.side .lang-pick { display: flex; gap: 4px; margin: 4px 0 8px; padding: 0 8px; flex-wrap: wrap; }

main { margin-left: 270px;
  background: linear-gradient(to right, var(--bg) 0, var(--bg) 56%, var(--dark) 56%); min-height: 100vh; }
.topbar { position: sticky; top: env(safe-area-inset-top, 0px); z-index: 5; display: flex;
  justify-content: flex-end; gap: 6px; padding: 10px 24px; pointer-events: none; }
.topbar .langs { pointer-events: auto; background: var(--dark-2); border-radius: 8px; padding: 4px; display: flex; gap: 2px; }
.lang-btn { border: 0; background: transparent; color: var(--dark-muted); padding: 5px 12px; border-radius: 6px;
  font: 600 12.5px/1 inherit; cursor: pointer; font-family: inherit; }
.lang-btn.on { background: var(--accent); color: #fff; }

.row { display: grid; grid-template-columns: minmax(0, 56%) minmax(0, 44%); }
.prose { padding: 8px 40px 28px; min-width: 0; }
.dark { padding: 8px 24px 28px; color: var(--dark-fg); min-width: 0; }
.row + .row .prose { border-top: 1px solid var(--line); }
.group .prose h2 { margin-top: 28px; }
h1 { font-size: 30px; margin: 18px 0 4px; }
h2 { font-size: 24px; margin: 22px 0 8px; }
h3 { font-size: 19px; margin: 24px 0 6px; }
.prose code { background: var(--code-bg); padding: 1px 5px; border-radius: 4px; overflow-wrap: anywhere; }
.prose pre.inline-code { background: var(--code-bg); padding: 12px 14px; border-radius: 6px; overflow-x: auto; }
.prose pre.inline-code code { background: none; padding: 0; }
.route { margin: 0 0 10px; }
.route code { font-size: 14px; background: none; padding: 0; }
.method { display: inline-block; font: 700 11px/1 ui-monospace, Menlo, Consolas, monospace; padding: 4px 6px;
  border-radius: 4px; color: #fff; text-align: center; letter-spacing: .02em; }
.m-get { background: var(--get); } .m-post { background: var(--post); } .m-put { background: var(--put); }
.m-delete { background: var(--delete); } .m-patch { background: var(--patch); }
.ptitle { font-size: 13px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted);
  margin: 22px 0 6px; border-bottom: 1px solid var(--line); padding-bottom: 6px; }
.param { padding: 8px 0; border-bottom: 1px dashed var(--line); }
.pname { font-weight: 700; background: none !important; padding: 0 !important; }
.ptype { color: var(--muted); font-size: 12.5px; font-family: ui-monospace, Menlo, Consolas, monospace; }
.req { color: var(--accent); font-size: 11.5px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em; }
.opt { color: var(--muted); font-size: 11.5px; text-transform: uppercase; letter-spacing: .04em; }
.pdesc { color: var(--fg); font-size: 14px; margin-top: 2px; }
.dflt { color: var(--muted); font-size: 13px; }
.statuses { list-style: none; padding: 0; margin: 0; }
.statuses li { padding: 4px 0; font-size: 14px; }
.status { display: inline-block; font: 700 11.5px/1 ui-monospace, Menlo, Consolas, monospace; padding: 3px 6px;
  border-radius: 4px; margin-right: 6px; color: #fff; background: #6b7280; }
.status.s2 { background: var(--get); } .status.s4 { background: #b45309; } .status.s5 { background: var(--delete); }

.sample { margin: 14px 0 18px; }
.sample-label { color: var(--dark-muted); font-size: 12px; text-transform: uppercase; letter-spacing: .06em;
  margin-bottom: 6px; }
pre.code { position: relative; background: var(--dark-2); color: var(--dark-fg); margin: 0; padding: 14px 16px;
  border-radius: 8px; overflow-x: auto; max-height: 520px; line-height: 1.5; }
.copy { position: absolute; top: 8px; right: 8px; border: 1px solid #3a4150; background: #2f3542; color: var(--dark-fg);
  border-radius: 5px; font: 11.5px/1 inherit; padding: 4px 8px; cursor: pointer; opacity: .75; font-family: inherit; }
.copy:hover { opacity: 1; }

details.try { margin-top: 18px; border: 1px solid var(--line); border-radius: 8px; }
details.try summary { cursor: pointer; padding: 9px 14px; font-weight: 600; color: var(--accent); }
.try-body { padding: 4px 14px 14px; display: grid; gap: 10px; }
.try-body label { display: grid; gap: 4px; font-size: 13px; color: var(--muted); }
.try-body input, .try-body textarea { width: 100%; padding: 7px 9px; border: 1px solid var(--line); border-radius: 6px;
  background: var(--bg); color: var(--fg); font: 13px/1.45 ui-monospace, Menlo, Consolas, monospace; }
.send { justify-self: start; background: var(--accent); color: #fff; border: 0; border-radius: 6px; padding: 8px 16px;
  font: 600 14px/1 inherit; cursor: pointer; font-family: inherit; }
.try-out { background: var(--code-bg); padding: 10px 12px; border-radius: 6px; overflow-x: auto; max-height: 420px; margin: 0; }

.asis { margin: 0; padding: 10px 40px; border-bottom: 1px solid var(--line); background: var(--accent-soft);
  color: var(--fg); font-size: 14px; }
.asis strong { color: var(--accent); }

.menu { display: none; }
@media (max-width: 1000px) {
  .side { position: static; width: auto; border-right: 0; border-bottom: 1px solid var(--line); max-height: none;
    padding: 14px 16px; }
  .side .nav-links { display: none; }
  .side.open .nav-links { display: block; }
  .menu { display: inline-block; margin-top: 10px; border: 1px solid var(--line); background: var(--bg);
    color: var(--fg); border-radius: 6px; padding: 6px 12px; font: 600 14px/1 inherit; font-family: inherit; cursor: pointer; }
  main { margin-left: 0; background: var(--bg); }
  .row { grid-template-columns: minmax(0, 1fr); }
  .prose { padding: 8px 16px 18px; }
  .dark { background: var(--dark); padding: 4px 16px 16px; }
  .dark:empty { display: none; }
  .topbar { justify-content: flex-start; padding: 8px 16px; }
  .asis { padding: 10px 16px; }
}
</style>
</head>
<body>
<nav class="side" aria-label="Contents">
  <div class="brand">%TITLE%<small>v%VERSION% · %BASE%</small></div>
  <button class="menu" type="button" aria-expanded="false">Contents</button>
  <div class="nav-links">
  <input class="search" type="search" placeholder="Filter endpoints" aria-label="Filter endpoints">
  %NAV%
  </div>
</nav>
<main>
  <p class="asis" role="note"><strong>Testnet.</strong> Experimental software, provided as-is, with no warranty of any kind. The network may break, stop, change or be reset at any time. Testnet coins are worthless, and taking part earns nothing on mainnet: no airdrops, no retroactive rewards.</p>
  <div class="topbar"><div class="langs" role="tablist" aria-label="Example language">
    <button class="lang-btn on" data-lang="bash" type="button">bash</button>
    <button class="lang-btn" data-lang="python" type="button">python</button>
    <button class="lang-btn" data-lang="javascript" type="button">javascript</button>
  </div></div>
  <section class="row"><div class="prose"><h1>%TITLE%</h1><p>Base URL: <code>%BASE%</code></p></div><div class="dark"></div></section>
  %SECTIONS%
</main>
<script>
(function () {
  function setLang(lang) {
    document.querySelectorAll('.lang-btn').forEach(function (b) { b.classList.toggle('on', b.dataset.lang === lang); });
    document.querySelectorAll('pre.code[class*="lang-"]').forEach(function (p) {
      p.hidden = !p.classList.contains('lang-' + lang);
    });
    try { localStorage.setItem('apidocs-lang', lang); } catch (e) {}
  }
  document.querySelectorAll('.lang-btn').forEach(function (b) {
    b.addEventListener('click', function () { setLang(b.dataset.lang); });
  });
  try { var saved = localStorage.getItem('apidocs-lang'); if (saved) setLang(saved); } catch (e) {}

  document.addEventListener('click', function (ev) {
    var btn = ev.target.closest('.copy');
    if (!btn) return;
    var code = btn.parentElement.querySelector('code').innerText;
    if (navigator.clipboard) navigator.clipboard.writeText(code).then(function () {
      btn.textContent = 'Copied'; setTimeout(function () { btn.textContent = 'Copy'; }, 1200);
    });
  });

  var side = document.querySelector('.side'), menu = document.querySelector('.menu');
  menu.addEventListener('click', function () {
    var open = side.classList.toggle('open');
    menu.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  side.addEventListener('click', function (ev) {
    if (ev.target.closest('a')) { side.classList.remove('open'); menu.setAttribute('aria-expanded', 'false'); }
  });

  var search = document.querySelector('.search');
  search.addEventListener('input', function () {
    var q = search.value.trim().toLowerCase();
    document.querySelectorAll('.nav-ep').forEach(function (a) {
      a.hidden = q && a.textContent.toLowerCase().indexOf(q) < 0;
    });
  });

  var links = Array.prototype.slice.call(document.querySelectorAll('.side a[href^="#"]'));
  var targets = links.map(function (a) { return document.getElementById(a.getAttribute('href').slice(1)); });
  if ('IntersectionObserver' in window) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        if (!e.isIntersecting) return;
        links.forEach(function (a) { a.classList.toggle('active', a.getAttribute('href') === '#' + e.target.id); });
      });
    }, { rootMargin: '0px 0px -75% 0px' });
    targets.forEach(function (t) { if (t) io.observe(t); });
  }

  document.querySelectorAll('details.try').forEach(function (d) {
    d.querySelector('.send').addEventListener('click', function () {
      var out = d.querySelector('.try-out');
      var path = d.dataset.path;
      d.querySelectorAll('[data-p]').forEach(function (i) {
        path = path.replace('{' + i.dataset.p + '}', encodeURIComponent(i.value));
      });
      var qs = [];
      d.querySelectorAll('[data-q]').forEach(function (i) {
        if (i.value !== '') qs.push(encodeURIComponent(i.dataset.q) + '=' + encodeURIComponent(i.value));
      });
      var headers = {};
      d.querySelectorAll('[data-h]').forEach(function (i) { if (i.value) headers[i.dataset.h] = i.value; });
      var opts = { method: d.dataset.method, headers: headers };
      var body = d.querySelector('[data-body]');
      if (body) {
        try { JSON.parse(body.value); } catch (e) {
          out.hidden = false; out.textContent = 'Body is not valid JSON: ' + e.message; return;
        }
        headers['Content-Type'] = 'application/json';
        opts.body = body.value;
      }
      out.hidden = false; out.textContent = 'Sending…';
      fetch('%BASE%' + path + (qs.length ? '?' + qs.join('&') : ''), opts).then(function (r) {
        return r.text().then(function (t) {
          var pretty = t;
          try { pretty = JSON.stringify(JSON.parse(t), null, 2); } catch (e) {}
          out.textContent = r.status + ' ' + r.statusText + '\\n\\n' + pretty;
        });
      }).catch(function (e) { out.textContent = 'Request failed: ' + e.message; });
    });
  });
})();
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Write the API reference as one HTML file.")
    ap.add_argument("--base-url", default="https://gateway.haruhi.io")
    ap.add_argument("--out", default="api.html")
    args = ap.parse_args(argv)
    from gateway.app import app

    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(render(app.openapi(), base_url=args.base_url))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
