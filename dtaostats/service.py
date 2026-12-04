"""Command line entry point: one-off runs, the update loop and the model check."""

import argparse
import logging
import os
import signal
import time
import urllib.parse
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

from . import __version__, chain, output, simulate
from .metrics import block_emission
from .rpc import Rpc, RpcStats

log = logging.getLogger("dtaostats")

DEFAULT_URL = "wss://entrypoint-finney.opentensor.ai:443"
BLOCK_SECONDS = 12
MAX_CATCH_UP = 3  # missed blocks worth computing after a slow update; older ones are skipped


def horizons(text: str) -> tuple[int, ...]:
    """'1,7,28' -> (1, 7, 28): whole days, at least 1."""
    try:
        days = sorted({int(part) for part in text.replace(" ", "").split(",") if part})
    except ValueError:
        days = []
    if not days or days[0] < 1:
        raise argparse.ArgumentTypeError(f"horizons are whole days of at least 1, like 1,7,28 (got {text!r})")
    return tuple(days)


def share(text: str) -> float:
    """'0.5' -> 0.5: a share from 0 to 1."""
    try:
        value = float(text)
    except ValueError:
        value = -1.0
    if not 0.0 <= value <= 1.0:
        raise argparse.ArgumentTypeError(f"a share is a number from 0 to 1 (got {text!r})")
    return value


def parse_args(argv=None) -> argparse.Namespace:
    env = os.environ.get
    p = argparse.ArgumentParser(prog="dtaostats", description="Compute dtaostats.json and dtaostats.csv from a subtensor node.")
    p.add_argument("--url", default=env("SUBTENSOR_URL", DEFAULT_URL),
                   help="node RPC endpoint, ws(s):// or http(s):// (env SUBTENSOR_URL)")
    p.add_argument("--out", type=Path, default=Path(env("DTAOSTATS_OUT", "data")),
                   help="directory for dtaostats.json and dtaostats.csv (env DTAOSTATS_OUT, default ./data)")
    p.add_argument("--block", type=int, help="compute for this block and exit (blocks older than ~256 need an archive node)")
    p.add_argument("--once", action="store_true", help="compute for the latest finalized block and exit")
    p.add_argument("--every", type=int, default=int(env("DTAOSTATS_EVERY", "1")),
                   help="blocks between updates in loop mode (env DTAOSTATS_EVERY, default 1 = every finalized block)")
    p.add_argument("--keep", type=int, default=int(env("DTAOSTATS_KEEP", "0")),
                   help="also keep the JSON of the newest N blocks as <out>/blocks/<block>.json "
                        "(env DTAOSTATS_KEEP, default 0 = off)")
    p.add_argument("--horizons", type=horizons, default=env("DTAOSTATS_HORIZONS", "1,7,28"),
                   help="simulated horizons in days (env DTAOSTATS_HORIZONS, default 1,7,28; the original "
                        "dtaostats fields such as yield_4wpct need 1, 7 and 28)")
    p.add_argument("--step", type=int, default=int(env("DTAOSTATS_STEP", "20")),
                   help="simulation step in blocks (env DTAOSTATS_STEP, default 20)")
    p.add_argument("--workers", type=int, default=int(env("DTAOSTATS_WORKERS", "2")),
                   help="processes for the two simulation scenarios; 1 runs them one after the other "
                        "(env DTAOSTATS_WORKERS, default 2)")
    p.add_argument("--root-selling", type=share, default=env("DTAOSTATS_ROOT_SELLING", "1"),
                   help="share of root's dividends sold as they are paid: 1 = all, as dtaostats.io assumes; "
                        "0 = never claimed (env DTAOSTATS_ROOT_SELLING, default 1)")
    p.add_argument("--check", action="store_true",
                   help="check the emission model against the chain: model block B+1 from block B and compare")
    p.add_argument("--log-level", default=env("LOG_LEVEL", "INFO"), help="DEBUG, INFO, WARNING (env LOG_LEVEL)")
    return p.parse_args(argv)


