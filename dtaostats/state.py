"""The per-subnet state a simulation moves forward, built from a snapshot."""

import math
from dataclasses import dataclass, field

from .chain import Snapshot, Subnet
from .metrics import emission_split
from .pool import Pool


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
    gamma_shares: tuple = ()  # (target subnet, share of the alpha emission) pairs
    gamma_pending: float = 0.0  # alpha accrued for the shares since the last epoch
    gamma_waiting: dict = field(default_factory=dict)  # target -> alpha an epoch could not convert
    gamma_target: bool = False  # gamma can be minted here, so other subnets' shares can convert
    tempo: int = 360
    next_epoch: float = math.inf  # block of the next epoch
    start_price: float = 0.0
    staker_yield: float = 0.0  # sum over blocks of alpha paid to alpha stakers / alpha staked
    prices: dict = field(default_factory=dict)  # day -> pool price
    yields: dict = field(default_factory=dict)  # day -> cumulative staker yield
    locked: dict = field(default_factory=dict)  # day -> TAO that stays in the pool if all stakers sell
    first_block: dict = field(default_factory=dict)  # per-block flows of the first block
    emission_band: tuple = (0.0, 0.0, -1.0)  # (alpha per block, issuance range) from halving_band


def _state(snap: Snapshot, s: Subnet) -> State:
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
        gamma_shares=tuple((int(target), float(share)) for target, share in s.gamma_shares),
        gamma_pending=s.gamma_pending,
        gamma_target=snap.gamma_enabled and s.gamma_enabled and s.subtoken_enabled,
        tempo=s.tempo,
        next_epoch=s.last_epoch_block + s.tempo if s.tempo > 0 else math.inf,  # the scheduler's period is the tempo
        start_price=pool.price,
    )


def initial_states(snap: Snapshot) -> list[State]:
    """One state per dynamic subnet whose emission has started."""
    return [_state(snap, s) for s in snap.started()]
