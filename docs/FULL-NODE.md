# Run a full node

A full node downloads every block and checks it itself: signatures, the
validator draw for every job, payments, rewards, burns. It doesn't take our
word for anything. Today one node (ours) makes the blocks; every extra full
node run by someone else means the ledger no longer exists only on our
machine, and anyone can check, keep and later continue the chain. That is why
we want other people running them early.

It needs no coins, no sign-up and no model: about 1 GB of RAM, a few GB of
disk, and Docker or Python 3.12.

## How it works

The node runs as a **follower**: it never makes blocks. Every few seconds it
asks the sealing node (today `https://gateway.haruhi.io/chain`) for new
blocks and checks each one exactly as `/sync` does. Anything it can't verify
is refused and logged. It forwards new transactions and work to the sealing
node, so a wallet or a gateway can point at your node instead of ours.

A node only accepts the chain if it runs the same **consensus settings** as
everyone else (activation heights, bootstrap validators, checkpoints, fee
rules). The sealing node publishes them at `GET /consensus`. A follower
compares them with its own before it adopts any block and refuses to follow
if they differ, logging each difference (`CHECKPOINTS` may differ: you can pin
more or fewer blocks).

## With Docker

```sh
git clone https://github.com/haruhi-io/haruhi-node.git
cd haruhi-node/deploy/follower
python3 ../../scripts/consensus_env.py https://gateway.haruhi.io/chain > consensus.env
docker compose up -d
docker compose logs -f chain     # "followed https://gateway.haruhi.io/chain to height N"
```

Check it agrees with ours:

```sh
curl -s http://127.0.0.1:8332/health            # height, bestblockhash, "follows"
curl -s https://gateway.haruhi.io/chain/health  # same height and hash, give or take a block
```

## Without Docker

```sh
pip install -r requirements.txt
python3 scripts/consensus_env.py https://gateway.haruhi.io/chain > consensus.env
set -a; . ./consensus.env; set +a
UPSTREAM_URL=https://gateway.haruhi.io/chain CHAIN_DATA=data/follower/chain.jsonl.gz \
  UPNP=0 python3 -m chain.node
```

## When the settings change

A new activation height (a rule switching on) changes `/consensus`. Your node
compares once per run, so restart it after an announced change; with
different settings it logs the differences and adopts nothing. Run
`consensus_env.py` again, read the diff, and restart. Settings change only
with notice on haruhi.io; a change you weren't told about is worth asking
about before you accept it.

## After a testnet reset

A reset starts the chain again from block 0, and your node doesn't follow it
on its own. Two things stop it. Its saved chain shares only block 0 with the
new one, and a node never replaces more than 100 of its own blocks, so every
sync is refused ("peer chain forks … blocks back"). A reset usually changes
`/consensus` too, so the settings no longer match. Either way the log shows
`following … failed` and the height stops moving.

