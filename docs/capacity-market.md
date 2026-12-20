# Capacity market (RAM → models → coins)

Users spend coins for the model they want. Miners earn by advertising RAM and hosting models that fit. The gateway is a convenient front door. Matching is by capacity and price.

## Roles

| Actor | Chooses |
|-------|---------|
| **User** | `model_id`, max price (coins), quality/latency prefs |
| **Miner** | Which GGUFs to load given local RAM; ask price per 1k tokens |
| **Catalog** | A default list of known models: id, weight hash, min RAM, size class, work weight. Not a gate: any weights can be served and asked for by hash |
| **Matcher** | Pick miner(s) that can serve the job within budget |
| **Validators** | Attest that claimed model work was done |

## v1 — Whole-model hosting (now)

Each miner loads **entire** models that fit in their RAM.

```
User: model=tinyllama-q4, max_price=X coins, prompt=...
  → Matcher finds live offers (refreshed within OFFER_TTL_S) where:
       model in offer.models (see "Model ids" below)
       offer.ram_gb >= model.min_ram_gb
       quote(tokens) <= max_price
  → User's wallet signs a payment for the quote, bound to this job; the chain holds it
  → Miner runs GGUF
  → Validators attest
  → Payment lands (miner share, rest burned); released if the job fails
```

No substitution: if no live node serves the requested model, the request is refused (`unknown_model` 404, `no_capacity` 503, `over_budget` 402). It is never answered by another model. `unknown_model` means a plain name that is not in the gateway's catalog; uncatalogued weights are asked for by hash. `pouw-auto` = the largest live catalogued model within budget. If no model is named, the gateway uses `DEFAULT_MODEL`.

More RAM means more (or larger) models, and access to higher-paying demand.
Optional later: small online-capacity stipend from tail emission (staked, slashable).

### Capacity advertisement

```json
{
  "miner_id": "miner-alice",
  "endpoint": "http://host:8200",
  "ram_gb": 32,
  "models": [
    {"model_id": "tinyllama-1.1b-q4", "gguf_sha256": "9fecc3b3…", "min_ram_gb": 2}
  ],
  "price_atoms_per_1k_tokens": 50000,
  "updated_at": 1710000000
}
```

Miners expose `GET /capacity`. The gateway (or a future P2P gossip layer) scrapes and caches offers.

The miner hashes the GGUF it loaded (SHA-256, once per file, kept in a `<file>.sha256` stamp) and declares it as `gguf_sha256` on every name it serves. A declared hash must be 64 hex characters, or the offer is rejected. The hash is the miner's own claim; spot checks are what catch a miner that runs another file (see "What validators can check" below).

### Model ids

A model is named in one of two ways:

| Id | Names | Matches an offer when |
|----|-------|------------------------|
| A catalog id, e.g. `pouw-cpu-8b` | The entry in the gateway's catalog | The offer lists that name, and its declared hash is the catalog pin (or it declares none) |
| `sha256:<64 lowercase hex>` | Exactly one weights file, catalogued or not | The offer declares that hash. The miner's name for it is ignored |

Rules:

- Any miner may serve any GGUF. It does not need to be in the catalog. Set `MODEL_PATH` to the file and `MODEL_ID` to any label; the miner also answers to `sha256:<its hash>`.
- Any payer may ask for any weights by hash. A plain name that is not in the catalog is refused (`unknown_model`), with a hint to use the hash. Two miners that call different files by the same name are never interchangeable: only the hash picks the file.
- A catalog id with a pinned hash refuses a miner that declares a different hash. That miner is still reachable by its own `sha256:` id.
- `sha256:<hash>` of a file the catalog pins is matched by hash and keeps that entry's work weight and RAM floor.
- `pouw-auto` and the job generator use catalogued models only.

### Work weight

A catalogued model keeps its catalog `work_weight`. An uncatalogued model counts **work weight 1**, whatever its size. A miner's own size claim can't be trusted for rewards, and the hash says nothing about size. The chain caps any weight at `MAX_WORK_WEIGHT` either way.

### What validators can check

