# Wallet & addresses

Haruhi uses its own address format. Bitcoin and Litecoin addresses are a different encoding.

## One copy: haruhi-wallet

Keys, addresses, seed phrases, HD derivation, wallet files (and their
encryption) and signed transfers live only in the open-source repo
`haruhi-io/haruhi-wallet` (local folder `../haruhi-wallet`), package
`haruhi_wallet`. This repo and the `haruhi-miner` image install a release of it,
pinned by URL and SHA-256 in `requirements.txt` and
`deploy/miner-repo/requirements.txt`. pip refuses any other file. The chain
verifies transfers with that same code.

`wallet/` here keeps only what runs next to a node or a miner: self-pay
(`selfpay.py`), the local proxy, bonds, HTLC swaps, refills, terms and the
`python -m wallet` CLI.

Cold storage is `haruhi-wallet cold` on a machine that stays offline: it creates
a seed phrase, checks a paper backup, or signs a transfer. It writes no wallet
file and opens no network connection.

**To change that code:**

1. Change it in `../haruhi-wallet`, with tests there. While working, `pip install -e ../haruhi-wallet` into this repo's venv so both test suites run against your edits.
2. Bump the version, build the wheel from a clean copy (no stale `build/`), and write `dist/v<version>/SHA256SUMS` and `RELEASE_NOTES.md`.
3. Push and tag `haruhi-wallet`, and attach the wheel and `SHA256SUMS` to the GitHub release.
4. Update the URL and hash in both requirements files, then sync and rebuild the miner image.

A change to derivation, address encoding or the signing payload is consensus:
it waits for a testnet reset. The public repo is checked against fixed vectors
in `../haruhi-wallet/tests/vectors.json`. The haruhi.io `/network` page links
the repo and shows one of these vectors.

## Format

