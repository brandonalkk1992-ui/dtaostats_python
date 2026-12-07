"""The update loop's scheduling and the per-block history files."""

import json
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from dtaostats import output, service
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

    def test_default_node_is_the_one_on_this_machine(self):
        """A locked-down run with no settings must find its node without the internet."""
        with mock.patch.dict("os.environ", clear=True):
            self.assertEqual(parse_args([]).url, "ws://127.0.0.1:9944")


class SettingsTest(unittest.TestCase):
    def test_root_selling_is_a_share(self):
        self.assertEqual(parse_args([]).root_selling, 1.0)
        self.assertEqual(parse_args(["--root-selling", "0.82"]).root_selling, 0.82)
        with mock.patch.dict("os.environ", {"DTAOSTATS_ROOT_SELLING": "0"}):
            self.assertEqual(parse_args([]).root_selling, 0.0)
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            parse_args(["--root-selling", "1.5"])


class DropRootTest(unittest.TestCase):
    def run_as(self, euid, owner):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(
                service.os, geteuid=lambda: euid, setgroups=mock.DEFAULT, setgid=mock.DEFAULT,
                setuid=mock.DEFAULT) as calls, mock.patch.object(Path, "stat") as stat:
            stat.return_value = mock.Mock(st_uid=owner[0], st_gid=owner[1], st_mode=0o040755)
            service.drop_root(Path(tmp))
            return calls

    def test_root_continues_as_the_owner_of_the_output_directory(self):
        calls = self.run_as(0, (1000, 1001))
        calls["setgroups"].assert_called_once_with([])
        calls["setgid"].assert_called_once_with(1001)
        calls["setuid"].assert_called_once_with(1000)

    def test_nothing_changes_for_a_root_owned_directory_or_another_user(self):
        for euid, owner in ((0, (0, 0)), (1000, (1000, 1000))):
            self.assertFalse(self.run_as(euid, owner)["setuid"].called)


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