The chain records `model_id` as a short string (up to 128 characters) and does not check it against any list. Validators judge the answer itself (validator/judge.py), which needs no model. Logit spot checks need the exact file: a checker votes only when it serves that model id and, for a catalog id, its file's hash is the catalog pin. For a `sha256:` id the id is the pin. A rare uncatalogued model has few or no checkers holding it, so its logit spot checks mostly abstain and only the reveal and sampling checks apply. That is the same limit as a catalogued model few people run.

### Default catalog

The catalog is a seed file served by the gateway: `config/model_registry.json`. It is a default. An operator points a gateway at their own file with `MODEL_REGISTRY=/path/to/catalog.json` (the miner reads the same variable for download pins and model flags). `GET /v1/models` lists every catalog entry, live or not, with `catalogued: true`, then every uncatalogued file a live miner declares, with `catalogued: false`, its `sha256:` id and the `names` miners gave it.

Catalog entries:

| Field | Meaning |
|-------|---------|
| `model_id` | User-facing id |
| `min_ram_gb` | Whole-model floor |
| `suggested_price_atoms_per_1k` | Soft guide, not a hard cap |
| `gguf_sha256` | Optional integrity pin |
| `size_class` | `1b` / `8b` / `13b` / `32b` / `72b` |
| `shard` | Sharded models: layers, hidden size, weights GB, replicas, pinned `manifest_root` |

Users never need to know miner IPs, only a model id and a budget.

### Pricing

```
quote = ceil(max_tokens / 1000) * price_atoms_per_1k_tokens
```

The user pays `quote` from their own wallet (self-pay), held on the chain while the miner works. It is spent only if the validators accept the answer; otherwise the hold is released and nothing moves. The price covers `max_tokens`, so a shorter answer costs the same.

## Shared pieces

One model is split into consecutive chapters. People do not pick chapter numbers. Each person sets the most memory they will lend, and the app assigns a consecutive run that fits.

| Rule | Value |
|------|-------|
| Leave for the computer | 8 GB |
| Smallest share | more than 4 GB |
| One chapter | about 2 GB |
| 16 GB computer | can lend 8 GB |
| 32 GB computer | can lend 16 GB |
| 4 GB or less | not an option |

A share of 4 GB or less is refused. Computers with 4 GB or less of total memory are not shown a share control. They hold no piece, do no work on the shared model, and earn no coins for sharing.

Coins are paid only when a request uses the piece. A larger piece takes a larger share of that job's fee, in proportion to the memory it held. Idle memory earns nothing.

Code: `miner/share.py`. Miner `GET /share`. Gateway `POST /v1/capacity/share` and `POST /v1/capacity/share/payout`.

Passing activations from chapter to chapter is still later work. The gate above is in place so a machine that cannot hold a piece is never offered one.

## v2 — RAM pooling (pipeline sharding)

See [sharding.md](sharding.md). The frontier holds the canonical 8B / 32B / 72B. Nodes replicate verified layer ranges into tight clusters, and each job is routed over the lowest-latency chain. Rewards split by RAM used × measured upload. Planner and rewards are in `shard/`. The stage runtime is next.

## Decentralization path

| Now | Later |
|-----|--------|
| Gateway hosts registry + matcher | On-chain / gossip model registry |
| Gateway scrapes miner `/capacity` | Peer discovery of capacity offers |
| Wallet-signed job payments, routed by one gateway (no keys, no escrow) | The same payments through any of several gateways |

Coins still pay for the work either way.

## Anti-abuse

- Fake RAM: stake + challenge (load a probe tensor / model slice) or lose stipend
- Wrong model: validators check `model_id` / output commitment; slash / no pay
- Griefing quotes: reputation + bond on offers

## Implementation map

| Code | Role |
|------|------|
| `docs/capacity-market.md` | This spec |
| `gateway/market.py` | Default catalog, model ids, offers cache, matcher, quotes |
| `miner` `GET /capacity` | Advertise RAM + models + price |
| `miner/share.py` | Refuse a share of 4 GB or less; split job coins by piece size |
| `GET /share` | Tell this computer whether it may lend memory |
| `POST /v1/capacity/share` | Accept or refuse a share. Refusal earns no coins |
| `config/model_registry.json` | Default catalog (`MODEL_REGISTRY` points elsewhere) |
| `POST /v1/quote` | Price a job before spend |
| `POST /v1/jobs`, `POST /v1/jobs/{job_id}/run` | Match → user signs the payment → mine (self-pay) |