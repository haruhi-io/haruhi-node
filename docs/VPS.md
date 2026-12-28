# Running the public testnet

Two layouts. The recommended one runs everything on the frontier box at home, and a small VPS sits in front so the public never sees your home IP.

```
miners, users, wallets ──HTTPS──▶ edge VPS (Caddy)  ══WireGuard══▶  frontier box (home, headless Linux)
                                  public IP, TLS       box dials out   Caddy :8088 on 10.8.0.2 only
                                  forwards all         no open ports     allowlist ─▶ gateway ─▶ validators x3
                                                                                   └─▶ chain (reads + /tx/send)
                                                                       your miner ──▶ gateway (inside Docker)
```

- **Edge VPS** (`deploy/edge/setup.sh`): runs Caddy and WireGuard natively, with no Docker. It uses about 150 MB of RAM, so 512 MB is enough. Its firewall allows SSH, 80, 443 and 51820/udp only.
- **Frontier box** (`deploy/home/`): runs the chain, 3 validators, the gateway, your miner, and a small Caddy. The box dials the VPS, so nothing opens on your router. The only published port is on the tunnel address.
- **The home box enforces the allowlist,** not the VPS. Even someone who took over the VPS could reach only the public routes, not the chain's unprotected write endpoints.

## Who sees your home IP

| Who | Sees it? |
|---|---|
| Miners, API users, wallets, scanners | **No.** DNS points at the VPS, and miners pull from the gateway, which never calls them |
| Your VPS provider | Yes, as the far end of the tunnel |
| Hugging Face | Yes, when the box downloads models |
| Other operators' nodes and gateways that yours calls | Yes, unless those calls go through the VPS (below) |

**Outgoing calls through the VPS.** A node calls its peers itself (polls, syncs, announcements, gossip), and pull validators call every gateway they judge for. The tunnel only covers what comes in. To send these calls out through the VPS as well:

1. On the VPS: `sudo EDGE_WG_IP=<its tunnel address> ./forward-proxy.sh <tunnel address of each of your machines>` (`deploy/edge`). It installs tinyproxy, listening on the tunnel only. The proxy can't connect to private, tailnet or loopback addresses.
2. On each machine, in `.env`: `EDGE_PROXY=http://<edge tunnel address>:8888`, and in `NO_PROXY_EXTRA` your own machines' addresses, comma-separated. Then `docker compose up -d`.

With the proxy down those calls fail; they don't go out directly. Set this before adding anyone else's URL to `SEED_PEERS` or `OTHER_GATEWAYS`. The home stack also never asks the router to open a port (`UPNP=0`).

**A second machine of yours on the same VPS:** run `sudo WG_IP=<a free tunnel address> EDGE_WG_IP=<edge's> ./setup-wireguard.sh <VPS IP> <edge public key>` (`deploy/home`) on it, then `sudo ./add-peer.sh <the key it prints> <that address>` on the VPS. The VPS can reach one port there (`HOME_PORT`, 8088). For your nodes to sync when the VPS is down, they need a path between them that doesn't use it: `BIND_IP2` publishes the box's public routes on one more address, such as a LAN one.

Never register a push-mode miner (`/v1/capacity/register`). In that mode the gateway calls out to the miner's address, so the miner sees your IP. It's admin-only for that reason.

**The second machine takes over when the box is down.** With the second machine on the tunnel, running `deploy/node` with `EDGE_BIND_IP` (its tunnel address) and `EDGE_WG_IP`:

1. On the VPS, from `deploy/edge`: `sudo HOME_WG_IP=<box> EDGE_WG_IP=<edge> ./setup-failover.sh <domain> <second machine>`. `failover.py` checks both every 5 s and moves the public gateway after 3 failures in a row, or when the box's chain stays more than 5 blocks behind. It goes back only once the box holds the same tip for a minute and the second machine has no job running (it waits at most 10 minutes for that). `https://<domain>/edge/active` says `main` or `standby`; to hold it by hand, write either word to `/var/lib/haruhi-edge/pin`.
2. On the second machine, add `http://<edge tunnel address>:8089/chain` to `SEED_PEERS` and use `http://<edge tunnel address>:8089` in `OTHER_GATEWAYS` (and list that address in `NO_PROXY_EXTRA` if you use the proxy). That always leads to the box. The public name leads the second machine back to itself during a takeover, so it would never see the box's blocks when it returns.

**Faucet and tracker on the second machine**, so they stay up while the box is off: `deploy/extras` next to its `deploy/node` stack, and `scripts/move_extras.sh` to move both with their data. Then on the VPS add `FAUCET_WG_IP=<second machine>` to `/etc/haruhi-edge.conf` and rerun `write-caddyfile.sh`: `/faucet/*` then always goes there, whoever serves the rest. Refills still come from the box's miner wallet, so only while it is on.