def _host(url: str) -> str:
    """Node URL without credentials or query, safe to log."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.hostname}" + (f":{parts.port}" if parts.port else "")


def run_once(rpc: Rpc, args: argparse.Namespace, block: int | None, executor: ProcessPoolExecutor | None) -> int:
    """Read one block (the latest finalized one for None), simulate and write the files."""
    rpc.stats = RpcStats()
    started = time.monotonic()
    snap = chain.fetch(rpc, block)
    fetched = time.monotonic()
    base, selling = simulate.scenarios(snap, args.horizons, args.step, args.root_selling, executor)
    simulated = time.monotonic()
    meta = {
        "generator": f"dtaostats-backend {__version__}",
        "tao_block_emission": block_emission(snap.total_issuance),
        "simulation": {"days": list(args.horizons), "step_blocks": args.step, "trading": False,
                       "root_selling": args.root_selling},
        "seconds": {"chain": round(fetched - started, 3), "simulation": round(simulated - fetched, 3)},
        "rpc": {"requests": rpc.stats.requests, "calls": rpc.stats.calls, "bytes": rpc.stats.bytes_received},
    }
    doc = output.build(snap, base, selling, meta)
    paths = output.write(doc, args.out)
    if args.keep > 0:
        paths.append(output.keep_history(doc, args.out / "blocks", args.keep))
    log.info("block %d: %d subnets | chain %.1fs (%s) | simulation %.1fs | wrote %s",
             snap.block, len(base), fetched - started, rpc.stats.summary(), simulated - fetched,
             ", ".join(str(p) for p in paths))
    return snap.block


def check(rpc: Rpc, block: int | None) -> bool:
    """Model block B+1 from the state at block B and compare with what the chain recorded."""
    head, _ = chain.resolve_block(rpc, None)
    start = block if block is not None else head - 1
    before = chain.fetch(rpc, start)
    after = chain.fetch(rpc, start + 1)
    flows = simulate.one_block(before)
    fields = {"tao_in": "tao_in_emission", "alpha_in": "alpha_in_emission",
              "excess_tao": "excess_tao", "alpha_out": "alpha_out_emission"}
    worst = {name: (0.0, None) for name in fields}
    for netuid, flow in flows.items():
        recorded = after.subnets[netuid]
        for name, attr in fields.items():
            error = abs(flow[name] - getattr(recorded, attr))
            if error > worst[name][0]:
                worst[name] = (error, netuid)
    ok = all(error < 1e-6 for error, _ in worst.values())
    log.info("model check, block %d -> %d, %d subnets: %s", start, start + 1, len(flows), "OK" if ok else "MISMATCH")
    for name, (error, netuid) in worst.items():
        log.info("  %-10s largest difference %.3g%s", name, error, f" (subnet {netuid})" if netuid is not None else "")
    return ok


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%Y-%m-%dT%H:%M:%SZ")
    logging.Formatter.converter = time.gmtime
    rpc = Rpc(args.url)
    log.info("dtaostats-backend %s, node %s", __version__, _host(args.url))

    if args.check:
        return 0 if check(rpc, args.block) else 1
    executor = ProcessPoolExecutor(max_workers=2) if args.workers > 1 else None
    if args.block is not None or args.once:
        run_once(rpc, args, args.block, executor)
        return 0
    follow(rpc, args, executor)
    return 0


def due_blocks(last: int | None, head: int, every: int) -> list[int]:
    """Blocks to compute now that `head` is finalized: every block since `last` when
    following each block (the newest MAX_CATCH_UP after a stall), else just `head`."""
    if last is None:
        return [head]
    if every > 1:
        return [head] if head >= last + every else []
    missed = list(range(last + 1, head + 1))
    if len(missed) > MAX_CATCH_UP:
        log.warning("skipping blocks %d-%d: more than %d behind", missed[0], missed[-MAX_CATCH_UP - 1], MAX_CATCH_UP)
    return missed[-MAX_CATCH_UP:]


def _sleep(seconds: float, stopping: list) -> None:
    end = time.monotonic() + seconds
    while not stopping and time.monotonic() < end:
        time.sleep(min(0.5, max(0.0, end - time.monotonic())))


def follow(rpc: Rpc, args: argparse.Namespace, executor: ProcessPoolExecutor | None) -> None:
    """Write the files for each finalized block (or every `args.every` blocks) until stopped.

    The head is polled once a second only when the next block is due, which keeps the
    load on the node to a few calls per block on top of the update itself."""
    stopping = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.append(True))
    log.info("updating %s every %s", args.out, "block" if args.every == 1 else f"{args.every} blocks")
    last, seen_at = None, None
    while not stopping:
        try:
            head, _ = chain.resolve_block(rpc, None)
            due = due_blocks(last, head, args.every)
            if due:
                seen_at = time.monotonic()
            for block in due:
                last = run_once(rpc, args, block, executor)
        except BrokenProcessPool:  # a worker died (e.g. out of memory): start new ones
            log.error("simulation worker died, restarting the workers")
            executor = ProcessPoolExecutor(max_workers=2)
        except Exception as err:  # keep serving the last good files, retry next block
            log.error("update failed: %s", err, exc_info=log.isEnabledFor(logging.DEBUG))
        next_due = BLOCK_SECONDS * args.every - 1.0 - (time.monotonic() - seen_at) if seen_at else 1.0
        _sleep(max(1.0, next_due), stopping)
    log.info("stopped")
