# Blocks without jobs

**Status:** built 2026-12-21. A consensus change: it lands with the next
testnet reset and applies from genesis, with no switch height.

Until this change, a block needed at least one job. With no paid queries
there were no blocks, and with no blocks nothing moved: transfers stayed
unconfirmed, swap locks never reached their expiry, disputes and unbonding
never finished. The testnet stopped this way for a day in December 2026,
when the job generator ran out of coins.

Now a node seals a block every minute whether or not jobs are queued. A
block without jobs mints nothing. It confirms whatever transactions are
waiting, and it moves every deadline that counts blocks.

Making that safe takes more than dropping the "at least one job" rule. A
block without jobs costs nothing to make, so anything that counted blocks
as a measure of work or of time passing had to be looked at again.

## The rules

**Consensus** (every node checks these, in `chain/node.py` `_link_ok`):

1. A block's work list may be empty. Its work root is the root of the empty
   list.
2. A block without work has exactly one coinbase, worth 0, with no outputs.
   One that mints anything is invalid.
3. A block with work mints the schedule's reward at its **work height**,
   which is the count of blocks with work up to and including it. Blocks
   without jobs don't count. Reward by work still applies: a block with less
   than the median work mints its share.
4. The bootstrap is counted the same way. Jobs may be unpaid until work height
   `FEE_REQUIRED_FROM_HEIGHT`, so a quiet launch can't use up the free blocks.
   Once nobody holds coins and the bootstrap is over, the chain could never
   start again.
5. The burn floor's median is taken over the last `BURN_FLOOR_WINDOW_BLOCKS`
   blocks **with work**.
6. Validator weight is the work over the last `VALIDATOR_WINDOW_BLOCKS`
   blocks **with work**.
7. Everything else is unchanged: at most one block per `BLOCK_INTERVAL_S`,
   transactions checked as before, deadlines counted in blocks.

**Fork choice** (which valid chain a node adopts from a peer or its
upstream, in `_sync_from`):

- The chain with **more work units** since the point where the two split
  wins, whichever is longer.
- A chain that holds our tip and adds blocks on top of it is taken when it
  is longer. Nothing of ours is replaced, so this is how a node keeps up
  with a sealer's blocks without jobs.
- A fork with the same work is refused, however long it is. The one
  exception is a follower and its `UPSTREAM_URL`: there a longer same-work
  fork is taken. The upstream is the follower's only source, and if it
  re-seals heights the follower already holds (restored from a backup,
  re-synced, log tail lost), refusing would strand the follower. Past
  `MAX_REORG_BLOCKS`, it would be stranded for good. A lighter chain is
  never taken, from anyone.
- Work counts only from `SIGNED_WORK_FROM_HEIGHT` on. Before it, a job's
  work units are the gateway's word and nothing checks them, so a made-up
  entry could claim any amount. There, only a chain that extends ours is
  taken.
- The reorg limit (`MAX_REORG_BLOCKS`) and checkpoints apply as before.

