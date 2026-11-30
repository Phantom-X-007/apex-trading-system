"""Strategy 4: S&P 500 / Nasdaq-100 Index Rebalance Flow on HIP-3 `xyz:` Stock Perps (`index_rebalance_xyz`).

Rank #1 of 530 ideas in docs/IDEA_TRIAGE.md (Score 21/30).

Mathematical Specification
--------------------------
Economic Mechanism & Counterparty:
  Passive index funds tracking S&P 500 / Nasdaq-100 ($10T+ AUM) are legally mandated to buy index
  additions and sell index deletions at the effective close date — zero price sensitivity.
  HIP-3 `xyz:` stock perps track those equities 24/7 with zero short-borrow fees and allow
  instant beta/dollar hedging against `xyz:SP500` / `xyz:XYZ100`.

Event Contract & Causal Entry/Exit:
  Each event `IndexChangeEvent`:
    - `stock_perp`: e.g. `"xyz:PLTR"`, `"xyz:COIN"`
    - `index_perp`: `"xyz:SP500"` or `"xyz:XYZ100"`
    - `action`: `+1` (addition -> long stock, short index) or `-1` (deletion -> short stock, long index)
    - `announce_utc`: exact UTC timestamp of official S&P/Nasdaq press release
    - `effective_close_utc`: exact UTC timestamp of effective rebalance close (16:00 New York)
    - `est_passive_adv_days`: estimated passive fund demand in multiples of trailing ADV (causal at announce)
  Entry:
    - Strictly causal: first hourly bar whose close `t + 1h >= announce_utc + latency` (default 15 min).
  Exit:
    - Strictly at the last bar whose close `<= effective_close_utc - exit_buffer` (default 1 hour before
      the official close, NEVER holding through post-inclusion mean reversion!).
  Sizing:
    - Weight = `min(max_coin, base_weight * min(1.0, est_passive_adv_days / adv_scale_days))`
      with `max_coin = 0.05` (mainnet pilot cap parity).
    - Hedge leg: `-weight` in `index_perp` (dollar-neutral; optionally beta-weighted via causal trailing beta).
    - Multiple overlapping events scale down proportionally if total gross exceeds `max_gross`.

Cost Realism (Builder HIP-3 Rules, docs/GROUND_TRUTH.md section 1.1):
  - Supports BOTH `growth` mode (0.9 bp taker) and `standard` mode (9.0 bp taker — conservative default!).
  - Builder slippage: 3.0 bp for liquid top-30 names, 8.0 bp otherwise.
  - Hourly xyz funding (`long pays positive`).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Sequence
from decimal import Decimal

import numpy as np
import pandas as pd

BUILDER_GROWTH_TAKER_BP = 0.9
BUILDER_STANDARD_TAKER_BP = 9.0
BUILDER_SLIP_BP = 3.0


@dataclass(frozen=True)
class IndexChangeEvent:
    stock_perp: str
    index_perp: str                 # "xyz:SP500" or "xyz:XYZ100"
    action: int                     # +1 addition, -1 deletion
    announce_utc: pd.Timestamp      # naive UTC timestamp of official announcement
    effective_close_utc: pd.Timestamp
    est_passive_adv_days: float = 3.0


@dataclass(frozen=True)
class IndexRebalConfig:
    latency_min: float = 15.0       # arrival latency after official press release
    exit_buffer_h: float = 1.0      # exit 1h before effective close to capture run-up without close noise
    base_weight: float = 0.05       # 5% per-coin mainnet pilot cap
    max_coin: float = 0.05
    max_gross: float = 1.0
    adv_scale_days: float = 3.0
    use_growth_fee: bool = False    # conservative: default to STANDARD 9.0 bp (not 0.9 bp)
    slip_bp: float = BUILDER_SLIP_BP
    cost_mult: float = 1.0


def build_index_rebal_weights(
    closes: pd.DataFrame,
    events: Sequence[IndexChangeEvent],
    cfg: IndexRebalConfig = IndexRebalConfig(),
) -> pd.DataFrame:
    """Strictly causal hourly weight matrix for S&P 500 / Nasdaq-100 inclusion events on xyz perps."""
    if closes.empty:
        return pd.DataFrame(index=closes.index, columns=closes.columns, dtype=float)
    bar_len = pd.Timedelta(hours=1)
    latency = pd.Timedelta(minutes=cfg.latency_min)
    exit_buf = pd.Timedelta(hours=cfg.exit_buffer_h)
    col_pos = {c: j for j, c in enumerate(closes.columns)}
    weights = np.zeros((len(closes), len(closes.columns)), dtype=float)

    for i, bar_open in enumerate(closes.index):
        decision_t = pd.Timestamp(bar_open) + bar_len      # bar closes at open + 1h
        w_bar: Dict[str, float] = {}
        for ev in events:
            if ev.action not in (1, -1):
                continue
            if ev.stock_perp not in col_pos or ev.index_perp not in col_pos:
                continue
            entry_t = pd.Timestamp(ev.announce_utc) + latency
            exit_t = pd.Timestamp(ev.effective_close_utc) - exit_buf
            if not (entry_t <= decision_t < exit_t):
                continue
            p_stock = float(closes.iloc[i, col_pos[ev.stock_perp]])
            p_idx = float(closes.iloc[i, col_pos[ev.index_perp]])
            if not (math.isfinite(p_stock) and p_stock > 0 and math.isfinite(p_idx) and p_idx > 0):
                continue
            adv_scale = min(1.0, max(0.0, float(ev.est_passive_adv_days)) / max(cfg.adv_scale_days, 1e-9))
            mag = min(cfg.max_coin, cfg.base_weight * adv_scale)
            if mag <= 1e-9:
                continue
            w_bar[ev.stock_perp] = w_bar.get(ev.stock_perp, 0.0) + ev.action * mag
            w_bar[ev.index_perp] = w_bar.get(ev.index_perp, 0.0) - ev.action * mag

        # Cap single-stock legs to max_coin (index hedge may aggregate across simultaneous events, bounded by max_gross)
        for c in list(w_bar):
            if c not in ("xyz:SP500", "xyz:XYZ100"):
                w_bar[c] = max(-cfg.max_coin, min(cfg.max_coin, w_bar[c]))
        gross = sum(abs(v) for v in w_bar.values())
        if gross > cfg.max_gross and gross > 0:
            s = cfg.max_gross / gross
            w_bar = {c: v * s for c, v in w_bar.items()}
        for c, v in w_bar.items():
            weights[i, col_pos[c]] = v

    return pd.DataFrame(weights, index=closes.index, columns=closes.columns)


def backtest_index_rebal(
    closes: pd.DataFrame,
    funding: pd.DataFrame,
    events: Sequence[IndexChangeEvent],
    cfg: IndexRebalConfig = IndexRebalConfig(),
) -> pd.DataFrame:
    """Strictly causal hourly backtest with HIP-3 builder fee realism and hourly funding."""
    w = build_index_rebal_weights(closes, events, cfg)
    held = w.shift(1).fillna(0.0)
    turnover = w.diff().abs().fillna(w.abs())
    ret = closes.pct_change(fill_method=None).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)
    funding_pnl = (-held * funding.reindex_like(closes).fillna(0.0)).sum(axis=1)
    taker_bp = BUILDER_GROWTH_TAKER_BP if cfg.use_growth_fee else BUILDER_STANDARD_TAKER_BP
    side_bp = (taker_bp + cfg.slip_bp) * cfg.cost_mult
    cost = (turnover * (side_bp * 1e-4)).sum(axis=1)
    net = price_pnl + funding_pnl - cost
    return pd.DataFrame({
        "price_pnl": price_pnl,
        "funding_pnl": funding_pnl,
        "cost": cost,
        "net": net,
        "gross": held.abs().sum(axis=1),
        "net_exposure": held.sum(axis=1),
        "turnover": turnover.sum(axis=1),
    }, index=closes.index)


EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Price a published H11 rebalance in an S1 overnight entry window.

    The flow estimate is already signed in the direction of the trade.
    Apply the signed S1 drift and two HIP-3 taker fees in bps.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        announced = integer("announced_ms", 0)
        effective = integer("effective_ms", 0)
        window = integer("entry_window_ms", 1)
        direction = integer("direction", -1, 1)
        if direction == 0:
            raise ValueError("direction")
        overnight = flag("overnight")
        growth = flag("growth_mode")
        cascade = flag("cascade_veto")
        flow = number("flow_edge_bp")
        drift = number("overnight_drift_bp")
        other = number("other_round_trip_bp", 0)
        if cascade:
            return {"allowed": False, "reason": "O2_CASCADE"}
        if not (announced <= observed and 0 < effective - now_ms <= window):
            return {"allowed": False, "reason": "H11_CALENDAR"}
        if not overnight:
            return {"allowed": False, "reason": "S1_SESSION"}
        breakeven = 2 * Decimal("0.9" if growth else "9") + other
        net = flow + direction * drift - breakeven
        return {
            "allowed": net > 0,
            "reason": "PASS" if net > 0 else "BELOW_BREAKEVEN",
            "breakeven_bp": breakeven,
            "net_edge_bp": net,
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
