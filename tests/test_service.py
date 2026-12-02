"""The update loop's scheduling and the per-block history files."""

import json
import tempfile
import unittest
from pathlib import Path

from dtaostats import output
from dtaostats.service import MAX_CATCH_UP, due_blocks, parse_args


class ScheduleTest(unittest.TestCase):
    def test_first_update_is_the_head(self):
        self.assertEqual(due_blocks(None, 100, 1), [100])

    def test_every_block_including_missed_ones(self):
        self.assertEqual(due_blocks(100, 100, 1), [])
        self.assertEqual(due_blocks(100, 102, 1), [101, 102])

    def test_long_stall_only_catches_up_the_newest_blocks(self):
        self.assertEqual(due_blocks(100, 110, 1), list(range(111 - MAX_CATCH_UP, 111)))

    def test_every_n_blocks(self):
        self.assertEqual(due_blocks(100, 105, 10), [])
        self.assertEqual(due_blocks(100, 112, 10), [112])

    def test_defaults_follow_every_block(self):
        args = parse_args([])
        self.assertEqual((args.every, args.keep, args.horizons), (1, 0, (1, 7, 28)))


class HistoryTest(unittest.TestCase):
    def test_keeps_the_newest_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for block in range(10, 16):
                output.keep_history({"block": block}, directory, keep=3)
            self.assertEqual(sorted(p.name for p in directory.glob("*.json")), ["13.json", "14.json", "15.json"])
            self.assertEqual(json.loads((directory / "15.json").read_text()), {"block": 15})


if __name__ == "__main__":
    unittest.main()
