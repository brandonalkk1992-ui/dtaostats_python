"""Balancer pool math of the subtensor swap pallet, in floating point.

A subnet pool holds x alpha (base) and y TAO (quote) with weights
w1 (alpha) + w2 (TAO) = 1; only w2 is stored on chain (SwapBalancer).

    price             p  = (w1 * y) / (w2 * x)
    sell dx alpha  -> dy = y * (1 - (x / (x + dx)) ** (w1 / w2))
    buy with dy TAO -> dx = x * (1 - (y / (y + dy)) ** (w2 / w1))

Adding liquidity disproportionally keeps the price by moving the weights
(`update_weights_for_added_liquidity`); amounts that would push a weight
outside [0.01, 0.99] stay in a reservoir.

The swap fee goes to the block author and never stays in the pool. On a sale
it is taken in alpha and sold too (`settle_alpha_fee_to_author`), so all the
alpha lands in the pool; on a purchase it is taken in TAO and leaves the
subnet, so only the rest reaches the pool.
"""

from dataclasses import dataclass

MIN_WEIGHT = 0.01


@dataclass
class Pool:
    tao: float  # y, TAO reserve (SubnetTAO)
    alpha: float  # x, alpha reserve (SubnetAlphaIn)
    w2: float = 0.5  # quote (TAO) weight
    fee: float = 0.0  # swap fee rate (fraction of the input), paid to the block author

    @property
    def w1(self) -> float:
        return 1.0 - self.w2

    @property
    def price(self) -> float:
        if self.alpha <= 0:
            return 0.0
        return ((1.0 - self.w2) * self.tao) / (self.w2 * self.alpha)  # w1 inlined: hot path

    def sell_alpha(self, dx: float) -> float:
        """Swap dx alpha into the pool; returns the TAO that leaves it. A fee does not change
        the pool's side of the trade, only who gets that TAO (see `seller_tao`)."""
        if dx <= 0 or self.alpha <= 0:
            return 0.0
        dy = self.tao * (1.0 - (self.alpha / (self.alpha + dx)) ** (self.w1 / self.w2))
        self.alpha += dx
        self.tao -= dy
        return dy

    def seller_tao(self, dx: float) -> float:
        """What a seller of dx alpha receives: the TAO for the alpha left after the fee.
        The rest of what `sell_alpha` takes out goes to the block author."""
        return self.tao_out_for(dx * (1.0 - self.fee))

    def buy_alpha(self, dy: float, fee_free: bool = False) -> float:
        """Swap dy TAO for alpha; returns the alpha paid out. Chain buys pay no fee."""
        if dy <= 0 or self.tao <= 0:
            return 0.0
        dy_in = dy if fee_free else dy * (1.0 - self.fee)
        dx = self.alpha * (1.0 - (self.tao / (self.tao + dy_in)) ** (self.w2 / self.w1))
        self.tao += dy_in
        self.alpha -= dx
        return dx

    def max_alpha_in(self, drop: float) -> float:
        """Alpha a sale can bring in before the price has fallen by the fraction `drop`:
        selling dx moves the price by (x / (x + dx)) ** (1 / w2)."""
        return self.alpha * ((1.0 - drop) ** -self.w2 - 1.0)

    def max_tao_in(self, rise: float) -> float:
        """TAO a purchase can bring in before the price has risen by the fraction `rise`:
        paying dy moves the price by ((y + dy) / y) ** (1 / w1)."""
        return self.tao * ((1.0 + rise) ** self.w1 - 1.0)

    def tao_out_for(self, dx: float) -> float:
        """TAO that selling dx alpha would pay, without changing the pool."""
        if dx <= 0 or self.alpha <= 0:
            return 0.0
        return self.tao * (1.0 - (self.alpha / (self.alpha + dx)) ** (self.w1 / self.w2))

    def add_liquidity(self, dy: float, dx: float) -> tuple[float, float]:
        """Add dy TAO and dx alpha at the current price by moving the weights.

        Returns the (TAO, alpha) that became part of the pool; the runtime keeps
        the rest in reservoirs when a weight would leave [MIN_WEIGHT, 1 - MIN_WEIGHT].
        """
        for tao, alpha in ((dy, dx), (0.0, dx), (dy, 0.0)):
            new_tao = self.tao + tao
            new_alpha = self.alpha + alpha
            if new_tao <= 0 or new_alpha <= 0:
                continue
            # keep p = (w1 / w2) * (y / x) unchanged: w2' = y' / (p x' + y')
            w2 = new_tao / (self.price * new_alpha + new_tao) if self.alpha > 0 else 0.5
            if MIN_WEIGHT <= w2 <= 1.0 - MIN_WEIGHT:
                self.w2 = w2
                self.tao = new_tao
                self.alpha = new_alpha
                return tao, alpha
        return 0.0, 0.0
