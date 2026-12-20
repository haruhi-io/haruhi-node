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

## Run a gateway on your node

A gateway (`python -m gateway.app`) with `CHAIN_URL` set to your follower
verifies the chain through your node, while its work still lands in the one
chain. Guide: [VPS.md](VPS.md); the decisions a gateway operator owns
(logging, blocking) are in [LOGGING-POLICY.md](LOGGING-POLICY.md).

## Tell us

If you run one, tell us (`contact@haruhi.io`) with the network it's on and
whether it's reachable. We count independent nodes in public. Only the count and
the networks are published, not who runs them, unless you want to be named.

## Limits today

- A follower re-checks the whole chain at each new block, and `/blocks`
  serves at most 10,000 blocks per request.
- Followers don't make blocks. Several block producers need a fork rule that
  isn't built yet, so for now
  the value of a follower is an independent, verified copy of the ledger
  that anyone could continue from.
- Hash-lock writes aren't forwarded; send them to a sealing node.
