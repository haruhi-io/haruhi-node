# Pipeline sharding (8B / 32B / 72B across many machines)

Status: **planner, rewards and catalog are in code and tested** (`shard/`, `tests/test_shard.py`). Moving real activations between machines is the next piece (see "Runtime" below). Sharded models are not offered on mainnet until a stage runtime exists and has been tested.

## The pieces

| Piece | Code | Job |
|-------|------|-----|
| Catalog | `config/model_registry.json` → `shard/catalog.py` | Single source of truth: layers, hidden size, weight size, pinned `manifest_root` |
| Frontier node | `NodeAd(is_frontier=True)` | Holds every model whole. Publishes the per-layer hash manifest. Fallback source and server |
| Coordinates | `shard/coords.py` | Vivaldi: each node learns a small coordinate from a few pings, so any pair's RTT can be estimated |
| Replication | `shard/planner.py: plan_replication` | Builds complete copies out of nodes that are close to each other |
| Routing | `shard/planner.py: route` | Lowest-latency chain over layers 0..L-1 for each job |
| Rewards | `shard/rewards.py` | Job split by RAM used × upload factor. Upload is measured from signed seeding receipts |
| Encrypted links | `shard/transport.py` | Ed25519 + ML-DSA-65 node identity, signed X25519 + ML-KEM-768 handshake, AES-GCM frames |
| Storage tier | `shard/storage.py` | Disk-only nodes hold and seed layers; paid from a seeding pool by verified bytes delivered |
| Demand | `shard/demand.py` | Popular models get more copies, quiet ones keep their floor |

## Single source of truth → replicas

```
frontier (full 8B, 32B, 72B)
  └─ manifest: sha256 per layer → merkle root  (root pinned in registry, later on-chain)
       └─ node fetches layers [a,b) from nearest holder (frontier if none)
            └─ checks every layer hash + root before it may serve
```

There is only one version of each model. A replica is a verified copy of a layer range, not a separate upload. The more nodes hold a range, the less the frontier has to send: the planner sets `fetch_from` to the nearest node that already holds it.

## Finding nodes close to each other

`plan_replication` builds each copy from one tight cluster:

1. Seed = free node with the most room.
2. Add its nearest free neighbours (by RTT) until their layers cover the model.
3. Order them as a nearest-neighbour chain, then give each a consecutive layer range, filled to capacity (fewer hops).
4. Repeat until `replicas` copies exist. Leftover nodes wait on standby.

`route` then runs Dijkstra over states (next layer, last node), starting and ending at the gateway or user. A job can switch between copies partway through when that is faster. The frontier is used only when `use_frontier=True`.

Machines on one USB4 / Thunderbolt / ConnectX DAC segment share a `link_group`. Hops inside the group cost ~0.1 ms and run at the link speed (40 Gbps for USB4).

### Where the time goes (32B, hidden 5120 → 10 KB per token per hop)

| Hop | Generate 1 token | 2,000-token prompt |
|-----|------------------|--------------------|
| USB4 40 Gbps, same desk | ~0.05 ms | ~4 ms |
| 1 GbE LAN | ~0.2 ms | ~165 ms |
| Same city, 100 Mbps upload | ~3–8 ms | ~1.6 s |
| Cross-country, 50 Mbps upload | ~20–40 ms | ~3.3 s |

Two different problems:
- **Generating tokens** is limited by the **round trip of each hop**. A fast link barely helps here. Being close does.
- **Reading the prompt** is limited by **upload bandwidth**. This is where USB4 and DAC help, and why upload is part of the reward.

## Rewards

```
stage weight = layers served × GB per layer        (the RAM put to work)
             × upload_factor(measured upload)      sqrt(up / 100 Mbps), clamped to 0.5–1.5
job fee split across stages by weight (sums exactly)
```

- **RAM is the base and the minimum.** A share of 4 GB or less is refused (`miner/share.py`, unchanged). Refused nodes hold nothing and earn nothing.
- **Upload is a bounded multiplier.** At the same layer count, the best node earns at most 3× the worst. A fast connection cannot outearn real RAM.
- **Upload floor:** 10 Mbps measured (`MIN_UPLOAD_MBPS`). Below that, every prompt stalls on that node.
- **Upload is measured, not claimed.** When a node seeds layers, the receiver signs a `SeedReceipt` (bytes, seconds). The node's upload figure is the median of its last 20 receipts. Self-receipts are ignored. New nodes start at 10 Mbps.
- **Closeness is paid by getting picked.** Latency is not in the split. The router sends more jobs to tight, fast clusters, so those nodes earn more often.
- Idle memory still earns nothing.

## Your example cluster (12 / 8 / 32 / 16 / 24 GB over USB4)

This scenario is covered by `test_your_usb4_cluster_runs_32b`. With the existing 8 GB OS reserve:

