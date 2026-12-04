"""Building and writing dtaostats.json and dtaostats.csv.

The JSON keeps every field of the original dtaostats.io file with the same
meaning (`price`, `trading_price`, ..., `yield_4wpct`, `burnpct`) and adds new
ones. The CSV keeps the original column names for the same metrics and
appends the new columns.
"""

import csv
import io
import json
import os
import tempfile
from pathlib import Path

from .chain import Snapshot
from .metrics import dereg_ranks, emission_split, root_share, state_metrics, takeover_scenario
from .simulate import BLOCKS_PER_DAY
from .state import State


def _pct_change(start: float, end: float) -> float:
    return (start - end) / start * 100 if start > 0 else 0.0


LEGACY_HORIZONS = (1, 7, 28)  # days that have fields of their own in the original files
HORIZON_FIGURES = ("yield", "price_drop", "net_yield", "est_price_drop", "est_yield")


def horizon_figures(base: State, selling: State) -> dict[int, dict[str, float]]:
    """Per simulated horizon (days), in %: the staker yield, the price drop while everybody
    holds and while miners sell, and the yields net of those drops."""
    figures = {}
    for days in sorted(base.prices):
        stake = base.yields[days] * 100
        drop = _pct_change(base.start_price, base.prices[days])
        est_drop = _pct_change(selling.start_price, selling.prices[days])
        figures[days] = {
            "yield": stake,
            "price_drop": drop,
            "net_yield": ((1 + stake / 100) * (1 - drop / 100) - 1) * 100,
            "est_price_drop": est_drop,
            "est_yield": ((1 + stake / 100) * (1 - est_drop / 100) - 1) * 100,
        }
    return figures


def _legacy_horizon_fields(h: dict[int, dict]) -> dict:
    """The original field names, for those of the 1, 7 and 28 day horizons that were simulated."""
    out = {}
    if 1 in h:
        out.update(yield_day_pct=h[1]["yield"], price_drop_day_pct=h[1]["price_drop"])
    if 7 in h:
        out.update(yield_week_pct=h[7]["yield"], price_drop_week_pct=h[7]["price_drop"])
    if 28 in h:
        out.update(yield_4week_pct=h[28]["yield"], price_drop_4week_pct=h[28]["price_drop"],
                   net_yield_4week_pct=h[28]["net_yield"], est_price_drop_4week_pct=h[28]["est_price_drop"],
                   est_yield_4week_pct=h[28]["est_yield"])
    if h:
        longest = max(h)
        out["yield_year_pct"] = h[longest]["yield"] / longest * 365.25
    return out


def _flow_fields(flows: dict) -> dict:
    keys = ("emission_share", "tao_emission", "tao_injected", "alpha_injected", "chain_buy_tao",
            "alpha_emission", "root_alpha", "staker_alpha")
    return {key: flows.get(key, 0.0) for key in keys}


def subnet_record(snap: Snapshot, netuid: int, base: State, selling: State, rank: int | None) -> dict:
    s = snap.subnets[netuid]
    m = state_metrics(snap, s)
    price = m["trading_price"]
    split = emission_split(s)
    h = horizon_figures(base, selling)
    # fields of the original dtaostats.json, same meaning and order
    original = {key: m[key] for key in ("price", "trading_price", "low_price", "tao_in", "alpha_in", "alpha_out",
                                         "alpha_held", "alpha_burned", "alpha_ratio", "tao_locked",
                                         "tao_dereg_excess", "liq_price", "root_prop")}
    if 28 in h:
        original["yield_4wpct"] = h[28]["est_yield"]
    original["burnpct"] = s.miner_burned * split["miner"]  # share of the subnet's alpha emission burned via miners
    added = {
        "name": s.name,
        **{key: m[key] for key in ("moving_price", "eq_price", "alpha_staked", "alpha_protocol", "registered_at",
                                   "immunity_left_blocks", "dereg_unfavorable")},
        "dereg_rank": rank,
        "low_ratio_pct": 100 * m["low_price"] / price if price else 0.0,
        "alpha_burned_pct": 100 * m["alpha_burned"] / m["alpha_out"] if m["alpha_out"] else 0.0,
        "liq_ratio_pct": 100 * m["liq_price"] / price if price else 0.0,
        **_legacy_horizon_fields(h),
        # every simulated horizon, keyed by its number of days
        **{f"{figure}_pct": {str(d): v[figure] for d, v in h.items()} for figure in HORIZON_FIGURES},
        "miner_burn_pct": 100 * s.miner_burned,
        "emission_split": split,
        "root_share": root_share(s, m["root_prop"]),
        "takeover": takeover_scenario(s),
    }
    return {**original, **added, **_flow_fields(base.first_block)}


def build(snap: Snapshot, base: dict[int, State], selling: dict[int, State], meta: dict) -> dict:
    ranks = dereg_ranks(snap)
    doc: dict = {"time": snap.time, "block": snap.block}
    subnets = {}
    for netuid in sorted(base):
        subnets[netuid] = subnet_record(snap, netuid, base[netuid], selling[netuid], ranks.get(netuid))
        doc[f"sn{netuid}"] = subnets[netuid]

    def per_block(key: str) -> float:
        return sum(r[key] for r in subnets.values())

    def tao_value(flow: str) -> float:
        """An alpha flow of every subnet's next block, valued at the current prices."""
        return sum(base[n].first_block.get(flow, 0.0) * r["trading_price"] for n, r in subnets.items())

    locked_now = sum(r["tao_locked"] for r in subnets.values())
    locked_day = sum(base[n].locked.get(1, r["tao_locked"]) for n, r in subnets.items())
    doc["summary"] = {
        "emission_per_block": meta["tao_block_emission"],
        "injected_per_block": per_block("tao_injected"),
        "chain_buys_per_block": per_block("chain_buy_tao"),
        "root_selling_per_block": tao_value("root_alpha_sold"),
        "burned_per_block": tao_value("alpha_burned"),
        "locked_increase_per_block": (locked_day - locked_now) / BLOCKS_PER_DAY,
        "subnets_with_emission": sum(1 for r in subnets.values() if r["emission_share"] > 1e-4),
        "emission_gate_bar": snap.emission_gate_bar,
        "emission_bar_rank": snap.emission_bar_rank,
    }
    doc["network_immunity_period"] = snap.network_immunity_period
    doc["meta"] = {"block_hash": snap.block_hash, "spec_version": snap.spec_version, **meta}
    return doc


