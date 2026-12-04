"""How a block's TAO emission is shared between subnets (runtime `get_shares`).

Moving-price shares are scaled by (1 - MinerBurned) and passed through the
Hill emission gate; subnets with emission disabled get nothing. The gate bar
is the share of the subnet ranked `EmissionBarRank` and is recomputed every
360 blocks.
"""

from .chain import Snapshot

GATE_INTERVAL = 360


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


def _price_shares(states: list) -> dict[int, float] | None:
    """Each eligible subnet's share of the sum of moving prices."""
    return _normalized({s.netuid: s.ema for s in states if s.eligible})


def _burn_adjusted(states: list, price_shares: dict[int, float]) -> dict[int, float] | None:
    """Price shares scaled by (1 - MinerBurned): what the gate bar is computed from."""
    burned = {s.netuid: s.miner_burned for s in states if s.eligible}
    return _normalized({n: p * (1.0 - burned[n]) for n, p in price_shares.items()})


def emission_shares(states: list, theta: float, exponent: float) -> dict[int, float]:
    """Share of the block's TAO emission per eligible subnet."""
    price_shares = _price_shares(states)
    if price_shares is None:
        return {}
    shares = _burn_adjusted(states, price_shares) or dict(price_shares)
    if theta > 0:
        shares = _hill_gate(shares, theta, exponent)
    eligible = [s for s in states if s.eligible]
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


def next_gate_bar(states: list, snap: Snapshot, theta: float, first: int, last: int) -> float:
    """The gate bar for blocks first..last: recomputed when they cross a multiple of 360 blocks."""
    if theta > 0 and (first - 1) // GATE_INTERVAL == last // GATE_INTERVAL:
        return theta
    price_shares = _price_shares(states)
    shares = _burn_adjusted(states, price_shares) if price_shares else None
    return gate_bar(shares or {}, snap.emission_bar_rank, snap.emission_bar_quantile) or theta
