# Tokenomics

## Why emission does not stop at zero

A Bitcoin-style supply that decays to **zero block reward** is a poor fit for this network.

Mining here is proof of useful work: miners spend real CPU cycles, RAM, and electricity to run LLM inference. Those costs do not stop when emission stops. On a young chain, fees alone will not cover AI capacity, so a hard cap that zeroes rewards risks draining miners and taking the inference service down with the security budget.

**Chosen model:** a predictable emission schedule that keeps paying miners.

| Parameter | Value | Notes |
|-----------|-------|-------|
| Atom precision | 1 coin = 100,000,000 atoms | Same scale as Bitcoin satoshis |
| Initial block reward | 50 coins | The first block with work |
| Emission curve | Smooth per-block decay | No cliff halvings |
| Decay half-life | 210,000 blocks with work | Reward halves in continuous compound sense; blocks without jobs don't count |
| Tail emission | 0.5 coins / block forever | Pays AI miner margins |
| Soft narrative cap | ~21M coins from decay phase | Tail continues after |
| Fee burn | Enforced by consensus | Tx fees 100% burned (min 1000 atoms); each paid job burns ≥ a reward-tracking floor; the gateway burns ≥ 50% of a request's price |
| Premine | 0 | Fair launch |
| Founder allocation | 0 | Founder mines like everyone else |

## Emission formula

Let `R0 = 50` coins, `H = 210000` (half-life in blocks), `T = 0.5` (tail).

For work height `h >= 1` (the count of blocks with work up to and including
this one):

```
decay(h) = R0 * 0.5 ** ((h - 1) / H)
reward(h) = max(decay(h), T)
```

Once `decay(h) < T`, every block with work pays at most `T` forever (tail emission).

The curve is the one above, but it is **computed in integers**, never in
floating point: the reward is a consensus rule to the atom, and `pow` is not
correctly rounded and differs between libm implementations. At height 1,163,182
the value is `107541913.49999991…`, eight hundredths of a millionth of an atom
below a rounding boundary, so two nodes built against different C libraries
could have minted coinbases one atom apart and forked for good. Each whole
halving is a shift and the rest comes from a table of per-bit decay factors, so
every node gets the same integer. The values are unchanged from the floating
point schedule at every height, so nothing already sealed moved.

A block without jobs mints nothing and doesn't move `h`, so a quiet minute
leaves the schedule where it was ([BLOCKS-WITHOUT-JOBS.md](BLOCKS-WITHOUT-JOBS.md)).
Before blocks without jobs existed, a quiet minute made no block at all, so
the schedule is the same as before.

Reference implementation: [`chain/emission.py`](../chain/emission.py).

### Approximate supply

- Coins minted during pure decay (before hitting tail): on the order of **~15–21M** depending on when decay crosses `T`.
- After that, annual inflation from tail depends on block time. Consensus enforces at most one block per 60 s (`BLOCK_INTERVAL_S`; see [pouw.md](pouw.md) "Block production"), and minutes with no useful work mint nothing. So this is a ceiling:  
  `0.5 * 525600 ≈ 262,800 coins/year`.
- Relative inflation falls as supply grows; fee burn can push **net** inflation toward zero under heavy usage.

## Why not a 21M hard stop?

1. **AI costs keep going.** Inference demand does not follow halvings.
2. **The product is the inference.** Hash mining can limp on fees. An empty AI network cannot serve users.
3. **A fixed schedule that keeps paying miners.** Decay, then a tail, plus fee burn, keeps emission predictable while miners are paid for work.

## Fee burn (enforced)

- **On-chain tx fees** (transfers, locks, claims, refunds): **100% burned**, none to miners. Every tx carries at least `MIN_TX_FEE_ATOMS` (1000) ([chain/node.py](../chain/node.py)).
- **Paid inference jobs** (from work height `FEE_REQUIRED_FROM_HEIGHT`, default 1440: the 1,440th block with work, blocks without jobs not counted): each job's payment must burn at least `burn_floor_per_unit(h) * work_units`. The floor adapts to real traffic: `reward(h) / median work units per block` over the last 1,440 blocks with work ("The adaptive burn floor" below). See [pouw.md](pouw.md) "Paying for requests".
- **Gateway pricing:** the reference gateway prices each job at the burn floor for its work plus a tip for the miner, `MINER_TIP_BPS` of the floor (default 1000 = 10%). The payer's transfer burns the floor and pays the rest to the miner; a miner that asks more than the least price keeps the difference. Once the chain's own jobs are on, the tip rises to what they pay for the same computing, if that is more (DRAWN-JOBS.md "Part 4"; `MATCH_DRAWN_PAY=0` turns it off). The burn is about what the job's work mints, so a payer gives back the coins their job creates, and the miner earns that mint from the block reward plus the tip. The payer signs it from their own wallet; the gateway holds no coins.
- High inference volume increases burns, offsetting tail inflation.
- Net issuance ≈ `tail_emission - burned_fees` (can be negative in high-usage epochs).

## Pricing and the dollar

**Written 2026-11-28.** Fees are set in HRH only. Nothing in the chain or the gateway refers to USD, and there is no price oracle.

**Work units by model size.** Each output token counts as the model's `work_weight` work units, set in the registry by one rule: `round(sqrt(total parameters in billions))`, at least 1. The burn floor, the price and the miner's share of the block reward all scale with it, so a bigger model's token costs more and earns more. The square root keeps big models affordable: hosted APIs charge a 120B model a few times an 8B's price, not 15 times.

