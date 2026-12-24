# Validators: how anyone becomes one (design, decided 2026-11-15)

Status: **partly built 2026-11-28, not yet active on the testnet.** Signed votes, the chain-drawn committee and judging over a pull connection exist and are checked by every node from `SIGNED_WORK_FROM_HEIGHT` ([chain/committee.py](../chain/committee.py)). Deposits, validator pay, and penalties for double votes and for approving what an audit panel rejects are built too, behind `VALIDATOR_BOND_FROM_HEIGHT`. Spot checks that re-run part of a job on the same model are built as well, behind `SPOT_CHECK_FROM_HEIGHT` ([spot-checks.md](spot-checks.md)); they penalize the miner, not the validators that read its answer. Until the height is set, 3 fixed validators run by the founder judge every job. **Deposits switch on with the next testnet reset** (`VALIDATOR_BOND_FROM_HEIGHT=1`, deposit 100 HRH, validator pay 5%): from then on only miners with recent work and a deposit are drawn, the 3 bootstrap validators filling in while fewer than three qualify. Miners lock the deposit on their dashboard ([JOIN.md](JOIN.md) "Judge other miners' work").

## Two kinds of checking

- **Chain rules** (signatures, rewards, payments, that each job's panel was drawn correctly): **every full node checks every block**, as in Bitcoin. This needs no sign-up.
- **Judging the AI answer:** a small panel per job (3 now, 5–7 as the network grows), drawn at random from an open pool. This page is about joining that pool.

## Who can join

A validator is a **miner that opts in**. It's the same program and the same node key, with no separate install. To be eligible, a miner needs both:

1. **Recent useful work.** Weight comes from accepted work over a rolling ~30-day window. It fades when you stop mining, so being early stops mattering about a month after you stop working.
2. **A small deposit,** locked on-chain. It's lost if you're caught voting dishonestly. It is small on purpose: enough to make fake identities cost something, not enough to favour big holders.

Your chance of being drawn for a panel is your recent work weight, **capped at 10% of all draws per validator**. Nobody is ever drawn to judge their own job.

**The founder's share is capped too, all addresses together.** The founder controls several addresses (the bootstrap validators and its miners' payout addresses), so a per-address cap alone would not limit its share. From `FOUNDER_CAP_FROM_HEIGHT`, a published height, the chain caps the founder's addresses' combined draw weight at `FOUNDER_CAP_PERCENT` (10%) of the weight of everyone who can be drawn for that job. See "The founder cap" below.

## How it works for a miner

1. **Mine as usual.** Work weight builds up automatically.
2. **Opt in** with `VALIDATE=1`, or `--validate` on `miner.launch`. Opting in is never automatic, because it locks your coins. Once the miner's wallet holds the deposit, it sends a **bond transaction** (a new on-chain transaction type). The miner logs when you become eligible.
3. **Judge.** Judging tasks arrive over the **same pull connection** as inference jobs: `/v1/miner/poll` returns either a job to run or an answer to judge. You still need no open ports. You sign each vote with your node key, and the vote goes into the block.
4. **Get paid.** Each vote that counts earns a share of the job's fee or reward. The exact share is still a launch number to set.
5. **Leave.** Send an **unbond transaction**. The deposit comes back after a waiting period (e.g. 7 days), so you can't vote badly and withdraw before the spot checks catch it.

Judging is cheap today: it reads the answer, about 50 MB. Once spot checks exist, judging means re-running part of the model, and miners already have it loaded.

## How a panel is drawn

`panel = draw(seed = hash(previous block hash, job_id), pool weights at that block)`

The draw is deterministic and public. Every full node recomputes it and rejects a block whose votes come from anyone outside the drawn panel. **Neither the gateway nor the miner can pick friendly validators.** If a drawn validator doesn't answer within the deadline, the next one in the draw order steps in. Missing a vote costs the absent validator a little weight, not their deposit.

## Penalties

| What | Penalty |
|---|---|
| Voting against what a spot check later finds (approving junk, or rejecting good work to hurt a rival) | Lose part of the deposit, and weight resets |
| Repeated misses (not answering when drawn) | Weight decays faster; dropped from the pool after N misses |
| Signing two different votes for the same job | Whole deposit lost (provable from the two signatures) |

## Launch honesty

At launch, the founder's frontier box does most of the mining, so **it does most of the judging too**. No fair scheme avoids that while there are few miners. The 10% cap applies as soon as there are enough validators for it to make sense. Before that, the share of judging done by the founder box is published, and as outside miners join it shrinks by design. [JOIN.md](JOIN.md) and the haruhi.io FAQ ("Who are the judges right now?") say this publicly. **The figure itself (2026-12-14):** `GET /chain/work/judging` counts the signed votes in the last 1,440 blocks by the founder's addresses (`FOUNDER_ADDRESSES` and bootstrap validators) against everyone else, and the haruhi.io explorer shows it as "Judged by founder".

