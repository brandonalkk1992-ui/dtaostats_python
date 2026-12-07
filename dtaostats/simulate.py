"""Forward simulation of the chain's emission logic without any trading.

Starting from a snapshot, the block step of runtime spec 498 is replayed (in
steps of `step` blocks):

1. TAO emission is split over eligible subnets by their moving price, scaled
   by (1 - MinerBurned) and passed through the emission gate (`emission.py`).
2. Each subnet injects TAO and price-neutral alpha into its pool, with the
   alpha capped at root_proportion x alpha emission; TAO over the cap is
   swapped for alpha (chain buys, protocol-owned alpha).
3. Alpha emission is split by the subnet's emission weights
   [burn, recycle, owner, validator, miner] and its gamma shares; root takes
   its baseline share off the top of the validator slot. Miner incentive
   withheld by MinerBurned is burned or recycled.
4. At a subnet's epoch its gamma shares are converted (`gamma.py`).
5. Moving prices follow the pool price with the runtime's EMA.

Nobody trades, stakes or unstakes. The two things the chain leaves to its
users are a `Scenario`: how much of root's dividends is sold (the chain pays
them into validator baskets and they are sold when stakers claim), and
whether miners sell their incentive.
"""

import logging
import math
import time
from dataclasses import dataclass

from . import gamma
from .chain import Snapshot
from .emission import emission_shares, next_gate_bar
from .metrics import DEFAULT_VALIDATOR_SHARE, block_emission, halving_band
from .state import State, initial_states

log = logging.getLogger(__name__)

BLOCKS_PER_DAY = 7200
DEFAULT_HORIZONS = (1, 7, 28)  # days


@dataclass(frozen=True)
class Scenario:
    """What the receivers of emission do with it; everything else follows the chain."""
    root_selling: float = 1.0  # share of root's dividends sold as they are paid (0 = never claimed)
    miners_sell: bool = False  # miners sell all the incentive they receive


ROOT_SELLS = Scenario()


@dataclass
class Network:
    """Network-wide values of one run."""
    snap: Snapshot
    scenario: Scenario
    states: list[State]
    by_netuid: dict[int, State]
    gate_bar: float
    tao_issuance: float
    block: int
    root_weighted: float  # root's TAO times the TAO weight: the numerator of every root proportion
    gamma_payers: list[State]  # the subnets with gamma shares


def _inject(st: State, tao_emission: float, alpha_cap: float) -> tuple[float, float, float, float]:
    """Pool injection: TAO plus price-neutral alpha, the alpha capped at `alpha_cap`; the TAO
    over the cap buys alpha for the protocol (chain buy). Returns (tao_in, alpha_in, excess, bought)."""
    pool = st.pool
    # the runtime divides by the price as a U96F32, so cut to 32 fractional bits (`get_subnet_terms`)
    price = math.floor(pool.price * 2**32) / 2**32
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
        bought = pool.buy_alpha(excess, fee_free=True)
        st.protocol += bought
        st.alpha_out += bought  # bought alpha leaves the pool for the protocol
    added_tao, added_alpha = pool.add_liquidity(tao_in + st.reservoir_tao, alpha_in + st.reservoir_alpha)
    st.reservoir_tao = tao_in + st.reservoir_tao - added_tao
    st.reservoir_alpha = alpha_in + st.reservoir_alpha - added_alpha
    return tao_in, alpha_in, excess, bought


def _pay_root(st: State, root_alpha: float, root_paid: bool, selling: float) -> float:
    """Root's dividends: recycled while the sum of moving prices is at most 1, else sold in
    the share `selling` and kept as stake for the rest. Returns the alpha sold."""
    if not root_paid:
        st.alpha_out -= root_alpha
        return 0.0
    sold = root_alpha * selling
    st.pool.sell_alpha(sold)
    st.alpha_out -= sold  # sold alpha moves into the pool
    st.staked += root_alpha - sold  # the rest stays in the validators' baskets
    return sold