**Node policy** (each operator's choice, not consensus):

- `SEAL_EMPTY_BLOCKS` (default on): seal a block every interval even with
  no job queued. Off restores the old behaviour, where a block seals only
  with a job.
- A heartbeat block with nothing in it isn't logged, so the log isn't
  filled with one line a minute.

## Two counters

The chain now keeps two counts, and each rule uses the one that fits it.

| Counts every block (time) | Counts only blocks with work (economics) |
|---|---|
| Swap lock expiry (`HTLC_MIN_BLOCKS`, `HTLC_MAX_BLOCKS`) | Emission schedule (`HALF_LIFE_BLOCKS`, the tail) |
| Dispute window, unbonding delay | Bootstrap (`FEE_REQUIRED_FROM_HEIGHT`) |
| Held pay, spot-check reveal deadlines | Burn floor median (`BURN_FLOOR_WINDOW_BLOCKS`) |
| Committee seed age (`COMMITTEE_SEED_MAX_AGE`) | Validator weight (`VALIDATOR_WINDOW_BLOCKS`) |
| Finality (`MAX_REORG_BLOCKS`), checkpoints, activation heights | Fork choice (total work) |

The left column is the point of the change. With a sealer up, N blocks take
about N minutes, so a swap refund, a dispute deadline or an unbonding delay
ends when its length says it will. Before, a quiet chain could stretch any of
them without limit.

The right column is what blocks without jobs must not move. Each case and
what would have gone wrong:

- **Burn floor.** The floor is `reward / median work per block`. If more
  than half the window were blocks without jobs, the median would fall to 0.
  The floor would then become a whole block reward per work unit, and under
  reward by work a single tiny job would mint the full reward.
- **Validator weight.** A quiet month would age everyone's work out of the
  pool. Judging would fall back to the bootstrap validators exactly when the
  network was weakest.
- **Emission.** If blocks without jobs used up the schedule, every quiet
  minute's reward would be skipped for good, and the half-life would become a
  fixed ~146 days of wall time. Counted by work height, supply follows
  [tokenomics.md](tokenomics.md) exactly, as it did before this change, when
  a quiet minute simply made no block.
- **Bootstrap.** See rule 4 above.

## Why fork choice had to change

Before, a node adopted any valid chain that was longer than its own. That
was safe only because every block needed work that a committee drawn by the
chain had signed, which cost something to make.

Blocks without jobs cost nothing. A chain made only of them grows by one
block a minute, plus up to `MAX_BLOCK_FUTURE_S` (120 s) of blocks dated
ahead. So under the old rule:

- Anyone could fork from up to `MAX_REORG_BLOCKS` back, seal one empty block
  a minute, end a block or two longer than the real chain, and replace it.
  Every transfer in the replaced blocks would be undone, which is a free
  double spend.
- Two honest sealers would each seal their own block every minute. Neither
  chain is ever longer, so the two never join.

Comparing work closes the first. A block without jobs adds nothing to a
chain's work, so a run of them can't outweigh a chain that has work in it,
and the same-work case keeps the node's own chain. Replacing a chain now
means doing more paid, committee-signed work than it holds, the same cost the
burn floor already sets.

The second is not solved here. Deciding who may seal which height is the
open "one block producer" problem ([pouw.md](pouw.md)). This change only
makes sure blocks without jobs don't make it worse.

Transactions confirmed only in blocks without jobs are as final as the
node's own chain. Nobody can replace them with a free fork, but they gain no
work-weighted protection until a block with work lands on top of them.
Finality after `MAX_REORG_BLOCKS` confirmations still applies.

## Sync past 10,000 blocks

At one block a minute, a chain passes the 10,000 blocks `/blocks` serves per
request within a week. A peer sync read only one page and then refused the
chain, because its first block wasn't genesis. Sync now pages back with
`before` until it reaches genesis. Since 2026-12-22 a node that only fell
behind fetches just the new blocks (`/blocks/after`) and checks them against
its own state. Only a fork needs the whole chain ([FULL-NODE.md](FULL-NODE.md)
"Limits today").

## What else changed

- `/health` reports `work_height` and `chain_work`. A follower fetches when
  the upstream is longer or has more work, since a shorter chain can win.
- `/work/pending` reports `next_work_height` and `fees_required`. The gateway
  uses `fees_required` to decide whether a job is a free bootstrap job.
- `/supply` reports `work_height`. `scheduled_atoms` is the schedule up to
  it, and `next_block_reward_atoms` is the most the next block with work can
  mint.
- The gateway's `/health` reports `chain_work_height`. The home box's alert
  for jobs not landing watches it, since the height now moves every minute
  regardless.
- The frontier tracker's drills count blocks **with jobs**. A sealer that is
  up but gets no work through doesn't pass.

## Costs

- **Storage:** about 1,440 more small blocks a day when the chain is quiet.
  A heartbeat block with nothing in it is a few hundred bytes, so about
  0.5 MB a day.
- **The explorer** shows many blocks with no jobs. Their summaries have
  `work_count` 0.
- **Nobody is paid to seal them.** Fees are burned and the coinbase is 0. A
  sealer runs anyway; the cost is negligible.

## Rollout

Every node must run this code together: a block without jobs is invalid to
an older node. Like other consensus changes before launch, it ships with a
testnet reset and is active from genesis. Keep `SEAL_EMPTY_BLOCKS` on for the
sealing node. Followers don't seal, so the setting doesn't affect them.

Tests: `tests/test_blocks_without_jobs.py`.
