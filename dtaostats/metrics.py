"""Statistics of the current chain state, per subnet (no simulation).

Definitions follow the original dtaostats output, computed with the pool's
actual Balancer weights instead of a constant-product approximation (they
agree to ~1e-7 while the weights are 0.5) and with the chain's own
deregistration rule.
"""

import math

from .chain import Snapshot, Subnet
from .pool import Pool

# Root is paid V0 * root_proportion of a subnet's emission off the top of the
# validator slot, with V0 the default validator share (runtime
# `baseline_root_emission_share`), whatever split the subnet owner chose.
DEFAULT_VALIDATOR_SHARE = 0.41
TOTAL_SUPPLY = 21_000_000.0


def block_emission(issuance: float) -> float:
    """Tokens minted per block for a given issuance (TAO or a subnet's alpha).

    Halves each time issuance crosses the midpoint of the remaining supply
    (runtime `get_block_emission_for_issuance`, 1 token per block before the
    first halving).
    """
    if issuance >= TOTAL_SUPPLY:
        return 0.0
    halvings = math.floor(math.log2(1.0 / (1.0 - issuance / TOTAL_SUPPLY)))
    return 1.0 / (2 ** halvings)


def halving_band(issuance: float) -> tuple[float, float, float]:
    """(block emission, lowest issuance, issuance where it halves next): `block_emission` is
    constant inside the band, so a simulation only recomputes it when issuance leaves it."""
    if issuance >= TOTAL_SUPPLY:
        return 0.0, TOTAL_SUPPLY, math.inf
    halvings = math.floor(math.log2(1.0 / (1.0 - issuance / TOTAL_SUPPLY)))
    return 1.0 / 2 ** halvings, TOTAL_SUPPLY * (1 - 2.0 ** -halvings), TOTAL_SUPPLY * (1 - 2.0 ** -(halvings + 1))


def alpha_issuance(s: Subnet) -> float:
    return s.alpha_in + s.alpha_out + s.alpha_reservoir


def root_proportion(root_tao_weighted: float, issuance: float) -> float:
    total = root_tao_weighted + issuance
    return root_tao_weighted / total if total > 0 else 0.0


def emission_split(s: Subnet) -> dict[str, float]:
    weights = (list(s.emission_weights) + [0.0] * 5)[:5]
    return dict(zip(("burn", "recycle", "owner", "validator", "miner"), weights, strict=True))


def root_share(s: Subnet, root_prop: float) -> float:
    """Root's share of the subnet's alpha emission, capped at the validator slot."""
    return min(DEFAULT_VALIDATOR_SHARE * root_prop, emission_split(s)["validator"])


def pool_of(s: Subnet) -> Pool:
    return Pool(tao=s.tao_in, alpha=s.alpha_in, w2=s.quote_weight, fee=s.fee_rate)


def state_metrics(snap: Snapshot, s: Subnet) -> dict:
    """Pool, supply and deregistration figures of one subnet."""
    tao, ain = s.tao_in, s.alpha_in
    staked = s.alpha_staked
    held = staked + s.protocol_alpha  # protocol-owned alpha counts as held, but is never sold
    pool = pool_of(s)
    trading_price = pool.price

    # Everything stakers hold dumped into the pool (protocol alpha stays put).
    tao_locked = tao - pool.tao_out_for(staked)
    low_price = Pool(tao=tao_locked, alpha=ain + staked, w2=s.quote_weight).price

    # Dissolution pays the pool TAO pro rata over all alpha value; subnets
    # registered after TaoInRefundDeploymentBlock also count the pool's own alpha.
    dereg_unfavorable = s.registered_at > snap.tao_in_refund_deployment_block
    if dereg_unfavorable:
        liq_price = tao / (ain + held) if ain + held > 0 else 0.0
    else:
        liq_price = tao / held if held > 0 else 0.0

    # Equilibrium between the pool price and the (legacy) liquidation price
    # tao/held, reached by trading between holders and the pool: alpha_in -> w1 * S.
    total = ain + held
    eq_price = 0.0
    if total > 0 and ain > 0:
        alpha_eq = pool.w1 * total
        tao_eq = tao * (ain / alpha_eq) ** (pool.w1 / pool.w2)
        eq_price = tao_eq / (total - alpha_eq)
    dereg_excess = tao - held * eq_price if held > 0 and tao / held > trading_price else 0.0

    issuance = alpha_issuance(s)
    rp = root_proportion(snap.root_tao * snap.tao_weight, issuance)
    immunity_left = s.registered_at + snap.network_immunity_period - snap.block
    return {
        "price": tao / ain if ain > 0 else 0.0,
        "trading_price": trading_price,
        "moving_price": s.moving_price,
        "low_price": low_price,
        "eq_price": eq_price,
        "tao_in": tao,
        "alpha_in": ain,
        "alpha_out": s.alpha_out,
        "alpha_held": held,
        "alpha_staked": staked,
        "alpha_protocol": s.protocol_alpha,
        "alpha_burned": s.alpha_out - held,
        "alpha_ratio": ain / held if held > 0 else 0.0,
        "tao_locked": tao_locked,
        "tao_dereg_excess": dereg_excess,
        "liq_price": liq_price,
        "root_prop": rp,
        "registered_at": s.registered_at,
        "immunity_left_blocks": immunity_left,
        "dereg_unfavorable": dereg_unfavorable,
        "pool_quote_weight": s.quote_weight,
        "alpha_issuance": issuance,
    }


def dereg_ranks(snap: Snapshot) -> dict[int, int]:
    """Position in the deregistration queue: lowest moving price among
    non-immune subnets goes first, ties to the earliest registration
    (runtime `get_network_to_prune`). 1 = next to be deregistered."""
    candidates = [s for s in snap.dynamic()
                  if snap.block >= s.registered_at + snap.network_immunity_period]
    candidates.sort(key=lambda s: (s.moving_price, s.registered_at))
    return {s.netuid: rank for rank, s in enumerate(candidates, 1)}