| Model | Weight |
|---|---|
| TinyLlama 1.1B | 1 |
| 8B (Qwen3-8B) | 3 |
| 13B | 4 |
| 32B | 6 |
| 72B | 8 |
| 120B (e.g. gpt-oss-120b) | 11 |

For a mixture-of-experts model the rule uses total parameters, not active ones: total sets the RAM a miner ties up, and that's the scarce resource.

**The adaptive burn floor (decided 2026-11-29).** Faking requests (paying your own miner to mint coins) is profitable while the burn per work unit is below `block reward / honest work per block`. So the chain measures the work itself:

```
floor/unit(h) = ceil(reward(h) / median work units per block over the
                1,440 blocks before h)        (BURN_FLOOR_WINDOW_BLOCKS)
```

- **Faking breaks even at best.** Fake work raises the median it is measured against, so the faker's burn grows as fast as its reward share.
- **Reward by work (decided 2026-12-21).** The floor alone left one gap: in a quiet minute with no honest work, a single tiny self-paid job makes a block on its own and, with a full reward, collects 50 HRH for a few units of burn. On the testnet a TinyLlama miner took about 37 HRH a block this way once the job generator could only afford small jobs. So from `REWARD_BY_WORK_FROM_HEIGHT` (0 = from genesis) a block mints `reward(h) × min(work units in it, median) ÷ median`, with the same median as the floor. Burn per unit is at least `reward ÷ median`, so a faker breaks even at best in every block, full or not. A block at or above the median mints the full reward, never more. Only once jobs must be paid (`FEE_REQUIRED_FROM_HEIGHT`): before that a job is free anyway. What a light block doesn't mint is never issued, so emission runs below the schedule while blocks are light; `/supply` shows it as `unminted_atoms`, apart from what was burned.
- **Median, not mean:** one giant block can't drag the floor down. Moving it takes inflating more than half a day of blocks, at full price each time.
- **Bootstrap:** until the window is full, empty slots count as `BURN_FLOOR_WORK_TARGET` (1,000 units, the testnet's level in 2026-11, when blocks carried ~100–1,350 units).
- **What it costs users:** together they burn about one block reward per block. Per token, that's expensive while demand is thin and cheap once it's heavy. On the testnet the job generator pays it from its own wallet, refilled from the frontier miners' own earnings (`deploy/home/refill-jobgen.sh`), so the coins go round.
- `/work/pending` on the chain shows the live floor, the median and how full the window is.

**What a request costs at the bootstrap level** (1,000 units per block, reward 50 HRH): the floor is 0.05 HRH per work unit, and the gateway charges that plus the miner's 10% tip (`MINER_TIP_BPS`), times the weight (2026-12-22; it was twice the floor before):

| | Weight 1 (TinyLlama) | Weight 3 (8B) | Weight 11 (120B) |
|---|---|---|---|
| Per output token | 0.055 HRH | 0.165 HRH | 0.605 HRH |
| A 96-token answer | ~5.3 HRH | ~16 HRH | ~58 HRH |

The burn is signed before the job runs, so it covers `max_tokens`, not the tokens the answer uses: ask for about as many as you need.

Prices scale with `1,000 / median work per block`: ten times the traffic, a tenth of the price per token. Miner asks (`PRICE_ATOMS_PER_1K`) are far below the floor, so every job pays it. `/v1/models` lists each model's `work_weight` and live `min_price_atoms_per_1k_tokens`.

**Trust, until validators sign:** the gateway computes work units, and the chain accepts them as attested. Once votes are signed, validators should check the weight against the pinned registry.

**In dollars** it's `HRH charged × HRH market price`, and there is no market price yet (testnet coins are worthless). With the adaptive floor, users together spend about one block reward per block, so the dollar cost of the network's whole output is roughly `50 HRH × HRH price` per minute early on, shared across however much work there is.

**Inflation.** USD inflation is not modelled. What moves the dollar price instead:

- **HRH's own price swings**, far larger than a few percent a year of USD inflation.
- **The floor falls on schedule.** It tracks the block reward, which halves every 210,000 blocks with work (~146 days if every minute has work) down to the 0.5 HRH tail: a 100× drop over roughly 2.7 years if every minute has work. Quiet minutes slow it down. So HRH-denominated prices fall over time, which can offset a rising HRH price. Nothing guarantees they balance.
- **The floor exists for security, not pricing.** It makes self-dealing (paying yourself for fake jobs to mint coins) cost as much as it earns, which is why it follows the reward and real traffic, not a dollar value.

**Decision: keep consensus priced in HRH.** A USD feed in consensus would make whoever runs it a trusted party. Gateways may quote customers in USD off-chain, converting at the market rate once one exists. The user still pays in HRH from their own wallet: the card/USDC front door was dropped on 2026-12-13.

## Fair launch rules

- No premine, ICO, or VC tranche.
- Genesis coinbase is unspendable (standard practice) or zero-value.
- Public announcement of start time; anyone may mine from block 1.
- Seed nodes / gateway / explorer are bootstrap infrastructure, not privileged coin allocation.

## Decision

A `MAX_MONEY` hard stop with eventual `reward = 0` is rejected.

The chain uses decaying emission into a permanent low tail, with fees burned as a cost of using the network.