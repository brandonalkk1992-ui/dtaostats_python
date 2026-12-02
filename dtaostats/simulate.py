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
from .metrics import DEFAULT_VALIDATOR_SHARE, block_emission, emission_split, halving_band
from .pool import Pool

log = logging.getLogger(__name__)

BLOCKS_PER_DAY = 7200
GATE_INTERVAL = 360
DEFAULT_HORIZONS = (1, 7, 28)  # days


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
    emission_band: tuple = (0.0, 0.0, -1.0)  # (alpha per block, issuance range) from halving_band


def _state(s: Subnet) -> State:
    pool = Pool(tao=s.tao_in, alpha=s.alpha_in, w2=s.quote_weight, fee=s.fee_rate)
    return State(
        netuid=s.netuid,
        pool=pool,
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
        start_price=pool.price,
    )


def _normalized(values: dict[int, float]) -> dict[int, float] | None:
    """The values scaled to sum to 1, or None when they sum to nothing."""
    total = sum(values.values())
    return {n: v / total for n, v in values.items()} if total > 0 else None


def _hill_gate(shares: dict[int, float], theta: float, exponent: float) -> dict[int, float]:
    """The emission gate: each share becomes s / (1 + (theta / s) ** h), renormalized."""
    gated = {n: s / (1.0 + (theta / s) ** exponent) if s > 0 else 0.0 for n, s in shares.items()}
    return _normalized(gated) or shares


def _only_enabled(shares: dict[int, float], enabled: set[int]) -> dict[int, float]:
    """Subnets with emission disabled get nothing; the others share what is left."""
    kept = {n: v if n in enabled else 0.0 for n, v in shares.items()}
    return _normalized(kept) or {n: 0.0 for n in shares}


def emission_shares(states: list[State], theta: float, exponent: float) -> dict[int, float]:
    """Share of the block's TAO emission per eligible subnet (runtime `get_shares`):
    moving-price shares, scaled by (1 - MinerBurned), through the gate, enabled subnets only."""
    eligible = [s for s in states if s.eligible]
    price_shares = _normalized({s.netuid: s.ema for s in eligible})
    if price_shares is None:
        return {}
    burned = {s.netuid: s.miner_burned for s in eligible}
    shares = _normalized({n: p * (1.0 - burned[n]) for n, p in price_shares.items()}) or dict(price_shares)
    if theta > 0:
        shares = _hill_gate(shares, theta, exponent)
    enabled = {s.netuid for s in eligible if s.emission_enabled}
    if len(enabled) < len(eligible):
        shares = _only_enabled(shares, enabled)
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


def _gate_bar(states: list[State], snap: Snapshot, theta: float, first: int, last: int) -> float:
    """The gate bar for blocks first..last: recomputed when they cross a multiple of 360 blocks."""
    if theta <= 0 or (first - 1) // GATE_INTERVAL != last // GATE_INTERVAL:
        return gate_bar(_burn_adjusted_shares(states), snap.emission_bar_rank, snap.emission_bar_quantile) or theta
    return theta


def _inject(st: State, tao_emission: float, alpha_cap: float) -> tuple[float, float, float, float]:
    """Pool injection: TAO plus price-neutral alpha, the alpha capped at `alpha_cap`; the TAO
    over the cap buys alpha for the protocol (chain buy). Returns (tao_in, alpha_in, excess, bought)."""
    pool = st.pool
    price = pool.price
    if not st.emission_enabled or tao_emission <= 0 or price <= 0:
        return 0.0, 0.0, 0.0, 0.0
    alpha_in = tao_emission / price
    tao_in = tao_emission
    if alpha_in > alpha_cap:
        alpha_in = alpha_cap
        tao_in = alpha_cap * price
    excess = tao_emission - tao_in
    bought = 0.0
    if excess > 0:
        fee, pool.fee = pool.fee, 0.0  # protocol buys pay no swap fee
        bought = pool.buy_alpha(excess)
        pool.fee = fee
        st.protocol += bought
        st.alpha_out += bought  # bought alpha leaves the pool for the protocol
    added_tao, added_alpha = pool.add_liquidity(tao_in + st.reservoir_tao, alpha_in + st.reservoir_alpha)
    st.reservoir_tao = tao_in + st.reservoir_tao - added_tao
    st.reservoir_alpha = alpha_in + st.reservoir_alpha - added_alpha
    return tao_in, alpha_in, excess, bought


def _pay_alpha(st: State, alpha_emission: float, root_prop: float, root_paid: bool, miners_sell: bool,
               root_sells: bool) -> tuple[float, float, float]:
    """Split the alpha emission [burn, recycle, owner, validator, miner]; root's share comes off the
    top of the validator slot. Returns (root_alpha, to_stakers, miner alpha withheld)."""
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
    if not root_paid:
        st.alpha_out -= root_alpha  # recycled
    elif root_sells:
        st.pool.sell_alpha(root_alpha)
        st.alpha_out -= root_alpha  # sold alpha moves into the pool
    else:
        st.staked += root_alpha  # held in validator baskets as stake
    if miners_sell and paid > 0:
        st.pool.sell_alpha(paid)
        st.staked -= paid
        st.alpha_out -= paid
    return root_alpha, to_stakers, withheld


