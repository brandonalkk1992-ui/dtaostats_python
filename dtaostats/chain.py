"""Reading a consistent snapshot of the chain state the statistics need.

Everything is read at one block hash, so all numbers belong to the same block.
Storage keys are built locally and fetched with state_queryStorageAt in a few
batched requests; no per-subnet or per-hotkey round trips. Alpha held by all
stakers comes from the per-subnet total `TotalAlphaStaked`, so the 45k-entry
hotkey map never has to be scanned.
"""

import logging
import time
from dataclasses import asdict, dataclass, field
from dataclasses import fields as dataclass_fields
from typing import Any, Callable

from . import scale
from .hashing import HASHERS, storage_prefix
from .rpc import Rpc

log = logging.getLogger(__name__)

# Defaults the runtime uses for absent map entries (ValueQuery defaults).
LEGACY_EMISSION_WEIGHTS = [0.0, 0.0, 0.18, 0.41, 0.41]  # burn, recycle, owner, validator, miner
DEFAULT_TAO_WEIGHT = 971_718_665_099_567_868 / (2**64 - 1)


@dataclass(frozen=True)
class Item:
    pallet: str
    name: str
    decode: Callable[[bytes], Any]
    default: Any = None
    hasher: str | None = None  # map key hasher for NetUid-keyed maps, None for plain values

    def key(self, netuid: int | None = None) -> str:
        key = storage_prefix(self.pallet, self.name)
        if self.hasher is not None:
            key += HASHERS[self.hasher](netuid.to_bytes(2, "little"))
        return "0x" + key.hex()


def _sub(name, decode, default=None, hasher="Identity", pallet="SubtensorModule"):
    return Item(pallet, name, decode, default, hasher)


def _swap(name, decode, default=None):
    return Item("Swap", name, decode, default, "Twox64Concat")


def _value(name, decode, default=None, pallet="SubtensorModule"):
    return Item(pallet, name, decode, default, None)


# Per-subnet storage, attribute name -> item.
SUBNET_ITEMS: dict[str, Item] = {
    "tao_in": _sub("SubnetTAO", scale.balance, 0.0),
    "alpha_in": _sub("SubnetAlphaIn", scale.balance, 0.0),
    "alpha_out": _sub("SubnetAlphaOut", scale.balance, 0.0),
    "alpha_staked": _sub("TotalAlphaStaked", scale.balance, 0.0),
    "protocol_alpha": _sub("SubnetProtocolAlpha", scale.balance, 0.0),
    "moving_price": _sub("SubnetMovingPrice", scale.i96f32, 0.0),
    "root_prop": _sub("RootProp", scale.u96f32, 0.0),
    "registered_at": _sub("NetworkRegisteredAt", scale.u64, 0),
    "first_emission_block": _sub("FirstEmissionBlockNumber", scale.u64, None),
    "emission_weights": _sub("SubnetEmissionWeights", scale.u64_fractions, LEGACY_EMISSION_WEIGHTS),
    "miner_burned": _sub("MinerBurned", scale.u96f32, 0.0),
    "tao_in_emission": _sub("SubnetTaoInEmission", scale.balance, 0.0),
    "alpha_in_emission": _sub("SubnetAlphaInEmission", scale.balance, 0.0),
    "alpha_out_emission": _sub("SubnetAlphaOutEmission", scale.balance, 0.0),
    "excess_tao": _sub("SubnetExcessTao", scale.balance, 0.0),
    "emission_enabled": _sub("SubnetEmissionEnabled", scale.boolean, True),
    "subtoken_enabled": _sub("SubtokenEnabled", scale.boolean, False),
    "registration_allowed": _sub("NetworkRegistrationAllowed", scale.boolean, True),
    "mechanism": _sub("SubnetMechanism", scale.u16, 0),
    "ema_halving_blocks": _sub("EMAPriceHalvingBlocks", scale.u64, 201_600),
    "recycle_withheld": _sub("RecycleOrBurn", lambda b: b[0] == 1, False),  # enum: 0 Burn, 1 Recycle
    "gamma_shares": _sub("SubnetGammaEmission", scale.gamma_shares, ()),
    "gamma_pending": _sub("PendingGammaEmission", scale.balance, 0.0),
    "gamma_enabled": _sub("SubnetGammaEnabled", scale.boolean, False),
    "tempo": _sub("Tempo", scale.u16, 360),
    "last_epoch_block": _sub("LastEpochBlock", scale.u64, 0),
    "identity": _sub("SubnetIdentitiesV3", scale.identity_v3, None, hasher="Blake2_128Concat"),
    "quote_weight": _swap("SwapBalancer", scale.perquintill, 0.5),
    "tao_reservoir": _swap("BalancerTaoReservoir", scale.balance, 0.0),
    "alpha_reservoir": _swap("BalancerAlphaReservoir", scale.balance, 0.0),
    "fee_rate": _swap("FeeRate", lambda b: scale.u16(b) / 65535, 33 / 65535),
}

