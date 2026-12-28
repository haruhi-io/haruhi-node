# Spot checks: how we verify AI answers

Status: **Tier 1 built 2026-11-28, off until `SPOT_CHECK_FROM_HEIGHT` is set.** The first section says what exists and what was measured; the design note from 2026-11-17 follows, kept for its reasoning. Tier 2 (exact replay on pinned configs) is not built.

## What is built

Code: [proto/trace.py](../proto/trace.py) (the rule and the checks), [miner/batch_engine.py](../miner/batch_engine.py) (traced sampling, replay), [miner/worker.py](../miner/worker.py) (`reveal`, `post_due_reveals`, `spot_check`), [chain/committee.py](../chain/committee.py) and [chain/node.py](../chain/node.py) (selection, reveal transactions, slashing).

1. **Seed in the job.** The gateway draws `sample_seed`; it is part of the job commitment, so the miner can't choose it.
2. **A public sampling rule, per position.** Candidates are the top 40 logits minus those below `max + ln(0.05)`; the token is `argmax(logit / temperature + G)` with `G` Gumbel noise from `sha256(seed | position | token)` (the Gumbel-max trick, so the distribution is the usual softmax). Temperature 0 is plain argmax. Given the logits at a position, anyone can recompute the token exactly.
3. **Commit.** The miner records the top-40 ids and logits and the emitted token at every position, builds a Merkle tree over them, and puts `trace_root` and `trace_len` in its signed receipt. From `SPOT_CHECK_FROM_HEIGHT` the chain refuses work without one.
4. **The chain selects.** The hash of the block after the job's picks `SPOT_CHECK_PERCENT` (5%) of jobs and `SPOT_CHECK_POSITIONS` (8) positions in each (all of them, for an answer shorter than that). Nobody sends a challenge, so there is nobody to accuse of targeting or of not passing one on.
5. **Reveal on chain, or be slashed.** The miner of a selected job posts those positions (all 40 candidate ids and logits for each, its token list, the Merkle proofs) as a reveal transaction signed with its node key, within `SPOT_REVEAL_BLOCKS` (30). Miners watch for this themselves (`post_due_reveals`, every 20 s, against every chain URL they know) and keep posting until the reveal is in a block. Traces are saved under the miner's data directory, so a restart doesn't lose them. The chain checks, with no model, that the reveal opens the committed trace and that each emitted token is the one the revealed logits and the seed dictate. No valid reveal by the deadline: the block after the deadline must slash the miner's payout address (`SLASH_PERCENT` of its deposit, burned) and take back what the job paid it (below). Every node computes that itself.
6. **Recompute.** Validators that hold the same model replay the job once, up to the last checked position, and compare their logits with the revealed ones at each. Two thirds of a panel signing "mismatch" (any one position off) slashes the miner the same way, half to whoever brought the check, and takes back the job's pay. Validators without the model abstain. A gateway does this automatically for selected jobs it routed (it holds the prompt); a payer can ask for it with `python -m wallet dispute`.

The checker also confirms the answer text is what the committed tokens spell (after the same stop-string and thinking/harmony clean-up the miner applies), so a miner can't run the real model and return different text.

**Pay is held.** What a job earns its miner, the user's payment and the miner's share of that block's reward, is not spendable for `PAY_HOLD_BLOCKS` (60, about an hour). A miner convicted over that job in the meantime, by silence or by a panel, never gets it: the payment goes back to whoever paid, and the reward share is burned. So a miner with no deposit still loses something, and a cheated user is refunded. A logit dispute has to settle inside that window. (`/wallet/balance` shows `held_atoms`.)

**Who is on the panel.** Validators that mined the same model recently are the ones that hold the file, and the chain can see them: every job records its model. When at least `SPOT_MODEL_PANEL_MIN` (3) of them are eligible, besides the accused miner, they are the panel for step 6, and each counts for its recent work on that model. A conviction needs "mismatch" from at least 3 of them who together did two thirds of *all* recent work on the model, the accused's own work included. Otherwise the panel is drawn from everyone, two thirds of its seats must say "mismatch", and members without the model abstain.

Counting by work is what stops a cheap capture: a model id on a job is only what the miner claims, so three addresses that each mined one job on a rare model would otherwise be the whole panel. With weights, framing a miner takes twice that miner's own work on the model.

**Who is punished.** Penalties fall on a job's payout address, so that address must have agreed to the miner: every receipt carries the payout key's signature over the miner's node key, and the chain refuses work without it. Otherwise anyone could mine in a victim's name, stay silent, and have the victim slashed. A miner that created its own wallet signs this by itself. With an external `MINER_ADDRESS`, run `python -m wallet authorize-miner --node-key <the miner's node key>` where that key lives and give the miner the printed `MINER_AUTH`.

**What a miner refuses.** A traced job whose parameters couldn't go into a reveal later (temperature outside 0 to 100, over 8192 tokens to generate, an over-long id), and any traced job when it runs with `N_PARALLEL=1` (that path records no trace). The gateway bounds temperature (0 to 2) and `max_tokens` (1 to 4096) before a miner ever sees them.

