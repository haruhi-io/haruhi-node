# Logging and abuse policy

Decided 2026-12-07; updated 2026-12-13 (no API keys). **Scope:** this covers only the gateways the project runs (today gateway.haruhi.io). Anyone may run a gateway, and each sets its own policy (its `/docs` links to its own `POLICY_URL`); every miner decides what it logs; the protocol can't censor or remove anything. The public page says so in its first lines. This page is for the operator: what is decided, what the code does to keep it true, and how to handle a report. The public version is the "Privacy and abuse" page on haruhi.io (`/abuse`), and the two must say the same thing.

## Decisions

| Question | Decision |
|---|---|
| Prompt and answer text | **Not kept.** The gateway never stores or logs it |
| Request metadata (time, paying address, model, price, job id) | **Not stored by the gateway.** The chain records it publicly and permanently |
| Testnet faucet claims | **24 hours:** the address and a salted hash of the IP, to enforce one claim a day. Never the IP itself |
| Abuse contact | **abuse@haruhi.io**, answered within 72 hours |
| On a valid report | This gateway stops serving the paying address. There are no API keys or accounts |

## What the code does

- **Prompts and answers.** They pass through the gateway's memory while a job runs and are not written anywhere: not to the ledger, not to logs.
- **Metadata.** There are no API keys or accounts. Every job is paid from the asker's own wallet, so who paid how much for which job is in the job's payment on the public chain, not in a gateway database. The gateway's ledger (`rewards.db`) records block rewards, not payers. Blocked addresses and the reason given are kept in `BLOCKLIST_PATH` (`blocklist.db`). The OFAC SDN address list is a public download (`sdn_addresses.json`), not data about users. The edge refuses visitors from sanctioned places using the location Cloudflare attaches to each request; nothing about them is stored.
- **Terms acceptances.** Once `TERMS_VERSION` is set, `POST /v1/jobs` needs `accept_terms` equal to it (clickwrap; the wallet asks the person to type "I agree"). The gateway then keeps, in `TERMS_LOG_PATH` (`/data/terms.db`), one row per paying address and terms version: the address, the version, and the time it was first accepted. Later jobs from the same address under the same version add nothing. No IP, prompt, answer, job id or price goes in it. Why: it is the evidence that the holder of that address agreed to the terms, which is required before the first mainnet job. Kept as long as that version can be relied on (in practice, indefinitely), and backed up with the blocklist.
- **Testnet faucet** ([faucet/](../faucet), BUILDERS.md phase 5). To hold everyone to one claim per address and per connection a day, `FAUCET_STATE` (`faucet.db`) keeps each claim's address, a sha256 of a random per-database salt and the client IP, the amount and the time, and deletes rows older than 24 hours at startup and on every claim and status request (the faucet page asks for its status on every visit). The IP comes from the `X-Haruhi-Client-IP` header that Caddy sets; it is hashed in memory and never written. The transfer itself is on the public chain like any other. Testnet only: the faucet refuses to start on mainnet.
- **Spot-check traces.** A miner records the token ids of each answer (proto/trace.py) so the chain can check it ran the model it claims. The trace stays on the miner until the job's check window closes (`SPOT_REVEAL_BLOCKS`, 30 blocks, about 30 minutes), then it is deleted from disk and memory; a job the miner can't find on any chain is dropped after 2 hours. Only the job id is kept, so the same job can't be run twice. This is the operator's own miners' behaviour; outside miners run the same code, but nobody can force them to.
- **Service logs.** The gateway logs request lines (method, path, status) with internal container addresses, no visitor IP, prompt or key. The home and edge Caddy keep no access log. Docker rotates each service's log by size (5 files of 20 MB). Cloudflare, in front of the edge, sees visitors' IP addresses under its own policy.
- **The chain.** Every job's record (job id, model, miner, payment, the hashes of prompt and answer, validator votes) is public and permanent. Prompt and answer text never goes on chain; their hashes do.
- **Backups** (VPS.md "Backups and monitoring") copy the ledger and the blocklist, and keep 14 bundles.

## Handling a report

1. Reports arrive at abuse@haruhi.io. Answer within 72 hours.
2. Find the job: the report should name a time, a job id (every answer carries `pouw.job_id`) or a paying address. The chain maps a job id to the address that paid.
3. Block the address: `POST /v1/blocked` (admin key) with `{"address": "...", "reason": "report <date>"}`. Lifting it: the same with `"blocked": false`. `GET /v1/blocked` lists them. This only affects this gateway; other gateways decide for themselves.
4. There is no prompt text to review, by design. Decisions rest on the report, the metadata and the public chain record.

## What the policy does not promise

- Miners and sharded stage operators are outside this operator's control. A miner can log what it receives, and miners see the prompt text of the jobs they run.
- Prompts routed to a sharded stage are visible to that stage's operator while the job is alive. Sealed prompts (`--seal`) hide the prompt from the gateway, not from the miner.
- Chain data is public and permanent.

## Before publishing

- [x] Create the abuse@haruhi.io mailbox. Done 2026-12-07.
- [x] Publish the `/abuse` page on haruhi.io. Live 2026-12-07 (`https://haruhi.io/abuse`, linked from the site footer).
- [x] Link it from the gateway's `/docs` page (intro, `POLICY_URL`). Done 2026-12-07.
