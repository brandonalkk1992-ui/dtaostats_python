import unittest

from dtaostats import scale
from dtaostats.chain import SUBNET_ITEMS
from dtaostats.hashing import storage_prefix, twox128, twox64_concat, xxh64


class HashingTest(unittest.TestCase):
    def test_xxh64_reference_vectors(self):
        self.assertEqual(xxh64(b""), 0xEF46DB3751D8E999)
        self.assertEqual(xxh64(b"a" * 100, 7), 0xB97967D02E227E7B)

    def test_storage_keys_match_the_chain(self):
        self.assertEqual(twox128(b"System").hex(), "26aa394eea5630e07c48ae0c9558cef7")
        self.assertEqual(storage_prefix("SubtensorModule", "TotalHotkeyAlpha").hex(),
                         "658faa385070e074c85bf6b568cf0555ee25c3b5b1886863480497907f1829e6")
        # Identity-hashed map key: prefix ++ netuid (u16 little endian)
        self.assertTrue(SUBNET_ITEMS["tao_in"].key(72).endswith("4800"))
        self.assertEqual(twox64_concat(b"\x48\x00")[8:], b"\x48\x00")


class ScaleTest(unittest.TestCase):
    def test_compact(self):
        for value, encoded in [(0, "00"), (63, "fc"), (64, "0101"), (16383, "fdff"),
                               (16384, "02000100"), (2**30, "0300000040")]:
            self.assertEqual(scale.Reader(bytes.fromhex(encoded)).compact(), value, encoded)

    def test_fixed_point_and_balances(self):
        self.assertEqual(scale.u96f32((2**32).to_bytes(16, "little")), 1.0)
        self.assertEqual(scale.i96f32((-(2**31)).to_bytes(16, "little", signed=True)), -0.5)
        self.assertEqual(scale.u64f64((2**63).to_bytes(16, "little")), 0.5)
        self.assertEqual(scale.balance((1_500_000_000).to_bytes(8, "little")), 1.5)
        self.assertAlmostEqual(scale.perquintill((5 * 10**17).to_bytes(8, "little")), 0.5)

    def test_emission_weights_vector(self):
        parts = [0, 0, 3689348814741910323, 8669785247202752716, 6087610011764888576]
        encoded = bytes([len(parts) << 2]) + b"".join(p.to_bytes(8, "little") for p in parts)
        weights = scale.u64_fractions(encoded)
        self.assertAlmostEqual(sum(weights), 1.0)
        self.assertAlmostEqual(weights[2], 0.2)

    def test_gamma_shares(self):
        # sn76 on 2026-12-04: 3% of its alpha emission to sn28's gamma, 5% to sn53's
        pairs = [(28, 3), (53, 5)]
        encoded = bytes([len(pairs) << 2]) + b"".join(
            netuid.to_bytes(2, "little") + ((2**64 - 1) * pct // 100).to_bytes(8, "little") for netuid, pct in pairs)
        shares = scale.gamma_shares(encoded)
        self.assertEqual([target for target, _ in shares], [28, 53])
        self.assertAlmostEqual(shares[0][1], 0.03)
        self.assertAlmostEqual(shares[1][1], 0.05)
        self.assertEqual(scale.gamma_shares(b"\x00"), [])

    def test_subnet_identity(self):
        fields = [b"coldev", b"https://github.com/x", b"", b"https://coldev.io", b"", b"Collaborative", b"", b""]
        encoded = b"".join(bytes([len(f) << 2]) + f for f in fields)
        identity = scale.identity_v3(encoded)
        self.assertEqual(identity["subnet_name"], "coldev")
        self.assertEqual(identity["subnet_url"], "https://coldev.io")


if __name__ == "__main__":
    unittest.main()
