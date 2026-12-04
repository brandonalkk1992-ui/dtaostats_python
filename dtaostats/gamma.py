"""Gamma shares: alpha emission a subnet turns into another subnet's gamma.

A subnet can give up to 10% of its alpha emission to each of several
whitelisted subnets (`SubnetGammaEmission`). That alpha accrues every block
and is converted at the paying subnet's epoch (runtime `mint_gamma_emission`):
it is sold into the subnet's own pool, and the TAO buys the target subnet's
alpha, which is burned. So a gamma share is sell pressure on the paying
subnet and buy pressure on the target.

One conversion may move neither price by more than 2%; alpha beyond that
waits for the next epoch. The chain measures the 2% from the fast moving
price or the spot price, whichever is stricter; without trading the two stay
close, so the spot price is used for both here.
"""

MAX_PRICE_MOVE = 0.02  # runtime GAMMA_EMISSION_MAX_SLIPPAGE_BPS


def accrue(st, alpha_emission: float) -> None:
    """Set aside the gamma shares' part of this alpha emission until the epoch."""
    for _, share in st.gamma_shares:
        st.gamma_pending += alpha_emission * share


def _convert(source, target, alpha: float) -> float:
    """Sell up to `alpha` into the source's pool, buy the target's alpha with the TAO and burn
    it. Returns the alpha sold."""
    price = source.pool.price
    if price <= 0:
        return 0.0
    room = target.pool.max_tao_in(MAX_PRICE_MOVE) / price  # what the target's pool takes, in source alpha
    sold = min(alpha, room, source.pool.max_alpha_in(MAX_PRICE_MOVE))
    if sold <= 0:
        return 0.0
    tao = source.pool.seller_tao(sold)
    source.pool.sell_alpha(sold)
    source.alpha_out -= sold  # the alpha moves from outstanding into the pool
    target.alpha_out += target.pool.buy_alpha(tao)  # burned alpha stays outstanding, held by nobody
    return sold


def run_epoch(source, states: dict) -> None:
    """Allot the accrued alpha to the shares by size and convert each one; a share whose
    target cannot mint gamma, or whose trade hits a price limit, keeps its alpha waiting."""
    total = sum(share for _, share in source.gamma_shares)
    if total <= 0:
        return
    pending, source.gamma_pending = source.gamma_pending, 0.0
    for target_netuid, share in source.gamma_shares:
        alpha = source.gamma_waiting.get(target_netuid, 0.0) + pending * share / total
        target = states.get(target_netuid)
        if target is not None and target.gamma_target:
            alpha -= _convert(source, target, alpha)
        source.gamma_waiting[target_netuid] = alpha