**Turning the box off on purpose:** `./stop.sh && sudo poweroff` in `deploy/home`. It stops the chain node only once the second machine holds its last block. After a plain stop or a crash at the wrong second, the two can hold different blocks at one height; that settles by itself once either chain gets a job.

Jobs don't move: one running at the switch fails and isn't charged. If the box died in the middle of a paid job, the payer's coins can stay reserved for up to 15 minutes (`PAYMENT_HOLD_S`), then they are free again. The faucet, the tracker and the box's models are offline until it returns.

### Why a gateway and a VPS, not a direct connection

Written 2026-12-25 from the docs, git history and saved notes.

- **Why a gateway:** home miners sit behind routers. They make outbound HTTPS calls to pull jobs and return results, so nobody has to forward a port, but they need a reachable place to call.
- **Why the VPS:** decided 2026-11-15, before the gateway went live, to keep the home IP hidden. A plain DNS record to the home box would publish its IP. Cloudflare's proxy hides the IP in DNS, but the box would still need an open port at home, which old DNS records, an unproxied subdomain or a scan can reveal. With WireGuard the box dials out and nothing opens on the router.
- **Cloudflare came later:** it went in front of the VPS from 2026-11-28, for DoS protection and then the geo-block. It isn't why the gateway or the VPS exists. Until then the DNS record was DNS-only (grey cloud) so Caddy on the VPS could get its HTTPS certificate.
- **Why not `cloudflared` instead of the VPS:** it was never weighed against the VPS, as far as the records show. A VPS was already being priced to run the network on, and the plan became using it to hide the home IP, with WireGuard. `cloudflared` also dials out, so it would have hidden the home IP just as well; `gateway2.haruhi.io` runs that way. Avoiding a leak explains not connecting directly, not the choice between these two. Cloudflare's terms are not a known reason. Its CDN terms (read 2026-12-25, last updated 2026-12-14) restrict video and other large files on non-Enterprise plans; we found nothing there about JSON APIs, crypto or Tunnel. The gateway sends small text responses, and model files come from Hugging Face. The main gateway is behind Cloudflare's proxy as well, so the VPS doesn't avoid those terms.
- **What the VPS still gives us:** an entry point we control. If Cloudflare were ever a problem, DNS could point straight at the VPS and the home IP would stay hidden. That would lose Cloudflare's DoS protection and the geo-block's location headers, so replace those first.
- **Nodes are different:** since 2026-12-19, nodes may connect to each other directly with visible IPs. The VPS is optional for other operators.

## Setup

Use Debian or Ubuntu on both machines. Copy the repo to the frontier box (without `models/` and `data/`), and copy the `deploy/edge/` folder to the VPS (`setup.sh` runs `write-caddyfile.sh` from the same folder).

1. **Frontier box: make its key.**

   ```sh
   cd deploy/home && sudo bash setup-wireguard.sh
   ```

   It prints the box's public key.

2. **VPS: install the edge.**

   ```sh
   sudo bash setup.sh gateway.haruhi.io <home public key>
   ```

   It prints the VPS IP, the edge's public key and the next command to run.

3. **DNS:** add an A record for `gateway.haruhi.io` pointing to the VPS IP. Caddy fetches the certificate once DNS resolves, so the first HTTPS request may take a minute.

4. **Frontier box: bring up the tunnel.**

   ```sh
   sudo bash setup-wireguard.sh <VPS IP> <edge public key>
   ```

   It should print `Tunnel up`. The script also makes Docker start after the tunnel, so the published port can bind after a reboot.

5. **Frontier box: start the network.**

   ```sh
   cp .env.example .env
   ```

   In `.env`, generate `GATEWAY_ADMIN_KEY` and `RPC_PASSWORD` with `python3 -c "import secrets; print(secrets.token_hex(24))"`. Keep `POUW_MAGIC=48a7e501`, which marks a fresh chain separate from the old local testnet. Then:

   ```sh
   docker compose up -d --build
   docker compose logs -f miner
   ```

   The first build compiles llama.cpp, which takes about 10 minutes. On first start the miner downloads TinyLlama, checks its hash and prints your payout address. Back up the `miner-data` volume, or set `MINER_ADDRESS` to an address you already own.

6. **Check from outside** (your phone on mobile data, or any other network):

   ```sh
   curl https://gateway.haruhi.io/health              # pays_on_chain: true, pull_miners_live: 1
   curl https://gateway.haruhi.io/chain/health        # chain height
   curl https://gateway.haruhi.io/chain/connect -X POST  # must be 404 "not public"
   ```

   Look up `gateway.haruhi.io` (`nslookup`). It must resolve to the VPS, never your home IP.

## Sending requests (this is what mints blocks)

