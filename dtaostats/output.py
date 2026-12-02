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
from .metrics import dereg_ranks, emission_split, root_share, state_metrics
from .simulate import BLOCKS_PER_DAY, State


def _pct_change(start: float, end: float) -> float:
    return (start - end) / start * 100 if start > 0 else 0.0


def subnet_record(snap: Snapshot, netuid: int, base: State, selling: State, rank: int | None) -> dict:
    s = snap.subnets[netuid]
    m = state_metrics(snap, s)
    price = m["trading_price"]
    split = emission_split(s)
    drop = {d: _pct_change(base.start_price, base.prices[d]) for d in (1, 7, 28)}
    est_drop = _pct_change(selling.start_price, selling.prices[28])
    yields = {d: base.yields[d] * 100 for d in (1, 7, 28)}
    year = yields[28] / 28 * 365.25
    net = ((1 + yields[28] / 100) * (1 - drop[28] / 100) - 1) * 100
    est = ((1 + yields[28] / 100) * (1 - est_drop / 100) - 1) * 100
    flows = base.first_block
    record = {
        # fields of the original dtaostats.json, same meaning
        "price": m["price"],
        "trading_price": price,
        "low_price": m["low_price"],
        "tao_in": m["tao_in"],
        "alpha_in": m["alpha_in"],
        "alpha_out": m["alpha_out"],
        "alpha_held": m["alpha_held"],
        "alpha_burned": m["alpha_burned"],
        "alpha_ratio": m["alpha_ratio"],
        "tao_locked": m["tao_locked"],
        "tao_dereg_excess": m["tao_dereg_excess"],
        "liq_price": m["liq_price"],
        "root_prop": m["root_prop"],
        "yield_4wpct": est,
        "burnpct": s.miner_burned * split["miner"],  # fraction of the subnet's alpha emission burned via miners
        # added
        "name": s.name,
        "moving_price": m["moving_price"],
        "eq_price": m["eq_price"],
        "alpha_staked": m["alpha_staked"],
        "alpha_protocol": m["alpha_protocol"],
        "registered_at": m["registered_at"],
        "immunity_left_blocks": m["immunity_left_blocks"],
        "dereg_unfavorable": m["dereg_unfavorable"],
        "dereg_rank": rank,
        "low_ratio_pct": 100 * m["low_price"] / price if price else 0.0,
        "alpha_burned_pct": 100 * m["alpha_burned"] / m["alpha_out"] if m["alpha_out"] else 0.0,
        "liq_ratio_pct": 100 * m["liq_price"] / price if price else 0.0,
        "yield_day_pct": yields[1],
        "yield_week_pct": yields[7],
        "yield_4week_pct": yields[28],
        "yield_year_pct": year,
        "price_drop_day_pct": drop[1],
        "price_drop_week_pct": drop[7],
        "price_drop_4week_pct": drop[28],
        "net_yield_4week_pct": net,
        "est_price_drop_4week_pct": est_drop,
        "est_yield_4week_pct": est,
        "miner_burn_pct": 100 * s.miner_burned,
        "emission_split": split,
        "root_share": root_share(s, m["root_prop"]),
        "emission_share": flows.get("emission_share", 0.0),
        "tao_emission": flows.get("tao_emission", 0.0),
        "tao_injected": flows.get("tao_injected", 0.0),
        "alpha_injected": flows.get("alpha_injected", 0.0),
        "chain_buy_tao": flows.get("chain_buy_tao", 0.0),
        "alpha_emission": flows.get("alpha_emission", 0.0),
        "root_alpha": flows.get("root_alpha", 0.0),
        "staker_alpha": flows.get("staker_alpha", 0.0),
    }
    return record


def build(snap: Snapshot, base: dict[int, State], selling: dict[int, State], meta: dict) -> dict:
    ranks = dereg_ranks(snap)
    doc: dict = {"time": snap.time, "block": snap.block}
    subnets = {}
    for netuid in sorted(base):
        subnets[netuid] = subnet_record(snap, netuid, base[netuid], selling[netuid], ranks.get(netuid))
        doc[f"sn{netuid}"] = subnets[netuid]

    def per_block(key: str) -> float:
        return sum(r[key] for r in subnets.values())

    burned_tao = sum(base[n].first_block.get("alpha_burned", 0.0) * r["trading_price"] for n, r in subnets.items())
    locked_now = sum(r["tao_locked"] for r in subnets.values())
    locked_day = sum(base[n].locked.get(1, r["tao_locked"]) for n, r in subnets.items())
    doc["summary"] = {
        "emission_per_block": meta["tao_block_emission"],
        "injected_per_block": per_block("tao_injected"),
        "chain_buys_per_block": per_block("chain_buy_tao"),
        "root_selling_per_block": 0.0,  # root dividends are kept in validator baskets (runtime v441)
        "burned_per_block": burned_tao,
        "locked_increase_per_block": (locked_day - locked_now) / BLOCKS_PER_DAY,
        "subnets_with_emission": sum(1 for r in subnets.values() if r["emission_share"] > 1e-4),
        "emission_gate_bar": snap.emission_gate_bar,
        "emission_bar_rank": snap.emission_bar_rank,
    }
    doc["network_immunity_period"] = snap.network_immunity_period
    doc["meta"] = {"block_hash": snap.block_hash, "spec_version": snap.spec_version, **meta}
    return doc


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
    # new
    ("name", "name"), ("trading_price", "trading_price"), ("moving_price", "moving_price"),
    ("alpha_staked", "alpha_staked"), ("dereg_unfavorable", "dereg_unfavorable"),
    ("immunity_left_blocks", "immunity_left_blocks"), ("dereg_rank", "dereg_rank"),
    ("emission_share", "emission_share"), ("tao_emission", "tao_emission"), ("tao_injected", "tao_injected"),
    ("chain_buy_tao", "chain_buy_tao"), ("alpha_emission", "alpha_emission"), ("root_share", "root_share"),
    ("est_price_drop_4week%", "est_price_drop_4week_pct"),
]


def to_csv(doc: dict) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow([name for name, _ in CSV_COLUMNS])
    for key, record in doc.items():
        if not key.startswith("sn"):
            continue
        row = []
        for name, field in CSV_COLUMNS:
            value = key[2:] if field is None else record.get(field)
            if isinstance(value, bool):
                value = "True" if value else "False"
            elif isinstance(value, float) and name.endswith("%"):
                value = f"{value:.4f}"
            elif value is None:
                value = ""
            row.append(value)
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


def write(doc: dict, directory: Path) -> list[Path]:
    """Write dtaostats.json and dtaostats.csv atomically (readers never see half a file)."""
    json_path = directory / "dtaostats.json"
    csv_path = directory / "dtaostats.csv"
    _atomic_write(json_path, json.dumps(doc, separators=(",", ":")))
    _atomic_write(csv_path, to_csv(doc))
    return [json_path, csv_path]
