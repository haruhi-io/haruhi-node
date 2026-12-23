#!/bin/sh
# Testnet only: move the frontier miners' earnings into the job generator's
# funding account.
#
# The job generator pays for its jobs from its own wallet (the jobgen-data
# volume), and with the adaptive burn floor those jobs burn
# about one block reward per block. The miners here earn the reward plus half
# of every fee, but into the miner wallet. So this moves the miner wallet's
# balance above a reserve into the generator's `jobgen` account, which tops
# up its paying accounts itself. Run every 5 minutes by
# systemd/haruhi-refill.timer.
#
#   REFILL_MIN_COINS      move when the miner wallet holds more (default 500).
#                         Also move when it holds less, down to the reserve,
#                         if no generator account can pay for a job, and pay
#                         one short job so that transfer has a block to confirm in.
#   REFILL_RESERVE_COINS  leave this much behind (default 100)
#   FAUCET_ADDRESS        the testnet faucet's address (its log prints it). When
#                         set, a run where the generator can pay first tops the
#                         faucet up to FAUCET_TARGET_COINS (default 500).
#   JOBGEN_MAX_TOKENS, JOBGEN_MODEL, JOBGEN_MAX_COINS
#                         same knobs as the generator, so "can pay" means a
#                         job it would actually send. Read from .env when unset.
set -eu
cd "$(dirname "$0")"

network=$(sed -n 's/^NETWORK=//p' .env | tail -1)
if [ "${network:-testnet}" != "testnet" ]; then
  echo "refill-jobgen: testnet only (NETWORK=$network)" >&2
  exit 1
fi

setting() { sed -n "s/^$1=//p" .env | tail -1; }
# Encrypted wallets (VPS.md "Encrypted keys"): the same passphrase folder as the services.
secret_dir="${HARUHI_SECRET_DIR:-$(setting HARUHI_SECRET_DIR)}"
secret_dir="${secret_dir:-/run/haruhi-no-secret}"

docker run --rm --network haruhi_default -v haruhi_miner-data:/data \
  -v haruhi_jobgen-data:/jobgen:ro \
  -v "$secret_dir":/run/haruhi-secret:ro \
  -e HARUHI_PASSPHRASE_FILE="${HARUHI_PASSPHRASE_FILE:-$(setting HARUHI_PASSPHRASE_FILE)}" \
  -e NETWORK=testnet \
  -e REFILL_MIN_COINS="${REFILL_MIN_COINS:-500}" \
  -e REFILL_RESERVE_COINS="${REFILL_RESERVE_COINS:-100}" \
  -e FAUCET_ADDRESS="${FAUCET_ADDRESS:-$(setting FAUCET_ADDRESS)}" \
  -e FAUCET_TARGET_COINS="${FAUCET_TARGET_COINS:-$(setting FAUCET_TARGET_COINS)}" \
  -e JOBGEN_MAX_TOKENS="${JOBGEN_MAX_TOKENS:-$(setting JOBGEN_MAX_TOKENS)}" \
  -e JOBGEN_MODEL="${JOBGEN_MODEL:-$(setting JOBGEN_MODEL)}" \
  -e JOBGEN_MAX_COINS="${JOBGEN_MAX_COINS:-$(setting JOBGEN_MAX_COINS)}" \
  -e JOBGEN_ACCEPT_TERMS="${TERMS_VERSION:-$(setting TERMS_VERSION)}" \
  -e GATEWAY_URL="${GATEWAY_URL:-http://gateway:8080}" \
  -e CHAIN_URL="${CHAIN_URL:-http://chain:8332}" \
  "${MINER_IMAGE:-haruhi-miner:local}" python -m wallet.refill