# Network-wide values, attribute name -> item.
GLOBAL_ITEMS: dict[str, Item] = {
    "timestamp_ms": _value("Now", scale.u64, 0, pallet="Timestamp"),
    "total_issuance": _value("TotalIssuance", scale.balance, 0.0),
    "tao_weight": _value("TaoWeight", scale.u64_fraction, DEFAULT_TAO_WEIGHT),
    "moving_alpha": _value("SubnetMovingAlpha", scale.i96f32, 0.000003),
    "emission_gate_bar": _value("EmissionGateBar", scale.u64f64, 0.0),
    "emission_bar_rank": _value("EmissionBarRank", scale.u16, 32),
    "emission_gate_exponent": _value("EmissionGateExponent", scale.u64f64, 3.0),
    "emission_bar_quantile": _value("EmissionBarQuantile", scale.u64f64, 0.61),
    "tao_in_refund_deployment_block": _value("TaoInRefundDeploymentBlock", scale.u64, 0),
    "network_registration_start_block": _value("NetworkRegistrationStartBlock", scale.u64, 0),
    "network_immunity_period": _value("NetworkImmunityPeriod", scale.u64, 1_296_000),
    "gamma_enabled": _value("GammaEnabled", scale.boolean, False),
}

NETWORKS_ADDED = _sub("NetworksAdded", scale.boolean, False)


@dataclass
class Subnet:
    netuid: int
    tao_in: float = 0.0
    alpha_in: float = 0.0
    alpha_out: float = 0.0
    alpha_staked: float = 0.0
    protocol_alpha: float = 0.0
    moving_price: float = 0.0
    root_prop: float = 0.0
    registered_at: int = 0
    first_emission_block: int | None = None
    emission_weights: list = field(default_factory=lambda: list(LEGACY_EMISSION_WEIGHTS))
    miner_burned: float = 0.0
    tao_in_emission: float = 0.0
    alpha_in_emission: float = 0.0
    alpha_out_emission: float = 0.0
    excess_tao: float = 0.0
    emission_enabled: bool = True
    subtoken_enabled: bool = False
    registration_allowed: bool = True
    mechanism: int = 0
    ema_halving_blocks: int = 201_600
    recycle_withheld: bool = False
    gamma_shares: tuple = ()  # (target subnet, share of the alpha emission) pairs
    gamma_pending: float = 0.0  # alpha accrued for the gamma shares since the last epoch
    gamma_enabled: bool = False  # gamma can be minted on this subnet (it can be a target)
    tempo: int = 360
    last_epoch_block: int = 0
    identity: dict | None = None
    quote_weight: float = 0.5
    tao_reservoir: float = 0.0
    alpha_reservoir: float = 0.0
    fee_rate: float = 33 / 65535

    @property
    def name(self) -> str:
        return (self.identity or {}).get("subnet_name", "")

    @property
    def emits(self) -> bool:
        """Eligible for emission (`get_subnets_to_emit_to`)."""
        return (self.netuid != 0 and self.first_emission_block is not None
                and self.subtoken_enabled and self.registration_allowed)


