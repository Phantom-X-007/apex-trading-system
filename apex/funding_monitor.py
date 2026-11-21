"""Audit V10: Weekly Funding-Capture vs Model-Expected Decay Monitor (`apex/funding_monitor.py`).

Why (AUDIT_REPORT.md / venues_blindspots.md V10):
  Total carry P&L has ~10% price vol, so detecting alpha decay from total returns takes ~550 days.
  Funding income alone has an annualized Sharpe ~11.86: comparing realized funding captured on held
  positions against model-expected funding (`-w_{t-1} * f_t`) detects carry crowding / execution lag /
  funding-rate compression within weeks rather than years!

Pure, read-only, deterministic module (zero I/O side effects, zero keys, zero orders).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class FundingMonitorConfig:
    window_days: int = 7
    min_obs_days: int = 5
    capture_ratio_warn: float = 0.70     # warn if realized funding < 70% of model-expected funding
    min_expected_bp_week: float = 5.0    # ignore ratio noise when expected weekly funding < 5 bp


def evaluate_funding_capture(
    expected_daily: pd.Series,
    realized_daily: pd.Series,
    cfg: FundingMonitorConfig = FundingMonitorConfig(),
) -> dict:
    """Compare realized vs model-expected funding returns (as fractions of equity) over trailing `window_days`.

    Returns structured report with `status` in {'ok', 'insufficient_data', 'warn_decay', 'warn_compression'}.
    """
    df = pd.DataFrame({"exp": expected_daily, "real": realized_daily}).dropna()
    if len(df) < cfg.min_obs_days:
        return {
            "status": "insufficient_data",
            "days": int(len(df)),
            "expected_bp": None,
            "realized_bp": None,
            "capture_ratio": None,
            "gap_bp": None,
            "alert": None,
        }
    tail = df.iloc[-cfg.window_days :]
    exp_bp = float(tail["exp"].sum()) * 1e4
    real_bp = float(tail["real"].sum()) * 1e4
    gap_bp = real_bp - exp_bp

    if exp_bp <= 0.0:
        return {
            "status": "warn_compression",
            "days": int(len(tail)),
            "expected_bp": round(exp_bp, 2),
            "realized_bp": round(real_bp, 2),
            "capture_ratio": None,
            "gap_bp": round(gap_bp, 2),
            "alert": f"Carry funding compression: {len(tail)}d model-expected funding is {exp_bp:+.1f} bp (realized {real_bp:+.1f} bp)",
        }

    ratio = real_bp / exp_bp if exp_bp >= cfg.min_expected_bp_week else None
    if ratio is not None and ratio < cfg.capture_ratio_warn:
        return {
            "status": "warn_decay",
            "days": int(len(tail)),
            "expected_bp": round(exp_bp, 2),
            "realized_bp": round(real_bp, 2),
            "capture_ratio": round(ratio, 3),
            "gap_bp": round(gap_bp, 2),
            "alert": f"Funding capture lag: realized {real_bp:+.1f} bp vs expected {exp_bp:+.1f} bp ({ratio:.0%} capture over {len(tail)}d)",
        }

    return {
        "status": "ok",
        "days": int(len(tail)),
        "expected_bp": round(exp_bp, 2),
        "realized_bp": round(real_bp, 2),
        "capture_ratio": round(ratio, 3) if ratio is not None else None,
        "gap_bp": round(gap_bp, 2),
        "alert": None,
    }


def per_coin_funding_gaps(
    expected_by_coin: Dict[str, float],
    realized_by_coin: Dict[str, float],
    *,
    top_n: int = 8,
) -> List[dict]:
    """Rank coins by largest shortfall `realized_bp - expected_bp` (most negative first)."""
    coins = sorted(set(expected_by_coin) | set(realized_by_coin))
    rows = []
    for c in coins:
        e = float(expected_by_coin.get(c, 0.0)) * 1e4
        r = float(realized_by_coin.get(c, 0.0)) * 1e4
        rows.append({"coin": c, "expected_bp": round(e, 2), "realized_bp": round(r, 2), "gap_bp": round(r - e, 2)})
    rows.sort(key=lambda x: x["gap_bp"])
    return rows[:top_n]


def status_lines(expected_daily: pd.Series, realized_daily: pd.Series, cfg: FundingMonitorConfig = FundingMonitorConfig()) -> Tuple[List[str], List[str]]:
    """Return `(lines, problems)` compatible with `apex.hl_status`."""
    rep = evaluate_funding_capture(expected_daily, realized_daily, cfg)
    if rep["status"] == "insufficient_data":
        return [f"Funding capture ({cfg.window_days}d): waiting ({rep['days']}/{cfg.min_obs_days} days)"], []
    cap_txt = f"{rep['capture_ratio']:.0%}" if rep["capture_ratio"] is not None else "n/a"
    line = f"Funding capture ({rep['days']}d): realized {rep['realized_bp']:+.1f} bp vs model {rep['expected_bp']:+.1f} bp (ratio {cap_txt})"
    bad = [rep["alert"]] if rep["alert"] else []
    return [line], bad
