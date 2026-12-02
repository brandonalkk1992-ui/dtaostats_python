# dtaostats backend

Computes `dtaostats.json` and `dtaostats.csv` for a block from a subtensor
node: the current pool, supply and deregistration figures of every subnet,
plus yields and price changes from a 28-day simulation of the chain's own
emission logic (runtime spec 497) without any trading.

- **Python standard library only.** No pip packages; runs on the official
  `python:3.12-slim` image without a build step.
- **A JSON for every block.** By default it follows the chain and rewrites the
  files for each finalized block: about 1 s to read the chain and 2 s to
  simulate, a quarter of a 12-second block.
- **Light on the node.** One update reads ~3,400 storage values in 3 HTTP
  requests (~0.4 MB); no per-hotkey scans.
- **Checked against the chain.** `--check` replays one block with the model
  and compares every subnet's emission, injection and chain buy with what the
  chain recorded; they agree to ~1e-9 τ.

## Run it

```sh
docker compose up -d          # writes ./data/dtaostats.json and ./data/dtaostats.csv
docker compose logs -f
```

Without Docker (Python 3.11+):

```sh
python3 -m dtaostats                 # update ./data on every finalized block
python3 -m dtaostats --once          # latest finalized block, then exit
python3 -m dtaostats --block 9631448 --url wss://archive.chain.opentensor.ai:443
python3 -m dtaostats --check         # verify the emission model against the chain
```

| Setting | Flag | Environment | Default |
|---|---|---|---|
| Node endpoint (ws, wss, http, https) | `--url` | `SUBTENSOR_URL` | `wss://entrypoint-finney.opentensor.ai:443` |
| Output directory | `--out` | `DTAOSTATS_OUT` | `./data` (`/data` in the container) |
| Blocks between updates | `--every` | `DTAOSTATS_EVERY` | `1` (every finalized block) |
| Simulated horizons in days | `--horizons` | `DTAOSTATS_HORIZONS` | `1,7,28` |
| Simulation step (blocks) | `--step` | `DTAOSTATS_STEP` | `20` |
| Processes for the two simulation scenarios | `--workers` | `DTAOSTATS_WORKERS` | `2` (`1` = one after the other) |
| Also keep the JSON of the newest N blocks as `blocks/<block>.json` | `--keep` | `DTAOSTATS_KEEP` | `0` (off) |
| Sell root dividends on arrival (pre-v441 behaviour, for comparison) | `--root-sells` | `DTAOSTATS_ROOT_SELLS` | off |
| Log level | `--log-level` | `LOG_LEVEL` | `INFO` |

Any node works, a local archive or lite node best: from the container it is
`SUBTENSOR_URL=ws://host.docker.internal:9944 docker compose up -d`. Blocks
older than ~256 (`--block`) need an archive node. The node must accept
JSON-RPC over HTTP on its RPC port, which Substrate nodes do by default.