**Selection can't be steered by submitters.** From `SPOT_CHECK_FROM_HEIGHT` every block carries a random salt chosen by the sealer when it seals, inside the block hash. Without it, a miner could try transactions in the next block until its own job isn't picked. (The sealer itself still could; one sealer today.)

**Who may check.** A validator only votes on logits when its own file's sha256 is the one the catalog pins for that model. For an uncatalogued model (`sha256:<hash>` id, see [capacity-market.md](capacity-market.md)) the id is the pin: only machines running that exact file check it, so a rare file mostly gets the reveal and sampling checks alone. A different build of the "same" model would report honest miners as mismatches, so it abstains. A spot dispute doesn't need the job to have been selected: a miner signs any position it is asked for, and a checker only ever votes on a reveal that carries the miner's signature.

**Billing.** The chain refuses a job that bills more tokens than its trace holds, and a checker confirms the billed count is what the committed tokens give.

## What was measured

`python scripts/logit_drift.py` on this project's development PC (16 threads, llama-cpp-python 0.3.36, TinyLlama 1.1B Q4_K_M, 157 positions over 6 prompts):

| Miner generated | Checker replays | Mean \|diff\| per position (worst) | Largest \|diff\| (worst) |
|---|---|---|---|
| alone | alone, 1 / 8 / 16 threads | 0.0000 | 0.0000 |
| alone | with 3 other jobs in its batch | 0.16 | 0.72 |
| with 3 other jobs in its batch | alone | 0.16 | 0.56 |
| with 3 other jobs in its batch | with 3 other jobs | 0.19 | 0.53 |
| **a different build of the same model (Q2_K instead of Q4_K_M)** | | **0.49 at best**, median 1.03 | **1.58 at best**, median 3.1 |

What this says:

- **Thread count does not move the logits at all.** Replaying the miner's steps one token at a time is bit-identical on the same machine.
- **Other jobs sharing the batch do** (continuous batching, how miners run): up to about 0.2 on average and 0.7 at worst per position. So the tolerance has to cover batch neighbours, not hardware.
- **The checker must replay token by token.** Decoding the whole prefix as one batch is cheaper but is itself off by 0.16 / 0.61 from step-by-step generation.
- **A heavier quantization of the same model, the hardest cheat to tell apart, is clearly outside.** With the defaults `LOGIT_MEAN_TOLERANCE = 0.4` and `LOGIT_TOLERANCE = 1.5`, all 157 Q2 positions were caught and no honest position was flagged. A genuinely smaller model is much further away.

### Across CPUs and on Qwen3-8B (2026-12-23)

`logit_drift.py --save` on the testnet box (AMD Threadripper PRO 3945WX, Zen 2, AVX2) and `--against` on a second machine (Intel i5-4460, Haswell, AVX2), both in the public miner image (`ghcr.io/haruhi-io/haruhi-miner:testnet`, llama-cpp-python 0.3.36), same pinned GGUFs. Worst position, mean |diff| / largest |diff|:

| Model | Same machine, alone | Box vs the Intel machine, alone | Batched (3 other jobs), worst case |
|---|---|---|---|
| TinyLlama 1.1B Q4_K_M (134 positions) | 0 / 0 at 1, 4, 12 threads | **0 / 0, bit-identical** | 0.24 / 0.70, the same on both machines |
| Qwen3-8B Q4_K_M (144 positions) | 0 / 0 at 4 and 12 threads | **0 / 0, bit-identical** | **0.55 / 2.12**, the same on both machines |
| nomic-embed-text-v1.5 Q8_0 (15 inputs) | cosine 1.0 in one batch | **identical vectors** | cosine 0.99972 one at a time against one batch (limit `EMBED_MIN_COSINE` 0.99) |

What this says:

- **The CPU adds nothing between these two.** Two vendors and generations give bit-identical logits and vectors: the image's build takes the same AVX2 code path on both. Not covered: CPUs with AVX-512 or AVX-VNNI (llama.cpp may pick other kernels there), ARM, and GPU offload (below).
- **Batching is what moves the logits, and on Qwen3-8B it breaks the tolerances.** An honest 8B miner with other jobs in its batch (`N_PARALLEL` > 1) differs from a checker by up to 0.55 mean and 2.12 largest, against 0.4 and 1.5. With checks on as they stand, honest batching 8B miners would be voted mismatches. TinyLlama's 0.24 / 0.70, which the tolerances were set from, does not carry over to bigger models.
- **Embeddings are safe as they stand:** batching moves the cosine by 0.0003, far inside 0.99.

So `SPOT_CHECK_FROM_HEIGHT` stays unset. Before it is set, one of:

1. **Per-model tolerances**, each set above that model's batched drift and checked against a different build of the same model (measured below for Qwen3-8B).
2. **Traced jobs run alone**: a miner generates a job that may be checked without neighbours in its batch (0 / 0 above), at a throughput cost while it does.

