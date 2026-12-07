"""Checks against real data captured at block 9631448.

fixtures/snapshot_9631448.json       chain state read by dtaostats.chain.fetch
fixtures/chain_flows_9631449.json    what the chain recorded for the next block
fixtures/dtaostats_io_9631448.*      the dtaostats.io files of that block
"""

import csv
import json
import unittest
from pathlib import Path

from dtaostats import simulate
from dtaostats.chain import Snapshot
from dtaostats.metrics import state_metrics, takeover_scenario

FIXTURES = Path(__file__).parent / "fixtures"
BLOCK = 9631448


def load(name):
    return json.loads((FIXTURES / name).read_text())


SNAPSHOT = Snapshot.from_dict(load(f"snapshot_{BLOCK}.json"))
DTAOSTATS = load(f"dtaostats_io_{BLOCK}.json")
DTAOSTATS_CSV = {int(r["sn"]): r for r in csv.DictReader((FIXTURES / f"dtaostats_io_{BLOCK}.csv").open())}


class CurrentStateTest(unittest.TestCase):
    """Pool and supply figures agree with dtaostats.io where the definition is unchanged."""

    def test_same_values_as_dtaostats_io(self):
        # dtaostats.io treats every pool as 50/50; we use the pool's Balancer weights,
        # which are within ~4e-7 of 0.5 today, hence agreement to a few 1e-6.
        fields = ["price", "trading_price", "tao_in", "alpha_in", "alpha_held", "alpha_ratio",
                  "tao_locked", "low_price", "liq_price"]
        for key, theirs in DTAOSTATS.items():
            if not key.startswith("sn"):
                continue
            ours = state_metrics(SNAPSHOT, SNAPSHOT.subnets[int(key[2:])])
            for field in fields:
                with self.subTest(subnet=key, field=field):
                    self.assertAlmostEqual(ours[field] / theirs[field], 1.0, delta=1e-5)
            with self.subTest(subnet=key, field="eq_price"):
                self.assertAlmostEqual(ours["eq_price"] / float(DTAOSTATS_CSV[int(key[2:])]["eq_price"]), 1.0, delta=1e-5)
            with self.subTest(subnet=key, field="tao_dereg_excess"):
                self.assertAlmostEqual(ours["tao_dereg_excess"], theirs["tao_dereg_excess"], delta=1e-3)

    def test_registered_at_counts_from_the_dtao_launch(self):
        """dtaostats.io reports subnets older than dTAO as registered at its launch block."""
        older = 0
        for netuid, row in DTAOSTATS_CSV.items():
            subnet = SNAPSHOT.subnets[netuid]
            self.assertEqual(state_metrics(SNAPSHOT, subnet)["registered_at"], int(row["registered_at"]), netuid)
            older += subnet.registered_at < int(row["registered_at"])
        self.assertGreater(older, 40)

    def test_takeover_scenario_columns(self):
        """`TH` to `underwater` of the original CSV, on every subnet."""
        for netuid, row in DTAOSTATS_CSV.items():
            ours = takeover_scenario(SNAPSHOT.subnets[netuid])
            self.assertEqual(str(ours["underwater"]), row["underwater"], netuid)
            for column in ("TH", "TH0f", "w2", "X1", "X2", "stakef", "phi", "adebt", "abought"):
                with self.subTest(subnet=netuid, column=column):
                    self.assertAlmostEqual(ours[column], float(row[column]), delta=1e-9 * max(1.0, float(row[column])))

    def test_alpha_out_without_the_old_constant_offset(self):
        """dtaostats.io adds 17473 alpha to subnets 1-64 (4950 / 2003 for 65 / 66), an
        earlier correction for the RAO-launch accounting bug that the chain has since
        fixed itself (migrate_fix_rao_alpha_out_accounting). We report SubnetAlphaOut."""
        offsets = {}
        for key, theirs in DTAOSTATS.items():
            if key.startswith("sn"):
                netuid = int(key[2:])
                offsets[netuid] = round(theirs["alpha_out"] - SNAPSHOT.subnets[netuid].alpha_out, 6)
        self.assertEqual({v for n, v in offsets.items() if n <= 64}, {17473.0})
        self.assertEqual((offsets[65], offsets[66]), (4950.0, 2003.0))
        self.assertEqual({v for n, v in offsets.items() if n > 66}, {0.0})

    def test_old_yield_formula_is_understood(self):
        """dtaostats.io's DPY is 41% x (1 - root_prop) of the alpha emission over alpha
        staked: the pre-Etao validator share. We use each subnet's real split."""
        for netuid, row in DTAOSTATS_CSV.items():
            subnet = SNAPSHOT.subnets[netuid]
            old = 0.41 * (1 - DTAOSTATS[f"sn{netuid}"]["root_prop"]) * subnet.alpha_out_emission * 7200 / subnet.alpha_staked * 100
            self.assertAlmostEqual(old, float(row["yield_per_day%"]), delta=1e-4)


