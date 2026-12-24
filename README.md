# haruhi-node

The Haruhi chain node, validators and gateway. Website: [haruhi.io](https://haruhi.io).

Haruhi is a CPU-mineable coin where block work is useful LLM inference, not empty hashes (proof of useful work). This repo is what you need to check the chain yourself, or to run a network of your own.

| You want to | Use |
|---|---|
| Mine on the public testnet | [haruhi-miner](https://github.com/haruhi-io/haruhi-miner), or [docs/JOIN.md](docs/JOIN.md): one `docker run`, no ports to open |
| Hold and send coins | [haruhi-wallet](https://github.com/haruhi-io/haruhi-wallet) |
| Keep your own verified copy of the chain | [Run a full node](#run-a-full-node) below |
| Run a public gateway for the testnet | [Run a public gateway](#run-a-public-gateway) below |
| Run a whole network of your own | [Run your own network](#run-your-own-network) below |

**Testnet coins are worthless. Experimental software, provided as-is,** with no warranty of any kind. The testnet may break, stop, change or be reset at any time.

## Run a full node

A full node downloads every block and checks it itself: signatures, the validator draw for each job, payments, rewards and burns. It needs no coins and no model: about 1 GB of RAM, a few GB of disk, and Docker or Python 3.11+.

```bash
git clone https://github.com/haruhi-io/haruhi-node.git
cd haruhi-node/deploy/follower
python3 ../../scripts/consensus_env.py https://gateway.haruhi.io/chain > consensus.env
docker compose up -d
docker compose logs -f chain     # "followed https://gateway.haruhi.io/chain to height N"
```

Without Docker, and the full details: [docs/FULL-NODE.md](docs/FULL-NODE.md).

## Run a public gateway

A gateway on your own server, with its own full node and HTTPS: `deploy/gateway/`. It seals nothing and runs no model, so a small VPS with a domain name is enough.

```bash
cd haruhi-node/deploy/gateway
python3 ../../scripts/consensus_env.py https://gateway.haruhi.io/chain > consensus.env
cp .env.example .env     # DOMAIN, and a GATEWAY_ADMIN_KEY
docker compose up -d
```

Then tell us its URL (contact@haruhi.io), so validators and miners connect to it: steps, checks and what you decide as its operator are in [docs/FULL-NODE.md](docs/FULL-NODE.md) "Run a public gateway".

## How connections work today

Everything goes through a gateway. Blocks are sealed by a ranked set of sealing nodes, and full nodes sync from each other, checking every block. Users and miners connect only to gateways.

| Who | Connects to | Opens a port? |
|---|---|---|
| Someone asking a question | A gateway (`POST /v1/jobs`) | No |
| Miner | Dials out to a gateway and waits for work (`/v1/miner/poll`) | No |
| Validator in a miner | Same, for judging tasks (`/v1/validator/poll`) | No |
| Full node | Copies blocks from its peers over HTTPS | No |
| Gateway operator | Reachable on 80/443, either on their own IP or behind an edge VPS | Yes |

Anyone can run a gateway: one pointed at your own full node checks the chain itself, and its work still lands in the one chain.

## Run your own network

This runs a whole network of your own: chain, 3 validators and a gateway with HTTPS, on a Linux machine with Docker Compose v2. It's a separate chain from the public testnet, so give it its own network id. Miners anywhere can join it.

### On your own IP (the simple way)

The stack is in `deploy/vps/`. It needs 1 GB of RAM or more and a domain name, and works on a VPS or a machine at home.

1. Point an A record for your domain (say `gateway.example.com`) at the machine's public IP. At home, also forward TCP 80 and 443 on your router to the machine.
2. Configure it:

   ```bash
   cd deploy/vps
   cp .env.example .env
   python3 -c "import secrets; print(secrets.token_hex(4))"    # new POUW_MAGIC: your own network id
   python3 -c "import secrets; print(secrets.token_hex(24))"   # run twice: GATEWAY_ADMIN_KEY, RPC_PASSWORD
   ```

   In `.env`, set `DOMAIN`, `POUW_MAGIC`, `GATEWAY_ADMIN_KEY` and `RPC_PASSWORD`.
3. Start it: `docker compose up -d --build`. Caddy fetches the TLS certificate once DNS resolves.
4. Check it from another network:

   ```bash
   curl https://gateway.example.com/health
   curl https://gateway.example.com/chain/health          # chain height
   curl -X POST https://gateway.example.com/chain/sync    # must be 404 "not public"
   ```

5. Mine on it from any machine: the `docker run` from [docs/JOIN.md](docs/JOIN.md) with your URL in `GATEWAY_URL`.

Your IP is public in this layout. Miners open no ports either way: they connect out to your gateway, so your gateway sees their IPs, as any web server would.

### Optional: hide your IP behind an edge VPS

Run the network at home and put a small VPS in front of it. It takes two machines and more moving parts, so only do it if you're comfortable with WireGuard and a firewall.

```
users, miners ──HTTPS──▶ edge VPS (Caddy, public IP) ══WireGuard══▶ your box at home (no open ports)
```

1. Copy this repo to the box (without `models/` and `data/`), and the `deploy/edge/` folder to the VPS.
2. **Box:** `cd deploy/home && sudo bash setup-wireguard.sh` prints the box's WireGuard public key.
3. **VPS:** `sudo bash setup.sh gateway.example.com <box public key>` installs Caddy and WireGuard, opens only SSH, 80, 443 and 51820/udp, and prints the VPS IP and the edge's key.
4. **DNS:** point the domain's A record at the VPS, never at your home IP.
5. **Box:** `sudo bash setup-wireguard.sh <VPS IP> <edge public key>` should print `Tunnel up`.
6. **Box:** `cp .env.example .env`, set `POUW_MAGIC`, `GATEWAY_ADMIN_KEY` and `RPC_PASSWORD` as above, then `docker compose up -d --build`. The first build compiles llama.cpp, which takes about 10 minutes.
7. Check from outside with the same `curl` commands, and confirm the domain resolves to the VPS.

Full guide: [docs/VPS.md](docs/VPS.md).

## For developers

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export PYTHONPATH=.
python -m unittest discover -s tests -v
python -m chain.node                       # a local chain on 127.0.0.1:8332
```

Specs: [docs/pouw.md](docs/pouw.md) (jobs, votes, work root, coinbase), [docs/tokenomics.md](docs/tokenomics.md) (decaying emission with a permanent tail), [docs/validators.md](docs/validators.md), [docs/spot-checks.md](docs/spot-checks.md), [docs/sharding.md](docs/sharding.md), [docs/capacity-market.md](docs/capacity-market.md), [docs/SWAPS.md](docs/SWAPS.md), [docs/WALLET.md](docs/WALLET.md).

## License

Apache License 2.0. See [LICENSE](LICENSE). Model weights are not covered by this license: each model in `config/model_registry.json` keeps its own license.