### A cheaper build of Qwen3-8B against per-model tolerances (2026-12-23)

The likeliest cheat on a paid model is a smaller build of it: the same answers' style, less RAM, faster. On the testnet box, unsloth's `Qwen3-8B-Q3_K_M.gguf` (4.1 GB, the Q3 build closest to the pinned Q4_K_M, sha256 `4924cf38…`) generated the answers and a checker holding the pinned Q4_K_M replayed them, alone and batched; the honest cases ran in the same pass (12 threads, 144 positions each, 6 prompts, every second position).

| Case | Mean \|diff\| per position: p5 / median / worst | Largest \|diff\|: p5 / median / worst |
|---|---|---|
| Honest Q4, the miner or the checker batched (432 positions) | 0.08 / 0.15 / **0.63** | 0.23 / 0.44 / **2.12** |
| Q3_K_M miner, Q4 checker, alone | **0.52** / 1.12 / 4.37 | 1.56 / 3.41 / 11.7 |
| Q3_K_M miner, Q4 checker, batched | **0.52** / 1.12 / 5.15 | 1.64 / 3.43 / 10.5 |

Share of positions over the limits (a position fails if either is over):

| Mean / largest limit | Honest positions failed | Q3_K_M positions caught | A checked all-Q3 job caught (8 positions) |
|---|---|---|---|
| 0.4 / 1.5 (today, global) | **9 of 432** | 99-100% | 100% |
| 0.8 / 2.65 | 0 | 79-81% | 100% |
| **1.0 / 3.0** | **0** | **67-69%** | **> 99.99%** |
| 1.26 / 4.24 | 0 | 40-43% | 98-99% |

What this says:

- **For Qwen3-8B, 1.0 / 3.0 fits:** no honest position failed, with 1.6x room over the worst honest mean (0.63) and 1.4x over the worst largest difference (2.12), and two thirds of a Q3 build's positions still fail. The mean is the better separator: honest and Q3 overlap on the largest difference (honest worst 2.12 against Q3 p5 1.56), barely on the mean (0.63 against 0.52 at p5).
- **A miner faking part of an answer** is caught with `0.05 x (1 - (1 - 0.68 f)^8)` per job at these limits: 2.1% per job at `f` = 10%, 5% at most of an answer, close to the figures under Limits.
- **Limits are per model, not global.** TinyLlama's 0.4 / 1.5 fits TinyLlama; one global pair either fails honest 8B miners or lets a cheaper TinyLlama through. So the tolerance belongs in the model's registry entry, with the global value as the fallback. **Built (reset-only, not live yet):** `logit_tolerance` and `logit_mean_tolerance` in a model's entry in `config/model_registry.json` (`proto.trace.model_tolerances`), used by the checking miner; `pouw-cpu-8b` is 3.0 / 1.0, `tinyllama-1.1b-q4` 1.5 / 0.4, and every other model falls back to `LOGIT_TOLERANCE` / `LOGIT_MEAN_TOLERANCE`. The largest-difference limit also bounds the "missing from the candidates" check, so a wider one loosens that too. A model gets its own limits once its batched drift and a cheaper build of it are measured.
- Caveats: one honest machine, 432 honest positions, one cheaper build. A Q4 build from another quantizer (same size, different weights) is closer still and was not measured.

### TinyLlama on a GPU (2026-12-28)

The testnet box's NVIDIA Quadro K2200 (4 GB, Maxwell, driver 580, llama-cpp-python 0.3.36 built with CUDA 12.8), every layer on the card, against the public miner image on the same box's CPU. 6 prompts, every second position, limits 0.4 / 1.5. Worst position, mean |diff| / largest |diff|:

| Miner | Checker | Both alone | Miner or checker with 3 other jobs, worst case | Positions over |
|---|---|---|---|---|
| **GPU** | **CPU** | 0.24 / 0.65 | **0.33 / 0.92** | 0 of 548 |
| CPU | GPU | 0.24 / 0.65 | 0.35 / 0.92 | 0 of 530 |
| GPU | the same GPU | 0 / 0 | 0.10 / 0.39 | 0 of 548 |

What this says:

- **An honest GPU miner passes** on TinyLlama, whole model on the card.
- **The mean has little room:** 0.35 against 0.4. Another card could go over it. The cheaper Q2 build starts at 0.49, so the limit can go up a little, not far; to settle with a second card.
- **A GPU alone is as repeatable as a CPU alone** (0 / 0 on the same card).
- The script used to start measuring before the other jobs were in the batch, so its busy figures could come out too low. Fixed for the first row. The other two rows ran before the fix; for the CPU miner alone against the busy GPU, a repeat with the other jobs confirmed in the batch gave 0.24 / 0.65. The CPU tables above also predate the fix.

Repeat it: `N_GPU_LAYERS=99 python scripts/logit_drift.py --model M.gguf --save gpu.json --save-only` with a CUDA build, then `--against gpu.json` on a CPU.

### Qwen3-8B partly on a GPU (2026-12-28)

