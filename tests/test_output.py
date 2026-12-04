"""Output files: the original fields stay, and every configured horizon is written."""

import csv
import io
import json
import unittest
from pathlib import Path

from dtaostats import output, simulate
from dtaostats.chain import Snapshot

SNAPSHOT = Snapshot.from_dict(json.loads((Path(__file__).parent / "fixtures" / "snapshot_9631448.json").read_text()))


def build(days):
    base, selling = simulate.scenarios(SNAPSHOT, days=days, step=360)
    return output.build(SNAPSHOT, base, selling, {"tao_block_emission": 0.5, "simulation": {"days": list(days)}})


class HorizonsTest(unittest.TestCase):
    def test_default_horizons_keep_the_original_fields(self):
        record = build(simulate.DEFAULT_HORIZONS)["sn64"]
        for key in ("yield_4wpct", "yield_day_pct", "yield_week_pct", "yield_4week_pct", "est_yield_4week_pct",
                    "price_drop_4week_pct", "net_yield_4week_pct"):
            self.assertIn(key, record)
        self.assertEqual(sorted(record["yield_pct"], key=int), ["1", "7", "28"])
        self.assertAlmostEqual(record["yield_pct"]["28"], record["yield_4week_pct"])
        self.assertAlmostEqual(record["est_yield_pct"]["28"], record["yield_4wpct"])

    def test_other_horizons_get_generic_fields_and_csv_columns(self):
        doc = build((1, 3))
        record = doc["sn64"]
        self.assertNotIn("yield_4wpct", record)  # the 4-week fields need a 28-day horizon
        self.assertEqual(sorted(record["yield_pct"], key=int), ["1", "3"])
        self.assertIn("yield_day_pct", record)
        header = next(csv.reader(io.StringIO(output.to_csv(doc))))
        for column in ("yield_per_3d%", "price_drop_3d%", "net_yield_per_3d%", "est_yield_per_3d%"):
            self.assertIn(column, header)
        self.assertEqual(header[:3], ["sn", "registered_at", "price"])

    def test_csv_starts_with_the_original_columns_in_order(self):
        fixtures = Path(__file__).parent / "fixtures"
        original = (fixtures / "dtaostats_io_9631448.csv").read_text().splitlines()[0].split(",")
        rows = list(csv.reader(io.StringIO(output.to_csv(build(simulate.DEFAULT_HORIZONS)))))
        self.assertEqual(rows[0][:len(original)], original)
        row = dict(zip(rows[0], rows[1], strict=True))
        self.assertEqual(row["TH"], "3000")
        self.assertIn(row["underwater"], ("True", "False"))
        self.assertEqual(row["F"], "")  # no formula for F and the gains: empty, not guessed

    def test_longer_horizons_yield_more(self):
        record = build((1, 7))["sn64"]
        self.assertGreater(record["yield_pct"]["7"], record["yield_pct"]["1"])


if __name__ == "__main__":
    unittest.main()
