"""Decoders for the few SCALE-encoded types this backend reads.

Balances are returned in whole tokens (rao / 1e9); fixed-point numbers
(substrate_fixed I96F32, U64F64, ...) are returned as floats.
"""

RAO = 1e9


class Reader:
    """Sequential SCALE reader over a byte string."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def take(self, n: int) -> bytes:
        chunk = self.data[self.pos:self.pos + n]
        if len(chunk) != n:
            raise ValueError(f"SCALE: wanted {n} bytes at {self.pos}, have {len(self.data) - self.pos}")
        self.pos += n
        return chunk

    def uint(self, n: int) -> int:
        return int.from_bytes(self.take(n), "little")

    def compact(self) -> int:
        first = self.data[self.pos]
        mode = first & 0b11
        if mode == 0:
            return self.uint(1) >> 2
        if mode == 1:
            return self.uint(2) >> 2
        if mode == 2:
            return self.uint(4) >> 2
        self.pos += 1
        return self.uint((first >> 2) + 4)

    def bytes(self) -> bytes:
        return self.take(self.compact())

    def vec(self, item):
        return [item(self) for _ in range(self.compact())]


def from_hex(value: str) -> bytes:
    return bytes.fromhex(value[2:] if value.startswith("0x") else value)


# Value decoders: bytes -> python value

def u16(b: bytes) -> int:
    return int.from_bytes(b, "little")


def u64(b: bytes) -> int:
    return int.from_bytes(b, "little")


def spec_version(b: bytes) -> int:
    """System.LastRuntimeUpgrade: compact spec_version, then the spec name."""
    return Reader(b).compact()


def balance(b: bytes) -> float:
    """TaoBalance / AlphaBalance (u64 rao) in whole tokens."""
    return int.from_bytes(b, "little") / RAO


def boolean(b: bytes) -> bool:
    return b[0] == 1


def u96f32(b: bytes) -> float:
    return int.from_bytes(b, "little") / 2**32


def i96f32(b: bytes) -> float:
    return int.from_bytes(b, "little", signed=True) / 2**32


def u64f64(b: bytes) -> float:
    return int.from_bytes(b, "little") / 2**64


def u64_fraction(b: bytes) -> float:
    """u64 interpreted as parts of u64::MAX (e.g. TaoWeight), as the runtime reads it."""
    return fraction(int.from_bytes(b, "little"))


def perquintill(b: bytes) -> float:
    return int.from_bytes(b, "little") / 1e18


U64_ONE = 2**64 - 1


def fraction(parts: int) -> float:
    """u64 parts of u64::MAX as the runtime turns them into a fraction
    (`emission_weight_to_fixed`): a U96F32, so cut to 32 fractional bits."""
    return ((parts << 32) // U64_ONE) / 2**32


def u64_fractions(b: bytes) -> list[float]:
    """Vec<u64> of parts of u64::MAX (e.g. SubnetEmissionWeights), as the runtime reads them."""
    return [fraction(v) for v in Reader(b).vec(lambda r: r.uint(8))]


def gamma_shares(b: bytes) -> list[tuple[int, float]]:
    """SubnetGammaEmission, Vec<(NetUid, u64)>: (target subnet, share of the alpha emission)."""
    return [(netuid, share / (2**64 - 1)) for netuid, share in Reader(b).vec(lambda r: (r.uint(2), r.uint(8)))]


def identity_v3(b: bytes) -> dict:
    fields = ("subnet_name", "github_repo", "subnet_contact", "subnet_url",
              "discord", "description", "logo_url", "additional")
    r = Reader(b)
    return {f: r.bytes().decode("utf-8", "replace") for f in fields}
