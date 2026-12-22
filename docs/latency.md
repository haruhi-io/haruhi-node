# Latency: why an answer arrives late, and how to fix it

**Written:** 2026-12-13. Status: **options A and B built (2026-12-22), not deployed yet**; C not built. See "Built so far" at the end.

## What happens today

A request (`POST /v1/jobs/{job_id}/run`) returns only after **all** of these are done, one after the other ([gateway/orchestrator.py](../gateway/orchestrator.py) `execute`):

1. **Committee check.** When the miner is known up front, the gateway asks the chain for the drawn committee and refuses the job if fewer than the quorum are connected. One chain request.
2. **The miner runs the whole job.** A pull miner picks the job up (up to `PULL_PICKUP_TIMEOUT_S`, 120 s), generates the whole answer, and posts it back (up to `PULL_RESULT_TIMEOUT_S`, 600 s). Nothing reaches the user while it generates.
3. **Votes.** The gateway sends the finished answer to every drawn validator it can reach and waits for **each** of them ([gateway/validators.py](../gateway/validators.py) `collect_signed_votes`). It doesn't stop once a quorum has voted, so one slow validator holds the answer for up to `VOTE_TIMEOUT_S` (30 s).
4. **Chain submit.** The work, votes and payment go to the chain, and then the answer is returned.

There is no streaming. `ChatCompletionRequest.stream` exists ([proto/schemas.py](../proto/schemas.py)) but is documented as "Not supported yet; answers come back whole."

**What that costs on the frontier box**: the 8B generates ~11 tok/s and reads prompts at ~65 tok/s. A 96-token answer to a short prompt is ~10 s of generation. A 1,000-token answer is ~90 s, plus up to 30 s of votes, with a blank screen the whole time. Hosted APIs show the first token in well under a second.

**Measured end to end (2026-12-13),** paid self-pay requests through the public gateway from a second home miner via the miner dashboard's Ask page; the frontier ran the 8B and 120B at once:

| Request | Model | Output | Quote | Total |
|---|---|---|---|---|
| One-line puzzle | Qwen3-8B | 12 tokens | 0.66 s | 3.2 s |
| Email to bullet points (~140-word email) | Qwen3-8B | 164 / 165 tokens | 0.47–0.59 s | 19.9 s / 23.6 s |
| Same email | gpt-oss-120b | 100 tokens (hit the limit) | 0.49 s | 30.2 s |

So about 8 tok/s end to end for the 8B, against ~11 tok/s generation alone. The network is not the cost: a round trip from the home LAN to the gateway (Cloudflare, then the edge VPS in Buffalo, then WireGuard back to the frontier) is ~0.2 s, about 1 s per request in total.

**Why it matters beyond comfort:** most OpenAI-compatible clients (chat UIs, editor plugins, agent frameworks) send `stream: true` by default. Clients that expect server-sent events fail on a single JSON body, or time out on a long silent request. Those tools also can't call the gateway directly today, since every job is signed by the asker's wallet; a local OpenAI-compatible proxy that signs each job with the user's own wallet could bridge that later. Streaming decides whether such a bridge would work with existing tools at all.

## The options

### A. Stop waiting once the outcome is fixed (small, do first)

Return from vote collection as soon as `quorum` accepts are in, or as soon as enough rejects are in that a quorum of accepts can no longer be reached. Leave the remaining requests running in the background, and keep any late votes that arrive before the chain submit.

- **Saves:** the slowest validator's delay, up to 30 s in the worst case.
- **Costs:** validators who answer late lose their share of the 5% validator pay for that job (pay goes by votes in the block). That's a fair reason to answer fast.
- **Consensus:** no change. The chain already accepts any quorum of valid votes from the drawn committee.

### B. Stream to the user, settle afterwards (the main fix)

Stream tokens to the user as the miner generates them, and judge and settle when the answer is complete, exactly as today. The user sees the first token after pickup plus prompt reading, not after the whole job plus votes.

Why it's safe with what is already built:

- **Payment is unchanged.** The payment is held on chain while the miner works (`/work/hold`) and is only spent if the quorum accepts. A rejected or unjudged answer costs the user nothing, as today.
- **The miner's pay is unchanged.** It is still paid only on a quorum accept, and is still held for `PAY_HOLD_BLOCKS` (60) for spot checks.
- **Validators judge the complete answer,** as today. Streaming changes when the user sees tokens, not what the validators see.

What changes, and who carries it:

- **The user gets the answer even when it is rejected or the committee falls short.** Today they get nothing and pay nothing. With streaming they get something and pay nothing. That's a gain for the user and a loss for the miner, who did the work for free. It's already the miner's loss today (it worked and wasn't paid), so this only lets the user keep the output.
- **Free answers by gaming the committee.** A user who could make jobs fail after generation would get free answers. They can't pick the committee (the chain draws it from the seed block) and can't cancel the held payment. A user running the drawn validators themselves could vote to reject, but they would be voting against an honest answer, which a later audit panel can punish (half the deposit). Watch the testnet numbers for a rising reject or `validators_unavailable` rate on streamed jobs.
- **Output already sent can't be withdrawn.** If the validators reject an answer as junk, the user has already read it. The response should end with a final event that tells the user whether the answer was accepted and paid, so clients can mark a rejected answer.

