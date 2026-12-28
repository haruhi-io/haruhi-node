# PoUW Specification (v0.1)

Proof of useful work for AI inference. This document is the contract between the Python spike, the gateway, and the future C++ consensus wiring.

## Goals

1. Block rewards require **attested AI work**.
2. Verification must be **cheaper than generation** (no full model recompute on validators).
3. Invalid or garbage outputs must not mint coins.

## Job ticket

```json
{
  "job_id": "uuid",
  "job_kind": "text",
  "model_id": "pouw-cpu-8b",
  "prompt": "string",
  "temperature": 0.7,
  "max_tokens": 256,
  "escrow_atoms": 1000000,
  "requester": "payer-address"
}
```

**Job commitment** = `SHA256(canonical_json({job_id, job_kind, model_id, prompt_sha256, temperature, max_tokens, params}))`, plus `sample_seed` when the job is traced. `job_kind` is always included. The only value a node accepts is `"text"`. `params` is always included; text jobs use `{}`. The format allows `params.image_sha256` for a later vision kind.

Canonical JSON: UTF-8, sorted keys, no whitespace (`separators=(',', ':')`).

## Miner result

```json
{
  "job_id": "...",
  "miner_id": "miner-1",
  "model_id": "pouw-cpu-8b",
  "output_text": "...",
  "job_kind": "text",
  "output_hash": "SHA256(utf8(output_text))",
  "tokens_generated": 42,
  "latency_ms": 123.4,
  "metrics": {"backend": "mock|llama"}
}
```

## Validator vote (asymmetric)

Each validator returns:

```json
{
  "job_id": "...",
  "validator_id": "validator-1",
  "accept": true,
  "score": 0.0-1.0,
  "reason": "ok",
  "embedding_sim": 0.12
}
```

### v1 checks (judge heuristics)

1. `job_id` matches.
2. `output_hash == SHA256(output_text)`.
3. Minimum length / character diversity (reject dumps like `aaaa`).
4. Lexical overlap with prompt (soft).
5. Cosine similarity of bag-of-words pseudo-embeddings (soft).
6. Lightweight “natural language” heuristics (punctuation, etc.).

**Accept if** aggregate score ≥ 0.5.

### Non-goals for v1

- zkML / zk-SNARK proofs (research track).
- Full 70B recompute.
- Pipeline sharding across nodes.

## Quorum / attestation

Given votes `V` and threshold `τ` (default **2/3**):

```
accept_ratio = count(accept) / |V|
quorum_passed = accept_ratio >= τ
```

Attestation:

```json
{
  "job_id": "...",
  "miner_id": "...",
  "output_hash": "...",
  "votes": [...],
  "quorum_passed": true,
  "accept_ratio": 1.0
}
```

**Work root** = `SHA256(canonical_json({job_id, miner_id, output_hash, quorum_passed, accept_ratio, payout_address, work_units, job_kind}))`. `payout_address` is the miner's own `haruhi1` address. `work_units` is the billable units of the job's kind: for text, output tokens capped at the job's `max_tokens`, times the work weight. `job_kind` is bound into the root, so it can't be changed after the vote. Both payout and units are bound into the root, so nobody in between can redirect the payout or inflate the share  
(`accept_ratio` rounded to 6 decimals).

A work entry is invalid unless `job_kind` is in `ACCEPTED_JOB_KINDS` (today `{"text"}`). That is a constant in the code, not an environment setting: every node rejects any other kind, however the validators voted.

Minimum committee size for production testnet: **3 validators**. Spike default: 1 miner + 3 validators.

## Block commitment (Phase 2)

A block template includes a `PouwCommitment`:

| Field | Meaning |
|-------|---------|
| `job_id` | Settled job |
| `job_commitment` | Hash of job ticket |
| `output_hash` | Hash of miner output |
| `work_root` | Attestation work root |
| `miner_id` | Coinbase beneficiary |
| `validator_ids` | Quorum participants |

### Coinbase eligibility rule

A coinbase payout at height `h` is **valid iff**:

1. Commitment fields are well-formed hex/ids.
2. Referenced attestation has `quorum_passed == true`.
3. `work_root` matches recomputation from attested votes (or a compact attestation blob).
4. `reward_atoms == emission(h)` (see tokenomics).
5. No prior block already settled the same `job_id` (replay protection).

Empty-nonce / hash-only blocks are **invalid** on mainnet consensus rules once PoUW activation height is reached.

## Block production (rate limit)

Work does **not** mint a block on arrival. Since 2026-11-14:

1. The gateway submits attested work to `POST /work/submit`. The node checks the attestation, the work root, replay, and that commitment and attestation agree on `payout_address` and `work_units`. Then it queues the work.
2. The node seals **at most one block per `BLOCK_INTERVAL_S` (60 s)**, holding every queued job (up to `MAX_WORK_PER_BLOCK`). With no queued work it still seals one (`SEAL_EMPTY_BLOCKS`, on by default): a block without jobs mints nothing but confirms waiting transactions and keeps deadlines moving ([BLOCKS-WITHOUT-JOBS.md](BLOCKS-WITHOUT-JOBS.md)).
3. The coinbase is exactly `emission(h)` at the block's work height `h` (blocks with work so far), scaled by work ([tokenomics.md](tokenomics.md) "Reward by work"), and split across payout addresses in proportion to work units. A block without jobs has a coinbase of 0. The split is deterministic: addresses sorted, floor shares, leftover atoms to the address with the most work (ties: the lowest address).
4. Block hash = `SHA256(height:prev:time:work_root:tx_root[:salt][:sealer])`, where `work_root` hashes the list of job work roots and `tx_root` hashes every transaction.

Every node re-checks all of this when it loads its log or syncs from a peer: the interval, every job's work root, no repeated job, and the exact split. So a doctored block is refused.

Sending more jobs earns a **larger share of the same block**, never more blocks. Over an hour, one block a minute is the most anyone can mint.

### Who seals

From `SEALERS_FROM_HEIGHT` (off by default; [chain/sealers.py](../chain/sealers.py)) only a ranked sealer may make a block, so several nodes can seal one chain:

- **Sealer set.** The validator pool at `h - COMMITTEE_SEED_MAX_AGE` (addresses with recent work, and a deposit once bonds are on), with the bootstrap validators filling in below three members and the per-address cap from ten. It is ranked for each height with the committees' weighted draw, seeded by the previous block's seed.
- **Back-off.** Rank `r` may seal once `time >= prev.time + BLOCK_INTERVAL_S + r * SEAL_BACKOFF_S` (20 s). If the first sealer is down, the next one seals 20 s later.
- **Sealer key.** A pool address authorises a separate sealer key once (`python -m wallet authorize-sealer --sealer-key <key>`). The node holds that key (`SEALER_WALLET`) and the authorisations (`SEALER_AUTH`), never the address's own key. Each block carries `sealer` = `{address, rank, reveal, seed, reg}`, and `sealer_sig`, the key's signature over the block hash (which covers the sealer fields).
- **Seed chain.** A sealer's first block (`reg`) registers its key and an anchor `SHA256^n(secret)`. From `ANCHOR_DELAY_BLOCKS` (20) later, each block it seals reveals the next preimage, and `seed(h) = SHA256(seed(h-1) | reveal)`. Exactly one value passes, so a sealer can only seal or not seal. Every draw (committees, spot checks, audit panels, sealer ranks, a wallet's miner pick) uses the seed instead of the block hash, which the sealer chooses.
- **Registering again.** A registration that replaces a live hash chain must carry that chain's due reveal, unless the old registration is at least `SEAL_ROTATE_AFTER_BLOCKS` (1,440) old, and its epoch must go up. Otherwise registering again would be a second way to pick the seed. The age limit lets a node that lost its sealer key start over within a day.
- **Clock.** A block from `SEALERS_FROM_HEIGHT` on may be dated at most `SEALED_BLOCK_FUTURE_S` (5 s) ahead of the receiving node's clock, or a lower rank could date its block forward into its slot. Sealing nodes need a synchronised clock (NTP).
- **Fork choice.** More signed work since the split wins. With the same work, the chain whose first block after the split has the lower rank wins (the lower hash, if one sealer signed both), while our side of the fork is at most `RANK_REORG_BLOCKS` (2) long. Otherwise each node keeps its own. A node polling a peer at its own height fetches the peer's chain only when the peer's last few block summaries show a fork that would win this way.

- **Double seals.** A sealer that signs two different blocks at one height, both on this chain's block below them, can be proven to have done so: a dispute of kind `double_seal` (`POST /work/dispute`) carries the address and the two headers (each block without its bodies: height, prev, time, work and transaction roots, salt, sealer fields and signature). Each header is checked under the key in force for it: the one its own registration names, if it has one, else the key registered before that height. So a key the address has replaced can't frame it, and such a key can never register for the address again. Settled in a block, it bars the address from the sealer set for `SEALER_BAN_BLOCKS` (10,080, about a week) and burns its whole deposit once bonds are on, as for a double vote. Bans never empty the sealer set: if every member were banned, the bootstrap validators stay. It may be filed within `DISPUTE_WINDOW_BLOCKS` of the offence, from height 2. A node that meets both blocks during a sync files it itself. The parent rule matters after a reset: genesis and the sealer keys stay the same, so without it a block from the old chain and one from the new would frame an honest sealer.
- **Never signing twice.** A sealing node records the highest height it signed for each address (next to `SEALER_WALLET`, tied to the chain by its block 1) and never signs that height again, even after a reorg or a restart, so an honest node can't be slashed. Until the fork is settled the lower hash wins, so nodes still converge.

