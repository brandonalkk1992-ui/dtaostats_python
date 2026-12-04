"""Gamma shares: accrual every block, conversion at the paying subnet's epoch."""

import copy
import json
import unittest
from pathlib import Path

from dtaostats import gamma, simulate
from dtaostats.chain import Snapshot
from dtaostats.pool import Pool
from dtaostats.state import State

SNAPSHOT = Snapshot.from_dict(json.loads((Path(__file__).parent / "fixtures" / "snapshot_9631448.json").read_text()))


def state(netuid, tao, alpha, **kwargs):
    return State(netuid=netuid, pool=Pool(tao=tao, alpha=alpha, fee=0.001), alpha_out=1_000_000.0, staked=500_000.0,
                 protocol=0.0, reservoir_alpha=0.0, reservoir_tao=0.0, ema=tao / alpha, first_emission=1,
                 ema_halving=201_600, eligible=True, emission_enabled=True, miner_burned=0.0,
                 recycle_withheld=False, split={}, **kwargs)


class ConversionTest(unittest.TestCase):
    def setUp(self):
        self.source = state(3, 60_000.0, 3_000_000.0, gamma_shares=((51, 0.1), (28, 0.05)), gamma_pending=30.0)
        self.target = state(51, 180_000.0, 1_600_000.0, gamma_target=True)
        self.other = state(28, 20_000.0, 1_000_000.0, gamma_target=True)
        self.states = {s.netuid: s for s in (self.source, self.target, self.other)}

    def test_accrual_takes_each_share_of_the_emission(self):
        gamma.accrue(self.source, 20.0)
        self.assertAlmostEqual(self.source.gamma_pending, 30.0 + 20.0 * 0.15)

    def test_epoch_sells_the_alpha_and_buys_and_burns_the_targets(self):
        before = {n: (s.pool.tao, s.pool.alpha, s.alpha_out) for n, s in self.states.items()}
        gamma.run_epoch(self.source, self.states)
        self.assertEqual(self.source.gamma_pending, 0.0)
        self.assertEqual(self.source.gamma_waiting, {51: 0.0, 28: 0.0})
        # all 30 alpha went from outstanding into the paying subnet's pool
        self.assertAlmostEqual(self.source.pool.alpha - before[3][1], 30.0)
        self.assertAlmostEqual(before[3][2] - self.source.alpha_out, 30.0)
        paid_out = before[3][0] - self.source.pool.tao
        self.assertAlmostEqual(paid_out, 30.0 * 0.02, delta=1e-4)  # 30 alpha at 0.02 TAO
        # the targets got the TAO two thirds / one third, less both swap fees
        gained = [s.pool.tao - before[s.netuid][0] for s in (self.target, self.other)]
        self.assertAlmostEqual(gained[0] / gained[1], 2.0, delta=1e-3)
        self.assertAlmostEqual(sum(gained) / paid_out, 0.999 ** 2, delta=1e-6)
        # the alpha bought left the target's pool and stays outstanding (burned)
        bought = before[51][1] - self.target.pool.alpha
        self.assertGreater(bought, 0)
        self.assertAlmostEqual(self.target.alpha_out - before[51][2], bought)
        self.assertEqual(self.target.staked, 500_000.0)

    def test_a_share_waits_while_its_target_cannot_mint_gamma(self):
        self.other.gamma_target = False
        del self.states[51]
        gamma.run_epoch(self.source, self.states)
        self.assertAlmostEqual(self.source.gamma_waiting[51], 20.0)
        self.assertAlmostEqual(self.source.gamma_waiting[28], 10.0)
        self.assertEqual(self.source.pool.alpha, 3_000_000.0)

    def test_one_conversion_moves_a_price_by_at_most_two_percent(self):
        tiny = state(7, 2.0, 1_000.0, gamma_target=True)
        source = state(3, 60_000.0, 3_000_000.0, gamma_shares=((7, 0.1),), gamma_pending=50.0)
        price = tiny.pool.price
        gamma.run_epoch(source, {3: source, 7: tiny})
        self.assertAlmostEqual(tiny.pool.price / price, 1.02, delta=2e-4)
        self.assertGreater(source.gamma_waiting[7], 45.0)  # the rest waits for the next epoch
        gamma.run_epoch(source, {3: source, 7: tiny})
        self.assertAlmostEqual(tiny.pool.price / price, 1.02 ** 2, delta=4e-4)


class SimulationTest(unittest.TestCase):
    def with_share(self):
        snap = copy.deepcopy(SNAPSHOT)
        snap.gamma_enabled = True
        snap.subnets[51].gamma_enabled = True
        source = snap.subnets[3]
        source.gamma_shares = ((51, 0.1),)
        source.tempo, source.last_epoch_block = 360, snap.block - 100  # next epoch in 260 blocks
        return snap

    def run_days(self, snap, **kwargs):
        return simulate.simulate(snap, days=(1,), step=20, **kwargs)

    def test_a_share_lowers_the_payers_price_and_lifts_the_targets(self):
        plain, shared = self.run_days(SNAPSHOT), self.run_days(self.with_share())
        self.assertLess(shared[3].prices[1], plain[3].prices[1])
        self.assertGreater(shared[51].prices[1], plain[51].prices[1])
        # 7200 blocks of 0.1 alpha: 19 epochs converted, the rest still pending
        epochs = (7200 - 260) // 360 + 1
        sold = shared[3].pool.alpha - plain[3].pool.alpha
        self.assertAlmostEqual(sold, 0.1 * (260 + 360 * (epochs - 1)), delta=1.0)
        self.assertAlmostEqual(shared[3].gamma_pending, 0.1 * (7200 - 260 - 360 * (epochs - 1)), delta=1e-6)

    def test_an_overdue_epoch_runs_once_and_the_schedule_moves_on(self):
        snap = self.with_share()
        snap.subnets[3].last_epoch_block = snap.block - 5000  # e.g. a subnet whose epochs were held up
        result = simulate.simulate(snap, days=(), step=20, blocks=20)
        self.assertEqual(result[3].gamma_pending, 0.0)
        self.assertEqual(result[3].next_epoch, snap.block - 5000 + 360 * 14)  # the first one after the step

    def test_nothing_converts_before_the_epoch(self):
        plain = simulate.simulate(SNAPSHOT, days=(), step=20, blocks=240)
        shared = simulate.simulate(self.with_share(), days=(), step=20, blocks=240)
        self.assertEqual(shared[3].pool.price, plain[3].pool.price)
        self.assertAlmostEqual(shared[3].gamma_pending, 24.0)



if __name__ == "__main__":
    unittest.main()