Resets are announced on the [Haruhi Discord](https://discord.gg/3xyjzrzSRB).
After one, update the code, delete the saved chain and fetch the settings
again. With Docker:

```sh
cd haruhi-node && git pull
cd deploy/follower
docker compose down -v           # deletes only this node's copy of the chain
python3 ../../scripts/consensus_env.py https://gateway.haruhi.io/chain > consensus.env
docker compose up -d --build
```

Without Docker, stop the node, `git pull`, delete the `CHAIN_DATA` file
(`data/follower/chain.jsonl.gz` in the example above), run
`consensus_env.py` again, load it, and start the node.

The node then checks the new chain from block 0. Compare `/health` with ours
as above.

## Peers

Besides its upstream, a node can keep in step with other nodes:

- `SEED_PEERS`: comma-separated node URLs to start from. For the testnet,
  `https://gateway.haruhi.io/chain`. The node says hello to each at start.
- Every `PEER_POLL_S` (30 s) the node asks each known peer for its tip and
  syncs when one is longer or carries more work. Known peers are the seeds,
  the upstream, and peers whose port this node reached (`/connect`, or the
  dial-back after a hello). A URL someone only claims is never fetched.
- A node that seals and sets `PUBLIC_URL` (how peers reach it) announces each
  new block to its peers (`POST /blocks/announce`), so they fetch it at once
  instead of at their next poll.
- Transactions, work, holds, reveals, disputes and hash-lock writes a node
  accepts are passed on to the peers that seal, once (`GOSSIP=0` turns this
  off). A job id fits in one block and a nonce is spent once, so a copy that
  arrives twice is refused, never applied twice.
- `/sync` takes a known peer without the admin key: every block is checked
  and fork choice decides. Any other URL, and `/connect`, need `CHAIN_ADMIN_KEY`;
  with no key set, both are refused.
- A full sync refuses a peer that claims a height no valid chain can have
  reached yet (blocks are at least `BLOCK_INTERVAL_S` apart), before fetching
  anything else from it.
- A sealing node with `SEED_PEERS` seals nothing until its first round of
  polls is over and the syncs it started have finished (at most 5 minutes).
  A node that starts behind so catches up first instead of filling heights
  its peers already filled. A round where every peer is down still counts,
  so a lone node seals on.

## Run a sealing node

[`deploy/node`](../deploy/node/docker-compose.yml) is a whole node in one
stack: a chain node that seals, a gateway, and validators, behind Caddy with
the same public routes as `gateway.haruhi.io`. Nothing in it loads a model,
so it runs on a small machine (two cores and a few GB of RAM).

```bash
cd deploy/node
python3 ../../scripts/consensus_env.py https://gateway.haruhi.io/chain > consensus.env
cp .env.example .env        # SEED_PEERS, PUBLIC_URL, BIND_IP, keys
docker compose up -d        # add --profile validator to judge as well
```

- **Sealing.** The chain node prints its sealer key at start. Each address in
  the sealer set that this node seals for (a validator or a miner's payout
  address, [pouw.md](pouw.md) "Who seals") signs that key once with
  `python -m wallet authorize-sealer --sealer-key <key>`; put the output in
  `SEALER_AUTH`. Never let two nodes seal for one address: two blocks it
  signed at one height get it banned from sealing for a week.
- **Moving an address to another sealer key.** An address's sealer key can't
  be replaced while its registration is live and younger than
  `SEAL_ROTATE_AFTER_BLOCKS` (a day), unless the block that registers the new
  key carries the reveal that is due, which only the old key can give. So
  when you change keys, or move an address to another node, give the new
  node the old key as `SEALER_PREVIOUS_WALLET` (a copy of the old
  `sealer.json`, in the chain volume) and authorise the new key
  (`SEALER_AUTH`). Each address then moves to the new key the next time it
  seals, with no wait. Once the log shows every address registered with the
  new key, remove the setting and the old file. Without the old key the move
  waits out the day. A node that can't seal for an address yet says so once
  in its log. Never seal one address from two nodes: that is a double seal.
- **Validators** (`--profile validator`) run `python -m validator.pull`: every
  key in `VALIDATOR_WALLET` (wallet files in the validator volume,
  comma-separated; `file.json#label` for a key not labelled `validator`) long-polls this gateway and every one in `OTHER_GATEWAYS`,
  so it votes through whichever is up and needs no open port. It never
  creates a key. A key must judge from one place only: stop any other copy
  first, since two copies can sign two different votes for one job.
- **Reachability.** Caddy publishes plain HTTP on `BIND_IP:HTTP_PORT` (and
  `BIND_IP2` for a second network). Keep that on a private network, or put
  HTTPS in front; other nodes reach the chain at `http://<ip>:<port>/chain`,
  which is what `PUBLIC_URL` should say. Miners add the gateway to their
  comma-separated `GATEWAY_URL`.

## Run a public gateway

[`deploy/gateway`](../deploy/gateway/docker-compose.yml) is a public gateway
in one stack: a chain node that checks every block, a gateway, and Caddy with
automatic HTTPS for your domain. It seals nothing and loads no model, so a
small VPS runs it: two cores, 2 GB of RAM, and disk for the chain, which grows
by about 100 MB a day. (The chain node peaked at 330 MB in a first sync at
block 1,360, and old blocks stay on disk.) Askers pay the
miners from their own wallets; the gateway holds no coins, its own included.

1. Point your domain's DNS (A, and AAAA if you have IPv6) at the server and
   open TCP 80 and 443, plus UDP 443 for HTTP/3.
2. Configure and start it:

   ```sh
   git clone https://github.com/haruhi-io/haruhi-node.git
   cd haruhi-node/deploy/gateway
   python3 ../../scripts/consensus_env.py https://gateway.haruhi.io/chain > consensus.env
   cp .env.example .env     # DOMAIN, and a GATEWAY_ADMIN_KEY
   docker compose up -d     # the first start builds Caddy, a few minutes
   docker compose logs -f chain
   ```

3. Check it from another network:

   ```sh
   curl https://gateway.example.org/health          # "chain_work_height" matches ours
   curl https://gateway.example.org/chain/health    # same height and hash as gateway.haruhi.io
   curl https://gateway.example.org/v1/models
   curl -X POST https://gateway.example.org/chain/rpc   # must be 404 "not public"
   ```

What it does:

- **The chain node** starts from `SEED_PEERS` (both of our gateways by
  default), checks every block, and passes the work, holds and transfers this
  gateway takes on to the nodes that seal, so its jobs land in the one chain.
  It asks its peers for new blocks every 30 seconds (`PEER_POLL_S`), so at
  first it can run up to that far behind. Sealing nodes announce blocks only
  to peers they know: once we add your `https://<domain>/chain` to our nodes'
  `SEED_PEERS` ([tell us](#tell-us)), they announce each new block to
  it. If one of our gateways is down it keeps in step through the other.
- **The gateway** places jobs with the miners connected to it, collects
  signed votes from the validators the chain drew for each job, and refuses
  payers and miner payouts on OFAC's SDN list (refreshed daily,
  `SANCTIONS_REFRESH_HOURS`). The admin key is for blocking abusive payers.
- **Caddy** publishes only the public routes ([`deploy/caddy/routes.caddy`](../deploy/caddy/routes.caddy)),
  with the same per-IP limits as ours. It sees each visitor's own IP and
  trusts no forwarding header. Behind Cloudflare's proxy or a tunnel, use the
  tunnel listener below instead, or every visitor shares one limit.
- **Validating** (optional): with a bonded key ([JOIN.md](JOIN.md) "Judge
  other miners' work"), `docker compose --profile validator up -d` judges
  through this gateway and the ones in `OTHER_GATEWAYS`.

**Miners and validators have to reach your gateway.** A job needs its miner
and the validators the chain drew for it connected to the gateway that placed
it. Until they are, a paid request answers 503 `validators_unavailable` and
nothing is spent. So [tell us](#tell-us) the URL: we add it to the validators
we run and to the public gateway list, and miners add it to their
comma-separated `GATEWAY_URL` ([JOIN.md](JOIN.md)). Then check one paid
request end to end:

```sh
python -m wallet pay --gateway https://gateway.example.org --label <yours> \
  --model tinyllama-1.1b-q4 --max-tokens 50 "Say hello."
```

Let `pay` check against the gateway's own chain, its default: a `--chain` node
one block ahead of your gateway gets a 409 ("read the tip again and retry"),
and nothing is spent. A miner new to the chain can't take encrypted prompts
(`--seal`) until its first job is in a block; until then the wallet refuses
to sign, with "no miner with work on chain".

What you decide as its operator (what you log, whom you block, your terms,
`TERMS_VERSION`, `TERMS_URL`, and where you serve) is yours:
[LOGGING-POLICY.md](LOGGING-POLICY.md). This stack doesn't geo-block: a
server reached directly gets no location from Cloudflare. A gateway behind
Cloudflare can use `deploy/caddy/geoblock.caddy` through the tunnel listener
below.

### A gateway on a node you already run

A gateway (`python -m gateway.app`) with `CHAIN_URL` set to your own node
verifies the chain through it, while its work still lands in the one chain.
[`deploy/node`](../deploy/node/docker-compose.yml) runs one next to a
sealing node; without Docker, see [VPS.md](VPS.md).

### A public gateway behind a tunnel

`deploy/node` already runs a gateway behind Caddy. To make it public without
opening a port, point a tunnel on the same machine at its tunnel listener,
`127.0.0.1:8091` (`TUNNEL_PORT`). With Cloudflare's `cloudflared`, add to the
tunnel's `config.yml`, above the catch-all rule:

```yaml
  - hostname: gateway.example.org
    service: http://127.0.0.1:8091
```

then `cloudflared tunnel route dns <tunnel> gateway.example.org` and restart
cloudflared. The listener:

- takes the visitor's IP from Cloudflare (`CF-Connecting-IP`), so the per-IP
  limits (`deploy/caddy/ratelimit.caddy`, the same as our gateway's) see each
  visitor;
- turns away the places in `deploy/caddy/geoblock.caddy` with 451. Regions
  such as New York need "Add visitor location headers" on in Cloudflare
  (Rules > Settings > Managed Transforms); check with
  `curl https://gateway.example.org/edge/geo`;
- serves only the public routes (`deploy/caddy/routes.caddy`).

The gateway fetches OFAC's SDN list every day (`SANCTIONS_REFRESH_HOURS`) and
refuses payers on it. Publish only the tunnel listener: it trusts whoever
connects to it to name the visitor, which is why compose binds it to loopback.
The first `docker compose up` builds Caddy with the rate-limit module, which
takes a few minutes.

## Tell us

If you run one, tell us (`contact@haruhi.io`) with the network it's on and
whether it's reachable. We count independent nodes in public. Only the count and
the networks are published, not who runs them, unless you want to be named.

## Limits today

- A follower that only fell behind fetches and checks just the new blocks
  (`/blocks/after`). After a fork, or from an upstream without that route, it
  fetches and re-checks the whole chain. Blocks are fetched 100 at a time,
  and a first sync checks and stores each page before it asks for the next.
- The block log grows by about 70 KB for a block with jobs, so roughly 100 MB
  a day at one a minute. The last 256 blocks are also kept in memory
  (`BLOCKS_IN_MEMORY`); older ones are read from the log when asked for. A
  node without `CHAIN_DATA`, or on Windows without Docker, keeps them all in
  memory: about 190 MB a day.
- Followers don't make blocks. Sealing is open to the sealer set
  ([pouw.md](pouw.md) "Who seals"; [`deploy/node`](../deploy/node/docker-compose.yml)
  above), so a follower's value is an independent, verified copy of the
  ledger that anyone could continue from.
- A follower doesn't forward hash-lock writes; send them to a sealing node.
- Writes are passed on one hop, to the sealing peers a node knows. Until
  every sealer knows every other (a seed list they all share), one that
  isn't known can miss them.