@dataclass
class Snapshot:
    block: int
    block_hash: str
    spec_version: int
    subnets: dict[int, Subnet]
    timestamp_ms: int = 0
    total_issuance: float = 0.0
    tao_weight: float = DEFAULT_TAO_WEIGHT
    moving_alpha: float = 0.000003
    emission_gate_bar: float = 0.0
    emission_bar_rank: int = 32
    emission_gate_exponent: float = 3.0
    emission_bar_quantile: float = 0.61
    tao_in_refund_deployment_block: int = 0
    network_registration_start_block: int = 0
    network_immunity_period: int = 1_296_000
    gamma_enabled: bool = False

    @property
    def time(self) -> float:
        return self.timestamp_ms / 1000

    @property
    def root_tao(self) -> float:
        root = self.subnets.get(0)
        return root.tao_in if root else 0.0

    def dynamic(self) -> list[Subnet]:
        """All non-root subnets with a pool (dynamic mechanism)."""
        return [s for n, s in sorted(self.subnets.items()) if n != 0 and s.mechanism == 1]

    def started(self) -> list[Subnet]:
        """Dynamic subnets whose emission has started (start_call done)."""
        return [s for s in self.dynamic() if s.first_emission_block is not None]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Snapshot":
        fields = dict(data)
        known = {f.name for f in dataclass_fields(Subnet)}  # older snapshots may carry more
        fields["subnets"] = {int(n): Subnet(**{k: v for k, v in s.items() if k in known})
                             for n, s in data["subnets"].items()}
        return cls(**fields)


def _decode(item: Item, raw: str | None):
    if raw is None:
        return item.default
    return item.decode(scale.from_hex(raw))


def _query(rpc: Rpc, keys: list[str], block_hash: str, chunk: int = 1000) -> dict[str, str | None]:
    """Values of many keys at one block, in as few requests as the node allows."""
    calls = [("state_queryStorageAt", [keys[i:i + chunk], block_hash]) for i in range(0, len(keys), chunk)]
    values: dict[str, str | None] = {}
    for result in rpc.batch(calls):
        for change_set in result:
            for key, value in change_set["changes"]:
                values[key] = value
    return values


def resolve_block(rpc: Rpc, block: int | None) -> tuple[int, str]:
    """(number, hash) of the requested block, or of the latest finalized one."""
    if block is not None:
        block_hash = rpc.call("chain_getBlockHash", block)
        if block_hash is None:
            raise ValueError(f"block {block} not found")
        return block, block_hash
    block_hash = rpc.call("chain_getFinalizedHead")
    header = rpc.call("chain_getHeader", block_hash)
    return int(header["number"], 16), block_hash


def fetch(rpc: Rpc, block: int | None = None) -> Snapshot:
    started = time.monotonic()
    number, block_hash = resolve_block(rpc, block)

    # Round trip 1: which subnets exist, network-wide values, runtime version.
    prefix = "0x" + storage_prefix(NETWORKS_ADDED.pallet, NETWORKS_ADDED.name).hex()
    global_keys = {name: item.key() for name, item in GLOBAL_ITEMS.items()}
    keys, global_values, version = rpc.batch([
        ("state_getKeysPaged", [prefix, 1000, None, block_hash]),
        ("state_queryStorageAt", [list(global_keys.values()), block_hash]),
        ("state_getRuntimeVersion", [block_hash]),
    ])
    netuids = sorted(int.from_bytes(scale.from_hex(k)[32:34], "little") for k in keys)
    raw_globals = {k: v for change_set in global_values for k, v in change_set["changes"]}

    # Round trip 2: every per-subnet item for every subnet.
    wanted = {(netuid, name): item.key(netuid) for netuid in netuids for name, item in SUBNET_ITEMS.items()}
    values = _query(rpc, list(wanted.values()), block_hash)

    subnets = {}
    for netuid in netuids:
        subnet = Subnet(netuid)
        for name, item in SUBNET_ITEMS.items():
            setattr(subnet, name, _decode(item, values.get(wanted[(netuid, name)])))
        subnets[netuid] = subnet

    snapshot = Snapshot(block=number, block_hash=block_hash, spec_version=version["specVersion"], subnets=subnets)
    for name, item in GLOBAL_ITEMS.items():
        setattr(snapshot, name, _decode(item, raw_globals.get(global_keys[name])))
    log.debug("snapshot of block %d: %d subnets, %d keys in %.2fs", number, len(netuids),
              len(wanted) + len(global_keys), time.monotonic() - started)
    return snapshot