| Machine | Can lend | 32B layers (0.33 GB each) |
|---------|----------|---------------------------|
| 32 GB | 16 GB | 48 |
| 24 GB | 12 GB | 36 |
| 16 GB | 8 GB | 24 |
| 12 GB | 4 GB → **refused** | 0 |
| 8 GB | 0 → **refused** | 0 |

The 32 GB and 16 GB machines alone cover 32B's 64 layers (48 + 24), so the chain has 2 stages. The 24 GB machine stays on standby for a second copy. 72B (80 layers × 0.61 GB) needs ~49 GB. That takes the frontier, or a bigger cluster.

## Runtime

### Cross-owner stage server (built 2026-11-14)

| Piece | Code | Job |
|---|---|---|
| Layer runtime | `shard/llama_stage.py` | Reads only layers `[a,b)` out of a Llama GGUF (`gguf` package), checks each against the manifest, runs them in torch. First stage also holds the embedding, last stage the output head |
| Stage server | `shard/stage_server.py` | `POST /link/hello` (handshake), `POST /stage` (encrypted frame in, encrypted frame out), `GET /info`. Per-job KV cache, `STAGE_ALLOW` for who may connect |
| Entry client | `shard/pipeline.py` | Dials each stage by its planned `node_id`, passes activations stage to stage, greedy decoding |
| Manifest tool | `scripts/make_manifest.py` | Per-layer hashes + `embed`/`head` → root for the registry |
| Demo | `scripts/pipeline_demo.py` | Starts N stage processes on 127.0.0.1 and generates through them |

Checked against llama.cpp: TinyLlama split into 2 stages gives **the same greedy tokens** as llama.cpp on the whole model (`tests/test_stage_runtime.py`), with fp16 activations on the wire.

Measured on the dev PC (all stages on one machine, so no network delay):

| Split | Decode | Sent per token |
|---|---|---|
| 2 stages (0–11, 11–22) | ~250 ms/token | ~4 KB per hop, encrypted |
| 3 stages | ~250 ms/token | same |

