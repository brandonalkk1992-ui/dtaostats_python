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
DTAO_LAUNCH_BLOCK = 4_920_350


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


def _equilibrium(pool: Pool, held: float) -> tuple[float, float]:
    """(eq_price, tao_dereg_excess): the price where the pool price and the legacy liquidation
    price tao/held meet when holders trade with the pool (alpha_in -> w1 * all alpha), and the
    TAO beyond it while liquidation pays more than the price."""
    total = pool.alpha + held
    if total <= 0 or pool.alpha <= 0:
        return 0.0, 0.0
    alpha_eq = pool.w1 * total
    tao_eq = pool.tao * (pool.alpha / alpha_eq) ** (pool.w1 / pool.w2)
    eq_price = tao_eq / (total - alpha_eq)
    excess = pool.tao - held * eq_price if held > 0 and pool.tao / held > pool.price else 0.0
    return eq_price, excess


def _liquidation_price(snap: Snapshot, s: Subnet, held: float) -> tuple[float, bool]:
    """(liq_price, dereg_unfavorable). Dissolution pays the pool's TAO pro rata over all alpha
    value; subnets registered after TaoInRefundDeploymentBlock also count the pool's own alpha."""
    unfavorable = s.registered_at > snap.tao_in_refund_deployment_block
    alpha = s.alpha_in + held if unfavorable else held
    return (s.tao_in / alpha if alpha > 0 else 0.0), unfavorable


TAKEOVER_TAO = 3000  # the "TH" of the original CSV
TAKEOVER_POOL_SHARE = 0.05


def takeover_scenario(s: Subnet) -> dict:
    """The takeover scenario columns of the original dtaostats.csv, `TH` to `underwater`,
    for a 3,000 TAO entry; they match dtaostats.io to 13 digits.

    `F` and the `gain` columns are not here: the site's numbers obey gain = tao_in * (1 - F),
    but the formula of F is not published and could not be recovered from them."""
    if s.tao_in <= 0 or not 0 < s.quote_weight < 1:
        return {}
    size = TAKEOVER_TAO / s.tao_in
    stake = max(size - TAKEOVER_POOL_SHARE, 0)
    phi = size - stake
    exponent = s.quote_weight / (1 - s.quote_weight)
    a = (1 - phi) ** (1 / s.quote_weight)
    x1 = a / (a + stake)
    x2 = (1 + stake) / (a + stake)
    debt = phi * s.alpha_in
    bought = s.alpha_in * x1 ** exponent * (1 - x2 ** -exponent)
    return {"TH": TAKEOVER_TAO, "TH0f": size, "w2": s.quote_weight, "X1": x1, "X2": x2, "stakef": stake,
            "phi": phi, "adebt": debt, "abought": bought, "underwater": bought < debt}


def state_metrics(snap: Snapshot, s: Subnet) -> dict:
    """Pool, supply and deregistration figures of one subnet."""
    tao, ain = s.tao_in, s.alpha_in
    staked = s.alpha_staked
    held = staked + s.protocol_alpha  # protocol-owned alpha counts as held, but is never sold
    pool = pool_of(s)
    # Everything stakers hold dumped into the pool (protocol alpha stays put).
    tao_locked = tao - pool.tao_out_for(staked)
    liq_price, dereg_unfavorable = _liquidation_price(snap, s, held)
    eq_price, dereg_excess = _equilibrium(pool, held)
    issuance = alpha_issuance(s)
    return {
        "price": tao / ain if ain > 0 else 0.0,
        "trading_price": pool.price,
        "moving_price": s.moving_price,
        "low_price": Pool(tao=tao_locked, alpha=ain + staked, w2=s.quote_weight).price,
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
        "root_prop": root_proportion(snap.root_tao * snap.tao_weight, issuance),
        # subnets older than dTAO count from its launch, as dtaostats.io reports them
        "registered_at": max(s.registered_at, DTAO_LAUNCH_BLOCK),
        "immunity_left_blocks": s.registered_at + snap.network_immunity_period - snap.block,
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