The same card with 20 of the model's 36 layers on it and the rest on the CPU (4 GB doesn't hold the whole model), limits 1.0 / 3.0. The whole comparison ran twice, the second time with the fixed script and new answers. Worst position, mean |diff| / largest |diff|:

| Miner | Checker | Both alone | Other jobs in the batch, first run | Second run | Positions over, both runs |
|---|---|---|---|---|---|
| **GPU + CPU** | **CPU** | 0.46 / 1.18 | **0.80 / 2.40** | 0.47 / 1.56 | 0 of 1,152 |
| CPU | GPU + CPU | 0.46 / 1.20 | 0.41 / 1.84 | 0.60 / 1.61 | 0 of 1,152 |

What this says:

- **An honest miner with part of the 8B on a GPU passes** at 1.0 / 3.0.
- **The worst position varies a lot between runs** (0.80 against 0.47), so one run doesn't show the limit. The worst seen leaves a quarter of room.
- Raising the limits is possible but lets more of a cheaper build's positions through (table above), so it waits for a modern card's figures.
- Not measured: the whole 8B on a card, and a cheaper build running on a GPU.

**Not measured yet, do before turning it on:**

- **CPUs with AVX-512 or AVX-VNNI, and ARM**, with `logit_drift.py --against` a saved trace.
- **gpt-oss-120b** (one copy on the network; no second machine holds it) and the paid models' other quantizations.
- **GPU offload on a modern card,** with the whole 8B on it. Measured so far on one old NVIDIA card only (above). [MINER.md](MINER.md) welcomes GPU miners and says honest GPU output is paid the same. Once checks are on, a GPU miner's logits are compared with tolerances measured on CPUs, so if GPU drift is larger, an honest GPU miner would be voted a mismatch and slashed. Measure `logit_drift.py --against` with a CUDA build (full and partial offload) before `SPOT_CHECK_FROM_HEIGHT`. If GPU drift doesn't fit, widen the tolerances (if a Q2 build is still caught) or make them per backend. Don't turn checks on in a way that locks GPU miners out.

## Deposits: 5% of jobs checked is not enough

Added 2026-12-28. Model: `scripts/sim_deposit.py`. **The rule below is built, off until `SPOT_RISK_FROM_HEIGHT` is set.**

A caught miner loses that block's pay and half its deposit. The other 95% of its cheated jobs are paid, and one deposit stands behind all the jobs it sends before the first is judged. Worst case for us: an honest miner's costs eat all its pay, so a cheat keeps everything it saves, and new addresses are free. The best a cheat can do, in job pays per job (above 0, cheating pays):

