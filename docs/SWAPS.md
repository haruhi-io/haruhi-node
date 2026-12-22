# Atomic swaps (HRH ↔ BTC)

**The swap tool moved on 2026-12-14** to its own public repository,
[haruhi-io/haruhi-swap](https://github.com/haruhi-io/haruhi-swap) (`haruhi-swap`
command, `haruhi_swap` package, built on haruhi-wallet). Its protocol, safety
checks, Bitcoin signing, Bitcoin Core helper, regtest scripts, tests and the
outside reviews are documented there. We run no board or market for swaps: the two sides agree terms between themselves and each runs
the tool.

What stays here is the on-chain half, which is a consensus rule of this chain.

## The chain's HTLC rules

One secret `s` and its hash `H = sha256(s)` lock coins on both chains. On this
chain (`wallet/htlc.py`, checked in `chain/node.py`):

| Transaction | Rule |
|---|---|
| **Lock** | The sender locks `atoms` for a recipient behind `H` (lowercase hex), until block `expiry_height`, 10 to 20,160 blocks ahead. More than the swap fee must be locked |
| **Claim** | Only the recipient, signed by them, with the secret, while the lock is open. Seeing the secret is useless to anyone else |
| **Refund** | Only the sender, signed by them, from `expiry_height`, if nobody claimed |
| **Release** | Only the recipient, signed by them, at any time: the coins go back to the sender at once (unwinds an abandoned swap) |

A lock settles once. In one block: claims, then releases, then refunds. The
block hash covers every transaction, and replay re-checks every lock, claim,
release and refund. Every one pays the burned transaction fee (at least
`MIN_TX_FEE_ATOMS`); claim and refund fees come out of the locked amount.

**Deadlines are block heights.** Blocks are at least 60 s apart, so "N blocks
from now" lasts at least N minutes. The sealer makes a block every minute
even with no jobs ([BLOCKS-WITHOUT-JOBS.md](BLOCKS-WITHOUT-JOBS.md)), so
while it runs, N blocks also take about N minutes. If the sealer itself
stops, the chain stalls, and a stall freezes both the refund and the claim.
That is harmless for the longer leg of a swap and dangerous for the shorter
one, so the HRH seller always locks first and for longer; the tool checks
that.

**Keep the client in step.** `haruhi_swap/htlc.py` in haruhi-swap is a copy of
`wallet/htlc.py`'s transaction builders. A change to these transactions'
signed fields or txids here must be made there too, in the same release.

Tests: `tests/test_htlc.py` (consensus).