# The original CSV's takeover scenario: `TH` to `underwater` are filled in, `F` and the
# gains stay empty (see metrics.takeover_scenario).
TAKEOVER_COLUMNS = ("TH", "TH0f", "w2", "X1", "X2", "stakef", "phi", "adebt", "abought", "underwater", "F", "gain",
                    "gain100", "gain300", "gain1000", "gain3000", "gain10000", "gain30000", "gain140000")

# Original dtaostats.csv columns (same order), then the new ones.
CSV_COLUMNS = [
    ("sn", None), ("registered_at", "registered_at"), ("price", "price"), ("low_price", "low_price"),
    ("low_price/price%", "low_ratio_pct"), ("eq_price", "eq_price"), ("tao_in", "tao_in"),
    ("alpha_in", "alpha_in"), ("alpha_out", "alpha_out"), ("alpha_held", "alpha_held"),
    ("alpha_protocol", "alpha_protocol"), ("alpha_burned", "alpha_burned"),
    ("alpha_in/alpha_held", "alpha_ratio"), ("alpha_burned%", "alpha_burned_pct"),
    ("tao_locked", "tao_locked"), ("tao_dereg_excess", "tao_dereg_excess"), ("liq_price", "liq_price"),
    ("liq_price/price%", "liq_ratio_pct"), ("root_prop", "root_prop"),
    ("yield_per_day%", "yield_day_pct"), ("yield_per_week%", "yield_week_pct"),
    ("yield_per_4week%", "yield_4week_pct"), ("yield_per_year%", "yield_year_pct"),
    ("price_drop_one_day%", "price_drop_day_pct"), ("price_drop_one_week%", "price_drop_week_pct"),
    ("price_drop_four_weeks%", "price_drop_4week_pct"), ("net_yield_per_4week%", "net_yield_4week_pct"),
    ("miner_burn", "miner_burn_pct"), ("est_yield_per_4week%", "est_yield_4week_pct"),
    *((name, ("takeover", name)) for name in TAKEOVER_COLUMNS),
    # new
    ("name", "name"), ("trading_price", "trading_price"), ("moving_price", "moving_price"),
    ("alpha_staked", "alpha_staked"), ("dereg_unfavorable", "dereg_unfavorable"),
    ("immunity_left_blocks", "immunity_left_blocks"), ("dereg_rank", "dereg_rank"),
    ("emission_share", "emission_share"), ("tao_emission", "tao_emission"), ("tao_injected", "tao_injected"),
    ("chain_buy_tao", "chain_buy_tao"), ("alpha_emission", "alpha_emission"), ("root_share", "root_share"),
    ("est_price_drop_4week%", "est_price_drop_4week_pct"),
]


def csv_columns(doc: dict) -> list[tuple[str, object]]:
    """The original columns, the new ones, then four per horizon outside 1/7/28 days."""
    extra = []
    for days in doc.get("meta", {}).get("simulation", {}).get("days", []):
        if days not in LEGACY_HORIZONS:
            key = str(days)
            extra += [(f"yield_per_{days}d%", ("yield_pct", key)), (f"price_drop_{days}d%", ("price_drop_pct", key)),
                      (f"net_yield_per_{days}d%", ("net_yield_pct", key)), (f"est_yield_per_{days}d%", ("est_yield_pct", key))]
    return CSV_COLUMNS + extra


def _cell(name: str, value):
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, float) and name.endswith("%"):
        return f"{value:.4f}"
    return "" if value is None else value


def to_csv(doc: dict) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    columns = csv_columns(doc)
    writer.writerow([name for name, _ in columns])
    for key, record in doc.items():
        if not key.startswith("sn"):
            continue
        row = []
        for name, field in columns:
            if field is None:
                value = key[2:]
            elif isinstance(field, tuple):
                value = (record.get(field[0]) or {}).get(field[1])
            else:
                value = record.get(field)
            row.append(_cell(name, value))
        writer.writerow(row)
    return out.getvalue()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def keep_history(doc: dict, directory: Path, keep: int) -> Path:
    """Also save this block's JSON as <directory>/<block>.json; only the newest `keep` stay."""
    path = directory / f"{doc['block']}.json"
    _atomic_write(path, json.dumps(doc, separators=(",", ":")))
    saved = sorted((p for p in directory.glob("*.json") if p.stem.isdigit()), key=lambda p: int(p.stem))
    for old in saved[:-keep]:
        old.unlink(missing_ok=True)
    return path


def write(doc: dict, directory: Path) -> list[Path]:
    """Write dtaostats.json and dtaostats.csv atomically (readers never see half a file)."""
    json_path = directory / "dtaostats.json"
    csv_path = directory / "dtaostats.csv"
    _atomic_write(json_path, json.dumps(doc, separators=(",", ":")))
    _atomic_write(csv_path, to_csv(doc))
    return [json_path, csv_path]