| Deposit, in job pays | Smaller build (saves 20%, assumed): 5% checked | Much smaller model (saves 90%, assumed): 5% checked | The same two, checked by exposure |
|---|---|---|---|
| 0 | +0.15 | +0.85 | -0.80 / -0.10 |
| 6 (about 100 HRH at the testnet's 16 a job) | +0.14 | +0.84 | -0.76 / -0.06 |
| 100 | -0.05 | +0.65 | -0.76 / -0.06 |
| 500 | -0.85 | -0.15 | -1.25 / -0.55 |

So a fixed deposit works only when it is hundreds of job pays, which locks out anyone new, and switching spot checks on as they stand would not stop a cheat.

**Checked by exposure:** the chance that a job is checked is `held / (held + half the deposit)`, never under 5%, where `held` is the pay of that address not yet released, this job included. The chain already tracks both. Without a deposit every job is checked, so nobody is locked out; a deposit buys fewer checks. Share of an honest miner's jobs recomputed:

| Deposit, in job pays | 1 job's pay held | 5 | 20 | 60 |
|---|---|---|---|---|
| 0 | 100% | 100% | 100% | 100% |
| 34 | 6% | 23% | 54% | 78% |
| 100 | 5% | 9% | 29% | 55% |
| 500 | 5% | 5% | 7% | 19% |

What it costs: a check is about as much computing as the job itself, done by validators who hold the model, and each reveal takes chain space (a few kilobytes per position, eight positions). A shorter `PAY_HOLD_BLOCKS` (60; the least is `SPOT_REVEAL_BLOCKS` + 3 = 33) lowers both. 

**How it is built** (`risk_bps`, `check_rates` in [chain/committee.py](../chain/committee.py)): from `SPOT_RISK_FROM_HEIGHT`, which can't be before `SPOT_CHECK_FROM_HEIGHT`, whoever seals a block writes each paid miner's rate into it (`check_bps` in the coinbase, in hundredths of a percent), from the held pay and deposit after the block's own transactions. Every node works the rates out again when it applies the block and refuses one that differs. A deposit being withdrawn still counts, because a slash still takes it. `SPOT_CHECK_PERCENT` is the floor.

Still open:

- **The recompute doesn't start by itself.** The reveal does; the comparison with the model is started by the gateway that routed the job, or by its payer, since they hold the prompt. Since 2026-12-28 the job's judges can start it too: "Starting a check without the gateway" below.
- **Embedding jobs have no trace,** so they are never selected.

## Listed models

Added 2026-12-28, off until `MODEL_LIST` is set. A job's model id and weight are only what the gateway and miner say, and a model nobody else holds can't be recomputed. `MODEL_LIST` names the models the chain records work for:

```
MODEL_LIST=0|pouw-cpu-8b=3,tinyllama-1.1b-q4=1,nomic-embed-text-v1.5=1/embed
```

- `HEIGHT|id=weight,...`, with `/embed` for embedding models. A later list goes after a `;` with its own height and replaces the one before it. It applies by the height a job was started at, so a job already running isn't lost.
- The chain refuses work on a model that isn't listed, and more work units than the listed weight gives. Without a list it believes any weight up to `MAX_WORK_WEIGHT`.
- The gateway reads the list from the chain (`models` in `/work/pending`), offers only those models, and refuses the rest before anything is paid.
- **It doesn't catch a miner that names a listed model and runs a smaller one.** That is what the checks are for. The list makes sure someone can do the check.
- Listing a model that only one operator holds leaves it uncheckable on its logits, as under Limits.
- The price is openness: a new model needs a new list on every node.

## Starting a check without the gateway

Added 2026-12-28. **Built the same day, not deployed** (`validator/watch.py`, `judge_check` in `gateway/orchestrator.py`, `POST /v1/validator/check`, `tests/test_judge_checks.py`). It changes no consensus rule, so it needs no reset. It does nothing until the chain selects jobs (`SPOT_CHECK_FROM_HEIGHT`).

**The gap.** A gateway working with a miner simply never starts the check, and if they also made the job, they are its payer. The miner reveals on chain, nobody compares the reveal with the model, and the pay is released.

**Who can start it instead: the job's own judges.** The chain draws them, not the gateway, and they already get the prompt and the answer in order to vote. A job is only recorded once two thirds of them signed "accept", so unless that whole quorum is dishonest, at least one honest judge holds everything a check needs.

1. **Keep.** After voting on a traced job, a judge keeps the prompt and the answer in memory only, and drops them when the chain doesn't select the job, or when its pay is released.
2. **Watch.** It asks a chain node (`/work/job/{id}`) whether the job was selected, and waits for the miner's reveal. No reveal: nothing to do, the chain slashes the miner.
3. **Rebuild the receipt from the chain entry,** never use the one it was shown (see below).
4. **Check it alone first,** if it holds the model: one replay. A match ends it, and nobody else sees the prompt.
5. **On a mismatch, call the panel** through any gateway: a signed request that runs the existing `spot_check` with the chain's reveal. **The prompt always goes sealed to the panel members' published keys,** so a second gateway never reads it (it does see the answer). The gateway answers at once and the judge asks again for the outcome, because a replay can outlast a web proxy's time limit. The judge files the evidence itself as well. The gateway doesn't pick the panel and can't forge its votes; one that refuses is skipped for the next.
6. **If fewer than two judges of the job hold the model** (the chain shows who mined it recently), the judges take it to the panel unscreened, one after another in the order they were drawn, a few blocks apart. The panel's signed "match" votes tell the next one to stop.

**Why the receipt must come from the chain.** A judge's vote covers the job and the answer, not the trace commitment. A miner can sign two receipts for one answer, show the judges one and record the other. Tried on the in-memory test chain: with the receipt they were shown, all 7 checkers abstained; with the receipt rebuilt from the chain entry, all 7 said "mismatch" and the chain accepted the dispute. The entry holds every field the receipt signs.

**Limits on abuse.** A gateway runs a judge's request only if that address voted on the job on chain, the chain selected the job, and the reveal is there, and it runs four checks at a time. A check the panel decided isn't run again; an undecided one can be brought once by each judge. A judge keeps at most 2,000 jobs or 64 MB of text, for 6 hours. A false alarm costs the panel a replay and can't convict anyone.

**Sealed prompts.** The judges can decrypt them, so steps 1 to 4 work unchanged. Step 5 lets more validators read that prompt, and the wallet's `--seal` help says so. Step 6 doesn't apply to sealed jobs: an unscreened prompt isn't passed around, so a sealed job none of whose judges holds the model stays unchecked unless its payer brings it.

**Timing.** The miner has 30 blocks to reveal and a check must settle within 60 of the job, so at least about 28 blocks are left for steps 4 to 6.

What it doesn't solve:

- **It still needs one honest gateway** to reach the panel, because validators only connect out to gateways. Today there is only one gateway. Letting chain nodes pass on sealed messages between validators would remove that; it belongs with "the network survives without the gateway".
- **Checking isn't paid.** A judge that finds a cheat gets half of what is slashed, which is nothing if the miner has no deposit. An honest check earns nothing, so this relies on the default software doing it.
- **Cost:** every judge that holds the model replays each selected job once: up to 3 replays in a small pool, up to 7 in a large one. With the check rate following the pay at risk, that applies to every job of a miner without a deposit.
- **A judge that brings a check sits out the panel,** so a model panel needs three other miners of that model.
- **It can't convict anyone on today's testnet.** On 2026-12-28 the pool held one validator with a deposit, the frontier's own miner, plus the three bootstrap validators, which hold no model. A planted cheat needs at least three other validators that mine the same model and together do two thirds of its work.

- **Only validators that connect out do this** (`python -m validator.pull`, and miners that judge). A push validator (`VALIDATOR_URLS`) doesn't.
- **Tried with the mock model only.** A run with real models on the testnet comes with the planted cheat.

## Limits

- **A miner without a deposit loses only the job's pay.** `MINER_BOND_ATOMS` (0 by default) can require a deposit to mine at all; that shuts out a new miner with no coins, so it is a choice for later. Miners that also validate already hold a deposit under the same address.
- **A convicted miner loses its whole reward share for that block,** not only the convicted job's part of it. Its payments for other jobs in the block are untouched.
- **A model only one operator runs can't be checked on its logits by anyone else** (the 120B on the testnet today: nobody else has the file). Selection, the on-chain reveal, the sampling-rule check and the held pay still apply to it. The fix is a second operator running the model, not code.
- **A miner doing more than a third of a model's work can't be convicted on its logits** by the others, because they can't reach two thirds of the work without it. That is the price of the rule that protects it from being framed. Selection, the on-chain reveal, the sampling-rule check and the held pay still apply.
- **Refunds go to whoever signed the payment,** which is always the user: every job is paid from the asker's own wallet.
- **Job ids** must be 1 to 128 letters, digits, `.`, `_` or `-`, starting with a letter or digit, or the miner refuses the job and the chain refuses the work: a miner looks its jobs up on the chain by id.
- **Sealed prompts:** the gateway can't bring step 6, because it can't read the prompt. The payer can, and so can a judge of the job that holds the model ("Starting a check without the gateway"). The chain demands the reveal either way.
- **Eight positions per selected job.** A miner that fakes a fraction `f` of its tokens is caught with probability `0.05 x (1 - (1 - f)^8)` per job: 2.8% per job at `f` = 10%, 5% once it fakes most of an answer. Over 100 jobs that is 94% and 99%. Raising `SPOT_CHECK_PERCENT` or `SPOT_CHECK_POSITIONS` costs chain space (a reveal is a few kilobytes per position) and checkers' time.
- **The end-of-text decision isn't in the trace.** A miner can stop early (and be paid less); it can't change what was emitted.
- **The one-at-a-time path (`N_PARALLEL=1`) records no trace,** so such a miner refuses traced jobs.
- **An empty answer has no trace** (the model stopped at once), so it can't be recorded once traces are required. Validators reject empty answers anyway.
- **A miner cut off from every chain node for the whole reveal window is slashed** like a silent one. It tries each gateway's `/chain` and any `CHAIN_URL` it was given.

## When do the two checking limits lift? (2026-12-13)

Two of the limits above decide whether logit checks can convict anyone: a model only one operator runs, and a miner doing more than a third of a model's work. **More operators joining lifts the first. The second lifts only once the work on a model is spread out, and the frontier box is the miner it protects at launch.**

How the panel is chosen today (`spot_panel` in [chain/committee.py](../chain/committee.py)):

- **Model panel:** when at least `SPOT_MODEL_PANEL_MIN` (3) addresses in the validator pool, other than the accused and whoever brought the check, have recent work on the same `model_id`, they are the panel, each counting for its work on that model. A conviction needs "mismatch" from at least 3 of them, together holding two thirds of **all** recent work on that model, the accused's included.
- **General panel** otherwise: drawn from the whole pool. Two thirds of the seats must say "mismatch", and members without the model abstain. So a conviction needs most of a randomly drawn panel to hold the model, which rarely happens while few operators run it.

So, per model:

| Condition | What it takes | Lifted by more operators? |
|---|---|---|
| **Somebody else can recompute** | At least 3 other pool addresses (recent work, plus a deposit once `VALIDATOR_BOND_FROM_HEIGHT` is set) with recent work on that model | **Yes,** once 3 outside operators mine that model and join the pool |
| **The accused can be outvoted** | The accused does no more than a third of that model's recent work (the 30-day window), so the others can reach two thirds | **Only if the work spreads.** Three small outside miners next to a frontier doing 90% of the 8B's work can check each other, not the frontier |

At launch the frontier will do most of the 8B's work and all of the 120B's, so **logit checks can't convict the frontier** on either model. Selection, the on-chain reveal, the sampling-rule check and the held pay still apply to it, as to any miner.

### Provisions

1. **Report each model's checkability on the chain API.** A read-only endpoint (or fields on `/work/pool`) per `model_id`: the number of eligible holders besides the top miner, the largest single share of recent work, and two flags, *checkable* (3 or more other holders) and *top miner convictable* (largest share at most one third). Nothing new in consensus; it's the same arithmetic `spot_panel` already does. Show it on the explorer.
2. **Publish the frontier's checkability, whatever it says.** Before mainnet, and on haruhi.io while it's true: "logit checks can't yet convict the frontier on the 8B or the 120B; here is the live figure". This belongs next to the "founder box does most of the judging" statement.
3. **Let anyone check the frontier's work, even without a conviction.** Reveals are already public on chain, but the prompt isn't (only its hash), and recomputing needs the prompt. The job generator's prompts are ours, so nothing stops us publishing them: for each job-generator job that the chain selects for a spot check, publish its prompt once the reveal is on chain. Anyone holding the model file can then replay the revealed positions with a small script (to write: `scripts/replay_reveal.py`, reusing the validator's recompute path) and say so in public if the frontier's logits don't match. It's a reputational check, not a slash, but it covers exactly the miner that conviction can't reach.
4. **Spread the work on purpose.** A gateway-side routing rule, not consensus: on a model where one address holds more than a third of recent work, prefer other live miners for that model's jobs. The frontier's gateway applies it to the frontier first. That moves the 8B toward "convictable" as soon as outside 8B miners exist.
5. **Recruit for the models that have nobody else.** The 120B needs 72 GB of RAM (`min_ram_gb` in the registry), so few people can run it. Until 3 outside operators run it, the 120B stays labelled "checkable: no" in the model list, and spot checks on it mean reveal-or-be-slashed only.
6. **Don't lower the one-third rule to make the numbers look better.** It is what stops a group with modest work from framing an honest miner. The fix is more operators and spread work, not a weaker threshold.

