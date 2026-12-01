#!/usr/bin/env python3
"""Pure Lane A CLI writer for intraday same-day carry targets (``hl_core_sameday_targets.json``).

Writes ``state/fund/hl_shadow/hl_core_sameday_targets.json`` atomically via
``apex.fsutil.replace_retry`` in the exact schema expected by
``apex.live.mainnet.carry_targets`` (PR #423 ``carry_sameday`` switch).

Posture
-------
- Strictly ``PAPER_SHADOW_ONLY`` (``live_order_capable = False``).
- Zero real orders, zero private keys, zero network calls, never writes under ``state/mainnet/``.
- Fail-closed on missing, stale, non-finite, or under-populated data.

Examples
--------
    python scripts/write_hl_sameday_targets.py --dry-run --offline-fixture --json
    python scripts/write_hl_sameday_targets.py --dry-run --offline-fixture --verify-causal
    python scripts/write_hl_sameday_targets.py --offline-fixture --output state/fund/hl_shadow/hl_core_sameday_targets.json
    python scripts/write_hl_sameday_targets.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Optional, Sequence

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from apex.fund import hl_sameday_writer as W  # noqa: E402

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=(
            "Write state/fund/hl_shadow/hl_core_sameday_targets.json from local "
            "Hyperliquid caches + recorded Binance predictedFundings (or --offline-fixture). "
            "Pure Lane A: zero orders, zero keys, zero network."
        )
    )
    ap.add_argument(
        "--output",
        type=Path,
        default=W.DEFAULT_OUTPUT_PATH,
        help="Destination JSON path (default: state/fund/hl_shadow/hl_core_sameday_targets.json; state/mainnet/* refused).",
    )
    ap.add_argument(
        "--as-of-utc",
        default=None,
        help="Evaluation UTC ISO timestamp (default: current UTC time, or 2026-11-18T13:30:00Z with --offline-fixture).",
    )
    ap.add_argument(
        "--live-root",
        type=Path,
        default=W.DEFAULT_LIVE_ROOT,
        help="Read-only local Hyperliquid cache directory (default: data/hl/live).",
    )
    ap.add_argument(
        "--venues-root",
        type=Path,
        default=W.DEFAULT_VENUES_ROOT,
        help="Read-only Hyperliquid predictedFundings recorder directory (default: data/venues/funding/hyperliquid).",
    )
    ap.add_argument(
        "--carry-daily",
        type=Path,
        default=W.DEFAULT_CARRY_DAILY_PATH,
        help="Optional realized carry daily parquet for causal 90d vol scaling.",
    )
    ap.add_argument(
        "--rebalance-mode",
        choices=("monday", "seven"),
        default="monday",
        help="Rebalance schedule: monday (default, live hl_core parity) or seven (7-tranche daily).",
    )
    ap.add_argument(
        "--max-age-h",
        default=str(W.DEFAULT_MAX_DATA_AGE_H),
        help="Maximum allowed closed-bar age in hours (default: 48).",
    )
    ap.add_argument(
        "--offline-fixture",
        action="store_true",
        help="Use deterministic built-in offline fixture data (zero disk caches, zero network).",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute and validate targets without writing any file to disk.",
    )
    ap.add_argument(
        "--verify-causal",
        action="store_true",
        help="Also run lookahead-shuffling prefix_sha256 causality proof and fail closed if not ok.",
    )
    ap.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON result to stdout.",
    )
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(list(argv) if argv is not None else None)

    try:
        rebalance_days = W.MONDAY_DAYS if args.rebalance_mode == "monday" else W.SEVEN_TRANCHE_DAYS
        max_age_d = W.to_finite_decimal(args.max_age_h, "max_age_h")

        if args.as_of_utc is not None:
            as_of_utc = W.parse_utc_naive(args.as_of_utc, "as_of_utc")
        elif args.offline_fixture:
            as_of_utc = W.parse_utc_naive("2026-11-18T13:30:00Z", "as_of_utc")
        else:
            as_of_utc = pd.Timestamp.now(tz="UTC").tz_localize(None)

        if args.offline_fixture:
            inputs = W.build_offline_fixture_inputs(
                as_of_utc=as_of_utc,
                n_days=60,
                future_days=10 if args.verify_causal else 0,
            )
        else:
            inputs = W.load_local_sameday_inputs(
                as_of_utc=as_of_utc,
                live_root=args.live_root,
                venues_root=args.venues_root,
                carry_daily_path=args.carry_daily,
            )

        targets = W.build_sameday_targets(
            P=inputs["P"],
            V=inputs["V"],
            predictions=inputs["predictions"],
            as_of_utc=as_of_utc,
            membership=inputs.get("membership"),
            hype_hourly_funding=inputs.get("hype_hourly_funding"),
            carry_net=inputs.get("carry_net"),
            rebalance_days=rebalance_days,
            max_data_age_h=max_age_d,
            data_source=str(inputs.get("data_source") or "local_cache"),
        )

        causal_proof = None
        if args.verify_causal:
            p_idx = inputs["P"].index
            # If the loaded panel ends at as_of_utc, pick an interior split 10 days earlier; else prove right at as_of_utc.
            has_future = bool(((p_idx + pd.Timedelta(days=1)) > as_of_utc).any())
            cut_utc = as_of_utc if has_future else (pd.Timestamp(p_idx[-1]) - pd.Timedelta(days=9) + pd.Timedelta(hours=12))
            causal_proof = W.run_causal_prefix_proof(
                P=inputs["P"],
                V=inputs["V"],
                predictions=inputs["predictions"],
                cut_utc=cut_utc,
                membership=inputs.get("membership"),
                hype_hourly_funding=inputs.get("hype_hourly_funding"),
                carry_net=inputs.get("carry_net"),
                rebalance_days=rebalance_days,
            )
            if not causal_proof["ok"]:
                raise RuntimeError(f"causal prefix_sha256 proof failed: {causal_proof}")

        written_path: Optional[Path] = None
        if args.dry_run:
            # Validate output destination safety even in dry-run so protected paths fail fast.
            W._refuse_protected_output_path(args.output)
        else:
            written_path = W.write_sameday_targets_atomic(targets, args.output)

        if args.json:
            payload = {
                "status": "DRY_RUN_OK" if args.dry_run else "WRITTEN_OK",
                "dry_run": bool(args.dry_run),
                "output_path": str(written_path or args.output),
                "targets": targets,
            }
            if causal_proof is not None:
                payload["causal_proof"] = causal_proof
            print(json.dumps(payload, indent=2, allow_nan=False))
        else:
            prov = targets["provenance"]
            action = "DRY-RUN (no file written)" if args.dry_run else f"WROTE {written_path}"
            print(
                f"[hl_sameday_writer] {action} | as_of={targets['as_of']} as_of_utc={targets['as_of_utc']} "
                f"| legs={len(targets['binance_sleeve_perps'])} (L={prov['long_count']}/S={prov['short_count']}) "
                f"| gross={targets['binance_sleeve_gross']} | hype={targets['hype_sleeve']['spot_HYPE']} "
                f"| sha256={targets['content_sha256'][:12]}"
            )
            if causal_proof is not None:
                print(
                    f"[hl_sameday_writer] causal_proof=PASS cut={causal_proof['cut_utc']} "
                    f"prefix_sha256={causal_proof['prefix_sha256'][:12]}"
                )
        return 0
    except Exception as exc:
        print(f"[hl_sameday_writer] FAIL-CLOSED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
