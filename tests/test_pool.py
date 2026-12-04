import unittest

from dtaostats.pool import Pool


class PoolTest(unittest.TestCase):
    def test_price_uses_the_weights(self):
        self.assertAlmostEqual(Pool(tao=100, alpha=1000).price, 0.1)
        self.assertAlmostEqual(Pool(tao=100, alpha=1000, w2=0.25).price, 0.3)

    def test_swaps_keep_the_balancer_invariant(self):
        for w2 in (0.5, 0.3, 0.7):
            pool = Pool(tao=500.0, alpha=200_000.0, w2=w2)
            invariant = pool.alpha ** pool.w1 * pool.tao ** pool.w2
            pool.buy_alpha(25.0)
            self.assertAlmostEqual(pool.alpha ** pool.w1 * pool.tao ** pool.w2 / invariant, 1.0, places=12)
            pool.sell_alpha(30_000.0)
            self.assertAlmostEqual(pool.alpha ** pool.w1 * pool.tao ** pool.w2 / invariant, 1.0, places=12)

    def test_round_trip_without_fee_returns_the_input(self):
        pool = Pool(tao=500.0, alpha=200_000.0, w2=0.4)
        alpha = pool.buy_alpha(10.0)
        self.assertAlmostEqual(pool.sell_alpha(alpha), 10.0, places=9)

    def test_fee_reduces_the_output(self):
        self.assertLess(Pool(tao=500.0, alpha=200_000.0, fee=0.001).buy_alpha(10.0),
                        Pool(tao=500.0, alpha=200_000.0).buy_alpha(10.0))

    def test_the_fee_goes_to_the_block_author_not_the_pool(self):
        # purchase: the fee leaves the subnet, the rest enters the pool
        pool = Pool(tao=500.0, alpha=200_000.0, fee=0.01)
        pool.buy_alpha(10.0)
        self.assertAlmostEqual(pool.tao, 509.9)
        self.assertEqual(Pool(tao=500.0, alpha=200_000.0, fee=0.01).buy_alpha(10.0, fee_free=True),
                         Pool(tao=500.0, alpha=200_000.0).buy_alpha(10.0))
        # sale: the fee is alpha that is sold as well, so the pool moves as in a fee-free sale
        pool, free = Pool(tao=500.0, alpha=200_000.0, fee=0.01), Pool(tao=500.0, alpha=200_000.0)
        seller = pool.seller_tao(30_000.0)
        self.assertEqual(pool.sell_alpha(30_000.0), free.sell_alpha(30_000.0))
        self.assertEqual((pool.tao, pool.alpha), (free.tao, free.alpha))
        self.assertAlmostEqual(seller, Pool(tao=500.0, alpha=200_000.0).tao_out_for(29_700.0))
        self.assertLess(seller, 500.0 - pool.tao)

    def test_price_limits_of_a_trade(self):
        for w2 in (0.5, 0.3):
            pool = Pool(tao=500.0, alpha=200_000.0, w2=w2)
            price = pool.price
            pool.sell_alpha(pool.max_alpha_in(0.02))
            self.assertAlmostEqual(pool.price / price, 0.98)
            price = pool.price
            pool.buy_alpha(pool.max_tao_in(0.02))
            self.assertAlmostEqual(pool.price / price, 1.02)

    def test_quote_matches_the_swap(self):
        pool = Pool(tao=500.0, alpha=200_000.0, w2=0.45)
        quoted = pool.tao_out_for(12_345.0)
        self.assertAlmostEqual(pool.sell_alpha(12_345.0), quoted)

    def test_adding_liquidity_keeps_the_price(self):
        pool = Pool(tao=500.0, alpha=200_000.0)
        price = pool.price
        added = pool.add_liquidity(5.0, 1_000.0)  # not in the price ratio
        self.assertEqual(added, (5.0, 1_000.0))
        self.assertAlmostEqual(pool.price, price, places=15)
        self.assertNotAlmostEqual(pool.w2, 0.5)

    def test_weights_out_of_range_go_to_the_reservoir(self):
        pool = Pool(tao=1.0, alpha=1_000.0)
        self.assertEqual(pool.add_liquidity(1_000.0, 0.0), (0.0, 0.0))
        self.assertEqual((pool.tao, pool.alpha, pool.w2), (1.0, 1_000.0, 0.5))


if __name__ == "__main__":
    unittest.main()
