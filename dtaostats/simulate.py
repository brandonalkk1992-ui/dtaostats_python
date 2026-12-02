"""Forward simulation of the chain's emission logic without any trading.

Starting from a snapshot, the coinbase of runtime spec 497 is replayed block
by block (in steps of `step` blocks):

1. TAO emission is split over eligible subnets by their EMA (moving) price,
   scaled by (1 - MinerBurned), then passed through the Hill emission gate
   (bar = share of the N-th ranked subnet, recomputed every 360 blocks).
2. Each subnet injects TAO and price-neutral alpha into its pool, with the
   alpha capped at root_proportion x alpha emission; TAO over the cap is
   swapped for alpha (chain buys, protocol-owned alpha).
3. Alpha emission is split by the subnet's emission weights
   [burn, recycle, owner, validator, miner]; root takes its baseline share off
   the top of the validator slot. Since runtime v441 root dividends accrue as
   stake in validator baskets instead of being sold. Miner incentive withheld
   by MinerBurned is burned or recycled.
4. Moving prices follow the pool price with the runtime's EMA.

Nobody trades, claims or unstakes. With `miners_sell` the miners sell all the
incentive they receive (the "est" scenario); with `root_sells` root dividends
are sold on arrival, as the chain did before v441 (for comparison only).
"""

import logging
import time
from dataclasses import dataclass, field

from .chain import Snapshot, Subnet
from .metrics import DEFAULT_VALIDATOR_SHARE, alpha_issuance, block_emission, emission_split
from .pool import Pool

log = logging.getLogger(__name__)

BLOCKS_PER_DAY = 7200
GATE_INTERVAL = 360


@dataclass
class State:
    """Mutable per-subnet state during a simulation."""
    netuid: int
    pool: Pool
    alpha_out: float
    staked: float
    protocol: float
    reservoir_alpha: float
    reservoir_tao: float
    ema: float
    first_emission: int | None
    ema_halving: int
    eligible: bool
    emission_enabled: bool
    miner_burned: float
    recycle_withheld: bool
    split: dict
    start_price: float = 0.0
    staker_yield: float = 0.0  # sum over blocks of alpha paid to alpha stakers / alpha staked
    prices: dict = field(default_factory=dict)  # day -> pool price
    yields: dict = field(default_factory=dict)  # day -> cumulative staker yield
    locked: dict = field(default_factory=dict)  # day -> TAO that stays in the pool if all stakers sell
    first_block: dict = field(default_factory=dict)  # per-block flows of the first block


def _state(s: Subnet) -> State:
    return State(
        netuid=s.netuid,
        pool=Pool(tao=s.tao_in, alpha=s.alpha_in, w2=s.quote_weight, fee=s.fee_rate),
        alpha_out=s.alpha_out,
        staked=s.alpha_staked,
        protocol=s.protocol_alpha,
        reservoir_alpha=s.alpha_reservoir,
        reservoir_tao=s.tao_reservoir,
        ema=s.moving_price,
        first_emission=s.first_emission_block,
        ema_halving=s.ema_halving_blocks,
        eligible=s.emits,
        emission_enabled=s.emission_enabled,
        miner_burned=min(max(s.miner_burned, 0.0), 1.0),
        recycle_withheld=s.recycle_withheld,
        split=emission_split(s),
    )


def emission_shares(states: list[State], theta: float, exponent: float) -> dict[int, float]:
    """Share of the block's TAO emission per eligible subnet (runtime `get_shares`)."""
    eligible = [s for s in states if s.eligible]
    total_ema = sum(s.ema for s in eligible)
    if total_ema <= 0:
        return {}
    price_shares = {s.netuid: s.ema / total_ema for s in eligible}
    burned = {s.netuid: s.miner_burned for s in eligible}
    weighted = {n: share * (1.0 - burned[n]) for n, share in price_shares.items()}
    total = sum(weighted.values())
    shares = {n: w / total for n, w in weighted.items()} if total > 0 else dict(price_shares)
    if theta > 0:
        gated = {n: (s / (1.0 + (theta / s) ** exponent) if s > 0 else 0.0) for n, s in shares.items()}
        total = sum(gated.values())
        if total > 0:
            shares = {n: g / total for n, g in gated.items()}
    enabled = {s.netuid for s in eligible if s.emission_enabled}
    if len(enabled) < len(eligible):
        total = sum(v for n, v in shares.items() if n in enabled)
        shares = {n: (v / total if n in enabled and total > 0 else 0.0) for n, v in shares.items()}
    return shares


