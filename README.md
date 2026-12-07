# dtaostats backend

Computes `dtaostats.json` and `dtaostats.csv` for a block from a subtensor
node: the current pool, supply and deregistration figures of every subnet,
plus yields and price changes from a 28-day simulation of the chain's own
block step (runtime spec 498) without any trading.

- **Runs locked down, next to your node.** `docker compose up -d` with no
  settings follows the node on the same machine (`ws://127.0.0.1:9944`, host
  networking); at runtime that node is its only connection. Installing needs
  Docker Hub only, for the `python:3.12-slim` image: `registry-1.docker.io`,
  `auth.docker.io`, `production.cloudfront.docker.com`.
- **Python standard library only.** No pip packages; runs on the official
  `python:3.12-slim` image without a build step.
- **A JSON for every block.** By default it follows the chain and rewrites the
  files for each finalized block: about 0.1 s to read a local node and 3 s
  to simulate, a quarter of a 12-second block.
- **Light on the node.** One request per block, a single
  `state_queryStorageAt` of ~3,600 storage values (0.4 MB), plus a one-line
  poll for the finalized head. No per-hotkey scans.
- **Checked against the chain.** `--check` replays one block with the model
  and compares, for every subnet, the emission, injection and chain buy with
  what the chain recorded (TAO within 1 rao, alpha within 3 rao), and root's
  and the stakers' alpha with what the chain adds to their pending pots
  (within 1.3 rao; the chain rounds each down to whole rao).