## The design note (2026-11-17)

## Problem

A miner can return fluent text from a smaller or different model, or from a cached answer. A validator panel reading the text cannot tell. Two things must hold:

1. **Model honesty:** the answer came from the model the job asked for.
2. **Output honesty:** the answer is what that model produces for that prompt, not junk that happens to read well.

Recomputing the whole answer on every job costs as much as the job itself, so we spot-check a sample instead.

## What blocks exact recomputation today

Three things in the current code stop a validator from reproducing an answer:

- **No seed in the job.** `proto/schemas.py` has `temperature` (default 0.7) but no seed. `miner/batch_engine.py` picks `random.getrandbits(32)` when no seed is given, so two runs of the same job differ. The seed is not in the job commitment (`pouw.md`), so the miner could pick any seed after the fact.
- **Temperature 0 is a separate code path.** `batch_engine.py` takes a greedy path when `temperature <= 0`. A job at 0.7 gets sampling. Any audit has to choose one path and pin it.
- **Batching.** The engine batches requests. Batch size and order can change floating-point reductions, so one prompt can give different tokens depending on its neighbours. A verifier running the prompt alone may not match.

Stronger verification (ZK proofs) is out of reach on CPUs for an 8B model in this timeframe. Gensyn's Verde approach (refereed bisection) needs bitwise-identical kernels across machines, which we cannot guarantee on mixed CPUs. So we use the two cheaper tiers below.