## Paying for requests (on-chain)

From `FEE_REQUIRED_FROM_HEIGHT` on (default 1440), **every job in a block must carry a signed coin payment**:

- A normal transfer **to the job's `payout_address`**. `atoms` go to the miner, and `fee_atoms` are **burned**.
  - Built, off until `JOB_REFUND_FROM_HEIGHT`: only the burn for the work recorded is burned, and the rest of `fee_atoms` goes back to the payer in the same block (SUPPLY-SIM.md "How the refund is built").
- `fee_atoms >= burn_floor_per_unit(h) * work_units`, where **`burn_floor_per_unit(h) = ceil(emission(h) / median work units per block over the BURN_FLOOR_WINDOW_BLOCKS (1,440) blocks before h)`** ([chain/burn_floor.py](../chain/burn_floor.py)).
  - Why: someone faking requests at a per-unit burn `b`, against `U` honest units per block, profits only while `b < reward / U`. Measuring `U` from the chain keeps `b` on that line; fake work raises the median it is measured against, so faking breaks even at best. The median (not the mean) means a faker must inflate more than half the window to move it.
  - Empty window slots (a young chain) count as `BURN_FLOOR_WORK_TARGET` (default 1,000 units per block). Each height's floor depends only on earlier blocks, so a node replaying its log or syncing from a peer checks every payment against the same floor.
  - Built, off until `SUPPLY_PRICE_FROM_HEIGHT`: `emission(h)` here and in the reward of paid jobs is capped so that a day of full blocks costs at most 2% of the coins that exist, and the median falls slowly (SUPPLY-SIM.md "How the price rule is built").
  - Cost: users together burn about one block reward per block. At the bootstrap level that's 0.05 coin per work unit. The reference gateway charges at least the floor plus a 10% tip for the miner (`MINER_TIP_BPS` 1000), times the model's weight. `/work/pending` shows the live floor and median.
- The payment's txid is stored on the work entry and committed in the block's work root. One payment pays for one job, and it must be in the same block.
- If the payment fails when the block is sealed (funds spent, bad nonce), the job is dropped and earns nothing. If every job fails, the block still seals without jobs and mints nothing ([BLOCKS-WITHOUT-JOBS.md](BLOCKS-WITHOUT-JOBS.md)).

Before that work height (blocks with jobs; blocks without jobs don't count) nobody holds coins yet, so jobs may be unpaid (**bootstrap**). Every node enforces this when it replays its log or syncs: an unpaid job after the bootstrap height makes the block invalid, and so does a transfer that fails.

The mempool accepts sequential nonces from one address (balance checked against pending spends), so one address can send several transfers inside one block interval. `GET /wallet/nonce/{addr}` returns `next_nonce` and `pending_spend_atoms`.

### Who pays

The gateway holds no wallet and pays nobody. Every job is paid by whoever asks, from their own wallet (self-pay, below): of the job's `charge`, the floor for its work is burned and the rest goes to the miner. The least charge is the floor plus `MINER_TIP_BPS` of it (1000 = 10%); a miner that asks more keeps the difference. There are no API keys, accounts or deposits, and no free play money once fees are required.

During bootstrap (before `FEE_REQUIRED_FROM_HEIGHT`) nobody holds coins and the chain takes unpaid work, so `/v1/jobs` returns a free job (`"bootstrap": true`, `"payment": null`, price 0) and `/run` takes no payment. From that height on every job must be paid, and the chain enforces it.

**What this does and doesn't stop:** each fake job burns real coins and only buys a share of a capped block. Once honest traffic is near the target, faking stops paying. A lone operator on an empty network still collects each block for a small burn. No floor fixes that without also pricing out honest early users; it's the same position as a solo miner in Bitcoin's early days.

### Paying with your own coins (self-pay)

Users, miners included, pay for each request from their own wallet, with no API key and no deposit. This is the only way to pay. The gateway never holds their coins ([gateway/selfpay.py](../gateway/selfpay.py), [wallet/selfpay.py](../wallet/selfpay.py)).

Tools that speak the OpenAI API can't sign, so the wallet has a local OpenAI-compatible endpoint, `python -m wallet proxy` ([wallet/proxy.py](../wallet/proxy.py)). Each chat completion it receives becomes one self-paid job, checked and signed on the user's machine with the same checks as `wallet pay`. It caps the price per request (`--max-coins`, required) and in all (`--budget-coins`), needs a local key, refuses requests from web pages, and runs one job at a time (one per paying address). With `stream: true` the answer arrives as OpenAI chunks while the miner writes it, before it is judged; the last chunk carries `pouw.verified` ([latency.md](latency.md)).

1. `POST /v1/jobs` with the messages and `payer_address`. The gateway picks a live miner that advertises a payout address, prices the job for its most possible work (`max_tokens × work_weight`), and returns the job's fields plus the exact transfer to sign: `atoms` to the miner, `fee_atoms` burned (at least the floor and the chain's minimum fee), the payer's next `nonce`, and `job_commitment`, the hash of this job.
2. The wallet checks the request before signing: the payment comes from its own address, the job's prompt, model, temperature and `max_tokens` are what the user sent, `job_commitment` is that job's hash, and the total is within the user's limit. Then it signs. A bootstrap job has no transfer to sign.
3. `POST /v1/jobs/{job_id}/run` with the signed transfer. The gateway checks it is exactly the requested transfer and re-checks the floor. Then it **holds** the payment on the chain (`/work/hold`, below) and runs the job on the chosen miner. It refuses to go on if the miner reports a different payout address. Only after the validators accept the answer does it hand the payment to `/work/submit` with the work. If the job fails, it releases the hold (`/work/release`).

