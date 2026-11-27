"""One-shot, read-only refresh of the intel engines from public market data.

    python scripts/run_live_intel_feeds.py [--state-dir state] [--sources all|<comma-list>]
                                           [--timeout-s 8] [--dry-run] [--write-on-error]

Feeds: vol = Deribit option chains -> state/vol_surface.json; onchain = DefiLlama stablecoins and
protocol TVL -> state/onchain_flow.json; tca = Hyperliquid L2 books -> state/tca_report.json;
oev = Hyperliquid + Coinbase + Kraken + Pyth quotes -> state/oev_oracle.json;
funding_basis = perpetual funding and spot basis -> state/funding_basis.json;
liq_squeeze = public perpetual liquidation estimates -> state/liq_squeeze_radar.json;
mm_quoting = paper quote ladders -> state/mm_quoting.json;
sor = paper spot/perpetual liquidity comparison -> state/sor_plan.json;
venue_sla = REST probe telemetry -> state/venue_sla.json.

Write rules: a feed's file is replaced (atomically: temp file, fsync, os.replace) only when its
refresh is valid and hash-verified. A failed or empty refresh keeps the previous file untouched. `--write-on-error`
instead writes the engine's own fail-closed snapshot, or an `apex.live_public_feeds.error.v1`
envelope when no snapshot could be built, so loaders show an error rather than stale data.
`--dry-run` writes nothing (no snapshots, no status, no breaker state) and only prints.
Every run also writes state/live_public_feeds_status.json (per-feed errors) and
state/live_public_feeds_breaker.json (per-source circuit state, so a dead host is not hammered
by the next scheduled run).

No keys, no auth headers, no environment reads, no orders. A blocked endpoint is reported in
errors[] and never routed around. Prints one JSON summary line. Exit code 0 when every requested
feed refreshed, 1 when any failed (its previous file is kept), 2 on bad arguments.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import live_public_feeds as feeds  # noqa: E402


def wall_clock_ms() -> int:
    """The receipt clock for live runs (PC clock, UTC epoch ms). Tests inject their own."""
    return time.time_ns() // 1_000_000


def parse_sources(text: str) -> tuple[str, ...]:
    items = [item.strip() for item in text.split(",") if item.strip()]
    if items == ["all"]:
        return feeds.FEEDS
    unknown = [item for item in items if item not in feeds.FEEDS]
    if not items or unknown:
        raise argparse.ArgumentTypeError(f"--sources must be 'all' or a comma list of {','.join(feeds.FEEDS)}")
    return tuple(dict.fromkeys(items))


def parse_timeout(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("--timeout-s must be a number") from None
    if not 0 < value <= 60:
        raise argparse.ArgumentTypeError("--timeout-s must be in (0, 60]")
    return value


def main(argv=None, *, transport=feeds.urllib_transport, clock=wall_clock_ms) -> int:
    parser = argparse.ArgumentParser(description="Read-only public feed refresh for the paper-only intel engines.")
    parser.add_argument("--state-dir", type=Path, default=Path("state"), help="where snapshots are written")
    parser.add_argument("--sources", type=parse_sources, default=feeds.FEEDS,
                        help=f"all, or a comma list from {','.join(feeds.FEEDS)}")
    parser.add_argument("--timeout-s", type=parse_timeout, default=feeds.DEFAULT_TIMEOUT_S, help="per request")
    parser.add_argument("--dry-run", action="store_true", help="fetch and print the summary; write nothing")
    parser.add_argument("--write-on-error", action="store_true",
                        help="write fail-closed snapshots for failed feeds instead of keeping the previous file")
    args = parser.parse_args(argv)
    status = feeds.run_live_feeds(state_dir=args.state_dir, feeds=args.sources, transport=transport, clock=clock,
                                  timeout_s=args.timeout_s, dry_run=args.dry_run, write_on_error=args.write_on_error)
    print(json.dumps(feeds.summary_line(status), sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    return 0 if not status["failed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
