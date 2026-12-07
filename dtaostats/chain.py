"""Reading a consistent snapshot of the chain state the statistics need.

Everything is read at one block hash, so all numbers belong to the same block.
Storage keys are built locally and fetched with one state_queryStorageAt; no
per-subnet or per-hotkey round trips. Alpha held by all stakers comes from the
per-subnet total `TotalAlphaStaked`, so the 45k-entry hotkey map never has to
be scanned. The block number and runtime version come from storage too
(`System.Number`, `System.LastRuntimeUpgrade`), which saves two more calls.

The list of subnets changes rarely, so `fetch` accepts the list of an earlier
snapshot and checks it in the same request (`TotalNetworks` and each subnet's
`NetworksAdded` flag); the subnets are listed again only when it is out of date.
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

# The runtime's canonical split [burn, recycle, owner, validator, miner] for a subnet that never
# set its own (`default_emission_weights`): the owner gets InitialSubnetOwnerCut, 11,796 / 65,535
# ("18%"), validators half the rest and miners the remainder, in u64 parts of u64::MAX.
_OWNER_PARTS = 11_796 * scale.U64_ONE // 65_535
_VALIDATOR_PARTS = (scale.U64_ONE - _OWNER_PARTS) // 2
_MINER_PARTS = scale.U64_ONE - _OWNER_PARTS - _VALIDATOR_PARTS
# Root is paid DEFAULT_VALIDATOR_SHARE (0.4100022886..., "41%") times the root proportion of every
# subnet's emission, whatever split its owner chose (`baseline_root_emission_share`).
DEFAULT_VALIDATOR_SHARE = scale.fraction(_VALIDATOR_PARTS)

# Defaults the runtime uses for absent map entries (ValueQuery defaults).
LEGACY_EMISSION_WEIGHTS = [0.0, 0.0] + [scale.fraction(p) for p in (_OWNER_PARTS, _VALIDATOR_PARTS, _MINER_PARTS)]
DEFAULT_TAO_WEIGHT = scale.fraction(971_718_665_099_567_868)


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
    "registered_at": _sub("NetworkRegisteredAt", scale.u64, 0),
    "first_emission_block": _sub("FirstEmissionBlockNumber", scale.u64, None),
    "emission_weights": _sub("SubnetEmissionWeights", scale.u64_fractions, LEGACY_EMISSION_WEIGHTS),
    "miner_burned": _sub("MinerBurned", scale.u96f32, 0.0),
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

# What the chain recorded for the block's own emission. The statistics do not need it, so it
# is read only to check the model against the chain (`fetch(..., recorded=True)`).
RECORDED_ITEMS: dict[str, Item] = {
    "tao_in_emission": _sub("SubnetTaoInEmission", scale.balance, 0.0),
    "alpha_in_emission": _sub("SubnetAlphaInEmission", scale.balance, 0.0),
    "alpha_out_emission": _sub("SubnetAlphaOutEmission", scale.balance, 0.0),
    "excess_tao": _sub("SubnetExcessTao", scale.balance, 0.0),
    "pending_root": _sub("PendingRootAlphaDivs", scale.balance, 0.0),
    "pending_validator": _sub("PendingValidatorEmission", scale.balance, 0.0),
}

# Network-wide values, attribute name -> item.
GLOBAL_ITEMS: dict[str, Item] = {
    "block": _value("Number", scale.u64, 0, pallet="System"),
    "spec_version": _value("LastRuntimeUpgrade", scale.spec_version, 0, pallet="System"),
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
TOTAL_NETWORKS = _value("TotalNetworks", scale.u16, 0)
QUERY_CHUNK = 5000  # keys per state_queryStorageAt call; a block is about 3,600 keys


@dataclass
class Subnet:
    netuid: int
    tao_in: float = 0.0
    alpha_in: float = 0.0
    alpha_out: float = 0.0
    alpha_staked: float = 0.0
    protocol_alpha: float = 0.0
    moving_price: float = 0.0
    registered_at: int = 0
    first_emission_block: int | None = None
    emission_weights: list = field(default_factory=lambda: list(LEGACY_EMISSION_WEIGHTS))
    miner_burned: float = 0.0
    tao_in_emission: float = 0.0
    alpha_in_emission: float = 0.0
    alpha_out_emission: float = 0.0
    excess_tao: float = 0.0
    pending_root: float = 0.0  # root's alpha dividends accrued since the last epoch (read for --check)
    pending_validator: float = 0.0  # the alpha stakers' accrued since the last epoch (read for --check)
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


def _query(rpc: Rpc, keys: list[str], block_hash: str) -> dict[str, str | None]:
    """Values of many keys at one block, in one request."""
    calls = [("state_queryStorageAt", [keys[i:i + QUERY_CHUNK], block_hash]) for i in range(0, len(keys), QUERY_CHUNK)]
    values: dict[str, str | None] = {}
    for result in rpc.batch(calls):
        for change_set in result:
            for key, value in change_set["changes"]:
                values[key] = value
    return values


def finalized_hash(rpc: Rpc) -> str:
    return rpc.call("chain_getFinalizedHead")


def hash_of(rpc: Rpc, block: int | None) -> str:
    """Hash of the given block, or of the latest finalized one."""
    if block is None:
        return finalized_hash(rpc)
    block_hash = rpc.call("chain_getBlockHash", block)
    if block_hash is None:
        raise ValueError(f"block {block} not found")
    return block_hash


def list_netuids(rpc: Rpc, block_hash: str) -> list[int]:
    prefix = "0x" + storage_prefix(NETWORKS_ADDED.pallet, NETWORKS_ADDED.name).hex()
    keys = rpc.call("state_getKeysPaged", prefix, 1000, None, block_hash)
    return sorted(int.from_bytes(scale.from_hex(k)[32:34], "little") for k in keys)


def _read(rpc: Rpc, netuids: list[int], block_hash: str, items: dict[str, Item]) -> tuple[dict[str, str | None], bool]:
    """The given items of the listed subnets and the network-wide values in one request, and
    whether the list is still the chain's: no subnet added or removed since it was taken."""
    listed = [NETWORKS_ADDED.key(netuid) for netuid in netuids]
    keys = [item.key(netuid) for netuid in netuids for item in items.values()]
    keys += [item.key() for item in GLOBAL_ITEMS.values()] + listed + [TOTAL_NETWORKS.key()]
    values = _query(rpc, keys, block_hash)
    current = (_decode(TOTAL_NETWORKS, values.get(TOTAL_NETWORKS.key())) == len(netuids)
               and all(_decode(NETWORKS_ADDED, values.get(key)) for key in listed))
    return values, current