def _pay_alpha(st: State, alpha_emission: float, root_weighted: float, root_paid: bool,
               scenario: Scenario) -> tuple[float, float, float, float]:
    """Split the alpha emission [burn, recycle, owner, validator, miner]; root's share comes off
    the top of the validator slot and the gamma shares wait for the epoch.
    Returns (root_alpha, root alpha sold, to_stakers, miner alpha withheld)."""
    split = st.split
    st.alpha_out += alpha_emission
    st.alpha_out -= alpha_emission * split["recycle"]  # burn stays in alpha_out, recycle leaves it
    # Root's proportion is read again here, after the block's alpha is minted (injection, alpha
    # out, recycle), as `emit_to_subnets` does; the injection cap used the one from before.
    issuance = st.pool.alpha + st.alpha_out + st.reservoir_alpha
    root_prop = root_weighted / (root_weighted + issuance) if root_weighted + issuance > 0 else 0.0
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
    root_sold = _pay_root(st, root_alpha, root_paid, scenario.root_selling)
    if scenario.miners_sell and paid > 0:
        st.pool.sell_alpha(paid)
        st.staked -= paid
        st.alpha_out -= paid
    if st.gamma_shares:
        gamma.accrue(st, alpha_emission)
    return root_alpha, root_sold, to_stakers, withheld


def _first_block(st: State, share: float, n: int, tao_emission: float, injected: tuple,
                 alpha_emission: float, paid: tuple, root_paid: bool) -> dict:
    """Per-block flows of the first step, for the output and the model check."""
    tao_in, alpha_in, excess, bought = injected
    root_alpha, root_sold, to_stakers, withheld = paid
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
        "root_alpha_sold": root_sold / n,
        "staker_alpha": to_stakers / n,
        "miner_alpha_withheld": withheld / n,
        "alpha_burned": burned / n,
        "root_paid": root_paid,
    }


def _emit(net: Network, st: State, tao_emission: float, share: float, n: int, root_paid: bool) -> None:
    """n blocks of emission for one subnet: injection, chain buy and the alpha emission split."""
    issuance = st.pool.alpha + st.alpha_out + st.reservoir_alpha
    if not st.emission_band[1] <= issuance < st.emission_band[2]:
        st.emission_band = halving_band(issuance)
    alpha_emission = st.emission_band[0] * n
    root_prop = net.root_weighted / (net.root_weighted + issuance) if net.root_weighted + issuance > 0 else 0.0
    injected = _inject(st, tao_emission, root_prop * alpha_emission)
    paid = _pay_alpha(st, alpha_emission, net.root_weighted, root_paid, net.scenario)
    if not st.first_block:
        st.first_block = _first_block(st, share, n, tao_emission, injected, alpha_emission, paid, root_paid)