- **The numbers of dtaostats.io where its definitions still hold**, and the
  chain's own where the old script has fallen behind it (see
  [What changed](#what-changed-compared-to-dtaostatsio)).

## Run it

```sh
docker compose up -d
```

This follows the subtensor node on this machine (RPC on `127.0.0.1:9944`)
and writes `./data/dtaostats.json` and `./data/dtaostats.csv` for every
finalized block; `docker compose logs -f` shows one line per block. Nothing
else is contacted at runtime. A node elsewhere:
`SUBTENSOR_URL=ws://<node>:9944 docker compose up -d`.

Without Docker (Python 3.11+):

```sh
python3 -m dtaostats                 # update ./data on every finalized block
python3 -m dtaostats --once          # latest finalized block, then exit
python3 -m dtaostats --block 9645222 --url ws://<archive-node>:9944
python3 -m dtaostats --check         # verify the emission model against the chain
```

| Setting | Flag | Environment | Default |
|---|---|---|---|
| Node endpoint (ws, wss, http, https) | `--url` | `SUBTENSOR_URL` | `ws://127.0.0.1:9944` |
| Output directory | `--out` | `DTAOSTATS_OUT` | `./data` (`/data` in the container) |
| Blocks between updates | `--every` | `DTAOSTATS_EVERY` | `1` (every finalized block) |
| Simulated horizons in days | `--horizons` | `DTAOSTATS_HORIZONS` | `1,7,28` |
| Share of root's dividends that is sold, 0 to 1 | `--root-selling` | `DTAOSTATS_ROOT_SELLING` | `1` (all, as dtaostats.io assumes) |
| Simulation step (blocks) | `--step` | `DTAOSTATS_STEP` | `20` |
| Processes for the two simulation scenarios | `--workers` | `DTAOSTATS_WORKERS` | `2` (`1` = one after the other) |
| Also keep the JSON of the newest N blocks as `blocks/<block>.json` | `--keep` | `DTAOSTATS_KEEP` | `0` (off) |
| Log level | `--log-level` | `LOG_LEVEL` | `INFO` |

Any node works, a local archive or lite node best. The container uses the
host's network, so `127.0.0.1` is the machine running Docker; the compose file
also shows how to run it without host networking. Blocks older than ~256
(`--block`) need an archive node. The node must accept
JSON-RPC over HTTP on its RPC port, which Substrate nodes do by default.

To serve the files with the dtaostats frontend, point its data directory at
this output (for example mount `./data` as the frontend's `/srv/data`).

## Design choices

- **Standard library only**, because there is then nothing to install, pin or
  audit: the container is the official `python:3.12-slim` image with the code
  mounted read-only, and an update is `git pull` and a restart. Storage
  hashing (xxHash64, blake2) and SCALE decoding are a few hundred lines,
  smaller than the dependencies they replace.
- **One request per block instead of thousands.** Everything the model needs
  is per-subnet aggregates (`TotalAlphaStaked`, `SubnetProtocolAlpha`, ...), so
  nothing scales with the number of hotkeys. The block number and the runtime
  version are read from storage in the same query, which saves the header and
  version calls. The subnet list is kept from the previous block, because it
  changes rarely; the same query proves it is still right
  (`TotalNetworks` and every `NetworksAdded` flag), and only a mismatch lists
  the subnets again.
- **Finalized blocks only**, so that a file never describes a block that is
  later replaced; the cost is ~2 blocks (24 s) of latency.
- **Poll the head only when a block is due.** After an update the loop sleeps
  until the next block should be final and then asks once a second, one small
  call each time. A WebSocket subscription would save those calls, but needs a
  non-stdlib client.
- **Two scenarios in two processes.** The run with root selling and the run
  where miners sell too are independent, so they run side by side and an
  update takes ~4 s instead of ~7 s.
- **Floats and a step of 20 blocks, not the runtime's fixed point every
  block.** That is what makes a 28-day run take 3 s instead of most of a
  minute, so every block can get its own files. The price paid is small: the per-block
  flows written come from a separate one-block run and `--check` shows they agree
  with the chain to about a rao, and stepping every
  block instead (`--step 1`, 49 s) moves no subnet's 1, 7 or 28-day price
  change by more than 0.005 percentage points. The current site also runs
  `tokenomics.py --step 20`.
- **The chain's rules are followed; what its users decide is a setting.**
  Injection, chain buys, the emission gate, emission weights and gamma shares
  need no assumption, so they are simulated as the runtime does them. Whether
  root's dividends are sold is not decided by the chain, so it is
  `--root-selling` (see [The model](#the-model)).
- **Old fields kept, new ones added.** The schema is free, but every reader of
  today's files (the page, scripts, spreadsheets) keeps working because the
  JSON keeps its keys and the CSV its 48 columns in their order; new
  information goes into new fields behind them.
- **An empty cell instead of a guess.** Nine columns of the original CSV (`F`
  and the gains) follow no published formula, so they are written empty
  rather than filled with something that only looks right.
- **Horizons are settings.** 1, 7 and 28 days by default, and the original
  field names stay for those; other horizons get fields keyed by their number
  of days, so that a name never says "week" for something else.
- **Not root for longer than needed.** The container starts as root so that
  it can write to whatever `./data` is, then continues as the owner of that
  directory: the files belong to the user who cloned the repository, and no
  process keeps running as root.
- **Fail safe.** Files are replaced atomically, so readers never see a
  half-written file; when an update fails (node down, timeout) the last good
  files stay and the next block retries.

## What changed compared to dtaostats.io

Where a definition is unchanged, the numbers match dtaostats.io at the same
block: prices, pool amounts, `alpha_held`, `liq_price`, `registered_at` and
the takeover columns to 13 digits, and `tao_locked`, `low_price` and
`eq_price` to 5, because the old script uses constant-product math for those
(`tests/test_against_chain.py` checks every subnet at block 9631448). The
differences come from chain features the old script does not know about:

| | dtaostats.io | here |
|---|---|---|
| Alpha emission split | 18 / 41 / 41 for every subnet | each subnet's emission weights (Etao, v480): owner, validator and miner shares as set by the owner; root's baseline `0.41 × root_prop` taken off the validator slot |
| TAO emission per subnet | EMA price share | EMA price share × (1 − MinerBurned), then the Hill emission gate (bar = share of the subnet ranked `EmissionBarRank`, now 48; exponent 3) |
| Injection | all TAO with price-neutral alpha | alpha injection capped at `root_prop × alpha emission`; TAO above the cap buys alpha for the protocol (chain buys) |
| Gamma shares | — | alpha emission that subnets pay into other subnets' gamma is sold into their own pool at each epoch, and the TAO buys and burns the target's alpha |
| Root dividends | sold every block | the same by default, as a setting (`--root-selling`), sold without a swap fee as a claim is |
| Swap fees | — | paid to the block author, as on chain: they do not stay in the pool |
| `burnpct` | miner burn × 0.41 | MinerBurned × the subnet's miner share |
| `alpha_out` of subnets 1–66 | `SubnetAlphaOut` + 17473 (4950 / 2003 for 65 / 66) | `SubnetAlphaOut`: the chain corrected the RAO-launch accounting itself (`migrate_fix_rao_alpha_out_accounting`), so the extra constant now double-counts, inflating `alpha_burned` by 17473 α |
| `miner_burn` | from the weights of the last epoch | the chain's `MinerBurned`, which is what emission actually uses |
| Pool math | constant product (Balancer weights in the takeover columns) | Balancer pools with their weights (`SwapBalancer`) everywhere; same results while weights are 0.5 |
| `F`, `gain`, `gain100` … `gain140000` | a takeover gain | empty: the site's values obey gain = tao_in × (1 − F), but F follows no formula that could be derived from them |

On 2026-12-04 (block 9645222) the 1-day price change differs from
dtaostats.io by a median of 0.05 percentage points and the 4-week one by 2.4.
The largest gaps are young subnets with small pools: as root selling lowers
their price, the emission gate cuts their TAO emission, so their pools stop
growing and the price falls further (sn7: 66% in 4 weeks here, 42% there).

## Output

`dtaostats.json` has `time`, `block`, one `sn<N>` object per subnet,
`summary` (network totals per block), `network_immunity_period` and `meta`
(block hash, runtime version, simulation settings, timings, RPC usage).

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
`emission_split`, `root_share`, `takeover` (the original CSV's scenario
columns, under their names) and the next block's flows: `emission_share`,
`tao_emission`, `tao_injected`, `alpha_injected`, `chain_buy_tao`,
`alpha_emission`, `root_alpha`, `staker_alpha`. These come from the model run
for one block, the same code `--check` compares with the chain.

`dtaostats.csv` starts with the 48 columns of the original file in their
order, followed by the new columns; horizons other than 1, 7 and 28 days add
`yield_per_<N>d%`, `price_drop_<N>d%`, `net_yield_per_<N>d%` and
`est_yield_per_<N>d%`.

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
- **registered_at**: the chain's `NetworkRegisteredAt`, or block 4,920,350
  (the dTAO launch) for subnets older than that, as dtaostats.io reports it.
- **yields**: alpha paid to alpha stakers (validator slot minus root's share)
  per alpha staked, summed over 1, 7 and 28 days; the yearly figure
  extrapolates the 28-day average.
- **price drops**: change of the pool price over 1, 7 and 28 days while root
  sells its dividends (negative = the price rises, e.g. from chain buys).
  **net yield** combines the 4-week yield and price change; **est yield**
  does the same while miners sell everything they earn.
- **takeover columns** (`TH` … `underwater`): the original scenario for a
  3,000 τ entry, computed on the pool's Balancer weights as the original does.

## The model

Each step (20 blocks by default) replays the runtime's block step:

1. TAO emission (from total issuance, halvings included) is shared by
   eligible subnets in proportion to their moving price, scaled by
   (1 − MinerBurned) and passed through the emission gate; the gate bar is
   recomputed every 360 blocks.
2. Each subnet injects that TAO with price-neutral alpha into its pool, alpha
   capped at `root_prop × alpha emission`; the rest of the TAO buys alpha for
   the protocol (no fee). Weights adjust to keep the price; amounts that would
   push a weight outside [0.01, 0.99] wait in reservoirs.
3. Alpha emission (halving with the subnet's own issuance) is split by the
   subnet's emission weights and gamma shares; root takes its share off the
   validator slot; withheld miner incentive is burned or recycled per
   `RecycleOrBurn`.
4. At a subnet's epoch (every `Tempo` blocks after `LastEpochBlock`) the alpha
   collected for its gamma shares is sold into its own pool and the TAO buys
   the target subnet's alpha, which is burned. One conversion moves neither
   price by more than 2%; the rest waits for the next epoch.
5. Moving prices follow the pool price with the runtime's EMA (rate growing
   with the subnet's age).

**Root selling.** The chain itself never sells root's dividends. At each
epoch a root validator's take (18% by default) is staked to it, and the rest
is queued for its basket, where it stays until a staker claims; a claim sells
the alpha without a swap fee. How much is claimed is the stakers' decision,
not the chain's, so it is the setting `--root-selling`: the share of root's
dividends that is sold as it is paid.

- `1` (default) is the assumption behind the original columns, which the page
  describes as the "simulated price drop due to root selling". It is kept as
  the default so that the two can be compared, and because it is the cautious
  end: no price can fall further through root than this.
- `0` shows the chain with no claims at all. On subnets where root holds most
  of the stake the price drop then disappears.
- About `0.82` is every staker claiming while validators keep their take.

While the sum of moving prices is 1 or less, the chain recycles root's share
instead of paying it; the model does the same.

Assumptions: nobody trades, stakes or unstakes; MinerBurned, emission weights,
gamma shares and gate parameters stay as they are; gamma conversions keep
succeeding as they do today (the chain needs a fresh TAO/USD price for them).
The 2% limit of a conversion is measured from the spot price; the chain also
looks at a fast moving average, which stays next to the spot price when
nobody trades. Alpha that an earlier epoch could not convert
(`UnconvertedGammaEmission`, zero on every subnet today) is not read.

## Code

```
dtaostats/
  rpc.py        JSON-RPC over HTTP(S) with batching, retries and usage counters
  hashing.py    storage key hashing (xxHash64 / twox, blake2)
  scale.py      decoding of the SCALE types read
  chain.py      the storage items read and the snapshot of one block
  pool.py       Balancer pool math and where swap fees go
  metrics.py    current-state statistics, takeover columns, deregistration order
  state.py      the per-subnet state a simulation moves forward
  emission.py   emission shares and the emission gate
  gamma.py      gamma shares: accrual and conversion at the epoch
  simulate.py   the block step, the scenarios and the one-block check
  output.py     dtaostats.json / dtaostats.csv
  service.py    command line, update loop, --check
tests/          unittest suites; fixtures captured at block 9631448
```

## Logs

The settings once at the start, then one line per update:

```
2026-12-07T00:07:48Z INFO dtaostats-backend 1.2.0, node ws://127.0.0.1:9944
2026-12-07T00:07:48Z INFO simulating 1, 7, 28 days in steps of 20 blocks, root sells 100% of its dividends
2026-12-07T00:07:48Z INFO updating /data every block
2026-12-07T00:07:51Z INFO block 9666487: 132 subnets | chain 0.1s (2 requests, 2 calls, 0.43 MB, 0.04s) | simulation 2.8s | wrote /data/dtaostats.json, /data/dtaostats.csv
2026-12-07T00:08:02Z INFO block 9666488: 132 subnets | chain 0.1s (1 request, 1 call, 0.42 MB, 0.03s) | simulation 2.9s | wrote /data/dtaostats.json, /data/dtaostats.csv
```

This is a bare `docker compose up -d` next to a local node. The first update also
lists the subnets, hence its second request. When `./data` belongs to a user
other than root, a line `running as uid N, the owner of /data` follows the first.

Node errors are logged with the retry, blocks skipped after a long stall with
a warning; `LOG_LEVEL=DEBUG` adds tracebacks and per-phase timings.

## Tests

```sh
python3 -m unittest discover -s tests -t .
```

The fixtures hold the chain state at block 9631448 (as read by
`chain.fetch`), what the chain recorded for block 9631449, and the
dtaostats.io JSON and CSV of block 9631448.