def fetch(rpc: Rpc, block: int | None = None, block_hash: str | None = None,
          netuids: list[int] | None = None, recorded: bool = False) -> Snapshot:
    """The state at `block_hash`, else at block number `block`, else at the latest finalized
    block. `netuids` is the subnet list of an earlier snapshot (see the module text);
    `recorded` also reads what the chain recorded for the block's own emission."""
    started = time.monotonic()
    block_hash = block_hash or hash_of(rpc, block)
    items = SUBNET_ITEMS | RECORDED_ITEMS if recorded else SUBNET_ITEMS
    values, current = _read(rpc, netuids, block_hash, items) if netuids else ({}, False)
    if not current:
        netuids = list_netuids(rpc, block_hash)
        values, _ = _read(rpc, netuids, block_hash, items)

    subnets = {}
    for netuid in netuids:
        subnet = Subnet(netuid)
        for name, item in items.items():
            setattr(subnet, name, _decode(item, values.get(item.key(netuid))))
        subnets[netuid] = subnet
    network = {name: _decode(item, values.get(item.key())) for name, item in GLOBAL_ITEMS.items()}
    snapshot = Snapshot(block_hash=block_hash, subnets=subnets, **network)
    log.debug("snapshot of block %d: %d subnets, %d keys in %.2fs", snapshot.block, len(netuids), len(values),
              time.monotonic() - started)
    return snapshot
