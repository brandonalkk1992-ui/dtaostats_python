"""Storage key hashers used by Substrate, standard library only.

twox128 / twox64_concat need xxHash64, which the standard library lacks, so a
compact implementation of XXH64 is included. blake2_128_concat uses hashlib.
"""

from hashlib import blake2b

_P1 = 0x9E3779B185EBCA87
_P2 = 0xC2B2AE3D27D4EB4F
_P3 = 0x165667B19E3779F9
_P4 = 0x85EBCA77C2B2AE63
_P5 = 0x27D4EB2F165667C5
_MASK = 0xFFFFFFFFFFFFFFFF


def _rotl(x: int, r: int) -> int:
    return ((x << r) | (x >> (64 - r))) & _MASK


def _round(acc: int, lane: int) -> int:
    return (_rotl((acc + lane * _P2) & _MASK, 31) * _P1) & _MASK


def _merge(acc: int, value: int) -> int:
    return ((acc ^ _round(0, value)) * _P1 + _P4) & _MASK


def _lane(data: bytes, pos: int, size: int = 8) -> int:
    return int.from_bytes(data[pos:pos + size], "little")


def xxh64(data: bytes, seed: int = 0) -> int:
    """XXH64 of `data` (reference algorithm)."""
    n = len(data)
    pos = 0
    if n >= 32:
        v1 = (seed + _P1 + _P2) & _MASK
        v2 = (seed + _P2) & _MASK
        v3 = seed & _MASK
        v4 = (seed - _P1) & _MASK
        while pos + 32 <= n:
            v1 = _round(v1, _lane(data, pos))
            v2 = _round(v2, _lane(data, pos + 8))
            v3 = _round(v3, _lane(data, pos + 16))
            v4 = _round(v4, _lane(data, pos + 24))
            pos += 32
        h = (_rotl(v1, 1) + _rotl(v2, 7) + _rotl(v3, 12) + _rotl(v4, 18)) & _MASK
        for v in (v1, v2, v3, v4):
            h = _merge(h, v)
    else:
        h = (seed + _P5) & _MASK
    h = (h + n) & _MASK
    while pos + 8 <= n:
        h ^= _round(0, _lane(data, pos))
        h = (_rotl(h, 27) * _P1 + _P4) & _MASK
        pos += 8
    if pos + 4 <= n:
        h ^= (_lane(data, pos, 4) * _P1) & _MASK
        h = (_rotl(h, 23) * _P2 + _P3) & _MASK
        pos += 4
    while pos < n:
        h ^= (data[pos] * _P5) & _MASK
        h = (_rotl(h, 11) * _P1) & _MASK
        pos += 1
    h ^= h >> 33
    h = (h * _P2) & _MASK
    h ^= h >> 29
    h = (h * _P3) & _MASK
    h ^= h >> 32
    return h


def twox128(data: bytes) -> bytes:
    return xxh64(data, 0).to_bytes(8, "little") + xxh64(data, 1).to_bytes(8, "little")


def twox64_concat(data: bytes) -> bytes:
    return xxh64(data, 0).to_bytes(8, "little") + data


def blake2_128_concat(data: bytes) -> bytes:
    return blake2b(data, digest_size=16).digest() + data


def identity(data: bytes) -> bytes:
    return data


HASHERS = {
    "Identity": identity,
    "Twox64Concat": twox64_concat,
    "Blake2_128Concat": blake2_128_concat,
}


def storage_prefix(pallet: str, item: str) -> bytes:
    """twox128(pallet) ++ twox128(item): the key of a value, the prefix of a map."""
    return twox128(pallet.encode()) + twox128(item.encode())