To serve the files with the dtaostats frontend, point its data directory at
this output (for example mount `./data` as the frontend's `/srv/data`).

Files are replaced atomically, so readers never see a half-written file. If
an update fails (node down, timeout), the last good files stay in place and
the next block retries.

## Design choices

- **Standard library only.** Nothing to install, pin or audit: the container is
  the official `python:3.12-slim` image with the code mounted read-only, so an
  update is `git pull` and a restart. Storage hashing (xxHash64, blake2) and
  SCALE decoding are a few hundred lines, smaller than the dependencies they replace.
- **Three requests per block instead of thousands.** Everything the model needs
  is per-subnet aggregates (`TotalAlphaStaked`, `SubnetProtocolAlpha`, ...), read
  with one batched `state_queryStorageAt`, so nothing scales with the number of
  hotkeys and following every block costs the node about 0.4 MB per block.
- **Finalized blocks only.** A file never describes a block that is later
  replaced; the cost is ~2 blocks (24 s) of latency.
- **Poll the head only when a block is due.** After an update the loop sleeps
  until the next block should be final and then checks once a second, a couple
  of calls per block. A WebSocket subscription would save those, but needs a
  non-stdlib client.
- **Two scenarios in two processes.** The holding run and the miners-sell run
  are independent, so they run side by side and an update takes ~3 s.
- **Floats, not the runtime's fixed point.** Simpler and fast; `--check` shows
  the per-block flows agree with the chain to ~1e-9 τ.
- **Old fields kept, new ones added.** The schema is free, but every reader of
  today's dtaostats.json (the page, scripts) keeps working; new information goes
  into new fields.
- **Horizons are settings.** 1, 7 and 28 days by default, the original field
  names stay for those; other horizons get fields keyed by their number of days.
- **Step of 20 blocks**, as the current site runs `tokenomics.py --step 20`;
  smaller steps change the 28-day results by far less than the digits shown.
- **Fail safe.** Files are replaced atomically; when an update fails the last
  good files stay and the next block retries.

## What changed compared to dtaostats.io

Where a definition is unchanged, the numbers match dtaostats.io at the same
block; `tests/test_against_chain.py` checks this for every subnet at block
9631448. The differences come from chain features the old script does not
know about:

| | dtaostats.io | here |
|---|---|---|
| Alpha emission split | 18 / 41 / 41 for every subnet | each subnet's emission weights (Etao, v480): owner, validator and miner shares as set by the owner; root's baseline `0.41 × root_prop` taken off the validator slot |
| TAO emission per subnet | EMA price share | EMA price share × (1 − MinerBurned), then the Hill emission gate (bar = share of the subnet ranked `EmissionBarRank`, now 48; exponent 3) |
| Injection | — | alpha injection capped at `root_prop × alpha emission`; TAO above the cap buys alpha for the protocol (chain buys) |
| Root dividends | sold every block (the "price drop due to root selling") | kept as stake in validator baskets since Root Reborn (v441); sold only when stakers claim, which is trading and not simulated. `--root-sells` restores the old assumption |
| `burnpct` | miner burn × 0.41 | MinerBurned × the subnet's miner share |
| `alpha_out` of subnets 1–66 | `SubnetAlphaOut` + 17473 (4950 / 2003 for 65 / 66) | `SubnetAlphaOut`: the chain corrected the RAO-launch accounting itself (`migrate_fix_rao_alpha_out_accounting`), so the extra constant now double-counts, inflating `alpha_burned` by 17473 α |
| `miner_burn` | from the weights of the last epoch | the chain's `MinerBurned`, which is what emission actually uses |
| Pool math | constant product | Balancer pools with their weights (`SwapBalancer`); same results while weights are 0.5 |

## Output

`dtaostats.json` has `time`, `block`, one `sn<N>` object per subnet,
`summary` (network totals per block), `network_immunity_period` and `meta`
(block hash, runtime version, timings, RPC usage).

Per subnet, the original fields keep their meaning:
`price` (τ_in/α_in), `trading_price` (pool price with weights), `low_price`,
`tao_in`, `alpha_in`, `alpha_out`, `alpha_held` (staked + protocol-owned),
`alpha_burned` (α_out − α_held), `alpha_ratio`, `tao_locked`,
`tao_dereg_excess`, `liq_price`, `root_prop`, `yield_4wpct` (4-week
estimate including miner selling), `burnpct`.

Added: `name`, `moving_price`, `eq_price`, `alpha_staked`, `alpha_protocol`,
`registered_at`, `immunity_left_blocks`, `dereg_unfavorable`, `dereg_rank`
(1 = next subnet to be deregistered), the ratio and yield percentages
(`low_ratio_pct`, `yield_day_pct`, ..., `price_drop_4week_pct`,
`net_yield_4week_pct`, `est_yield_4week_pct`, `miner_burn_pct`), every
simulated horizon as `yield_pct`, `price_drop_pct`, `net_yield_pct`,
`est_price_drop_pct` and `est_yield_pct` (objects keyed by the number of days,
e.g. `"yield_pct": {"1": 0.16, "7": 1.1, "28": 4.6}`),
`emission_split`, `root_share`, and this block's flows: `emission_share`,
`tao_emission`, `tao_injected`, `alpha_injected`, `chain_buy_tao`,
`alpha_emission`, `root_alpha`, `staker_alpha`.

`dtaostats.csv` keeps the original column names for these metrics, followed
by the new columns; horizons other than 1, 7 and 28 days add `yield_per_<N>d%`,
`price_drop_<N>d%`, `net_yield_per_<N>d%` and `est_yield_per_<N>d%`.

With `--keep N` the JSON of each block is also saved as `blocks/<block>.json`
and the newest N are kept.

Definitions:

- **tao_locked**: TAO left in the pool if every staker sold their alpha
  (protocol-owned alpha is never sold); **low_price**: the pool price after that.
- **liq_price**: what one alpha gets when the subnet is dissolved: the pool's
  TAO divided by all alpha value; subnets registered after
  `TaoInRefundDeploymentBlock` also count the pool's own alpha
  (`dereg_unfavorable`).
- **eq_price**: price at which pool price and `τ_in / α_held` meet when holders
  trade with the pool; **tao_dereg_excess**: TAO beyond that when the
  liquidation value exceeds the price.
- **yields**: alpha paid to alpha stakers (validator slot minus root's share)
  per alpha staked, summed over 1, 7 and 28 days; the yearly figure
  extrapolates the 28-day average.
- **price drops**: change of the pool price over 1, 7 and 28 days (negative =
  the price rises, e.g. from chain buys). **net yield** combines the 4-week
  yield and price change; **est yield** does the same while miners sell
  everything they earn.

## The model

Each step (20 blocks by default) replays the runtime's coinbase:

1. TAO emission (from total issuance, halvings included) is shared by
   eligible subnets in proportion to their moving price, scaled by
   (1 − MinerBurned) and passed through the emission gate; the gate bar is
   recomputed every 360 blocks.
2. Each subnet injects that TAO with price-neutral alpha into its pool, alpha
   capped at `root_prop × alpha emission`; the rest of the TAO buys alpha for
   the protocol (no fee). Weights adjust to keep the price; amounts that would
   push a weight outside [0.01, 0.99] wait in reservoirs.
3. Alpha emission (halving with the subnet's own issuance) is split by the
   subnet's emission weights; root takes its share of the validator slot into
   validator baskets; withheld miner incentive is burned or recycled per
   `RecycleOrBurn`.
4. Moving prices follow the pool price with the runtime's EMA (rate growing
   with the subnet's age).

Assumptions: nobody trades, stakes, unstakes or claims; MinerBurned, emission
weights and gate parameters stay as they are. Not modelled yet: gamma shares.
A few subnets (7 on 2026-12-02) pay part of their alpha emission into other
subnets' gamma; at each epoch that alpha is sold into the paying subnet's pool
and the TAO buys and burns the target's alpha. Their emission and yields are
right, but those subnets' simulated price changes leave the conversions out.

## Code

```
dtaostats/
  rpc.py        JSON-RPC over HTTP(S) with batching, retries and usage counters
  hashing.py    storage key hashing (xxHash64 / twox, blake2)
  scale.py      decoding of the SCALE types read
  chain.py      the storage items read and the snapshot of one block
  pool.py       Balancer pool math
  metrics.py    current-state statistics, deregistration order
  simulate.py   the emission model and the one-block check
  output.py     dtaostats.json / dtaostats.csv
  service.py    command line, update loop, --check
tests/          unittest suites; fixtures captured at block 9631448
```

## Logs

One line per update:

```
2026-12-02T08:16:41Z INFO block 9632941: 128 subnets | chain 1.1s (3 requests, 8 calls, 0.42 MB, 1.11s) | simulation 2.1s | wrote /data/dtaostats.json, /data/dtaostats.csv
```

Node errors are logged with the retry, blocks skipped after a long stall with
a warning; `LOG_LEVEL=DEBUG` adds tracebacks and per-phase timings.

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

The fixtures hold the chain state at block 9631448 (as read by
`chain.fetch`), what the chain recorded for block 9631449, and the
dtaostats.io JSON and CSV of block 9631448.