**The chain enforces the binding.** A transfer with `job_commitment` set (signed only when set, so older txids don't change):

- is refused by `/tx/send`;
- is accepted by `/work/submit` only with a job whose commitment matches;
- makes a block invalid unless it is the payment of a work entry in that same block carrying the same commitment.

So a signed self-pay payment can only ever pay for its own job, once. If the job fails, the gateway never submits it and the coins don't move.

**Holding the payment while the miner works.** Without a hold, the payer could send an ordinary transfer at the same nonce while the job runs. The job's payment would then fail after the miner had done the work. `/work/hold` runs every mempool check on the payment (signature, fee, nonce, balance) but keeps it out of the mempool, so it is applied only when its job arrives through `/work/submit`. While it is held, the chain refuses every other spend from that address, and `/wallet/nonce` counts it as pending. One hold per address. A hold the gateway doesn't release lapses after `PAYMENT_HOLD_S` (900 s, longer than a gateway waits for a miner). Nothing else from that address can queue behind it, so lapsing leaves no nonce gap. `/work/hold` and `/work/release` are private like `/work/submit`: if a payer could reach `/work/release`, they could free the nonce mid-job.

**Limits:**

- One running job per paying address. A second one would need the first payment to land before its own nonce is valid. To run jobs in parallel, pay from several addresses.
- Until signed work is active (below), the gateway picks the miner and runs the validators, so a dishonest gateway could pay a miner it colludes with for a job judged by validators it controls. It can't send the coins anywhere else, though. Signed work removes that trust, and `--pick-miner` lets the wallet choose the miner.
- A hold lives on the chain node the gateway talks to. With several block producers, another node could still include a conflicting transfer. That matters once other people run full nodes (the same point as the chain write endpoints in STATUS).

CLI: `python -m wallet pay --max-coins 100 "question"`. It tries both public gateways in turn; `--gateway` takes your own list, comma-separated. The full API reference is served at `/docs` on the gateway (`python -m gateway.apidocs` writes a static copy).

## Signed work: the chain checks the work itself

From `SIGNED_WORK_FROM_HEIGHT` on (off until a network sets it), the chain no longer takes the gateway's word that a job was done and judged ([chain/committee.py](../chain/committee.py), [proto/signing.py](../proto/signing.py)). Every job in a block must carry:

- **The miner's signed receipt:** job commitment, `job_kind`, answer hash, token count, model and payout address, signed by the miner's node key (its miner id is `m-` + the first 16 hex of that key). A gateway can't invent an answer or redirect the pay. For text jobs, work units may not exceed the signed tokens × `MAX_WORK_WEIGHT`.
- **Signed votes from the committee the chain draws.** The pool is every address credited with work over the last `VALIDATOR_WINDOW_BLOCKS` (30 days), weighted by that work, and (from `VALIDATOR_BOND_FROM_HEIGHT`) holding a deposit. A validator signs with that address's key, so mining is what makes you eligible. While fewer than 3 addresses qualify, `BOOTSTRAP_VALIDATORS` fill the pool.

**The draw.** Seeded by the hash of block `seed_height` and by the job commitment. Each validator gets a rank from that seed and its own weight alone ([proto/draw.py](../proto/draw.py): an exponential race in integer arithmetic, so the chance of ranking first is proportional to weight). Because nobody's rank depends on who else is in the pool, leaving out the job's miner (it never judges its own job) or a dispute's beneficiary does not reshuffle the others, so neither can be used to re-roll. Only real addresses count. With 10+ members, no weight counts for more than 10% of the (capped) total.

**The seed is fixed when the job is made.** The job commitment is hash(inner commitment, `seed_height`), where the inner commitment covers the job id, `job_kind`, the model, the prompt's hash, the temperature, `max_tokens`, the sampling seed and `params`. A self-pay payment signs it, every vote signs the seed too, and the chain recomputes it from the two parts, so a committee can't be re-rolled by waiting for another block or by presenting the votes under another seed. The job must be recorded within `COMMITTEE_SEED_MAX_AGE` (20) blocks of its seed.

**Size and quorum.** k = 3 / 5 / 7 judges for pools under 10 / under 30 / larger. Exactly k are drawn; there are no spares. A job is accepted when at least ceil(2k/3) of the k sign "accept". A missing vote counts the same as a reject, so leaving votes out gains nothing, and up to floor(k/3) validators can be offline.

`/work/submit` checks all of it before queuing a job, the sealer checks it again for the block it is about to seal (dropping any job that no longer passes, with its payment), and every node checks it when it replays its log or syncs from a peer (the proof is folded into the block's work root). `GET /work/committee` shows the draw for any job; it's a public read, so wallets can check answers against it.

**How votes are collected.** When the miner's address is known up front (always, for self-pay), the gateway asks the chain for the committee before the miner starts and refuses the job if fewer than the quorum are connected, so nobody works on a job that can't be judged. After the answer it asks all k at once: validators that connect out to it (`/v1/validator/poll`, signed with the validator's wallet key; miners run this by default when they hold their payout key), push validators (`VALIDATOR_URLS`), and in-process judges with keys. If fewer than the quorum answer, the request fails with `validators_unavailable` and nothing is spent.

**What's left to trust in the gateway**

- *Self-pay jobs:* nothing about who judges, as long as the wallet reads the chain from a node the gateway doesn't control. The wallet picks the job id and sends the chain tip it read as the seed block; both fix the draw, and it refuses to sign for any other seed. The gateway can only refuse the job, and the wallet then goes to another gateway. `--chain` defaults to the gateway's own `/chain` (the wallet says so when it does); then the gateway could lie about the tip, the committee and miners' work. Point it at a node you run for the full guarantee. With `pouw-auto` the gateway still picks the model, which is part of the job.
- *Relaying answers:* checked by the wallet. `verify_answer` confirms the text hashes to what the miner signed and that the votes come from the chain's committee for that job.

**Consensus settings.** `BOOTSTRAP_VALIDATORS` (a height schedule, `addr,addr` or `H1:addrs;H2:addrs`), `VALIDATOR_WINDOW_BLOCKS`, `COMMITTEE_SEED_MAX_AGE`, `VALIDATOR_CAP_PERCENT`, `MAX_WORK_WEIGHT`, `VALIDATOR_BOND_FROM_HEIGHT`, `VALIDATOR_BOND_ATOMS`, `UNBOND_DELAY_BLOCKS`, `DISPUTE_WINDOW_BLOCKS`, `SLASH_PERCENT` and `VALIDATOR_REWARD_PERCENT`, `SPOT_CHECK_FROM_HEIGHT`, `SPOT_RISK_FROM_HEIGHT`, `MODEL_LIST`, `SUPPLY_PRICE_FROM_HEIGHT`, `SUPPLY_PRICE_DAY_BPS`, `PRICE_FALL_HALF_BLOCKS`, `JOB_REFUND_FROM_HEIGHT`, `DRAWN_JOBS_FROM_HEIGHT` and the other `DRAWN_*` settings (DRAWN-JOBS.md), `BLOCK_SPACE_FROM_HEIGHT` with `FEE_ATOMS_PER_KB`, `MAX_SPEND_BYTES`, `MAX_SETTLE_BYTES` and `MAX_JOB_BYTES` ("Block space" below), `SPOT_CHECK_PERCENT`, `SPOT_CHECK_POSITIONS`, `SPOT_REVEAL_BLOCKS`, `PAY_HOLD_BLOCKS`, `SPOT_MODEL_PANEL_MIN`, `MINER_BOND_ATOMS`, `FOUNDER_ADDRESSES`, `FOUNDER_CAP_FROM_HEIGHT` and `FOUNDER_CAP_PERCENT` (the founder cap, [validators.md](validators.md)) decide which blocks are valid. Every node must use the same values; rotate bootstrap keys by adding a new height, never by editing the old list.

**Activating on a running network:** give the bootstrap validators keys (`VALIDATOR_WALLET`, in the compose files), put their addresses in the chain's `BOOTSTRAP_VALIDATORS`, upgrade miners (they must sign receipts), then set `SIGNED_WORK_FROM_HEIGHT` a little above the tip on every node and restart. Blocks below it replay under the old rules.

### Deposits, pay and penalties

From `VALIDATOR_BOND_FROM_HEIGHT` (off until set; needs signed work):

- **Deposit.** To be drawn, an address needs at least `VALIDATOR_BOND_ATOMS` locked: `python -m wallet bond --coins N` ([wallet/bond.py](../wallet/bond.py)). `unbond` takes it out of the pool at once and returns the coins after `UNBOND_DELAY_BLOCKS` (7 days). Bootstrap validators need no deposit; they are the founder's published keys.
- **Pay.** `VALIDATOR_REWARD_PERCENT` (5%) of each block reward goes to the validators whose votes are in the block: each job's weight is its work units, split equally among everyone who voted on it, accept or reject. Miners split the rest.
- **Audit dispute.** For `DISPUTE_WINDOW_BLOCKS` (1 day) after a job, whoever holds the prompt and the answer (the payer: `python -m wallet dispute`, or `POST /v1/disputes`) can show them to an audit panel of 2k+1 validators. The panel is drawn from the hash of the block after the job's (unknown when the first votes were cast) and never includes the original voters, the miner or the disputer. If two thirds sign "reject", every validator that signed "accept" loses `SLASH_PERCENT` (50%) of everything it has locked, including coins on their way out; half goes to the disputer, half is burned, and the remainder is locked for the unbond delay. The audit votes sign the disputer's address, so nobody relaying them can take the reward. A dispute the panel doesn't back never reaches the chain and costs nothing.
- **Double vote.** Two signatures by one validator, accept and reject, for the same job: its whole deposit is burned. Anyone can submit the two signatures.
- **A validator can't be tricked into either.** It signs nothing when what it is shown doesn't hang together (the text isn't the hash, the receipt isn't the job's, a sealed prompt can't be read): it answers "no" unsigned. And it gives one verdict per job and answer. So nobody can collect an honest validator's "reject" for a tampered copy and present it against the real answer.
- **Disputes are strictly typed.** A dispute is reduced to its own fields with exact types before anything reads it, so it has one spelling and one id and is settled once.

**What this does and doesn't deter.** An audit panel judges with the same checks as any validator ([validator/judge.py](../validator/judge.py)). It catches a small committee that approved obvious junk and makes that cost real money. It does not prove which model ran or that a fluent answer is the model's own: spot checks do (next section). A miner's reward for a slashed job is not taken back. Rejected work never reaches the chain, so a validator that wrongly rejects good work can't be disputed yet. With fewer than 3 validators outside the original committee, no audit panel can be drawn.

### Spot checks: did the miner run the model?

From `SPOT_CHECK_FROM_HEIGHT` (off until set; needs signed work). Full description and the measurements behind the numbers: [spot-checks.md](spot-checks.md).

- **Who pays the penalty.** The payout address. So every receipt carries that address's own signature authorising the miner's node key, and the chain refuses work without it; nobody can mine in someone else's name. (`python -m wallet authorize-miner` when the key lives elsewhere.)
- **Commit.** Each job carries a `sample_seed` in its commitment. The miner picks every token by a public rule from its top-40 logits and that seed ([proto/trace.py](../proto/trace.py)), records those logits, and signs a commitment to the whole trace (`trace_root`) in its receipt. Work without one is refused.
- **Select.** The hash of the block after the job's picks `SPOT_CHECK_PERCENT` (5%) of jobs and `SPOT_CHECK_POSITIONS` (8) positions in each. Blocks carry a random salt from the sealer in that hash, so a submitter can't steer it.
- **Reveal or be slashed.** The miner must put those positions on chain (`POST /work/reveal`, signed with its node key) within `SPOT_REVEAL_BLOCKS` (30). The chain checks, with no model, that it opens the committed trace and that the emitted token is the one the revealed logits and the seed dictate. The block after the deadline must slash every selected miner that stayed silent: `SLASH_PERCENT` of its deposit, burned. Every node computes that list itself.
- **Recompute.** Validators that hold the same model replay the job and compare logits at those positions (tolerances measured, see spot-checks.md). Two thirds of a panel signing "mismatch" slashes the miner the same way, half to whoever brought the check. When at least `SPOT_MODEL_PANEL_MIN` (3) eligible validators mined that model themselves, they are the panel, counted by their work on it: a conviction needs those holding two thirds of all recent work on the model, the accused's included. Otherwise the panel is drawn from everyone.
- **Pay is held.** A job's payment and the miner's share of that block's reward are not spendable for `PAY_HOLD_BLOCKS` (60). A miner convicted over the job in that time loses them: the payment goes back to the payer, the reward share is burned. A gateway does this for selected jobs it routed; a payer can ask with `python -m wallet dispute`. A checker only votes on a reveal the miner itself signed, and its vote names that miner's key, so nobody can frame a miner with a made-up reveal.

`MINER_BOND_ATOMS` (0 by default) can require a deposit to mine at all. Without a deposit a miner has nothing to lose here; requiring one shuts out new miners with no coins, so it is left as a setting.

### Who picks the miner

A gateway that picks the miner can pick its own, which defeats sealed prompts. So for sealed jobs (and with `--pick-miner`) the wallet picks: it reads miners' recent work from the chain (`GET /work/pool`) and live offers from the gateways (`/v1/capacity`), keeps the miners that serve the model and have work on chain, and ranks them by a draw weighted by that work, seeded by the chain tip and its own job id. It asks the gateway for the first (`miner_address` on `/v1/jobs`) and refuses to sign a payment to anyone else. If the gateway says that miner is unavailable it tries at most 2 more, so it can't be walked down the list.

A gateway that also mines then gets a given prompt about as often as its share of the network's recent work, like any other miner. Offers with no work on chain are ignored (listing one is free; work isn't). New miners build weight on unsealed jobs. On a network where one operator does most of the mining (the testnet today), that operator still sees most prompts; this is the honest limit.

### Sealed prompts

With `--seal` (wallet) / `prompt_sha256` (API), the gateway never sees the prompt ([proto/sealing.py](../proto/sealing.py)). The wallet encrypts it under a fresh key K and seals K to the chosen miner's encryption key (X25519 and ML-KEM-768 together, so a recorded prompt stays secret from a future quantum computer), which the miner publishes signed by its node key, so the wallet can tell if a gateway swapped it. The job commitment covers sha256(prompt). The committee is drawn before the job is dispatched; after answering, the miner seals K to each member whose encryption key is signed by its own validator key (and, if the miner has `CHAIN_URL`, who is on the chain's draw), so the judges can read and judge the prompt. Needs signed work to be active. The wallet picks the miner (above). To dispute a sealed job, the payer reveals the prompt to the audit panel.

### Sync safety

A node syncing from a peer (`/sync`, `/connect`) checks every block: hashes, signatures, committees, payments, rewards, disputes. On top of that ([chain/node.py](../chain/node.py)):

- **Checkpoints.** `CHECKPOINTS="height:hash,..."` pins known blocks; a chain that differs there is refused, on sync and when loading the log. Without one, someone could build a different history from genesis in which their own addresses did all the work and so sit on every committee. Set a checkpoint when signed work is switched on, and from time to time after. A new node trusts its checkpoints, as in most chains.
- **Reorg limit and finality.** A sync may replace at most `MAX_REORG_BLOCKS` (100) of the node's own blocks, so a block with 101 confirmations is final ([WALLET.md](WALLET.md) "Finality"). It is a compared consensus setting. Transactions and work in replaced blocks, and everything that was waiting, are queued again if still valid on the new chain.
- **No future blocks.** A block dated more than `MAX_BLOCK_FUTURE_S` (120 s) ahead is refused, so a chain can't be padded with blocks that haven't had time to exist.
- **Admin key.** With `CHAIN_ADMIN_KEY` set, `/connect`, and `/sync` from any URL that isn't a known peer, need it in `X-Admin-Key` ([FULL-NODE.md](FULL-NODE.md) "Peers").

### Block size and pruning

Every signed item carries a 1,984-byte key (Ed25519 + ML-DSA-65) and a 3,373-byte signature, as hex: about 10.7 kB each. A job with three validator votes has four of them (the miner's and three votes; five with a payout authorisation), so a block with one such job is about 45 kB of JSON. Two things keep that manageable ([chain/node.py](../chain/node.py), [tests/test_prune.py](../tests/test_prune.py)):

- **Compression.** A block log whose name ends in `.gz` (`CHAIN_DATA=/data/chain.jsonl.gz`, the default in the deploy files) is written gzip-compressed, one gzip member per block, so a block is still appended and synced to disk on its own and a half-written one is cut at startup as before. `/blocks` is compressed on the wire when the client accepts it. Measured: 44.2 kB becomes 25.7 kB. Nothing about blocks, hashes or signed messages changes.
- **Pruning** (`PRUNE_PROOFS=1`, off by default). A job's proof is hashed in two parts. The facts (job commitment, `job_kind`, model, tokens, seed height, trace commitment, who voted and how) stay in the block. The keys and signatures are committed through one hash, `sigs_hash`. A pruning node drops the keys and signatures of old jobs and keeps that hash, so the block's work root and hash are unchanged and every balance, reward split and committee pool recomputes exactly as before. The same block goes from 25.7 kB compressed to 0.9 kB.

Rules for pruned blocks:

- A node prunes only up to `DISPUTE_WINDOW_BLOCKS` behind the newest checkpoint its own chain holds. No dispute, reveal or pay hold in a later block can reach that far back, so nothing still to be judged loses its evidence. Without a checkpoint nothing is pruned.
- A node accepts a block with pruned signatures, from its own log or from a peer, only at or below one of its own checkpoints that the chain actually reaches. Block hashes link back from the checkpoint, so that history is the pinned one and cannot be a different one; its signatures, and disputes and reveals that cite pruned jobs, are taken as already checked. Above the checkpoint a pruned block is refused. A log that holds pruned blocks but no longer reaches its checkpoint is cut before the first of them.
- Everything the hashes cover is still checked on pruned blocks: work roots, payments, the burn floor, the reward split, block timing.
- Transactions are never pruned: a transfer's key is part of what its signature and txid cover.

Pruning is one way for that node. Someone who wants to verify every signature from genesis needs a node that kept them, so run at least one node with `PRUNE_PROOFS` unset (the home box). What a pruning node trusts is exactly what a checkpoint already means: the history up to it is the agreed one.

**Still one block producer.** Every node seals its own queued work. Fork choice prefers the chain with more work since the split, takes a longer chain that only adds to ours, and refuses a fork with the same work ([BLOCKS-WITHOUT-JOBS.md](BLOCKS-WITHOUT-JOBS.md) "Why fork choice had to change"). That stops a free run of blocks without jobs from replacing real ones. It doesn't decide who may seal which height, so two sealers would still each keep their own chain. That is fine while one sealer runs the network and other nodes only follow, and it must be solved before independent operators seal blocks.

### Block space

Built 2026-12-28, off until `BLOCK_SPACE_FROM_HEIGHT` is set ([chain/space.py](../chain/space.py), `tests/test_block_space.py`). Without it the least fee is `MIN_TX_FEE_ATOMS` (0.00001 HRH) whatever the size, and filling every block costs about 16 HRH a day.

**The fee goes by size:** `FEE_ATOMS_PER_KB` (0.001 HRH) for each 1,000 bytes of canonical JSON, so about 0.011 HRH for a transfer. It applies to transfers, swap locks, deposits, and swap claims, releases and refunds. `/work/pending` states `transfer_fee_atoms`, a fee that is enough for the largest of them (0.012 HRH). Two exceptions:

- A transfer that pays for a job owes only the old minimum. It burns for its job, and a fee by size would make small jobs dearer.
- A swap locked before the rule started can be settled at the old minimum. A new lock must hold more than `transfer_fee_atoms`, or nothing would be left after settling it.

**A block has room for three things, each counted on its own,** so filling one can't squeeze out another:

| | Room in a block | About |
|---|---|---|
| Transfers, swap locks, deposits | 1 MB | 90 transfers a minute |
| Swap claims, releases, refunds | 1 MB | |
| Jobs, with the transfers that pay for them | 4 MB | 70 jobs a minute |

- What pays most for its size goes first; the rest waits. One address's own transactions keep their order. Claims go before releases and refunds, because a claim has a deadline.
- A job that doesn't fit waits with its payment, and so does whatever its payer sent after it. After `COMMITTEE_SEED_MAX_AGE` blocks a waiting job is too old and is dropped: its payer isn't charged and its miner isn't paid.
- The rooms and the fees decide which blocks are valid. The order doesn't.
- Reveals, disputes and the chain's own jobs aren't counted; their own rules limit them.

| Filling it all day | Before | With the rule |
|---|---|---|
| Transfers | 17 GB for 16 HRH | 1.4 GB for 1,440 HRH |
| Swap settlements | in the same 17 GB | 1.4 GB for 1,440 HRH, and each needs a lock |
| Jobs | up to about 80 GB, at the price of the jobs | 5.8 GB, at the price of the jobs |

**What stays weak:** with a price that follows the supply, small jobs are cheap while few coins exist. By calculation, filling the job room with small jobs paid to oneself would cost roughly 94 HRH a day at 6,600 HRH in existence. Each one still needs the validators' votes.

## Settlement flow

```
User → Gateway (POST /v1/jobs): price + transfer to sign
User wallet signs → Gateway (POST /v1/jobs/{job_id}/run)
     → hold the payment on the chain (/work/hold)
     → Miner (inference)
     → Validators (vote)
     → if quorum: /work/submit (job + payment) → block, reward to miner; return completion
     → else: release the hold (nothing spent), HTTP 422
```

On-chain (Phase 2+): gateway or miner submits commitment; node verifies quorum artifacts; coinbase matures under normal maturity rules.

## Attack notes

| Attack | Mitigation |
|--------|------------|
| Garbage text | Judge rejects low diversity / short output |
| Hash tamper | Validators recompute `output_hash` |
| Replay job | `job_id` uniqueness in ledger/UTXO set |
| Colluding minority validators | 2/3 quorum; stake weights later (WBFT) |
| Single validator | Forbidden in production; min 3 |

## Activation

- `POUW_ACTIVATION_HEIGHT` (regtest: 0, testnet: 0, mainnet: configured at launch).
- Before activation, chain may mine placeholder work for bring-up only on private nets.