def _first_block(st: State, share: float, n: int, tao_emission: float, injected: tuple,
                 alpha_emission: float, paid: tuple) -> dict:
    """Per-block flows of the first step, for the output and the model check."""
    tao_in, alpha_in, excess, bought = injected
    root_alpha, to_stakers, withheld = paid
    burned = alpha_emission * st.split["burn"] + (0.0 if st.recycle_withheld else withheld)
    return {
        "emission_share": share,
        "tao_emission": tao_emission / n,
        "tao_injected": tao_in / n,
        "alpha_injected": alpha_in / n,
        "chain_buy_tao": excess / n,
        "chain_buy_alpha": bought / n,
        "alpha_emission": alpha_emission / n,
        "root_alpha": root_alpha / n,
        "staker_alpha": to_stakers / n,
        "miner_alpha_withheld": withheld / n,
        "alpha_burned": burned / n,
    }


def _update_ema(states: list[State], moving_alpha: float, last: int, n: int) -> None:
    """Moving prices after the coinbase, with the runtime's age-dependent smoothing."""
    for st in states:
        if st.first_emission is None:
            continue
        since_start = last - (st.first_emission - 1)
        alpha = moving_alpha * since_start / (since_start + st.ema_halving)
        target = min(st.pool.price, 1.0)
        st.ema = target + (st.ema - target) * (1.0 - alpha) ** n


def _checkpoint(states: list[State], day: int) -> None:
    for st in states:
        st.prices[day] = st.pool.price
        st.yields[day] = st.staker_yield
        st.locked[day] = st.pool.tao - st.pool.tao_out_for(st.staked)


def simulate(snap: Snapshot, days=DEFAULT_HORIZONS, step: int = 20, miners_sell: bool = False,
             root_sells: bool = False, blocks: int | None = None) -> dict[int, State]:
    """Run the model for max(days) days (or `blocks` blocks), recording prices,
    yields and locked TAO at each of `days`. `root_sells` sells root dividends
    on arrival as before v441."""
    started = time.monotonic()
    states = [_state(s) for s in snap.started()]
    root_weighted = snap.root_tao * snap.tao_weight
    theta = snap.emission_gate_bar
    tao_issuance = snap.total_issuance
    horizon = blocks if blocks is not None else max(days) * BLOCKS_PER_DAY
    checkpoints = {d * BLOCKS_PER_DAY: d for d in days if d * BLOCKS_PER_DAY <= horizon}
    block = snap.block
    elapsed = 0
    while elapsed < horizon:
        n = min([step, horizon - elapsed] + [c - elapsed for c in checkpoints if c > elapsed])
        theta = _gate_bar(states, snap, theta, block + 1, block + n)
        shares = emission_shares(states, theta, snap.emission_gate_exponent)
        tao_per_block = block_emission(tao_issuance)
        root_paid = sum(s.ema for s in states if s.eligible) > 1.0  # else recycled (runtime root sell flag)
        for st in states:
            if st.eligible:
                share = shares.get(st.netuid, 0.0)
                tao_emission = tao_per_block * share * n
                issuance = st.pool.alpha + st.alpha_out + st.reservoir_alpha
                if not st.emission_band[1] <= issuance < st.emission_band[2]:
                    st.emission_band = halving_band(issuance)
                alpha_emission = st.emission_band[0] * n
                root_prop = root_weighted / (root_weighted + issuance) if root_weighted + issuance > 0 else 0.0
                injected = _inject(st, tao_emission, root_prop * alpha_emission)
                paid = _pay_alpha(st, alpha_emission, root_prop, root_paid, miners_sell, root_sells)
                if elapsed == 0:
                    st.first_block = _first_block(st, share, n, tao_emission, injected, alpha_emission, paid)
        tao_issuance += tao_per_block * n
        _update_ema(states, snap.moving_alpha, block + n, n)
        block += n
        elapsed += n
        if elapsed in checkpoints:
            _checkpoint(states, checkpoints[elapsed])
    log.debug("simulated %d blocks of %d subnets in steps of %d%s in %.2fs", horizon, len(states), step,
              " (miners sell)" if miners_sell else "", time.monotonic() - started)
    return {st.netuid: st for st in states}


def scenarios(snap: Snapshot, days=DEFAULT_HORIZONS, step: int = 20, root_sells: bool = False,
              executor=None) -> tuple[dict[int, State], dict[int, State]]:
    """The two runs the output needs: everybody holds (yields, price drops) and miners sell
    their incentive (the "est" columns). With an executor they run in two processes."""
    args = (snap, tuple(days), step)
    if executor is None:
        return simulate(*args, root_sells=root_sells), simulate(*args, miners_sell=True, root_sells=root_sells)
    holding = executor.submit(simulate, *args, False, root_sells)
    selling = executor.submit(simulate, *args, True, root_sells)
    return holding.result(), selling.result()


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