Rules a stage enforces: only keys in `STAGE_ALLOW` may connect; a job belongs to the peer that started it; `pos` must equal the cached length (a lost request can't corrupt the cache); token ids and tensor shapes are checked; idle jobs expire (`job_ttl_s`).

Limits of this version:
- **Weights are float32 in RAM**, ~4× the Q4 file. Fine for TinyLlama, wrong for 32B. Next: run the range with quantized kernels (llama.cpp built with only a layer range, or ggml directly).
- **Llama architecture only** (Llama, TinyLlama, Mistral-style). Qwen2 needs attention biases added.
- **The entry calls each stage in turn.** Each step costs 2 hops per stage. A stage forwarding straight to the next one, with the last answering the entry, gets to n+1 hops (what `route` assumes). Not done yet.
- One computation at a time per stage. No batching across jobs.

### One owner's LAN or USB4 cluster

llama.cpp `rpc-server` on each box, with the head node splitting layers across them. The whole cluster joins the network as one `link_group`. llama.cpp RPC has **no authentication**, so keep it on the private link and never expose it to the internet.

## Encrypted links (`shard/transport.py`)

Every node has a signing key (Ed25519 and ML-DSA-65 together, see [WALLET.md](WALLET.md)), and its `node_id` is the public key in hex. Two nodes open a session with a two-message handshake (ephemeral X25519 and ML-KEM-768 together, so recorded traffic stays secret from a future quantum computer; both sides sign, the initiator refuses any key other than the `node_id` it dialed). Each direction gets its own AES-256-GCM key. Frames carry a counter, and replayed, reordered, reflected or edited frames are rejected. A `job_id` can be bound as associated data.

Measured on the dev PC (one core, seal + open):

| What | Time | Next to the network |
|---|---|---|
| Handshake (once per session) | ~0.6 ms | under one city hop |
| One token's activation (32B, 10 KB) | ~0.01 ms | 3–8 ms same-city hop: <0.5% |
| 2,000-token prefill (20 MB) | ~17 ms | 1.6 s at 100 Mbps: ~1%. **4 ms on USB4: slower than the cable** |

So encryption is on for every link except inside a cable group the owner lists in their **own local config** (`should_encrypt(..., trusted_groups)`). A `link_group` claimed in a `NodeAd` never turns it off.

Layer seeding uses the same links. The hash check against the manifest stays the integrity guarantee. Encryption adds secrecy on the wire, not trust in the sender.

## Storage tier (`shard/storage.py`)

Nodes can lend **disk** (`NodeAd.disk_gb`, at least 10 GB and the 10 Mbps upload floor). They store layer ranges (`NodeAd.stores`) and are used as fetch sources. They never run inference. This is the job the 8 GB / 12 GB machines that the RAM floor refuses can still do.

- **Placement:** `plan_storage` makes complete disk copies (at least 2). Copy 1 goes to the node with the most room and its nearest neighbours. Each later copy starts at the node farthest from every node already used, so each region gets a nearby seed.
- **Fetching:** a range is fetched **in pieces** from the nearest holders (`Assignment.fetch_parts`, RAM or disk), because disk and RAM ranges rarely line up. Layers nobody else holds come from the frontier.
- **Pay: deliveries, not capacity.** 5% of every sharded job's miner share (`SEED_POOL_BPS`) goes to a seeding pool. Each epoch it is split by bytes seeded, counting only transfers that are:
  - signed by the receiver (`sign_receipt`, after the hash check);
  - planned (receiver assigned that range, seeder named in `fetch_parts`, same epoch);
  - capped at the range's real size;
  - paid once per (receiver, range), so leaving and rejoining to trigger a re-seed earns nothing.

  Anyone who seeds earns from the pool: disk nodes, RAM nodes, the frontier. Idle disk earns nothing, the same as idle RAM.
- **Challenges:** the frontier asks a holder to hash 8 random 4 KB slices of a random stored layer with a fresh nonce, within 2 s. Two misses in a row and the listing for that model is dropped. A node could answer by fetching slices from a peer, but that earns it nothing, since pay only follows deliveries.

Why not pay per GB held: claimed disk can't be checked cheaply without Filecoin-style sealing. Deliveries can, because the receiver checks every byte against the manifest.

## Demand-scaled copies (`shard/demand.py`)

The gateway records each sharded job in a `DemandTracker` (one-hour half-life). `target_copies = clamp(ceil(jobs_per_hour / 60), replicas, max_replicas)`: `replicas` in the registry is the floor and `max_replicas` the ceiling (default 12). `plan_network` gives every model one RAM copy first (busiest first), then adds copies to whichever model is furthest below its target, so one hot model can't starve the rest. Disk copies use the same target via `plan_storage`.

## Prompt privacy

What is protected, and from whom:

| Who | Sees the prompt? |
|---|---|
| Someone on the network between nodes | **No**, once links are encrypted |
| The gateway (the entry point) | **Yes**, plaintext. Unless the user runs their own entry node |
| Stage 1 (embedding layer) | **Yes**, it gets token IDs, which are the text |
| Middle stages | Only hidden states. **But these can be turned back into text** with published inversion attacks, especially early layers |
| Last stage | The output logits, so the reply |

What could close the gap, and what it costs:

1. **User-run ends:** the user's own machine runs the embedding layer, the first few layers and the output head, so the network only sees mid-model hidden states. This removes plaintext exposure, but inversion attacks still recover much of the text. It reduces exposure. It does not make prompts private.
2. **Confidential computing** (AMD SEV-SNP, Intel TDX, H100 CC mode): the stage runs in an encrypted VM that attests to its code, and the operator can't read its memory. This is the only practical option close to native speed, but few home miners have it. It could be an opt-in "private" tier routed only to attested nodes.
3. **Homomorphic encryption / MPC:** real privacy, but 1,000–1,000,000× slower. Not usable for 32B inference.
4. **Trusted-only routing:** send sensitive jobs only to the user's own cluster or a chosen operator. This works today with the planner (restrict the node list).

Until (2) exists, the stance stands: **do not pitch privacy**.

### How long prompt data lasts

What the code keeps today, as of the stage server (`shard/stage_server.py`):

| Data | Where | How long it lasts |
|---|---|---|
| Token IDs (the text) | Stage 1 memory, per request | Only while the request is handled. Not written to disk by the stage server |
| Hidden states and output logits | Passed over encrypted links | Only in transit and in the receiving stage's memory |
| KV cache for a conversation | Each stage's memory, keyed by job | Until the job is idle for `job_ttl_s` (default 600 s), or the process exits. An active conversation keeps it alive |
| Gateway request bodies | `gateway/` | No logging of prompt bodies found in a search of `gateway/`. The retention policy is in [LOGGING-POLICY.md](LOGGING-POLICY.md) |

Nothing here is a retention guarantee. Operators can add logging, and a stage can be modified to keep more. Users should assume any stage they route to can read their text while the job is alive, and the gateway can read it always.

## Still open

- **Who checks a stage?** A wrong stage corrupts the whole answer. Plan: the frontier re-runs a randomly sampled stage on its logged input and compares the output within a tolerance (quantized CPU math is not bit-identical across machines). Mismatch means slashing and removal.
- Wire `shard/transport.py` into layer seeding (the stage server already uses it). Pin each node's key in its `NodeAd`.
- Feed only `receipt_valid` receipts into `measured_upload_mbps` once receipts come from real transfers.
- Seeding pool share (5%) is a launch decision. Revisit with real traffic.
- Gossip of `NodeAd` and coordinates (today: gateway registration, same as `/capacity`).
- KV cache lives on each stage for the length of a conversation. Long contexts raise `kv_gb_per_layer`.
- Ping sampling cadence for Vivaldi (a few peers every 30–60 s is typical).