What needs building:

1. **Miner to gateway:** pull miners post the whole result once today. Add a chunk channel: the miner posts partial output while generating (a streaming POST, or repeated small posts keyed by job id), and the final signed result as today. Only the final result counts for votes, receipt and trace.
2. **Gateway to user:** server-sent events in the OpenAI `chat.completion.chunk` format for `stream: true`, then one final event carrying the job id, the accept verdict and the payment status.
3. **The streamed text must equal the signed result.** The gateway compares the concatenated chunks with the final `output` before settling. On a mismatch the job fails, the miner isn't paid, and the final event says so.
4. **Sealed jobs.** The prompt is encrypted to the miner ([proto/sealing.py](../proto/sealing.py)). Check before building that streamed chunks keep the same confidentiality as the final answer. If that can't be done simply, leave sealed jobs whole at first.
5. **Self-pay** (`/v1/jobs/{job_id}/run`): the final event also tells the wallet whether its held payment was spent or released.

### C. Smaller things

- **Pickup time.** A miner that isn't polling holds the job for up to 120 s before the gateway gives up. Routing to miners with a recent poll (they already heartbeat) and a shorter pickup timeout for interactive jobs would cut the worst case.
- **Priority burn** (built) already lets a user jump a busy miner's queue. It doesn't help a single job's own generation time.
- **Smaller answers by default.** Clients asking for 4,096 tokens on CPU wait minutes. The gateway could suggest a lower `max_tokens` in `/v1/quote` for interactive use. That's a usability nudge, not a fix.

## What can't be fixed in software

CPU generation speed is set by memory bandwidth: ~11 tok/s for the 8B on the frontier, more on newer machines with more memory channels, and much more on GPU miners. Streaming makes that speed feel like typing, but a 1,000-token answer still takes about a minute and a half on the frontier. Haruhi is slower than hosted APIs on raw generation.

## Order of work

1. Option A (vote early exit): small, no consensus change.
2. Option B for unsealed jobs: miner chunk channel, SSE at the gateway, final verdict event, streamed-equals-signed check. Test with a client that expects the OpenAI chunk format and `stream: true`.
3. Option B for sealed jobs, once confidentiality is checked.
4. Pickup routing (C).

## Built so far (2026-12-22, not deployed)

Option B, end to end, with no consensus change:

- **Miner** ([miner/worker.py](../miner/worker.py) `stream_prefix`, [miner/pull_client.py](../miner/pull_client.py)): for a job with `stream: true` (a field outside the commitment) the batch engine reports the text after each token, and the miner posts it to `POST /v1/miner/chunk` `{job_id, offset, text}`, at most every 0.25 s, from its own thread. It sends only what the final answer is sure to start with: it holds back the last characters a stop string could still cut, any think block, and trailing whitespace. gpt-oss (harmony) answers aren't streamed yet, because they are cut to the job's tokens only at the end. They arrive whole, as do answers from the one-at-a-time path (N_PARALLEL=1).
- **Gateway** ([gateway/pull.py](../gateway/pull.py), [gateway/app.py](../gateway/app.py)): `/v1/miner/chunk` takes pieces only from the miner the job was handed to, in order, with resends ignored. `/v1/jobs/{id}/run` with `stream: true` answers with server-sent events: `text` pieces, then `completion` (the same body as without streaming) or `error`. A failure in the first `STREAM_FIRST_WAIT_S` (5 s) still gets its plain error status. A comment line every 15 s keeps proxies from closing a silent stream. **The final signed answer must start with everything streamed, or the job fails and the miner isn't paid** (point 3 above).
- **Wallet** ([wallet/selfpay.py](../wallet/selfpay.py) `run`, `read_run_events`) and **proxy** ([wallet/proxy.py](../wallet/proxy.py)): the proxy turns the events into OpenAI `chat.completion.chunk`s as they arrive. The last chunk carries `pouw.verified`, since the proof is checked only once the answer is complete. Against a gateway or miner that doesn't stream, the whole answer arrives as one piece at the end, as before.
- **Sealed jobs (point 4):** they stream too. Only the prompt is sealed; the answer reaches the gateway in plain text either way, so the pieces are exactly as private as the final answer.

**Option A** ([gateway/validators.py](../gateway/validators.py) `collect_signed_votes`): a job's votes stop being waited for once `quorum` accepts are in, or once so few answers are still to come that `quorum` accepts can't be reached. Votes arriving within `VOTE_GRACE_S` (1 s) after that still count and are paid; later ones are dropped. Audit and spot-check panels still wait for every answer. When a failure is fixed early, fewer than `quorum` votes may be in, so the asker sees `validators_unavailable` where a full wait might have shown `rejected`. Either way nothing is spent.

Still open: harmony streaming, C, and the numbers once deployed (time to first token, and whether reject or `validators_unavailable` rates rise on streamed jobs). If the asker goes away mid-stream, the job still runs and is paid if accepted, as the payment was signed for it.
