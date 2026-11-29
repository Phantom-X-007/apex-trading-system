"""Operator CLI for Wave 25-B Unified Server-Side Public Data Recorders Suite (Pure Lane A).

Designed for unattended Tokyo & EU VPS cron / systemd timer execution with ZERO API keys,
ZERO credentials, and ZERO order paths:

    python scripts/run_master_recorders.py --sample
    python scripts/run_master_recorders.py --once --recorders r1,i2,g2 \\
        --out-dir state/paper --data-dir data/recorders
    python scripts/run_master_recorders.py --sample --dry-run

Recorders:
  - r1 : R1 Hourly USD Rate Map (Deribit linear European boxes, DeFiLlama yields, HL/Binance funding)
         -> <out-dir>/usd_rate_map.json + <data-dir>/usd_rate_map.jsonl
  - i2 : I2 Weather Markets & Ensemble Forecasts (Polymarket/Kalshi + Open-Meteo/NOAA GFS & ECMWF)
         -> <out-dir>/weather_markets.json + <data-dir>/weather_markets.jsonl
  - g2 : G2 On-Chain Thermal (DeFiLlama fees/revenue, USDT/USDC mints) & H9–H13 Flow Calendar
         -> <out-dir>/ground_truth_flows.json + <data-dir>/ground_truth_flows.jsonl

Exit codes:
  0 : All requested recorders succeeded (`status == "OK"`).
  1 : One or more recorders degraded (last-known-valid snapshot files preserved untouched).
  2 : Invalid CLI arguments.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex import live_recorders_suite as suite  # noqa: E402

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
READ_ONLY_PUBLIC_DATA: bool = True


def _parse_recorders_arg(text: str) -> tuple[str, ...]:
    try:
        return suite.parse_recorder_selection(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _parse_timeout_arg(text: str) -> float:
    try:
        val = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("--timeout-s must be a finite number") from None
    if not math.isfinite(val) or val <= 0.0 or val > 60.0:
        raise argparse.ArgumentTypeError("--timeout-s must be in (0, 60]")
    return val


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_master_recorders.py",
        description="APEX Wave 25-B read-only public data recorders suite (R1, I2, G2+H9-H13).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--sample",
        action="store_true",
        help="Run deterministically offline using built-in public sample payloads (zero network I/O).",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="Run one live public read-only HTTPS recorder pass (default mode when --sample is omitted).",
    )
    parser.add_argument(
        "--recorders",
        type=_parse_recorders_arg,
        default=suite.RECORDER_IDS,
        help="Comma-separated subset of r1,i2,g2 (or 'all'). Default: r1,i2,g2.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("state/paper"),
        help="Directory for atomic latest JSON snapshots (default: state/paper).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("data/recorders"),
        help="Directory for append-only JSONL history logs (default: data/recorders).",
    )
    parser.add_argument(
        "--timeout-s",
        type=_parse_timeout_arg,
        default=suite.DEFAULT_TIMEOUT_S,
        help="Per-request HTTP timeout in seconds, in (0, 60] (default: 8.0).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run selected recorders and print summary JSON without writing any files.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: suite.TransportFn | None = None,
    clock: suite.ClockFn | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    use_sample = bool(args.sample)
    report: dict[str, Any] = suite.run_master_recorders(
        recorders=args.recorders,
        transport=transport,
        clock=clock,
        out_dir=args.out_dir,
        data_dir=args.data_dir,
        timeout_s=args.timeout_s,
        sample=use_sample,
        dry_run=bool(args.dry_run),
    )

    console_summary = {
        "schema": report["schema"],
        "paper_shadow_only": report["paper_shadow_only"],
        "live_order_capable": report["live_order_capable"],
        "read_only_public_data": report["read_only_public_data"],
        "sample_mode": report["sample_mode"],
        "dry_run": report["dry_run"],
        "recorded_at_ms": report["recorded_at_ms"],
        "succeeded": report["succeeded"],
        "degraded": report["degraded"],
        "all_ok": report["all_ok"],
        "suite_sha256": report["suite_sha256"],
        "recorders": {
            rid: {
                "status": row["status"],
                "action": row["action"],
                "jsonl_appended": row["jsonl_appended"],
                "data_contract": row["data_contract"],
                "data_contract_sha256": row["data_contract_sha256"][:16] if row["data_contract_sha256"] else None,
                "snapshot_sha256": row["snapshot_sha256"][:16] if row["snapshot_sha256"] else None,
                "receipt_ts_ms": row["receipt_ts_ms"],
                "source_clock_ms": row["source_clock_ms"],
                "clock_skew_ms": row["clock_skew_ms"],
                "error_count": row["error_count"],
            }
            for rid, row in report["recorders"].items()
        },
    }
    print(json.dumps(console_summary, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    return 0 if report["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