def _run_epochs(net: Network) -> None:
    """Convert the gamma shares of every subnet whose epoch fell in the blocks just simulated
    (once, also when a tempo shorter than the step put several epochs there)."""
    for st in net.gamma_payers:
        if st.next_epoch <= net.block:
            gamma.run_epoch(st, net.by_netuid)
            st.next_epoch += st.tempo * ((net.block - st.next_epoch) // st.tempo + 1)


def _update_ema(net: Network, n: int) -> None:
    """Moving prices after the coinbase, with the runtime's age-dependent smoothing."""
    for st in net.states:
        if st.first_emission is None:
            continue
        since_start = net.block - (st.first_emission - 1)
        alpha = net.snap.moving_alpha * since_start / (since_start + st.ema_halving)
        target = min(st.pool.price, 1.0)
        st.ema = target + (st.ema - target) * (1.0 - alpha) ** n


def _step(net: Network, n: int) -> None:
    """Advance every subnet by n blocks, in the order of the chain's block step."""
    snap = net.snap
    net.gate_bar = next_gate_bar(net.states, snap, net.gate_bar, net.block + 1, net.block + n)
    shares = emission_shares(net.states, net.gate_bar, snap.emission_gate_exponent)
    tao_emission = block_emission(net.tao_issuance) * n
    root_paid = sum(s.ema for s in net.states if s.eligible) > 1.0  # else recycled (runtime root sell flag)
    for st in net.states:
        if st.eligible:
            share = shares.get(st.netuid, 0.0)
            _emit(net, st, tao_emission * share, share, n, root_paid)
    net.tao_issuance += tao_emission
    net.block += n
    _run_epochs(net)
    _update_ema(net, n)


def _checkpoint(states: list[State], day: int) -> None:
    for st in states:
        st.prices[day] = st.pool.price
        st.yields[day] = st.staker_yield
        st.locked[day] = st.pool.tao - st.pool.tao_out_for(st.staked)


def _network(snap: Snapshot, scenario: Scenario) -> Network:
    states = initial_states(snap)
    return Network(snap, scenario, states, {st.netuid: st for st in states}, snap.emission_gate_bar,
                   snap.total_issuance, snap.block, snap.root_tao * snap.tao_weight,
                   [st for st in states if st.gamma_shares])


def simulate(snap: Snapshot, days=DEFAULT_HORIZONS, step: int = 20, scenario: Scenario = ROOT_SELLS,
             blocks: int | None = None) -> dict[int, State]:
    """Run the model for max(days) days (or `blocks` blocks), recording prices, yields and
    locked TAO at each of `days`."""
    started = time.monotonic()
    net = _network(snap, scenario)
    states = net.states
    horizon = blocks if blocks is not None else max(days) * BLOCKS_PER_DAY
    checkpoints = {d * BLOCKS_PER_DAY: d for d in days if d * BLOCKS_PER_DAY <= horizon}
    elapsed = 0
    while elapsed < horizon:
        n = min([step, horizon - elapsed] + [c - elapsed for c in checkpoints if c > elapsed])
        _step(net, n)
        elapsed += n
        if elapsed in checkpoints:
            _checkpoint(states, checkpoints[elapsed])
    log.debug("simulated %d blocks of %d subnets in steps of %d (%s) in %.2fs", horizon, len(states), step,
              scenario, time.monotonic() - started)
    return net.by_netuid


def scenarios(snap: Snapshot, days=DEFAULT_HORIZONS, step: int = 20, root_selling: float = 1.0,
              executor=None) -> tuple[dict[int, State], dict[int, State]]:
    """The two runs the output needs: the price drops and yields while root sells, and the same
    while miners sell their incentive too (the "est" columns). With an executor they run in
    two processes."""
    base, selling = Scenario(root_selling), Scenario(root_selling, miners_sell=True)
    args = (snap, tuple(days), step)
    if executor is None:
        runs = simulate(*args, base), simulate(*args, selling)
    else:
        first, second = executor.submit(simulate, *args, base), executor.submit(simulate, *args, selling)
        runs = first.result(), second.result()
    # The per-block flows written are the next block's, from a run of one block: a step's
    # flows are its average, and a chain buy of `step` blocks at once is not `step` buys.
    for netuid, st in simulate(snap, days=(), step=1, scenario=base, blocks=1).items():
        for run in runs:
            run[netuid].first_block = st.first_block
    return runs


def one_block(snap: Snapshot) -> dict[int, dict]:
    """The model's flows for block snap.block + 1, per eligible subnet.

    Runs the same code as `simulate` for a single block, to compare with what
    the chain records for that block (SubnetTaoInEmission, SubnetAlphaInEmission,
    SubnetExcessTao, SubnetAlphaOutEmission) and with what it adds to root's and the
    stakers' pending alpha (PendingRootAlphaDivs, PendingValidatorEmission).
    """
    states = simulate(snap, days=(), step=1, blocks=1)
    return {
        netuid: {
            "tao_in": st.first_block["tao_injected"],
            "alpha_in": st.first_block["alpha_injected"],
            "excess_tao": st.first_block["chain_buy_tao"],
            "alpha_out": st.first_block["alpha_emission"],
            "root_alpha": st.first_block["root_alpha"],
            "staker_alpha": st.first_block["staker_alpha"],
            "root_paid": st.first_block["root_paid"],
            "share": st.first_block["emission_share"],
        }
        for netuid, st in states.items() if st.eligible
    }