def gate_bar(shares: dict[int, float], rank: int, quantile: float) -> float:
    """Emission gate bar: the rank-th largest positive share, or the q-mass quantile."""
    ordered = sorted((s for s in shares.values() if s > 0), reverse=True)
    if not ordered:
        return 0.0
    if rank > 0:
        return ordered[min(rank, len(ordered)) - 1]
    cumulative = 0.0
    for share in ordered:
        cumulative += share
        if cumulative >= quantile:
            return share
    return ordered[-1]


def _burn_adjusted_shares(states: list[State]) -> dict[int, float]:
    """Shares before the gate, which is what the gate bar is computed from."""
    eligible = [s for s in states if s.eligible]
    total_ema = sum(s.ema for s in eligible)
    if total_ema <= 0:
        return {}
    weighted = {s.netuid: s.ema / total_ema * (1.0 - s.miner_burned) for s in eligible}
    total = sum(weighted.values())
    return {n: w / total for n, w in weighted.items()} if total > 0 else {}


def simulate(snap: Snapshot, days=(1, 7, 28), step: int = 20, miners_sell: bool = False,
             root_sells: bool = False, blocks: int | None = None) -> dict[int, State]:
    """Run the model for max(days) days (or `blocks` blocks), recording prices,
    yields and locked TAO at each of `days`. `root_sells` sells root dividends
    on arrival as before v441."""
    started = time.monotonic()
    states = [_state(s) for s in snap.started()]
    for st in states:
        st.start_price = st.pool.price
    root_weighted = snap.root_tao * snap.tao_weight
    theta = snap.emission_gate_bar
    tao_issuance = snap.total_issuance
    horizon = blocks if blocks is not None else max(days) * BLOCKS_PER_DAY
    checkpoints = {d * BLOCKS_PER_DAY: d for d in days if d * BLOCKS_PER_DAY <= horizon}
    block = snap.block
    elapsed = 0
    while elapsed < horizon:
        n = min([step, horizon - elapsed] + [c - elapsed for c in checkpoints if c > elapsed])
        first = block + 1
        last = block + n

        # 1. TAO emission shares (the gate bar is recomputed on multiples of 360 blocks)
        if theta <= 0 or (first - 1) // GATE_INTERVAL != last // GATE_INTERVAL:
            theta = gate_bar(_burn_adjusted_shares(states), snap.emission_bar_rank, snap.emission_bar_quantile) or theta
        shares = emission_shares(states, theta, snap.emission_gate_exponent)
        tao_per_block = block_emission(tao_issuance)
        root_dividends_paid = sum(s.ema for s in states if s.eligible) > 1.0  # else recycled (runtime root sell flag)

        for st in states:
            if not st.eligible:
                continue
            pool = st.pool
            issuance = pool.alpha + st.alpha_out + st.reservoir_alpha
            alpha_emission = block_emission(issuance) * n
            root_prop = root_weighted / (root_weighted + issuance) if root_weighted + issuance > 0 else 0.0
            tao_emission = tao_per_block * shares.get(st.netuid, 0.0) * n
            price = pool.price

            # 2. pool injection, capped; the rest becomes a chain buy
            tao_in = alpha_in = excess = bought = 0.0
            if st.emission_enabled and tao_emission > 0 and price > 0:
                alpha_in = tao_emission / price
                cap = root_prop * alpha_emission
                tao_in = tao_emission
                if alpha_in > cap:
                    alpha_in = cap
                    tao_in = cap * price
                excess = tao_emission - tao_in
                if excess > 0:
                    fee, pool.fee = pool.fee, 0.0  # protocol buys pay no swap fee
                    bought = pool.buy_alpha(excess)
                    pool.fee = fee
                    st.protocol += bought
                    st.alpha_out += bought  # bought alpha leaves the pool for the protocol
                added_tao, added_alpha = pool.add_liquidity(tao_in + st.reservoir_tao, alpha_in + st.reservoir_alpha)
                st.reservoir_tao = tao_in + st.reservoir_tao - added_tao
                st.reservoir_alpha = alpha_in + st.reservoir_alpha - added_alpha

            # 3. alpha emission to participants
            split = st.split
            st.alpha_out += alpha_emission
            st.alpha_out -= alpha_emission * split["recycle"]  # burn stays in alpha_out, recycle leaves it
            validator_slot = alpha_emission * split["validator"]
            root_alpha = min(alpha_emission * DEFAULT_VALIDATOR_SHARE * root_prop, validator_slot)
            to_stakers = validator_slot - root_alpha
            miner = alpha_emission * split["miner"]
            withheld = miner * st.miner_burned
            if st.recycle_withheld:
                st.alpha_out -= withheld
            paid = miner - withheld
            if st.staked > 0:
                st.staker_yield += to_stakers / st.staked
            st.staked += alpha_emission * split["owner"] + to_stakers + paid
            if not root_dividends_paid:
                st.alpha_out -= root_alpha  # recycled
            elif root_sells:
                pool.sell_alpha(root_alpha)
                st.alpha_out -= root_alpha  # sold alpha moves into the pool
            else:
                st.staked += root_alpha  # held in validator baskets as stake
            if miners_sell and paid > 0:
                pool.sell_alpha(paid)
                st.staked -= paid
                st.alpha_out -= paid

            if elapsed == 0:
                st.first_block = {
                    "emission_share": shares.get(st.netuid, 0.0),
                    "tao_emission": tao_emission / n,
                    "tao_injected": tao_in / n,
                    "alpha_injected": alpha_in / n,
                    "chain_buy_tao": excess / n,
                    "chain_buy_alpha": bought / n,
                    "alpha_emission": alpha_emission / n,
                    "root_alpha": root_alpha / n,
                    "staker_alpha": to_stakers / n,
                    "miner_alpha_withheld": withheld / n,
                    "alpha_burned": (alpha_emission * split["burn"] + (0.0 if st.recycle_withheld else withheld)) / n,
                }
        tao_issuance += tao_per_block * n

        # 4. moving prices, updated after the coinbase like the runtime does
        for st in states:
            if st.first_emission is None:
                continue
            since_start = last - (st.first_emission - 1)
            alpha = snap.moving_alpha * since_start / (since_start + st.ema_halving)
            target = min(st.pool.price, 1.0)
            st.ema = target + (st.ema - target) * (1.0 - alpha) ** n

        block = last
        elapsed += n
        if elapsed in checkpoints:
            day = checkpoints[elapsed]
            for st in states:
                st.prices[day] = st.pool.price
                st.yields[day] = st.staker_yield
                st.locked[day] = st.pool.tao - st.pool.tao_out_for(st.staked)
    log.debug("simulated %d blocks of %d subnets in steps of %d%s in %.2fs", horizon, len(states), step,
              " (miners sell)" if miners_sell else "", time.monotonic() - started)
    return {st.netuid: st for st in states}


def one_block(snap: Snapshot) -> dict[int, dict]:
    """The model's flows for block snap.block + 1, per eligible subnet.

    Runs the same code as `simulate` for a single block, to compare with what
    the chain records for that block (SubnetTaoInEmission, SubnetAlphaInEmission,
    SubnetExcessTao, SubnetAlphaOutEmission).
    """
    states = simulate(snap, days=(), step=1, blocks=1)
    return {
        netuid: {
            "tao_in": st.first_block["tao_injected"],
            "alpha_in": st.first_block["alpha_injected"],
            "excess_tao": st.first_block["chain_buy_tao"],
            "alpha_out": st.first_block["alpha_emission"],
            "share": st.first_block["emission_share"],
        }
        for netuid, st in states.items() if st.eligible
    }