Blocks only happen when there is work. There are no API keys and the gateway holds no wallet: whoever asks pays for each job from their own wallet. `POST /v1/jobs` prepares the job and returns the exact transfer to sign; `POST /v1/jobs/{job_id}/run` sends the signed payment and returns the answer in the OpenAI chat-completion format. Miners use the Ask box on their miner dashboard; anyone else uses the wallet in the public haruhi-miner repo:

```sh
python -m wallet pay --gateway https://gateway.haruhi.io --max-coins 100 "What is proof of useful work?"
```

Until `FEE_REQUIRED_FROM_HEIGHT` (200 by default) nobody holds coins and the chain takes unpaid work, so `/v1/jobs` returns a free job (`"bootstrap": true`, `"payment": null`) and `/run` takes no payment. Your miner earns the first coins this way. From that height on every job must be paid; the chain enforces it. To see what is live without paying: `curl https://gateway.haruhi.io/v1/models`.

Testers get in by mining, which earns them coins to ask with, or by paying from a wallet someone sent coins to. There is nothing to issue.

Optional request fields for `/v1/jobs`: `model` (default: the gateway's `DEFAULT_MODEL`; `pouw-auto` = the largest live model within budget), `max_price_atoms` / `max_price_coins` (a budget cap), and `priority_atoms` / `priority_coins`: extra paid on top and burned in full, so when a miner has jobs waiting, yours goes first (highest priority, then first come). It doesn't change work units, so it never moves block rewards, and the miner gets none of it. The response's `pouw.priority_atoms` and `pouw.fee_burned_atoms` show what was paid.

**Blocking an abusive payer.** `POST /v1/blocked` with the admin key (`X-Admin-Key: $GATEWAY_ADMIN_KEY`) and `{"address": "...", "reason": "..."}` stops this gateway preparing jobs for that address; `GET /v1/blocked` lists them. The list is kept in `BLOCKLIST_PATH` (`/data/blocklist.db` in the compose files). See [LOGGING-POLICY.md](LOGGING-POLICY.md).

**Sanctions screening (OFAC).** Two layers:
- **Places** (`deploy/edge/write-caddyfile.sh`; needed now, testnet included). The edge answers 451 for the whole domain (gateway, miners, chain) to visitors Cloudflare locates in Iran, North Korea, Cuba or Syria, or in Crimea, Sevastopol, Donetsk or Luhansk, and (since 2026-12-14) New York, until the network is decentralised. The country comes from `CF-IPCountry`, which Cloudflare always sends. The regions need Cloudflare's **Add visitor location headers** managed transform (Rules > Settings > Managed Transforms) for `CF-Region-Code`; without it only the countries are blocked, and New York isn't either. `https://gateway.haruhi.io/edge/geo` shows what the edge sees for you. The lists are at the top of the script; change them there and rerun it. Don't tell blocked visitors how to get around it.
- **Addresses** (`gateway/sanctions.py`). The gateway downloads OFAC's SDN list (`SDN.CSV`) every `SANCTIONS_REFRESH_HOURS` (24 in the compose files; 0 never downloads) and keeps the listed digital-currency addresses, about 520 across all currencies, in `SANCTIONS_PATH` (`/data/sdn_addresses.json`). A listed paying address gets 403 `payer_sanctioned` from `/v1/jobs`; a miner whose payout address is listed is refused at `/v1/miner/poll`. A failed or truncated download keeps the last good copy. `/health` shows the list under `sanctions`, and `healthcheck.sh` alerts once it is more than 3 days old. Not covered: addresses linked to listed ones (that needs chain analytics) and names (the gateway collects none).

**Legal switches (all off by default; set in `.env`, then `docker compose up -d`).**
- `TERMS_VERSION`: clickwrap terms (legal/TERMS.md). Once set, `/v1/jobs` needs `accept_terms` equal to it; acceptances go to `/data/terms.db`. Set it only once the terms are final and published at `TERMS_URL`; the job generator and refill pass the same value.
- `SELF_PAY_MIN_OUTSIDE_VALIDATORS`: paid jobs are refused until the chain's pool holds that many validators outside `FOUNDER_ADDRESSES` and the bootstrap list ([validators.md](validators.md) "The founder cap").
- `FOUNDER_ADDRESSES`, `FOUNDER_CAP_FROM_HEIGHT`, `FOUNDER_CAP_PERCENT`: consensus settings on the chain service. Announce the height before setting it; every node must match (`GET /chain/consensus`, [FULL-NODE.md](FULL-NODE.md)).
- `GATEWAY_NOTICE`, `GATEWAY_CLOSED`, `HTLC_LOCKS_CLOSED`: the wind-down switches.

### The job generator (testnet)

Without requests, outside miners sit idle and earn nothing. The `jobgen` service (`gateway/jobgen.py`) sends short varied prompts through the gateway, each to a chosen miner, every block interval (60 s), capped at 20 a round. It refuses to run unless `NETWORK=testnet`.

**Its coins are a stash, not an income.** The frontier's own miners hand what they earn back (the refill timer), so an own job costs the generator its burn minus the reward its block mints. Two things make that a loss unless the generator is careful. A payment burns for the most tokens the job may use, since it is signed before the job runs, while the block counts the tokens actually generated. And a block mints at most one reward ([tokenomics.md](tokenomics.md) "Reward by work") while its burn grows with its work: a 96-token gpt-oss-120b job (1,056 units) burned over two block rewards against a median of about 470. An outside miner keeps what it earns, so every coin it earns leaves the stash for good. Mining on the frontier box does not refill it: only a reset (free bootstrap blocks) or outsiders spending their coins on jobs does. On 2026-12-20 the old generator ran dry and the chain stopped at block 1,169; on 2026-12-21 it was still losing about 86 HRH a block. So each round now:

- **Work at or under the median.** The round's most possible work (max tokens × work weight, summed) stays at or under the chain's median work (`/work/pending`, times `JOBGEN_WORK_HEADROOM`, 1.0). A job that doesn't fit is shortened to what's left, or left out under `JOBGEN_MIN_TOKENS` (24). Such a block mints in proportion to its work and burns in proportion to its max work, so it breaks even when the answers use their tokens.
- **Tokens the answers use.** Each model is asked for about 10% over what its answers have been using (a moving average of `completion_tokens`), between `JOBGEN_MIN_TOKENS` and `JOBGEN_MAX_TOKENS`. The questions all take longer to answer than that, since the burn is paid on the tokens asked for and the reward follows the tokens used. A round that got no job done is tried again within a minute, whatever `JOBGEN_INTERVAL_S` is.
- **Own miners** (payout address in `JOBGEN_OWN_ADDRESSES`, the address the refill sweeps) get jobs in turn, as many as fit. While one is live the chain never stalls. gpt-oss-120b reasons before it answers, so a short job comes back empty and is rejected (nothing is charged); it gets generator jobs once the median leaves room for its answers.
- **Outside miners** get what a budget allows: the balance above `JOBGEN_RESERVE_COINS` (100), spread over `JOBGEN_RUNWAY_HOURS` (336, two weeks). The budget shrinks with the stash but never reaches zero. They are served in turn, longest waiting first. A job that doesn't fit waits for a later round and is never moved to a cheaper model (the old generator did that when money ran short, which handed most of the reward to whoever ran the cheapest model). A failed or refused job gives its budget back. A job is budgeted at its price plus 50%, in case the price moves; once it has run, the part it didn't cost goes back too. Saving stops at an hour's worth or the dearest waiting job, whichever is more; a round where the outside miner is missing takes nothing away from what is saved.
- The funding account always keeps one cheap job's worth: when no paying account can pay, it pays that job itself, and that block confirms the top-ups.
- The outside budget, whose turn it is and the learned answer lengths are kept in `jobgen-state.json` next to the wallet (`JOBGEN_STATE`), so a restart loses nothing.

The gateway quotes every job's burn `FLOOR_MARGIN_BPS` (300, i.e. 3%) over the chain's floor: a block sealed while a job runs can raise the floor, and without the margin the chain refuses the finished work.

Each round logs the outside budget (HRH per hour), what the generator holds and how many outside miners are waiting. With about 20,000 HRH and the defaults that is roughly 1,400 HRH a day for all outside miners together: at December 2026 prices, a 96-token job on TinyLlama every few minutes for one miner, fewer as more join. `healthcheck.sh` still alerts when the chain height stops moving.

It pays for its jobs like any user, with self-pay from its own wallet (`JOBGEN_WALLET`, `/data/wallet.json` in the `jobgen-data` volume, made on first start). The chain runs one job per paying address at a time, so the wallet has a funding account labelled `jobgen` and paying accounts `jobgen-1`, `jobgen-2`, and so on; the generator tops up the paying accounts from `jobgen` itself. During bootstrap it needs no funds.

To turn it on, add `jobgen` to `COMPOSE_PROFILES` in `.env` (`COMPOSE_PROFILES=miner,jobgen`), then `docker compose up -d --build` and `docker compose logs -f jobgen`. Each round logs how many jobs landed on which miner.

Knobs: `JOBGEN_OWN_ADDRESSES`, `JOBGEN_RUNWAY_HOURS`, `JOBGEN_RESERVE_COINS`, `JOBGEN_WORK_HEADROOM`, `JOBGEN_MIN_TOKENS`, `JOBGEN_JOBS_PER_MINER`, `JOBGEN_MAX_JOBS`, `JOBGEN_MAX_TOKENS` (96), `JOBGEN_MODEL` (default: every live catalogued model; a miner serving several rotates through them), `JOBGEN_MAX_COINS` (the most one job may cost, default 100). From height 200 each job is paid from the generator's wallet, at least the chain's adaptive burn floor times the model's weight. At height 776 a 96-token job cost about 1.6 HRH on TinyLlama and 105 HRH on gpt-oss-120b. Models whose jobs cost more than `JOBGEN_MAX_COINS`, at the tokens the generator would ask for, are skipped (the log says so); the frontier box sets it to 300. `JOBGEN_LOG_ANSWERS=1` logs every answer the generator gets back, with its miner, model and prompt, for the junk check: `docker compose logs --no-log-prefix jobgen | grep "answer:"`. The prompts are the generator's own, never a user's; leave it off otherwise. Own miners earn the reward plus half of every fee, and the refill timer moves it back, so with the work cap their part of the loop roughly pays for itself; outside miners' part is the budget above.

## Funding the job generator

From `FEE_REQUIRED_FROM_HEIGHT` on, the generator's jobs must be paid, so its `jobgen` account needs coins. Find its address:

```sh
docker compose exec jobgen python -m wallet address --wallet /data/wallet.json --label jobgen
```

**The refill timer does this automatically (testnet).** With the adaptive burn floor, the generator's jobs burn about one block reward per block. Your miners earn the reward plus half of every fee, but into the miner wallet, and the chain forbids paying yourself. `refill-jobgen.sh` moves the miner wallet's balance above a 100 HRH reserve into the generator's `jobgen` account whenever it holds more than 500 HRH. If no generator account can pay for a job, it moves that surplus even below 500 HRH: with no jobs the miner wallet never grows, so the cutoff would never be crossed. The move confirms only in the next block, so the miner wallet then pays one short job to a miner that pays out somewhere else, and that job is the block. It reads the `jobgen` address from the `jobgen-data` volume, so start the generator once first. It refuses to run unless `NETWORK=testnet`. Install its timer once:

```sh
sudo cp systemd/haruhi-refill.service systemd/haruhi-refill.timer /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now haruhi-refill.timer
journalctl -u haruhi-refill -n 5     # each run logs what it moved
```

To send coins by hand instead, from inside the miner container (the key never leaves its volume):

```sh
docker compose exec miner python -m wallet send --wallet /data/wallet.json \
  --label miner --to <jobgen address> --coins 100 --chain http://chain:8332
```

Check it landed a block later with `python -m wallet balance --wallet /data/wallet.json --address <jobgen address> --chain http://chain:8332`. The send pays the chain's minimum fee (1000 atoms). Wallets from before 2026-11-28 default to 0, which the chain refuses, so add `--fee-atoms 1000` there.

`systemd/haruhi-stack.service` (`docker compose up -d` at boot, so the stack returns even after a manual stop) installs the same way: `sudo systemctl enable haruhi-stack`.

If no account in the generator's wallet can pay for a job, it sends nothing until this refill restocks it. A top-up of a paying account confirms only in the next block, so when none of them can pay yet the funding account pays one job itself. That job is the block that confirms the top-up.

### Moving a running box to this setup

A box set up with the old gateway wallet and API keys moves over like this, in `deploy/home`:

1. Remove `API_KEYS` and `JOBGEN_API_KEY` from `.env`.
2. `docker compose build chain && docker compose up -d --no-deps --force-recreate gateway jobgen`. The gateway and job generator run the image the `chain` service builds, so `--build gateway jobgen` alone keeps the old code.
3. Point the installed refill unit at `refill-jobgen.sh`. Edit it in place, since an installed unit usually has its own paths and user rather than the repo copy's `/opt/haruhi`: `sudo sed -i 's/refill-gateway\.sh/refill-jobgen.sh/' /etc/systemd/system/haruhi-refill.service && sudo systemctl daemon-reload`.
4. Move whatever is left in the old gateway wallet (`/data/wallet.json`, label `gateway`, in the `gateway-data` volume) to the generator's `jobgen` address:

   ```sh
   docker compose exec gateway python -m wallet balance --wallet /data/wallet.json --label gateway --chain http://chain:8332
   docker compose exec gateway python -m wallet send --wallet /data/wallet.json \
     --label gateway --to <jobgen address> --coins <balance less the 0.00001 fee> --chain http://chain:8332
   ```

## Operating (on the frontier box, in `deploy/home`)

| Task | Command |
|---|---|
| Logs | `docker compose logs -f gateway` (or `chain`, `miner`, `validator1`) |
| Update after code changes | `docker compose up -d --build` |
| Stop | `docker compose down` (data volumes stay) |
| Wipe the network | `docker compose down -v`. **Deletes the chain, ledger, job generator wallet and miner wallet** |
| Back up | `./backup.sh` (nightly by timer; see "Backups and monitoring" below) |
| Health | `./healthcheck.sh -v` |
| Tunnel status | `sudo wg show haruhi` (a recent "latest handshake" means up) |

When home or the fiber is down, the VPS answers 503 "temporarily unreachable". Outside miners keep retrying and reconnect on their own.

**Bandwidth:** every request crosses the VPS twice (in from the public, out to home), which is still around 60 GB a month at 50,000 jobs a day. A 500 GB plan is plenty.

## Backups and monitoring (1.11)

**Backups.** `deploy/home/backup.sh` copies every data volume except model weights and download caches: the chain log, the gateway's keys and blocklist, the miner, validator and job generator wallets and keys, the reward ledger, spot-check traces and tracker state, plus `.env`. That is about 7 MB. SQLite files are copied with SQLite's backup API and the gzipped chain log is read to the end, so a file caught mid-write is retried, not saved torn. The bundle is encrypted on the box with gpg to a public key (`backup-pubkey.asc` next to the script, not in git), then sent with `tailscale ssh` to `BACKUP_DEST` under `BACKUP_DIR`. Its hash is checked there before it gets its final name. The newest `BACKUP_KEEP` (14) are kept on both sides; the box's copies live in `~/haruhi-backups`. A failure pushes an alert.

The private key never goes on the box. Keep it, and a copy of it offline, with the wallet seed phrases: without it no bundle can be opened. To restore:

```sh
gpg --decrypt haruhi-<time>.tar.gz.gpg | tar -xzf - -C restore/
cd restore && sha256sum -c SHA256SUMS      # every file must say OK
# volumes/<name>/... goes back into the volume haruhi_<name> (stack stopped), env into deploy/home/.env
```

**Faucet and tracker on the second machine** have their own bundle: the same `backup.sh` with `notify.sh` and `backup-pubkey.asc` in `~/haruhi-extras`, run nightly at 03:10 UTC from the user's crontab. That machine can't log in to the box, so it keeps its bundles itself (`BACKUP_DEST=none`, in `~/haruhi-extras-backups`) and the box fetches them during its own backup (`BACKUP_PULL=user@host:haruhi-extras-backups`). The box alerts when the newest one is older than 26 hours. While the box is off, the only new copies are on the second machine; the box catches up when it is back. Settings in `~/haruhi-extras/.env`: `BACKUP_DEST`, `BACKUP_PROJECT=haruhi-extras`, `BACKUP_IMAGE`, `BACKUP_LOCAL_DIR`, `NTFY_TOPIC`. The faucet wallet in it is encrypted with that machine's passphrase, which no bundle holds: keep it offline too.

**Restore tested 2026-12-07:** the first bundle was fetched from the backup host, decrypted off the box, and all 22 files matched `SHA256SUMS`. The restored gateway wallet's address matched the live one, and a chain node with no network, started from the restored chain log and `.env` settings, loaded and checked every block up to the height at backup time.

**Health check.** `deploy/home/healthcheck.sh` runs every 5 minutes. It checks disk (alert at 85% of `/`), available RAM (below 5%), the tunnel (the edge's WireGuard address answers ping), that every compose service is running, gateway `/health` with at least one live miner, the chain height moving (alert after 20 minutes still), NTP sync, and a good backup within 26 hours. It alerts when a check starts failing, every 6 hours while it fails, and on recovery. Thresholds can be changed in `.env` (`HEALTH_*`, see the script).

**Outside check.** The box can't report that it is down, so the edge VPS fetches `https://gateway.haruhi.io/health` every minute (`deploy/edge/uptime-check.sh`, installed as `/usr/local/sbin/haruhi-uptime-check` with `deploy/edge/systemd/haruhi-uptime.*`; settings in `/etc/haruhi-uptime.conf`, mode 600). After 3 failures in a row it sends an urgent alert, and another when the gateway answers again.

**Alerts** go to an ntfy topic (`NTFY_TOPIC` in `.env` on the box and in the edge's config). The topic name is the only secret, so keep it long and random. Subscribe to it in the ntfy phone app. Messages name the failing check only, never keys, addresses or IPs.

**Install on the box** (once, needs sudo; the units say `User=haruhi` and `/opt/haruhi`, so adjust them while copying):

```sh
cd ~/haruhi/deploy/home/systemd
for u in haruhi-backup.service haruhi-backup.timer haruhi-health.service haruhi-health.timer; do
  sed -e "s|/opt/haruhi|$HOME/haruhi|g" -e "s|^User=haruhi|User=$USER|" "$u" | sudo tee "/etc/systemd/system/$u" >/dev/null
done
sudo systemctl daemon-reload && sudo systemctl enable --now haruhi-backup.timer haruhi-health.timer
systemctl list-timers 'haruhi-*'
```

Settings in `.env`: `BACKUP_DEST` (user@host for `tailscale ssh`), `BACKUP_DIR`, `BACKUP_KEEP`, `NTFY_TOPIC`.

## Encrypted keys

Wallet files (`wallet.json`, `validator.json`, the job generator's) and node keys (`node.json`, `gateway_key.json`) can be encrypted with a passphrase (`haruhi_wallet/keyfile.py`: scrypt, then AES-256-GCM). On mainnet they must be: a service refuses to write an unencrypted key there. On the testnet it is optional.

Turn it on for the box (the chain node holds no keys):

1. Make the passphrase folder inside `/root`, owned by uid 1000, which the services run as in their containers (a file only root can read stops every service at start): `sudo install -d -m 700 -o 1000 -g 1000 /root/haruhi-secret`, write the passphrase to `/root/haruhi-secret/passphrase` (8 characters or more, no other content, no newline), then `chown 1000:1000` and `chmod 400` it. `/root` itself stays root-only, so the folder can't be browsed from the host's own user, and the nightly backup never copies it. **Done on the box 2026-12-23** (a random 32-character passphrase).
2. In `.env`: `HARUHI_SECRET_DIR=/root/haruhi-secret` and `HARUHI_PASSPHRASE_FILE=/run/haruhi-secret/passphrase`. Every key-holding service mounts the folder read-only at `/run/haruhi-secret` (and so does `refill-jobgen.sh`).
3. `docker compose up -d`. Node keys are encrypted the first time each service starts (so is the chain's `sealer.json`, a wallet file, once written or encrypted). Wallet files are encrypted the next time they are written; to do it at once, run `python -m wallet encrypt --wallet /data/<file> --new-passphrase-file /run/haruhi-secret/passphrase` in each container.

`python -m wallet encrypt` also changes the passphrase of an encrypted file (the old one from `HARUHI_PASSPHRASE_FILE` or a prompt). The nightly backup holds the encrypted files: keep the passphrase offline next to the seed phrases, or the backup can't be opened. Without the passphrase file, a service stops at start with "is encrypted".

## DoS protection

**Live since 2026-11-29.** Layers, outside in:

1. **Cloudflare** proxies `gateway.haruhi.io` (orange cloud; SSL/TLS **Full (strict)**, Always Use HTTPS). Never turn on Under Attack mode, Bot Fight Mode or challenges for this hostname: miners and wallets can't solve them. Miner long-polls (25 s) fit under Cloudflare's 100 s limit.
2. **Edge VPS** accepts ports 80/443 only from Cloudflare's IP ranges (`deploy/edge/cloudflare-firewall.sh`; `--open` undoes it). Its Caddy (`deploy/edge/write-caddyfile.sh`) trusts only those ranges, takes the visitor's IP from `CF-Connecting-IP`, and overwrites `X-Forwarded-For` with it, so a client can't fake its IP. Rerun both scripts now and then to pick up new Cloudflare ranges.
3. **Home Caddy** (`deploy/home/Caddyfile`, built with the rate_limit module by `Dockerfile.caddy`) limits each visitor IP per minute: jobs (`/v1/jobs`) 30, miner polls 600, chain reads 120, everything else 240. Over the limit: 429 with `Retry-After`. It trusts client IPs only from the edge (10.8.0.1).
4. **Gateway** (`gateway/pull.py`): miners silent for 10 minutes give up their slot when the table is full; one IP may bring 20 new miner identities an hour; a new miner holds one job at a time until it has delivered 3; a miner that takes jobs and doesn't answer 3 times in 10 minutes is benched for 10 minutes. `/chain/blocks` returns at most 10,000 blocks. Per key, after the signature is checked (`gateway/ratelimit.py`, built 2026-12-06): 240 polls per miner key and 120 per validator key, each per minute (`MINER_POLL_RATE_PER_MIN`, `VALIDATOR_POLL_RATE_PER_MIN`; 0 turns one off). Results and votes are never limited.

Paid requests and chain transactions cost the sender burned coins, so flooding those is self-limiting.

**Accepted risk (decided 2026-11-29):** the VPS's IP was public before Cloudflare, so a flood aimed straight at it can still fill its link even though the firewall drops the packets. The edge stays on this IP; moving it is not planned. If such a flood happens: the home box and the chain are unaffected (they're only reachable through the tunnel), and the fix then is a new edge on a fresh IP (new VPS, `setup.sh`, update the WireGuard peer, point the proxied record at it).

**Later:** a second edge on another provider (WireGuard 10.8.0.3, add it to the home Caddy's `trusted_proxies`) behind a second proxied A record, or Cloudflare Load Balancing for health-checked failover.

## Testnet and mainnet side by side (plan, decided 2026-12-13)

After mainnet launches, the testnet keeps running as the place where every rule change goes first. Not built yet.

**What runs where:**

- **The frontier box runs mainnet,** with all its miners. Mainnet needs the 8B from height 1, and miner8b (12 threads) plus miner120b (12 threads, ~70 GB) already fill the 12-core, 123 GiB box. Testnet inference next to them would slow mainnet and blur its speed numbers.
- **The testnet keeps its chain, validators, gateway and Caddy** (about 270 MB in all). They go on a 1 GB VPS with `deploy/vps/` (preferred), or on the box as a second stack.
- **The testnet runs one small miner at most** (TinyLlama, 2–4 threads) so blocks keep coming. Outside miners carry the rest. Heavy testnet tests happen before launch or on another machine.
- **The two networks share no keys:** separate wallets, `.env` and `GATEWAY_ADMIN_KEY`. The different `POUW_MAGIC` keeps the chains from mixing. A testnet bug or break-in should never reach mainnet's wallets, which is the main reason to prefer the VPS.
- **Hostnames:** mainnet takes `gateway.haruhi.io`; the testnet gets its own name, such as `testnet.haruhi.io`.

**If the testnet stays on the box, these change first:**

| What | Today | Change |
|---|---|---|
| Compose project | `name: haruhi`, so volumes are `haruhi_*` | Second project name for the testnet (for example `haruhi-testnet`), in its own directory with its own `.env` |
| Published port | `${WG_IP}:8088` | Testnet on another port, such as 8089 |
| Edge Caddy | `write-caddyfile.sh DOMAIN` writes a single site to `HOME_WG_IP:HOME_PORT` | Write both sites: mainnet to 8088, testnet to 8089 |
| `refill-jobgen.sh` | Names `haruhi_default`, `haruhi_miner-data` and `haruhi_jobgen-data` directly | Take the project name as a setting |
| `backup.sh` | Uses `COMPOSE_PROJECT_NAME`; local copies go to `~/haruhi-backups` | Separate backup directory per network |
| `healthcheck.sh` | Checks the compose project in its working directory; state in `~/.local/state/haruhi-health` | One timer per stack, with separate state directories and alert titles that name the network |
| systemd units | `haruhi-stack`, `-backup`, `-health`, `-refill` for one stack | A second set for the testnet |
| Outside check | The edge checks `gateway.haruhi.io/health` | Check both hostnames |

## Alternative: everything on one VPS

`deploy/vps/` runs the same stack (without a miner) directly on a VPS, with Caddy doing HTTPS. It needs 1 GB of RAM or more: the services use about 270 MB, plus Docker and the OS. Copy `.env.example` to `.env`, set `DOMAIN` and the keys, then run `docker compose up -d --build`.

## What is public, and why only that

Both layouts use the same routes (`deploy/caddy/routes.caddy`):

- **The gateway**
- **Chain reads:** `GET /chain/health`, `/chain/blocks`, `/chain/blocks/after`, `/chain/block/*`, `/chain/tx/*`, `/chain/wallet/*`, `/chain/htlc*`, `/chain/work/pending`, `/chain/work/committee`, `/chain/work/pool`, `/chain/work/judging`, `/chain/work/job/*`, `/chain/consensus`, `/chain/supply`, `/chain/bond/*`
- **Writes that prove themselves:** `POST /chain/tx/send` and `/chain/bond/send` (signed), `/chain/work/dispute` (carries signed votes), `/chain/work/reveal` (a miner's signed reveal)
- **For other gateways:** `POST /chain/work/relay` (only signed, paid work, once signed work is active), `/chain/work/hold` (needs the payer's signed job-bound payment) and `/chain/work/release` (needs the placing gateway's signature). Another operator's gateway points `CHAIN_URL` at its own node started with `UPSTREAM_URL=https://gateway.haruhi.io/chain`: that node verifies every block itself and forwards its gateway's work here.
- **For other sealers:** `POST /chain/blocks/announce` and `/chain/sync`. Both fetch only from peers the node already knows (`SEED_PEERS`, its upstream, peers it reached); any other URL needs the admin key. Every block is checked and fork choice decides.
- **The testnet faucet:** `/faucet/info`, `/faucet/challenge`, `/faucet/claim`.

The chain's other write endpoints stay private: `/work/submit` (a gateway's own work, before relay checks), `/connect`, `/rpc` (checks `RPC_PASSWORD`) and the HTLC writes.

## Publishing the miner image

Two images, each built and published by its own public repo:

- `ghcr.io/haruhi-io/haruhi-miner`, for outside miners ([JOIN.md](JOIN.md)), from [haruhi-io/haruhi-miner](https://github.com/haruhi-io/haruhi-miner).
- `ghcr.io/haruhi-io/haruhi-node` (chain, validators, gateway), from [haruhi-io/haruhi-node](https://github.com/haruhi-io/haruhi-node). Set `NODE_IMAGE=ghcr.io/haruhi-io/haruhi-node:latest` in `.env` to skip building it.