class EmissionModelTest(unittest.TestCase):
    def test_one_block_matches_what_the_chain_recorded(self):
        recorded = load(f"chain_flows_{BLOCK + 1}.json")["flows"]
        flows = simulate.one_block(SNAPSHOT)
        self.assertEqual(len(flows), 128)
        for netuid, flow in flows.items():
            chain = recorded[str(netuid)]
            for field in ("tao_in", "alpha_in", "excess_tao", "alpha_out"):
                with self.subTest(subnet=netuid, field=field):
                    self.assertAlmostEqual(flow[field], chain[field], delta=1e-6)

    def test_written_flows_are_the_next_blocks(self):
        """The flows in the output come from a one-block run, not from the first 20-block step."""
        base, selling = simulate.scenarios(SNAPSHOT, (1,), step=20)
        exact = simulate.one_block(SNAPSHOT)
        for netuid, flow in exact.items():
            for run in (base, selling):
                with self.subTest(subnet=netuid):
                    self.assertEqual(run[netuid].first_block["root_alpha"], flow["root_alpha"])
                    self.assertEqual(run[netuid].first_block["staker_alpha"], flow["staker_alpha"])
                    self.assertEqual(run[netuid].first_block["chain_buy_tao"], flow["excess_tao"])

    def test_default_split_is_the_runtimes(self):
        """InitialSubnetOwnerCut 11,796 / 65,535 to the owner, half the rest to validators,
        as U96F32 fractions: root is paid 0.4100022886... of the root proportion, not 0.41."""
        from dtaostats.chain import DEFAULT_VALIDATOR_SHARE, LEGACY_EMISSION_WEIGHTS
        self.assertAlmostEqual(DEFAULT_VALIDATOR_SHARE, 0.4100022886414081, delta=1e-16)
        self.assertAlmostEqual(LEGACY_EMISSION_WEIGHTS[2], 0.17999542224, delta=1e-10)
        self.assertAlmostEqual(sum(LEGACY_EMISSION_WEIGHTS), 1.0, delta=1e-9)

    def test_emission_shares_add_up_and_respect_miner_burn(self):
        flows = simulate.one_block(SNAPSHOT)
        self.assertAlmostEqual(sum(f["share"] for f in flows.values()), 1.0, places=9)
        for netuid, flow in flows.items():
            if SNAPSHOT.subnets[netuid].miner_burned >= 1.0:
                self.assertEqual(flow["share"], 0.0)

    def test_simulation(self):
        result = simulate.simulate(SNAPSHOT, step=60, scenario=simulate.Scenario(root_selling=0.0))
        coldev = result[72]  # burns all miner emission: no TAO emission, so no price change
        self.assertAlmostEqual(coldev.prices[28], coldev.start_price, places=12)
        # 47% validator share minus root's 0.41 x root_prop, over alpha staked
        expected_day = (0.46999 - 0.41 * 0.1450665) * 7200 / SNAPSHOT.subnets[72].alpha_staked
        self.assertAlmostEqual(coldev.yields[1] / expected_day, 1.0, delta=2e-3)
        top = max(result.values(), key=lambda s: s.first_block["emission_share"])
        self.assertLess(top.prices[28], top.start_price * 2)
        self.assertGreater(top.prices[28], top.start_price)  # chain buys lift the price

    def test_root_selling_lowers_prices_in_proportion(self):
        drops = []
        for selling in (0.0, 0.5, 1.0):
            result = simulate.simulate(SNAPSHOT, days=(1,), scenario=simulate.Scenario(root_selling=selling))
            drops.append(1 - result[64].prices[1] / result[64].start_price)
        self.assertLess(drops[0], drops[1])
        self.assertLess(drops[1], drops[2])
        self.assertAlmostEqual(drops[1] - drops[0], drops[2] - drops[1], delta=1e-5)

    def test_claims_pay_no_swap_fee(self):
        """Root's dividends leave the pool as in a fee-free sale: the summary counts all of them."""
        result = simulate.simulate(SNAPSHOT, days=(), step=1, blocks=1)
        flows = result[64].first_block
        self.assertGreater(flows["root_alpha"], 0)
        self.assertEqual(flows["root_alpha_sold"], flows["root_alpha"])
        kept = simulate.simulate(SNAPSHOT, days=(), step=1, blocks=1, scenario=simulate.Scenario(root_selling=0.0))
        self.assertEqual(kept[64].first_block["root_alpha_sold"], 0.0)


if __name__ == "__main__":
    unittest.main()