## Design

### Job change: commit to a seed

- Add `seed` (int, default drawn by the **gateway**, not the miner) to the job ticket.
- Put it in the job commitment: `SHA256(canonical_json({job_id, model_id, prompt, temperature, max_tokens, seed}))`.
- The miner must use that seed. The batch engine should take it from the job, never draw its own.

Effect: the miner cannot pick a seed after seeing the output.

### Job change: per-position randomness

- The randomness for output token `i` is `hash(seed, i)`, not the next draw from a running generator.
- Today's sampler (`llama_sampler_init_dist(req.seed)` in `miner/batch_engine.py`) carries state from token to token, so checking token `i` would mean replaying every token before it. This needs a custom sampling step in the engine.

Effect: given the logits at one position and the committed seed, anyone can confirm the token the miner emitted is the token those logits dictate. Without this, a miner could run the real model but choose its own tokens.

### Tier 1: commit, challenge, compare (sampled jobs, cheap)

Used for any job, including sampled ones at temperature 0.7. The structure follows Ambient's proof of logits (commit to per-token logits, check one random position), with one change: we compare revealed numbers within a tolerance instead of comparing hashes. Hash equality needs bit-identical floats, which mixed CPUs do not give. Rounding before hashing still fails at rounding boundaries.

**1. Commit.** While generating, the miner records one leaf per output token: `{position, top-k token ids, top-k logits, emitted token}` (k ≈ 20). It builds a Merkle tree over the leaves. The root, `logit_root`, goes into the miner result and into the work root, so it is fixed when the work is submitted.

**2. Challenge.** The checked job and the checked position are drawn from a block hash **later** than the block that holds the work:

`position = hash(block_hash(h + CHALLENGE_DELAY), job_id) mod tokens_generated`

Neither the miner nor the gateway knows the position when the root is committed. Every full node can recompute the draw.

**3. Reveal.** The miner returns the leaf at that position with its Merkle proof. No answer by the deadline counts as a mismatch. Miners therefore keep the leaves for each job until its challenge window closes.

**4. Recompute.** A validator feeds the prompt plus the output up to that position into the same model, runs one step, and gets its own logits.