### The founder cap

Consensus rule ([chain/committee.py](../chain/committee.py) `founder_cap`), checked by every node, so anyone can verify it on chain:

- **Who counts as the founder:** every address in `FOUNDER_ADDRESSES` (published; `addr,addr`, or `H1:addr,addr;H2:addr` where each list adds addresses from its height) plus every bootstrap validator ever listed in `BOOTSTRAP_VALIDATORS` up to that height.
- **When:** from `FOUNDER_CAP_FROM_HEIGHT` (off until set, like the other `*_FROM_HEIGHT` settings), judged at the job's seed height (for a dispute panel, its pool height), the same height every node draws at.
- **The rule:** after the 10% per-address cap, take everyone who can be drawn for the job (the miner and other excluded addresses left out). If the others hold weight O and the founder's addresses hold F, the founder may hold at most T = floor(O × p / (100 − p)), with p = `FOUNDER_CAP_PERCENT` (default 10). If F > T, each founder address's weight w becomes floor(w × T / F); one that rounds to 0 sits that draw out. Integer arithmetic only.
- **Only when others can fill the panel alone:** the cap applies only if at least k addresses outside the founder's (and not excluded) can be drawn, k being the panel size. Otherwise the founder's validators are needed for seats and weights stay as they are; the tracker and the published share show this.

The cap is on draw weight, so the founder's chance at the first seat is at most 10%. Seats after the first are drawn without replacement, which lifts a small holder's share of all seats a little (about 11–12% with a 5-seat panel from 12 validators). Set `FOUNDER_CAP_PERCENT` lower if the seat share itself must stay under 10%.

The founder's measured share of signed votes is published at `GET /chain/work/judging`. Gateways can also keep paid self-pay closed until enough outside validators exist: `SELF_PAY_MIN_OUTSIDE_VALIDATORS` (default 0, off) refuses paid jobs with `outside_validators_needed` until the chain's pool (`/work/pool`, `outside_validators`) holds that many addresses that are not the founder's. Free bootstrap jobs are not affected.

## What has to be built

1. ~~Validator keys sign votes; the chain checks the signatures.~~ **Built.** The miner also signs a receipt (job, answer hash, tokens, payout address) with its node key, checked the same way.
2. ~~Bond and unbond transaction types, with the deposit locked and the waiting period enforced (consensus change).~~ **Built** ([wallet/bond.py](../wallet/bond.py); `python -m wallet bond` / `unbond`).
3. ~~Work-weight bookkeeping over the rolling window, computed from the chain so every node agrees.~~ **Built** (`ValidatorWindow`, 30 days of blocks).
4. ~~The deterministic panel draw, its cap, and the fallback order, checked by every node.~~ **Built**, without a fallback order (see below).
5. ~~Judging tasks on the pull channel; miner-side `VALIDATE=1`.~~ **Built**, as its own pair of endpoints (`/v1/validator/poll`, `/v1/validator/vote`).
6. Validator pay split, and penalties tied to spot checks. **Pay built** (5% of each block reward, by votes cast). **Penalties built for what can be proven without re-running the model:** a double vote burns the whole deposit; approving an answer that an audit panel of 2k+1 later rejects costs half of it ([pouw.md](pouw.md) "Deposits, pay and penalties"). **Spot checks are built** ([spot-checks.md](spot-checks.md)): the chain selects 5% of jobs, the miner must reveal one position of its logit trace on chain or be slashed, and validators holding the model recompute it. A miner that also validates risks the same deposit for both. **Not built:** missed-vote decay, and penalties for wrongly rejecting good work (rejected work isn't on chain).

### How the build differs from the design above

- **Votes are signed with the payout key, not the node key.** Work is credited on chain to payout addresses, so that is the identity eligibility is measured on; signing with its key ties the vote to the work that earned the seat. A miner whose payout address is external (`MINER_ADDRESS` set, key elsewhere) can mine but not judge.
- **Validating is on by default** (`VALIDATE=0` turns it off), but bonding is a separate, manual step (`python -m wallet bond --coins N`), so nothing is locked without the operator choosing to. Once deposits are required, an unbonded miner is simply never drawn.
- **Seed:** the job names its seed block when it is made (the chain tip), inside the job commitment, and every vote signs it, so the draw can't be re-rolled. For self-pay jobs the wallet also chooses the job id.
- **No fallback order.** Exactly k are drawn and at least ceil(2k/3) must accept; a validator that doesn't answer counts as a reject. The design's "next in the draw order steps in" would have let a gateway choose among the spares.
- **Bootstrap list** is a height schedule (`H:addrs;H2:addrs`), so rotating keys never re-judges old blocks.
- **Bootstrap:** while fewer than 3 addresses qualify, the chain's `BOOTSTRAP_VALIDATORS` (the founder's published keys) fill the pool.

Launch numbers to set from testnet data: deposit size, window length, cap, panel sizes, waiting period, pay share.
