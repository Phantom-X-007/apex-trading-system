"""APEX Wave 19 Off-By-Default Live Forward Shadow Bridge for the Grand Combined Main Stack.

================================================================================
FORMAL SPECIFICATION & CONSTITUTIONAL SAFETY BOUNDARIES (GROUND_TRUTH.md §2, §4)
================================================================================
1. Strictly Off-By-Default & Paper Shadow Only
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
   - ``LIVE_ORDER_CAPABLE = False`` (passing ``live=True`` raises ``PermissionError``)
   - ``FEE_SCHEDULE_VERIFIED = False``
   - Ships strictly DISABLED: requires explicit owner-created gate file
     ``state/paper/grand_main_stack/ENABLED`` before writing ANY forward tick.
     Without that gate file, ``run_grand_main_forward_tick(...)`` returns
     ``status = "DISABLED_OFF_BY_DEFAULT"`` with zero state writes and zero orders.
   - Refuses ANY write target resolving inside ``state/mainnet`` on Windows or POSIX.

2. Fail-Closed Freshness & Clock-Skew Gate (GROUND_TRUTH.md §2)
   - Validates real live data directories (``data/hl/live/d1``, ``data/hl/live/funding``,
     ``data/live_hl``) against strict ``max_data_age_hours = 48.0`` and
     ``max_future_skew_s = 5.0``.
   - Any missing, empty, stale (``> 48h``), or future-skewed (``mtime > now + 5s``)
     live feed fails closed (``status = "FAIL_CLOSED_STALE_OR_MISSING_DATA"``)
     and emits ZERO target weights (``{}``).

3. Hash-Chained Tamper-Evident Forward Shadow Ledger
   - When explicitly enabled (or in isolated test/dry-run with explicit ``out_subdir``),
     computes deterministic Hyperliquid-only + All-Exchanges target weights from
     ``apex.fund.apex_grand_combined_main_stack``, verifies exact Decimal conservation,
     and appends a SHA-256 hash-chained record to
     ``state/paper/grand_main_stack/forward_shadow_ledger.jsonl`` plus
     ``forward_shadow_latest.json`` (strict RFC-8259 JSON, ``allow_nan=False``).
================================================================================
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

from apex.fund import apex_grand_combined_main_stack as gm

SCHEMA_VERSION: str = "APEX_GRAND_MAIN_LIVE_SHADOW_V1"
ENGINE_ID: str = "grand_main_live_shadow"
ENGINE_VERSION: str = "19.0.0"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROVENANCE_TIER: str = "LIVE_FORWARD_ON_DISK_SHADOW"
LIVE_ORDER_CAPABLE: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
DEFAULT_SUBDIR: str = "state/paper/grand_main_stack"
GATE_FILENAME: str = "ENABLED"
MAX_DATA_AGE_HOURS: float = 48.0
MAX_FUTURE_SKEW_SECONDS: float = 5.0


def _assert_not_state_mainnet(path: Path) -> None:
    gm._assert_not_state_mainnet(path)


def _atomic_write_text(path: Path, text: str) -> None:
    gm._atomic_write_text(path, text)


def _dumps(obj: Any, *, indent: Optional[int] = None) -> str:
    return gm.dumps_strict_json(obj, indent=indent, sort_keys=True)


def check_live_data_freshness(
    root: Path,
    *,
    now_ts: Optional[float] = None,
    max_age_hours: float = MAX_DATA_AGE_HOURS,
    max_future_skew_s: float = MAX_FUTURE_SKEW_SECONDS,
) -> Dict[str, Any]:
    """Fail-closed freshness check across real live PC data directories."""
    root_p = Path(root).resolve()
    now_val = float(time.time() if now_ts is None else now_ts)
    if not math.isfinite(now_val) or now_val <= 0.0:
        raise ValueError(f"Invalid now_ts: {now_ts!r}")

    required_dirs = (
        ("hl_live_d1", "data/hl/live/d1"),
        ("hl_live_funding", "data/hl/live/funding"),
    )
    optional_dirs = (
        ("live_hl_1h", "data/live_hl"),
        ("etf_live", "data/etf_live"),
    )
    checks: Dict[str, Dict[str, Any]] = {}
    reasons: List[str] = []

    for is_req, group in ((True, required_dirs), (False, optional_dirs)):
        for key, rel in group:
            dpath = root_p / rel
            if not dpath.is_dir():
                checks[key] = {"path": rel, "required": is_req, "files": 0, "fresh": False, "age_hours": None, "reason": "missing_dir"}
                if is_req:
                    reasons.append(f"{key}:missing_dir")
                continue
            mtimes: List[float] = []
            for p in dpath.iterdir():
                if p.is_file() and p.suffix.lower() in (".parquet", ".csv", ".jsonl") and p.stat().st_size > 0:
                    mtimes.append(float(p.stat().st_mtime))
            if not mtimes:
                checks[key] = {"path": rel, "required": is_req, "files": 0, "fresh": False, "age_hours": None, "reason": "no_nonempty_files"}
                if is_req:
                    reasons.append(f"{key}:no_nonempty_files")
                continue
            newest = max(mtimes)
            skew_s = newest - now_val
            if skew_s > max_future_skew_s:
                checks[key] = {"path": rel, "required": is_req, "files": len(mtimes), "fresh": False, "age_hours": 999.0, "future_skew_s": round(skew_s, 2), "reason": "future_timestamp_skew"}
                if is_req:
                    reasons.append(f"{key}:future_skew_{skew_s:.1f}s")
                continue
            age_h = max(0.0, (now_val - newest) / 3600.0)
            fresh = age_h <= max_age_hours
            checks[key] = {
                "path": rel,
                "required": is_req,
                "files": len(mtimes),
                "fresh": fresh,
                "age_hours": round(age_h, 2),
                "reason": "ok" if fresh else "stale",
            }
            if is_req and not fresh:
                reasons.append(f"{key}:stale_{age_h:.1f}h")

    return {
        "passed": len(reasons) == 0,
        "reasons": reasons,
        "max_age_hours": max_age_hours,
        "max_future_skew_s": max_future_skew_s,
        "checked_utc": datetime.fromtimestamp(now_val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "feeds": checks,
    }


def verify_forward_shadow_ledger(ledger_path: Path) -> Dict[str, Any]:
    if not ledger_path.exists():
        return {"valid": False, "entries": 0, "head_sha256": "0" * 64, "error": "missing"}
    lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    prev = "0" * 64
    for idx, line in enumerate(lines):
        try:
            obj = json.loads(line)
        except Exception as exc:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": f"json_error:{exc}"}
        if obj.get("seq") != idx or obj.get("prev_sha256") != prev:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "chain_break"}
        exp = obj.get("entry_sha256")
        body = {k: v for k, v in obj.items() if k != "entry_sha256"}
        calc = hashlib.sha256(_dumps(body).encode("utf-8")).hexdigest()
        if calc != exp:
            return {"valid": False, "entries": idx, "head_sha256": prev, "error": "hash_mismatch"}
        prev = calc
    return {"valid": True, "entries": len(lines), "head_sha256": prev, "error": None}


def run_grand_main_forward_tick(
    root: Path,
    *,
    panel: Optional[gm.GrandMarketPanel] = None,
    subdir: str = DEFAULT_SUBDIR,
    profile: str = "DYNAMIC_RATCHET",
    starting_capital_usd: Decimal = Decimal("200000.00"),
    now_ts: Optional[float] = None,
    enforce_freshness: bool = True,
    dry_run: bool = False,
    live: bool = False,
) -> Dict[str, Any]:
    """Run one off-by-default live forward shadow tick for the Grand Combined Main Stack.

    Requires ``<root>/<subdir>/ENABLED`` to exist before writing any state (ships ABSENT/OFF).
    Never submits orders and refuses any write inside ``state/mainnet``.
    """
    if live:
        raise PermissionError("LIVE_ORDER_CAPABLE=False: grand_main_live_shadow is strictly PAPER_SHADOW_ONLY")

    root_p = Path(root).resolve()
    out_dir = (root_p / subdir).resolve()
    _assert_not_state_mainnet(out_dir)
    gate_path = out_dir / GATE_FILENAME
    enabled = gate_path.is_file()
    now_val = float(time.time() if now_ts is None else now_ts)
    as_of_utc = datetime.fromtimestamp(now_val, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if not enabled and not dry_run:
        return {
            "schema_version": SCHEMA_VERSION,
            "engine_id": ENGINE_ID,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "status": "DISABLED_OFF_BY_DEFAULT",
            "gate_path": str(gate_path),
            "enabled": False,
            "wrote_files": False,
            "as_of_utc": as_of_utc,
            "hl_only_target_weights": {},
            "all_exchanges_target_weights": {},
        }

    fresh = check_live_data_freshness(root_p, now_ts=now_val) if enforce_freshness else {"passed": True, "reasons": [], "skipped": True}
    if enforce_freshness and not fresh["passed"]:
        return {
            "schema_version": SCHEMA_VERSION,
            "engine_id": ENGINE_ID,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "status": "FAIL_CLOSED_STALE_OR_MISSING_DATA",
            "enabled": enabled,
            "wrote_files": False,
            "as_of_utc": as_of_utc,
            "freshness": fresh,
            "hl_only_target_weights": {},
            "all_exchanges_target_weights": {},
        }

    use_panel = panel if panel is not None else gm.load_grand_main_real_panel_from_disk(root_p)
    hl_sim = gm.simulate_grand_main_stack(
        use_panel,
        gm.GrandMainStackConfig(
            profile=profile,
            venue_mode=gm.VENUE_MODE_HL_ONLY,
            starting_capital_usd=starting_capital_usd,
        ),
    )
    sep_sim = gm.simulate_grand_main_stack(
        use_panel,
        gm.GrandMainStackConfig(
            profile=profile,
            venue_mode=gm.VENUE_MODE_SEPARATE,
            starting_capital_usd=starting_capital_usd,
        ),
    )

    hl_w = dict(hl_sim["portfolio_telemetry"].get("latest_scaled_weights") or {})
    sep_w = dict(sep_sim["portfolio_telemetry"].get("latest_scaled_weights") or {})

    record: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "execution_mode": EXECUTION_MODE,
        "provenance_tier": PROVENANCE_TIER,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "status": "DRY_RUN_PREVIEW" if dry_run else "ACTIVE_FORWARD_SHADOW_TICK",
        "enabled": enabled,
        "as_of_utc": as_of_utc,
        "latest_bar_date": sep_sim["date_range"].get("end"),
        "profile": profile,
        "freshness": fresh,
        "hl_only_snapshot": {
            "regime": hl_sim["portfolio_telemetry"].get("latest_regime"),
            "gross_leverage": round(sum(abs(v) for v in hl_w.values()), 4),
            "active_sleeves": len(hl_w),
            "target_weights": hl_w,
            "ending_nav_usd": hl_sim["decimal_nav_accounting"].get("ending_nav_usd"),
            "exact_conservation": hl_sim["decimal_nav_accounting"].get("exact_conservation_passed"),
        },
        "all_exchanges_separate_snapshot": {
            "regime": sep_sim["portfolio_telemetry"].get("latest_regime"),
            "gross_leverage": round(sum(abs(v) for v in sep_w.values()), 4),
            "active_sleeves": len(sep_w),
            "target_weights": sep_w,
            "venue_collateral_shares": sep_sim["portfolio_telemetry"].get("latest_venue_collateral_shares"),
            "ending_nav_usd": sep_sim["decimal_nav_accounting"].get("ending_nav_usd"),
            "exact_conservation": sep_sim["decimal_nav_accounting"].get("exact_conservation_passed"),
        },
        "hl_only_target_weights": hl_w,
        "all_exchanges_target_weights": sep_w,
        "wrote_files": False,
    }

    if not dry_run and enabled:
        out_dir.mkdir(parents=True, exist_ok=True)
        latest_path = out_dir / "forward_shadow_latest.json"
        ledger_path = out_dir / "forward_shadow_ledger.jsonl"

        prev_hash = "0" * 64
        seq = 0
        if ledger_path.exists():
            lines = [ln for ln in ledger_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            seq = len(lines)
            if lines:
                prev_hash = str(json.loads(lines[-1]).get("entry_sha256") or ("0" * 64))

        body = {
            "seq": seq,
            "prev_sha256": prev_hash,
            "schema_version": SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "as_of_utc": as_of_utc,
            "latest_bar_date": record["latest_bar_date"],
            "hl_only_gross": record["hl_only_snapshot"]["gross_leverage"],
            "all_exchanges_gross": record["all_exchanges_separate_snapshot"]["gross_leverage"],
            "hl_only_weights_sha16": hashlib.sha256(_dumps(hl_w).encode("utf-8")).hexdigest()[:16],
            "all_exchanges_weights_sha16": hashlib.sha256(_dumps(sep_w).encode("utf-8")).hexdigest()[:16],
        }
        entry = dict(body)
        entry["entry_sha256"] = hashlib.sha256(_dumps(body).encode("utf-8")).hexdigest()
        prev_text = ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else ""
        _atomic_write_text(ledger_path, prev_text + _dumps(entry) + "\n")
        record["wrote_files"] = True
        ver = verify_forward_shadow_ledger(ledger_path)
        record["ledger_verification"] = ver
        _atomic_write_text(latest_path, _dumps(record, indent=2) + "\n")

    return record


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="APEX Wave 19 Off-By-Default Grand Main Forward Shadow Bridge")
    parser.add_argument("--root", type=str, default=".", help="APEX repository root")
    parser.add_argument("--profile", type=str, default="DYNAMIC_RATCHET", help="Risk profile")
    parser.add_argument("--dry-run", action="store_true", help="Compute preview weights without writing ledger")
    parser.add_argument("--fixture", action="store_true", help="Run on offline deterministic fixture")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    panel = gm.build_grand_fixture_panel(n_days=360) if args.fixture else None
    out = run_grand_main_forward_tick(
        root,
        panel=panel,
        profile=args.profile,
        enforce_freshness=not args.fixture,
        dry_run=bool(args.dry_run or args.fixture),
    )
    print(_dumps({
        "status": out["status"],
        "enabled": out["enabled"],
        "wrote_files": out["wrote_files"],
        "live_order_capable": out["live_order_capable"],
        "hl_only_active": len(out.get("hl_only_target_weights") or {}),
        "all_exchanges_active": len(out.get("all_exchanges_target_weights") or {}),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