**5. Compare.** Three checks:

- The Merkle proof opens to the committed `logit_root`.
- The revealed logits match the validator's within a tolerance. Following DiFR ([arXiv 2511.20621](https://arxiv.org/html/2511.20621)), compare post-Gumbel logit differences, which are unchanged by temperature rescaling. The tolerance is set from testnet data, not guessed.
- The emitted token is the one the revealed logits and `hash(seed, position)` dictate.

Output: `match`, `mismatch`, or `inconclusive` (the top tokens are too close to call at that position). Inconclusive draws another position; it does not slash.

**What this buys.** A miner that fakes a fraction `f` of its tokens is caught with probability `f` per check. To be safe on every check it has to run the real model for every token.

**What it does not buy.** The validator cannot reuse the miner's cached state, so it processes the whole prefix before the checked position. On a CPU that is a real fraction of the job's cost, not "one token". This is why Tier 1 runs on a sample of jobs.

### Tier 2: exact replay on pinned configs (sampled, rarer, decisive)

- Only for jobs whose `temperature == 0` and whose build and batch size are on an approved list (one llama.cpp build, one quantization, batch size 1). The gateway sets those fields; the miner cannot.
- A validator replays the job on that exact configuration and compares tokens. Exact match or mismatch; no tolerance.
- A mismatch is a finding only after the replay is confirmed on a second machine (guards against our own nondeterminism).

Tier 2 is what makes slashing defensible. Tier 1 flags, Tier 2 convicts.

### Sampling rate and penalties

- Tier 1: a random fraction of jobs (start at 5%, set from testnet). The miner cannot tell which jobs are checked, because the choice comes from a later block hash.
- Tier 2: a much smaller fraction of pinned-config jobs, plus any Tier 1 mismatch.
- Penalties follow [validators.md](validators.md): a convicted miner loses its capacity bond (4.10) and work weight; a validator that approved a convicted answer loses part of its deposit.
- **Bond size.** With check rate `p` and faked fraction `f`, a cheat is caught with probability `p × f` per job. The bond has to exceed what cheating earns over the `1 / (p × f)` jobs it expects to get away with. Set `p` and the bond together.
- **Panel.** Only validators that hold the job's model can run the check, so the panel draw for a Tier 1 check filters the pool by `model_id`.

## Cost

- Tier 1, miner side: storing top-k logits per token and one Merkle tree per job. Small.
- Tier 1, validator side: one pass over the prompt plus the output before the checked position, on average the prompt plus half the output. Cheaper than generating, because prompt processing is faster per token, but measure it on the 8B box before fixing the sample rate.
- Tier 2 is a full replay of the job. Keep it rare.

## Open questions

1. **Tolerance.** Measure logit drift across the CPUs we expect to see (batch size 1, two thread counts, two SIMD paths). The threshold comes from those numbers.
2. **Greedy vs sampled.** Do we require temperature 0 for any job that is paid at a higher tier? Simpler audits, less user choice.
3. **Batching.** Either run audited configs at batch 1, or prove the batched run is stable. Measure first.
4. **Challenge delay and retention.** How many blocks is `CHALLENGE_DELAY`, and how long must miners keep logit leaves? Longer is safer against a miner who can influence the next block; shorter means less storage and faster final pay.
5. **Pay timing.** Is a job's reward spendable before its challenge window closes, or held until then?
6. **Usefulness.** Spot checks prove the answer is real, not that anyone paid for it. The burn floor (`pouw.md`) covers demand; this note does not change that.

## Not in scope

- ZK or succinct proofs of inference.
- Bitwise determinism across heterogeneous CPUs (Gensyn's RepOps-style kernel control).
- Judging answer quality. That stays with the validator panel.

## Next steps

1. Add `seed` to the job schema and commitment; make the batch engine take it from the job. Add `logit_root` to the miner result and the work root. (Both change consensus-visible data, so do them before any testnet block relies on the old format.)
2. Replace the stateful sampler with per-position randomness, `hash(seed, i)`.
3. Write a determinism test: same job, same build, batch 1 and batch N, two CPUs. Record the logit drift.
4. Build Tier 1 in the frontier box first, against the 8B Q4 model: leaf recording, Merkle root, challenge draw, reveal, compare.
5. Set the tolerance, sampling rate, and bond from step 3 and testnet data.

## References

- DiFR: [arXiv 2511.20621](https://arxiv.org/html/2511.20621)
- LLM-42 (deterministic decoding): [arXiv 2601.17768](https://arxiv.org/html/2601.17768v1)
- Verde (refereed delegation): [arXiv 2502.19405](https://arxiv.org/html/2502.19405v1)
- Ambient's proof of logits: [litepaper PDF](https://ambient.xyz/Ambient_Litepaper_V1.pdf). The miner commits to a hash of per-token logit hashes; a validator re-runs one random position and compares hashes. It says hardware differences are handled by "hardware agnostic representations of the logits" but does not say how, and it assumes one model network-wide.