- Algorithm: **Ed25519 and ML-DSA-65 together** (a hybrid; ML-DSA-65 is FIPS 204, the lattice scheme once called Dilithium3). Every key is a pair, every signature is one Ed25519 signature followed by one ML-DSA-65 signature, and it is valid only if both are. Forging one takes breaking both:
  - a quantum computer breaks Ed25519 (Shor's algorithm, which also breaks the ECDSA and Schnorr signatures Bitcoin uses) but not ML-DSA;
  - a flaw in lattice cryptography, which is much younger, would break ML-DSA but not Ed25519.
- Address: Bech32m, version 1, of the full 32-byte SHA-256 of the public key (the Ed25519 key followed by the ML-DSA-65 key). A 256-bit hash keeps 128 bits of strength against a quantum search. The prefix depends on the network:

| Network | `NETWORK=` | Address prefix | BIP-44 coin type |
|---|---|---|---|
| Mainnet | `mainnet` | `haruhi1p…` | 1031 (SLIP-0044, pending registration) |
| Testnet | `testnet` | `testhrh1p…` | 1 (shared by all testnets) |
| Regtest (default) | `regtest` or unset | `testhrh1p…` | 1 |

- 1 coin = 100,000,000 atoms

| | Ed25519 + ML-DSA-65 (now) | Ed25519 alone (first testnet) |
|---|---|---|
| Private key | 32-byte seed | 32-byte seed |
| Public key | 32 + 1,952 = 1,984 bytes | 32 bytes |
| Signature | 64 + 3,309 = 3,373 bytes | 64 bytes |
| Address | 66 characters on mainnet | 45 characters |

One 32-byte seed makes both keys, side by side: the ML-DSA-65 seed is `sha256("haruhi-ml-dsa-65-v1|" + seed)` and the Ed25519 seed is `sha256("haruhi-ed25519-v1|" + seed)`. Neither comes from the other, so a leak of one half's secret says nothing about the other. Both halves sign `"haruhi-sig-v1|" + sha256(public key) + message`, where the public key is the whole pair, so neither half is a valid signature under any other pair of keys, or as a plain Ed25519 or ML-DSA signature of the message ([haruhi_wallet/keys.py](https://github.com/haruhi-io/haruhi-wallet/blob/main/haruhi_wallet/keys.py)).

A signed transfer is therefore about 10.7 kB of hex instead of about 200 bytes. The same holds for everything else a wallet key signs: validator votes, bonds, miner authorisations, swap locks. The ML-DSA half is hedged, as FIPS 204 recommends, so signing one transfer twice gives two different signatures and two different txids; both are valid, and the nonce lets only one of them into a block.

**Only these hybrid keys have an address.** An ML-DSA-65 key alone has none. The Ed25519 addresses of the first testnet (`testhrh1q…`, version 0) are rejected by every process, and wallet files that hold such keys are refused with a message. Their seed phrase still works: `restore` it into a new file to get the post-quantum accounts.

**Needs `cryptography` 51 or newer** (it brings ML-DSA from OpenSSL). A chain node on an older version refuses to start, and a wallet refuses to sign, instead of treating signatures it cannot check as bad.

### The rest of the network

Nothing in Haruhi depends on a signature or key exchange a quantum computer breaks:

- **Node identity keys** (`shard/transport.py`): the key a miner signs its receipts and pull requests with, and the gateway's key, are the same hybrid. A `node_id` is the public key in hex (3,968 characters); a miner id is still `m-` plus its first 16.
- **Sealed prompts** (`proto/sealing.py`) and **encrypted node links** (`shard/transport.py`) use X25519 and ML-KEM-768 together (FIPS 203). Both secrets go into the key, so what is recorded today stays secret from a future quantum computer, and stays secret today even if ML-KEM turned out to have a flaw.
- So signatures and encryption follow one rule: an old scheme and a post-quantum one together, safe while either holds.
- Hashes (SHA-256, HMAC-SHA512) and ciphers (ChaCha20-Poly1305, AES-256-GCM) are unchanged: a quantum computer only halves their strength, which leaves 128 bits.

The one exception is outside Haruhi: in a **Bitcoin swap** (the haruhi-swap tool) the Bitcoin side signs with Bitcoin's own secp256k1 keys. Only Bitcoin can change that. The Haruhi side of the swap is signed with the hybrid.

## Seed phrase

A new wallet gets a 24-word **BIP-39** seed phrase. Accounts are derived from it with **SLIP-0010** (the hardened-only version of BIP-32) at `m/44'/<coin type>'/<account>'`: one key per account. Every step is hardened, so every step has a `'`. The account's key seed is the 32 bytes SLIP-0010 gives for the path; both halves of the key come from it as described under "Format".

The seed phrase itself is safe from a quantum computer: the path from words to keys uses only hashes (PBKDF2, HMAC-SHA512, SHA-256).

- `python -m wallet create` prints the phrase **once**, the first time. Write it down.
- `python -m wallet seed` shows it again.
- `python -m wallet restore --accounts 3 --wallet data/restored.json` rebuilds accounts 0–2 from the phrase. It asks for the phrase at a prompt unless you pass `--phrase`, which would leave it in your shell history.

Wallet files from the first testnet (file versions 1 and 2) are refused: their keys are Ed25519 and have no valid address any more. The current file version is 3.

A wallet file records its network, and opening it under a different `NETWORK` is refused (testnet and regtest count as the same).

## Create an address

```powershell
$env:PYTHONPATH = "."
pip install "cryptography>=51"
python -m wallet create --label miner
python -m wallet address --label miner
python -m wallet list
python -m wallet validate testhrh1...
```

Wallet file: `data/wallet.json`. The seed phrase and keys are in **plaintext**: fine for testnet, not for real coins.

## Mine to your address

```powershell
$env:MINER_ADDRESS = (python -m wallet address --label miner)
$env:CHAIN_URL = "http://127.0.0.1:8332"
# run chain.node + gateway / submit_pouw_block.py
python -m wallet balance --label miner --chain http://127.0.0.1:8332
```

Chain endpoints:

- `GET /wallet/balance/{address}`
- `GET /wallet/richlist`

## Send coins (signed transfer)

Transfers are account-model, signed with Ed25519 + ML-DSA-65, nonce-ordered. Fees are **burned**.
They sit in the mempool until the next PoUW block includes them.

```powershell
# after mining some coins to `alice`
python -m wallet create --label bob
python -m wallet send --label alice --to bob --coins 0.01 --fee-atoms 1000 --chain http://127.0.0.1:8332
# mine another PoUW block so the transfer confirms
python -m wallet balance --label bob --chain http://127.0.0.1:8332
python -m wallet history --label alice --chain http://127.0.0.1:8332
```

`--memo "deposit 4471"` attaches up to 64 printable ASCII characters the receiver sees in its history (an exchange's deposit tag, an invoice number). It is signed with the transfer and public on chain.

Chain API:

- `POST /tx/send` — broadcast signed tx
- `GET /tx/mempool` (in admission order, `limit` up to 500; `queued`, `bytes` and `max_bytes` say how full the queue is without sending it)
- `GET /wallet/nonce/{address}`
- `GET /wallet/history/{address}` (newest first, `limit` up to 500)
- `GET /tx/{txid}`: one transaction or settled work event, confirmed (with its block, `confirmations` and `final`) or pending (`confirmations` 0)
- `GET /block/{height or hash}`: one block, with each entry's id in `txids`, its `confirmations` and `final`
- `GET /supply`: coins that exist now (`exists_atoms`: spendable plus locked in swaps, deposits and held mining pay), the most the schedule allows (`scheduled_atoms`), what the coinbases actually minted (`minted_atoms`; less once a block carries under the median work, [tokenomics.md](tokenomics.md) "Reward by work"), the part never issued (`unminted_atoms`) and what was burned (`removed_atoms` = minted − exists), all in atoms (1 HRH = 10^8)
- `GET /blocks?summary=true&before=N`: small per-block summaries, newest first, for paging back

The read routes are public through the gateway at `https://gateway.haruhi.io/chain/...`;
the block explorer at haruhi.io/explorer reads them.

### Finality

**A block is final after 101 confirmations** (`MAX_REORG_BLOCKS` + 1), or once it is at or
below a checkpoint the node holds. `final: true` on `/tx` and `/block` says so, and
`GET /consensus` publishes the rule under `finality`. Blocks come at most one a minute
and only when there is work, so 101 confirmations take at least 101 minutes.

Why it holds: a node adopts another chain only if it is longer, fully valid, and replaces
at most `MAX_REORG_BLOCKS` (100) of the node's own blocks. A block with 101 confirmations
would take a 101-block reorg to replace, which every node refuses. `MAX_REORG_BLOCKS` is a
consensus setting, compared like the others, so every node uses the same depth.

Before that depth a transaction can still move. If a reorg replaces its block, its balance
change is undone and the transaction goes back to the mempool, if it is still valid on the new
chain (as in Bitcoin). It confirms again in a later block, with a new height and
confirmation count. Work in a replaced block goes back in the queue too, with its payment.

What it does not cover: a brand-new node with no chain of its own adopts the longest
valid chain it is shown, so it relies on its checkpoints (`CHECKPOINTS`, [FULL-NODE.md](FULL-NODE.md)).
For a deposit, wait for `final: true`; for a small amount, fewer confirmations may do,
at the risk that a reorg moves it.

An encrypted wallet file: `python -m wallet encrypt` (scrypt, then AES-256-GCM). Commands then ask for the passphrase, or read it from the file named in `HARUHI_PASSPHRASE_FILE`. On mainnet a wallet can't be written unencrypted.

## Moving to mainnet

Nothing moves from the testnet to mainnet. No balance carries over, and no wallet file either. When mainnet starts, each user makes a new mainnet wallet. No update does it for them, and the wallet has no switch that re-points an open wallet at the other network.

- **A wallet file belongs to one network.** The file records the network it was made on, and opening it under another `NETWORK` is refused (see "Seed phrase"). A testnet file stays a testnet file.
- **Make a new wallet with a new phrase:** `NETWORK=mainnet python -m wallet create`. Mainnet requires a passphrase (see "Send coins"), so the wallet asks for one. The testnet phrase would work, because mainnet uses coin type 1031 and so derives different keys from the same phrase. But testnet phrases sat in plaintext files and in copied test setups. Treat them as exposed and don't put real coins behind one.
- **Keep the testnet wallet if you like.** The testnet keeps running after launch as the place rule changes go first. Its coins stay worthless.
- **Telling them apart.** Mainnet addresses start `haruhi1…` and testnet addresses `testhrh1…`. Every process refuses an address from the other network. Screens that show a testnet balance must label it as testnet, so nobody can sell testnet HRH to someone as the real coin.
- **No auto-update changes networks.** The miner image is tagged per network (`:testnet`, `:mainnet`), so updating a testnet miner, even automatically, keeps it on the testnet. Moving a miner is the user's own step ([JOIN.md](JOIN.md) "Stop or update").
- **If a screen ever offers a choice of network,** it picks which wallet file to open (one per network). It never converts or re-points the open wallet, and after launch it defaults to mainnet.

## Not included yet

- Hardware wallets (the derivation paths above are what a Ledger or Trezor app would use)
- Seed passphrase (the BIP-39 "25th word"; the code supports it, the CLI does not ask for one yet)
- Multi-input UTXO model (account model is intentional for v1)