"""Reading a block: one request when the subnet list is known, a new listing when it changed."""

import unittest

from dtaostats import chain
from dtaostats.hashing import storage_prefix
from dtaostats.rpc import RpcStats

HASH = "0x" + "ab" * 32


def encode(value: int, size: int) -> str:
    return "0x" + value.to_bytes(size, "little").hex()


class FakeNode:
    """Answers the three calls `chain.fetch` makes from a dict of storage values."""

    def __init__(self, netuids, block=9_645_000):
        self.calls = []
        self.storage = {
            chain.GLOBAL_ITEMS["block"].key(): encode(block, 4),
            chain.GLOBAL_ITEMS["spec_version"].key(): "0x" + bytes([498 % 64 << 2 | 1, 498 // 64]).hex() + "00",
            chain.TOTAL_NETWORKS.key(): encode(len(netuids), 2),
        }
        for netuid in netuids:
            self.storage[chain.NETWORKS_ADDED.key(netuid)] = "0x01"
            self.storage[chain.SUBNET_ITEMS["tao_in"].key(netuid)] = encode(1_000_000_000 * (netuid + 1), 8)

    def call(self, method, *params):
        return self.batch([(method, list(params))])[0]

    def batch(self, calls):
        self.calls += [method for method, _ in calls]
        return [self.answer(method, params) for method, params in calls]

    def answer(self, method, params):
        if method == "chain_getFinalizedHead":
            return HASH
        if method == "state_getKeysPaged":
            prefix = "0x" + storage_prefix("SubtensorModule", "NetworksAdded").hex()
            return [key for key in self.storage if key.startswith(prefix)]
        keys, block_hash = params
        assert block_hash == HASH
        return [{"block": HASH, "changes": [[key, self.storage.get(key)] for key in keys]}]


class StatsTest(unittest.TestCase):
    def test_summary_counts_in_plain_words(self):
        self.assertEqual(RpcStats(1, 1, 480_000, 0.95).summary(), "1 request, 1 call, 0.48 MB, 0.95s")
        self.assertEqual(RpcStats(2, 3, 0, 0.0).summary(), "2 requests, 3 calls, 0.00 MB, 0.00s")


class FetchTest(unittest.TestCase):
    def test_first_read_lists_the_subnets(self):
        node = FakeNode([0, 1, 72])
        snap = chain.fetch(node)
        self.assertEqual(node.calls, ["chain_getFinalizedHead", "state_getKeysPaged", "state_queryStorageAt"])
        self.assertEqual((snap.block, snap.spec_version, snap.block_hash), (9_645_000, 498, HASH))
        self.assertEqual(sorted(snap.subnets), [0, 1, 72])
        self.assertEqual(snap.subnets[72].tao_in, 73.0)
        self.assertEqual(snap.subnets[72].tempo, 360)  # absent keys take the runtime's defaults

    def test_known_list_needs_one_request(self):
        node = FakeNode([0, 1, 72])
        snap = chain.fetch(node, block_hash=HASH, netuids=[0, 1, 72])
        self.assertEqual(node.calls, ["state_queryStorageAt"])
        self.assertEqual(sorted(snap.subnets), [0, 1, 72])

    def test_new_subnet_is_noticed(self):
        node = FakeNode([0, 1, 72, 133])
        snap = chain.fetch(node, block_hash=HASH, netuids=[0, 1, 72])
        self.assertEqual(node.calls, ["state_queryStorageAt", "state_getKeysPaged", "state_queryStorageAt"])
        self.assertEqual(sorted(snap.subnets), [0, 1, 72, 133])

    def test_replaced_subnet_is_noticed(self):
        node = FakeNode([0, 1, 99])  # same count, but 72 is gone
        snap = chain.fetch(node, block_hash=HASH, netuids=[0, 1, 72])
        self.assertEqual(sorted(snap.subnets), [0, 1, 99])


if __name__ == "__main__":
    unittest.main()
