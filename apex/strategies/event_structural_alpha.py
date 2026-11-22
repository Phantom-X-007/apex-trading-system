"""Event & Structural-Flow Alpha Engine (strictly causal, pure Python + numpy/pandas).

Implements three recurring, mechanical crypto structural alpha modules plus a deterministic
lagged portfolio simulator, following docs/pending/STRAT_EVENT_STRUCTURAL_ALPHA.md and
docs/GROUND_TRUTH.md (§0, §1, §4, §5, §6):

1. Cross-Venue Funding-Clock Settlement Micro-Cycle (`score_funding_clock_cycle`):
   Exploits the settlement-clock mismatch between 8-hour funding venues (Binance/Bybit/OKX
   at 00:00, 08:00, 16:00 UTC) and 1-hour continuous funding venues (Hyperliquid), taking
   positions strictly when expected funding capture minus predicted ex-funding price
   snap-back exceeds round-trip fees + spread (or post-settlement snap-back exceeds costs).

2. New-Listing Perpetual Basis & Funding Convergence (`score_new_listing_convergence`):
   Models T+0h..T+72h perp-to-spot basis dislocation and exponentially decaying funding
   spikes on newly listed perps while arbitrageurs bridge inventory, guarded by hard
   liquidity, spread, manipulation, and squeeze stop-loss filters.

3. Token-Unlock Cliff Supply-Overhang & Post-Unlock Rebound
   (`generate_unlock_flow_weights_causal`):
   Strictly causal bar-by-bar weight generator using ONLY public pre-announced vesting
   schedules with `announced_at <= t`, building beta-neutral hedged pre-unlock shorts
   (T-14d..T-1d when unlock_pct_float >= 2.0% and circulating liquidity ratio is material)
   and conditional post-unlock short-covering rebounds (T+1d..T+7d when pre-unlock
   funding turns deeply negative), hedged against `btc_col` with exact beta-neutrality
   and strict per-coin and gross cap enforcement.

4. Deterministic Lagged Portfolio Backtester (`simulate_event_structural_portfolio`):
   Executes `weights(t)` on bar `t+1` with realistic Hyperliquid taker fees (4.5 bp),
   spread/slippage, funding settlement (long pays positive rate), causal delist exits,
   and JSON-safe performance, turnover, beta, and regime analytics.

Pure causal Python: stdlib + numpy/pandas ONLY. ZERO file I/O, ZERO network calls,
ZERO keys or signing, and strictly JSON-safe scalar/dict outputs.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Ground-truth venue & risk constants (docs/GROUND_TRUTH.md §1.1, §1.2, §4)
# ---------------------------------------------------------------------------

HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_SLIP_LARGE_BP: float = 2.0
HL_SLIP_ALT_EXTRA_BP: float = 4.0  # 2.0 + 4.0 = 6.0 bp total slippage on smaller alts
HL_DELIST_PENALTY_BP: float = 100.0
HL_EMERGENCY_FUNDING_1H: float = 0.01  # 1%/h emergency threshold (GROUND_TRUTH.md §1.1)

CYCLE_8H_MINUTES: float = 480.0
PRE_SETTLE_WINDOW_MIN: float = 60.0
POST_SETTLE_WINDOW_MIN: float = 30.0

_EPS: float = 1e-12
_CAP_GUARD: float = 1.0 - 1e-15


# ---------------------------------------------------------------------------
# Configuration dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NewListingConfig:
    """Risk, liquidity, and convergence parameters for new-listing perp basis trades."""

    min_hours_since_listing: float = 0.0
    max_hours_since_listing: float = 72.0
    min_remaining_hours: float = 4.0
    min_book_depth_usd: float = 250_000.0
    full_depth_usd: float = 1_000_000.0
    max_spread_bp: float = 35.0
    max_abs_funding_1h: float = HL_EMERGENCY_FUNDING_1H
    max_abs_basis: float = 0.15
    convergence_frac: float = 0.70
    funding_decay_hours: float = 12.0
    taker_fee_bp: float = HL_PERP_TAKER_BP
    base_slippage_bp: float = HL_SLIP_LARGE_BP
    impact_k_bp: float = 5.0
    ref_order_usd: float = 25_000.0
    hard_stop_loss_bp: float = 300.0
    basis_risk_mult: float = 0.50
    funding_risk_mult: float = 1.50
    min_squeeze_risk_bp: float = 50.0
    min_net_edge_bp: float = 10.0
    min_edge_to_risk: float = 0.25
    risk_scale: float = 1.50
    max_weight: float = 0.05


@dataclass(frozen=True)
class UnlockFlowConfig:
    """Causal window, materiality, funding-rebound, and hedging parameters for token unlocks."""

    pre_start_days: float = 14.0
    pre_end_days: float = 1.0
    post_start_days: float = 1.0
    post_end_days: float = 7.0
    min_unlock_pct_float: float = 2.0
    ref_unlock_pct_float: float = 5.0
    min_liquidity_ratio: float = 0.50
    ref_liquidity_ratio: float = 2.0
    rebound_funding_lookback_days: float = 7.0
    rebound_funding_threshold_daily: float = -0.0005  # -5 bp/day (-18.25%/yr)
    rebound_funding_full_daily: float = -0.0020       # -20 bp/day full conviction
    beta_window_days: int = 30
    beta_min_periods: int = 10
    beta_clip: float = 3.0
    btc_hedge_cap: Optional[float] = None  # None => enforce max_coin on BTC leg as well
    bars_per_day: Optional[float] = None


@dataclass(frozen=True)
class EventPortfolioConfig:
    """Execution cost, lag, risk-cap, and regime settings for the lagged portfolio simulator."""

    btc_col: str = "BTC"
    max_coin: float = 0.05
    max_gross: float = 2.0
    taker_fee_bp: float = HL_PERP_TAKER_BP
    spread_slippage_bp: float = HL_SLIP_LARGE_BP
    alt_extra_slippage_bp: float = HL_SLIP_ALT_EXTRA_BP
    delist_penalty_bp: float = HL_DELIST_PENALTY_BP
    cost_mult: float = 1.0
    signal_lag: int = 0
    vol_regime_window: int = 20
    unlock_config: Optional[UnlockFlowConfig] = None


# ---------------------------------------------------------------------------
# Internal validation & JSON-safety helpers
# ---------------------------------------------------------------------------


def _require_finite(value: Any, name: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _coerce_config(
    raw: Optional[Union[Any, Mapping[str, Any]]],
    cls: type,
) -> Any:
    if raw is None:
        return cls()
    if isinstance(raw, cls):
        return raw
    if isinstance(raw, Mapping):
        valid_names = {f.name for f in fields(cls)}
        unknown = set(raw.keys()) - valid_names
        if unknown:
            raise ValueError(f"Unknown {cls.__name__} parameter(s): {sorted(unknown)}")
        kwargs = dict(raw)
        if cls is EventPortfolioConfig and isinstance(kwargs.get("unlock_config"), Mapping):
            kwargs["unlock_config"] = _coerce_config(kwargs["unlock_config"], UnlockFlowConfig)
        return cls(**kwargs)
    raise TypeError(f"Expected {cls.__name__}, mapping, or None; got {type(raw).__name__}")


def _to_naive_utc(ts: Any) -> Optional[pd.Timestamp]:
    if ts is None:
        return None
    try:
        t = pd.Timestamp(ts)
    except (TypeError, ValueError):
        return None
    if pd.isna(t):
        return None
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t


def _normalize_index_utc(idx: pd.Index) -> pd.DatetimeIndex:
    dt_idx = pd.DatetimeIndex(pd.to_datetime(idx))
    if dt_idx.tz is not None:
        dt_idx = dt_idx.tz_convert("UTC").tz_localize(None)
    if not dt_idx.is_monotonic_increasing:
        raise ValueError("DataFrame index must be monotonically increasing UTC timestamps")
    return dt_idx


def _infer_bars_per_day(idx: pd.DatetimeIndex, explicit: Optional[float]) -> float:
    if explicit is not None:
        val = _require_finite(explicit, "bars_per_day")
        if val <= 0.0:
            raise ValueError(f"bars_per_day must be > 0, got {val}")
        return val
    if len(idx) < 2:
        return 1.0
    delta_s = (idx[1] - idx[0]).total_seconds()
    if delta_s <= 0.0:
        return 1.0
    return 86_400.0 / delta_s


def _json_float(val: Optional[float], ndigits: int = 8) -> Optional[float]:
    if val is None:
        return None
    f = float(val)
    if not math.isfinite(f):
        return None
    return round(f, ndigits)


# ---------------------------------------------------------------------------
# Pillar 1: Cross-Venue Funding-Clock Settlement Micro-Cycle
# ---------------------------------------------------------------------------


def score_funding_clock_cycle(
    funding_8h: float,
    funding_1h: float,
    minutes_to_8h_settle: float,
    expected_snapback_frac: float = 0.65,
    roundtrip_cost_bp: float = 12.0,
) -> Dict[str, Any]:
    """Score the cross-venue 8h-vs-1h funding-clock settlement micro-cycle trade.

    Sign convention (docs/GROUND_TRUTH.md §1.1):
      - Positive funding means longs pay and shorts receive.
      - `direction` is the 8h-venue leg direction (`-1` = SHORT 8h / LONG 1h;
        `+1` = LONG 8h / SHORT 1h; `0` = flat / do not trade).

    Windows on the 480-minute 8h funding cycle (00:00, 08:00, 16:00 UTC):
      - Pre-settlement (`0 < minutes_to_8h_settle <= 60`): capture discrete 8h funding
        minus 1h hedge prints and predicted post-settlement snap-back, net of costs.
      - Post-settlement (`-30 <= minutes_to_8h_settle <= 0` or `450 <= minutes_to_8h_settle <= 480`):
        capture decaying post-settlement snap-back reversal net of costs.
      - Inactive (`60 < minutes_to_8h_settle < 450`): strictly flat.

    Returns a strictly JSON-safe dictionary containing `direction`, `net_edge_bp`,
    `take_trade`, phase diagnostics, and clock-consistent annualised rates.
    """
    f8 = _require_finite(funding_8h, "funding_8h")
    f1 = _require_finite(funding_1h, "funding_1h")
    mins = _require_finite(minutes_to_8h_settle, "minutes_to_8h_settle")
    snap_frac = _require_finite(expected_snapback_frac, "expected_snapback_frac")
    cost_bp = _require_finite(roundtrip_cost_bp, "roundtrip_cost_bp")

    if snap_frac < 0.0:
        raise ValueError(f"expected_snapback_frac must be >= 0, got {snap_frac}")
    if cost_bp < 0.0:
        raise ValueError(f"roundtrip_cost_bp must be >= 0, got {cost_bp}")
    if mins < -CYCLE_8H_MINUTES or mins > CYCLE_8H_MINUTES:
        raise ValueError(
            f"minutes_to_8h_settle must be within [{-CYCLE_8H_MINUTES}, {CYCLE_8H_MINUTES}], got {mins}"
        )

    f8_bp = f8 * 1e4
    f1_bp = f1 * 1e4
    ann_8h = f8 * 3.0 * 365.0
    ann_1h = f1 * 24.0 * 365.0
    ann_spread = ann_8h - ann_1h

    # Classify phase on the periodic 480-minute settlement clock.
    elapsed_post_min: Optional[float] = None
    if 0.0 < mins <= PRE_SETTLE_WINDOW_MIN:
        phase = "pre_settle"
    elif -POST_SETTLE_WINDOW_MIN <= mins <= 0.0:
        phase = "post_settle"
        elapsed_post_min = -mins
    elif (CYCLE_8H_MINUTES - POST_SETTLE_WINDOW_MIN) <= mins <= CYCLE_8H_MINUTES:
        phase = "post_settle"
        elapsed_post_min = CYCLE_8H_MINUTES - mins
    else:
        phase = "inactive"

    if abs(f8) <= _EPS:
        return {
            "phase": phase,
            "direction": 0,
            "candidate_direction": 0,
            "funding_8h_bp": _json_float(f8_bp, 6),
            "funding_1h_bp": _json_float(f1_bp, 6),
            "ann_funding_8h": _json_float(ann_8h, 6),
            "ann_funding_1h": _json_float(ann_1h, 6),
            "ann_funding_spread": _json_float(ann_spread, 6),
            "n_1h_prints": 0,
            "expected_funding_capture_bp": 0.0,
            "predicted_snapback_bp": 0.0,
            "roundtrip_cost_bp": _json_float(cost_bp, 6),
            "net_edge_bp": _json_float(-cost_bp, 6),
            "take_trade": False,
            "reject_reason": "zero_funding_signal",
        }

    s_cap = -1 if f8 > 0.0 else 1
    if phase == "pre_settle":
        n_1h = max(1, int(math.ceil(mins / 60.0)))
        expected_capture_bp = float(s_cap * (n_1h * f1_bp - f8_bp))
        predicted_snapback_bp = float(snap_frac * max(0.0, (-s_cap) * (f8_bp - f1_bp)))
        net_edge_bp = expected_capture_bp - predicted_snapback_bp - cost_bp
        candidate_dir = s_cap
        if expected_capture_bp <= 0.0:
            take_trade = False
            direction = 0
            reject_reason: Optional[str] = "adverse_1h_carry"
        elif net_edge_bp > 0.0:
            take_trade = True
            direction = s_cap
            reject_reason = None
        else:
            take_trade = False
            direction = 0
            reject_reason = "insufficient_net_edge"
    elif phase == "post_settle":
        assert elapsed_post_min is not None
        s_rev = -s_cap
        n_1h = 0
        decay = max(0.0, 1.0 - elapsed_post_min / POST_SETTLE_WINDOW_MIN)
        expected_capture_bp = 0.0
        predicted_snapback_bp = float(decay * snap_frac * max(0.0, s_rev * (f8_bp - f1_bp)))
        net_edge_bp = predicted_snapback_bp - cost_bp
        candidate_dir = s_rev
        if predicted_snapback_bp <= 0.0:
            take_trade = False
            direction = 0
            reject_reason = "no_snapback_dislocation"
        elif net_edge_bp > 0.0:
            take_trade = True
            direction = s_rev
            reject_reason = None
        else:
            take_trade = False
            direction = 0
            reject_reason = "insufficient_net_edge"
    else:
        n_1h = max(1, int(math.ceil(mins / 60.0))) if mins > 0.0 else 1
        expected_capture_bp = float(s_cap * (n_1h * f1_bp - f8_bp))
        predicted_snapback_bp = float(snap_frac * max(0.0, (-s_cap) * (f8_bp - f1_bp)))
        net_edge_bp = expected_capture_bp - predicted_snapback_bp - cost_bp
        candidate_dir = s_cap
        take_trade = False
        direction = 0
        reject_reason = "outside_settlement_window"

    return {
        "phase": phase,
        "direction": int(direction),
        "candidate_direction": int(candidate_dir),
        "funding_8h_bp": _json_float(f8_bp, 6),
        "funding_1h_bp": _json_float(f1_bp, 6),
        "ann_funding_8h": _json_float(ann_8h, 6),
        "ann_funding_1h": _json_float(ann_1h, 6),
        "ann_funding_spread": _json_float(ann_spread, 6),
        "n_1h_prints": int(n_1h),
        "expected_funding_capture_bp": _json_float(expected_capture_bp, 6),
        "predicted_snapback_bp": _json_float(predicted_snapback_bp, 6),
        "roundtrip_cost_bp": _json_float(cost_bp, 6),
        "net_edge_bp": _json_float(net_edge_bp, 6),
        "take_trade": bool(take_trade),
        "reject_reason": reject_reason,
    }


# ---------------------------------------------------------------------------
# Pillar 2: New-Listing Perpetual Basis & Funding Convergence (T+0h..T+72h)
# ---------------------------------------------------------------------------


def score_new_listing_convergence(
    perp_px: float,
    spot_px: float,
    funding_1h: float,
    hours_since_listing: float,
    book_depth_usd: float,
    spread_bp: float,
    config: Optional[Union[NewListingConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Score a newly listed perpetual basis & funding convergence trade (T+0h..T+72h).

    Filters illiquid, wide-spread, or squeeze/manipulation-prone micro-cap listings,
    computes annualized convergence + decaying-funding edge versus squeeze risk, and
    emits a strictly bounded weight in `[-cfg.max_weight, +cfg.max_weight]` with an
    explicit hard squeeze stop-loss.

    Returns a strictly JSON-safe dictionary.
    """
    cfg: NewListingConfig = _coerce_config(config, NewListingConfig)

    p_px = _require_finite(perp_px, "perp_px")
    s_px = _require_finite(spot_px, "spot_px")
    f1 = _require_finite(funding_1h, "funding_1h")
    hrs = _require_finite(hours_since_listing, "hours_since_listing")
    depth = _require_finite(book_depth_usd, "book_depth_usd")
    spr = _require_finite(spread_bp, "spread_bp")

    if p_px <= 0.0:
        raise ValueError(f"perp_px must be > 0, got {p_px}")
    if s_px <= 0.0:
        raise ValueError(f"spot_px must be > 0, got {s_px}")
    if depth < 0.0:
        raise ValueError(f"book_depth_usd must be >= 0, got {depth}")
    if spr < 0.0:
        raise ValueError(f"spread_bp must be >= 0, got {spr}")
    if cfg.max_weight <= 0.0 or cfg.max_hours_since_listing <= 0.0:
        raise ValueError("NewListingConfig max_weight and max_hours_since_listing must be > 0")
    if cfg.funding_decay_hours <= 0.0 or cfg.risk_scale <= 0.0 or cfg.full_depth_usd <= 0.0:
        raise ValueError("NewListingConfig decay, risk_scale, and full_depth_usd must be > 0")

    basis = (p_px - s_px) / s_px
    basis_bp = basis * 1e4
    f1_bp = f1 * 1e4

    remaining_h = max(cfg.min_remaining_hours, cfg.max_hours_since_listing - max(0.0, hrs))
    eff_funding_h = cfg.funding_decay_hours * (1.0 - math.exp(-remaining_h / cfg.funding_decay_hours))

    combined_bp = cfg.convergence_frac * basis_bp + eff_funding_h * f1_bp
    if combined_bp > _EPS:
        candidate_dir = -1  # perp rich / positive funding -> SHORT perp
    elif combined_bp < -_EPS:
        candidate_dir = 1   # perp cheap / negative funding -> LONG perp
    else:
        candidate_dir = 0

    gross_edge_bp = abs(combined_bp)
    impact_bp: Optional[float] = (
        cfg.impact_k_bp * (cfg.ref_order_usd / depth) if depth > 0.0 else None
    )
    roundtrip_cost_bp = (
        2.0 * cfg.taker_fee_bp
        + spr
        + 2.0 * (cfg.base_slippage_bp + (impact_bp if impact_bp is not None else 0.0))
    )
    net_edge_bp = gross_edge_bp - roundtrip_cost_bp
    ann_edge = (net_edge_bp * 1e-4) * (8760.0 / remaining_h)

    raw_squeeze_risk_bp = (
        cfg.basis_risk_mult * abs(basis_bp)
        + cfg.funding_risk_mult * abs(f1_bp) * math.sqrt(remaining_h)
        + spr
    )
    squeeze_risk_bp = min(cfg.hard_stop_loss_bp, max(cfg.min_squeeze_risk_bp, raw_squeeze_risk_bp))
    edge_to_risk = net_edge_bp / squeeze_risk_bp

    # Hard microstructure & risk filters (evaluated deterministically).
    reject_reason: Optional[str] = None
    if hrs < cfg.min_hours_since_listing or hrs > cfg.max_hours_since_listing:
        reject_reason = "outside_listing_window"
    elif depth < cfg.min_book_depth_usd:
        reject_reason = "insufficient_book_depth"
    elif spr > cfg.max_spread_bp:
        reject_reason = "excessive_spread"
    elif abs(f1) > cfg.max_abs_funding_1h or abs(basis) > cfg.max_abs_basis:
        reject_reason = "squeeze_or_manipulation_risk"
    elif candidate_dir == 0 or net_edge_bp <= cfg.min_net_edge_bp:
        reject_reason = "insufficient_net_edge"
    elif edge_to_risk < cfg.min_edge_to_risk:
        reject_reason = "insufficient_edge_to_risk"

    if reject_reason is not None:
        take_trade = False
        direction = 0
        weight = 0.0
        stop_loss_perp_px: Optional[float] = None
    else:
        take_trade = True
        direction = candidate_dir
        depth_scale = min(1.0, depth / cfg.full_depth_usd)
        mag = cfg.max_weight * math.tanh(edge_to_risk / cfg.risk_scale) * depth_scale
        weight = float(direction * min(cfg.max_weight, max(0.0, mag)))
        stop_loss_perp_px = float(p_px * (1.0 - direction * cfg.hard_stop_loss_bp * 1e-4))

    return {
        "take_trade": bool(take_trade),
        "direction": int(direction),
        "candidate_direction": int(candidate_dir),
        "weight": _json_float(weight, 8),
        "basis_bp": _json_float(basis_bp, 6),
        "funding_1h_bp": _json_float(f1_bp, 6),
        "hours_since_listing": _json_float(hrs, 4),
        "remaining_hours": _json_float(remaining_h, 4),
        "effective_funding_hours": _json_float(eff_funding_h, 6),
        "gross_edge_bp": _json_float(gross_edge_bp, 6),
        "impact_bp": _json_float(impact_bp, 6),
        "roundtrip_cost_bp": _json_float(roundtrip_cost_bp, 6),
        "net_edge_bp": _json_float(net_edge_bp, 6),
        "ann_convergence_edge": _json_float(ann_edge, 6),
        "squeeze_risk_bp": _json_float(squeeze_risk_bp, 6),
        "edge_to_risk": _json_float(edge_to_risk, 6),
        "hard_stop_loss_bp": _json_float(cfg.hard_stop_loss_bp, 4),
        "stop_loss_perp_px": _json_float(stop_loss_perp_px, 8),
        "book_depth_usd": _json_float(depth, 2),
        "spread_bp": _json_float(spr, 4),
        "reject_reason": reject_reason,
    }


# ---------------------------------------------------------------------------
# Pillar 3: Token-Unlock Cliff Supply-Overhang & Post-Unlock Rebound
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ParsedUnlockEvent:
    coin: str
    unlock_time: pd.Timestamp
    announced_at: pd.Timestamp
    unlock_pct_float: float
    liquidity_ratio: float


def _parse_unlock_events(
    unlock_events: Union[Sequence[Mapping[str, Any]], pd.DataFrame],
) -> List[_ParsedUnlockEvent]:
    """Normalize unlock event records; drop any record lacking a valid `announced_at`."""
    if unlock_events is None:
        return []
    if isinstance(unlock_events, pd.DataFrame):
        if unlock_events.empty:
            return []
        rows: Sequence[Mapping[str, Any]] = unlock_events.to_dict(orient="records")
    else:
        rows = unlock_events

    parsed: List[_ParsedUnlockEvent] = []
    for rec in rows:
        if not isinstance(rec, Mapping):
            continue
        coin_raw = rec.get("coin", rec.get("symbol"))
        if coin_raw is None or str(coin_raw).strip() == "":
            continue
        coin = str(coin_raw).strip()

        # Fail-closed causality: events without a valid public announcement time are ignored.
        announced = _to_naive_utc(rec.get("announced_at"))
        unlock_ts = _to_naive_utc(
            rec.get("unlock_time", rec.get("unlock_at", rec.get("unlock_date")))
        )
        if announced is None or unlock_ts is None:
            continue

        pct_raw = rec.get("unlock_pct_float")
        if pct_raw is None:
            continue
        try:
            pct = float(pct_raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(pct) or pct <= 0.0:
            continue

        # Resolve circulating liquidity ratio (unlock_usd / adv_usd) if supplied.
        liq_raw = rec.get("circulating_liquidity_ratio", rec.get("liquidity_ratio"))
        if liq_raw is not None:
            try:
                liq = float(liq_raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(liq) or liq < 0.0:
                continue
        elif rec.get("unlock_usd") is not None and rec.get("adv_usd") is not None:
            try:
                u_usd = float(rec["unlock_usd"])
                a_usd = float(rec["adv_usd"])
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(u_usd) and math.isfinite(a_usd)) or u_usd < 0.0 or a_usd <= 0.0:
                continue
            liq = u_usd / a_usd
        else:
            # Neutral default when caller omits liquidity metadata; explicit ratios are filtered.
            liq = 1.0

        parsed.append(
            _ParsedUnlockEvent(
                coin=coin,
                unlock_time=unlock_ts,
                announced_at=announced,
                unlock_pct_float=pct,
                liquidity_ratio=liq,
            )
        )
    return parsed


def _causal_rolling_btc_beta(
    prices_df: pd.DataFrame,
    btc_col: str,
    window_bars: int,
    min_periods: int,
    beta_clip: float,
) -> pd.DataFrame:
    """Strictly causal rolling beta of each column against `btc_col` using only bars <= t."""
    if prices_df.empty:
        return pd.DataFrame(index=prices_df.index, columns=prices_df.columns, dtype=float)
    if btc_col not in prices_df.columns:
        return pd.DataFrame(1.0, index=prices_df.index, columns=prices_df.columns, dtype=float)

    log_ret = np.log(prices_df.where(prices_df > 0.0)).diff()
    btc = log_ret[btc_col]
    w = max(2, int(window_bars))
    mp = max(2, min(int(min_periods), w))
    var_btc = btc.rolling(w, min_periods=mp).var().replace(0.0, np.nan)

    beta_cols: Dict[Any, pd.Series] = {}
    for col in prices_df.columns:
        if col == btc_col:
            beta_cols[col] = pd.Series(1.0, index=prices_df.index, dtype=float)
        else:
            cov = log_ret[col].rolling(w, min_periods=mp).cov(btc)
            beta_cols[col] = (cov / var_btc).clip(-beta_clip, beta_clip).fillna(1.0).astype(float)
    return pd.DataFrame(beta_cols, index=prices_df.index, columns=prices_df.columns)


def generate_unlock_flow_weights_causal(
    prices_df: pd.DataFrame,
    unlock_events: Union[Sequence[Mapping[str, Any]], pd.DataFrame],
    funding_df: Optional[pd.DataFrame] = None,
    btc_col: str = "BTC",
    max_coin: float = 0.05,
    max_gross: float = 2.0,
    config: Optional[Union[UnlockFlowConfig, Mapping[str, Any]]] = None,
) -> pd.DataFrame:
    """Generate strictly causal, beta-neutral token-unlock flow weights bar-by-bar.

    Causality contract (docs/GROUND_TRUTH.md §0.2, §6.1, §6.5):
      - At bar `t`, ONLY unlock events with `announced_at <= t` are visible.
      - Rolling BTC betas use ONLY price returns at bars `<= t`.
      - Post-unlock rebound conditioning uses ONLY funding rows at bars `<= t` inside
        `[unlock_time - lookback, unlock_time]`.
      - Scrambling prices/funding strictly after `t0` leaves weights `<= t0` bit-for-bit
        identical.

    Portfolio constraints enforced simultaneously on every bar `t`:
      - Exact BTC beta-neutrality: `sum_j w_{j,t} * beta_{j,t} == 0` (within float epsilon).
      - Per-coin cap: `|w_{j,t}| <= max_coin` (including BTC hedge leg unless overridden
        via `config.btc_hedge_cap`).
      - Gross exposure cap: `sum_j |w_{j,t}| <= max_gross`.
    """
    cfg: UnlockFlowConfig = _coerce_config(config, UnlockFlowConfig)

    mc = _require_finite(max_coin, "max_coin")
    mg = _require_finite(max_gross, "max_gross")
    if mc <= 0.0:
        raise ValueError(f"max_coin must be > 0, got {mc}")
    if mg <= 0.0:
        raise ValueError(f"max_gross must be > 0, got {mg}")
    if cfg.ref_unlock_pct_float <= 0.0 or cfg.ref_liquidity_ratio <= 0.0:
        raise ValueError("ref_unlock_pct_float and ref_liquidity_ratio must be > 0")
    if cfg.rebound_funding_full_daily >= 0.0:
        raise ValueError("rebound_funding_full_daily must be < 0")

    if not isinstance(prices_df, pd.DataFrame):
        raise TypeError(f"prices_df must be a pandas DataFrame, got {type(prices_df).__name__}")

    cols = list(prices_df.columns)
    if prices_df.empty or len(cols) == 0:
        return pd.DataFrame(0.0, index=prices_df.index, columns=cols, dtype=float)

    orig_index = prices_df.index
    norm_index = _normalize_index_utc(orig_index)
    px = prices_df.copy()
    px.index = norm_index

    bars_per_day = _infer_bars_per_day(norm_index, cfg.bars_per_day)
    beta_window_bars = max(2, int(round(cfg.beta_window_days * bars_per_day)))
    betas = _causal_rolling_btc_beta(
        px,
        btc_col=btc_col,
        window_bars=beta_window_bars,
        min_periods=cfg.beta_min_periods,
        beta_clip=cfg.beta_clip,
    )

    f_clean: Optional[pd.DataFrame] = None
    if funding_df is not None and not funding_df.empty:
        f_idx = _normalize_index_utc(funding_df.index)
        f_tmp = funding_df.copy()
        f_tmp.index = f_idx
        f_clean = f_tmp

    # Keep only valid events targeting tradeable non-BTC columns present in prices_df.
    col_set = set(cols)
    events = [
        ev
        for ev in _parse_unlock_events(unlock_events)
        if ev.coin in col_set
        and ev.coin != btc_col
        and ev.unlock_pct_float >= cfg.min_unlock_pct_float
        and ev.liquidity_ratio >= cfg.min_liquidity_ratio
    ]

    hedge_cap = mc if cfg.btc_hedge_cap is None else min(float(cfg.btc_hedge_cap), mg)
    if hedge_cap <= 0.0:
        raise ValueError(f"btc_hedge_cap must be > 0, got {hedge_cap}")

    rebound_lb = pd.Timedelta(days=cfg.rebound_funding_lookback_days)
    n_bars = len(norm_index)
    n_cols = len(cols)
    col_to_pos = {c: i for i, c in enumerate(cols)}
    btc_pos = col_to_pos.get(btc_col)

    px_vals = px.to_numpy(dtype=float, copy=False)
    beta_vals = betas.to_numpy(dtype=float, copy=False)
    out = np.zeros((n_bars, n_cols), dtype=float)

    if not events or btc_pos is None:
        return pd.DataFrame(out, index=orig_index, columns=cols, dtype=float)

    # Pre-index events by coin for fast deterministic iteration.
    events_by_coin: Dict[str, List[_ParsedUnlockEvent]] = {}
    for ev in events:
        events_by_coin.setdefault(ev.coin, []).append(ev)

    for i, t in enumerate(norm_index):
        btc_px = px_vals[i, btc_pos]
        if not (math.isfinite(btc_px) and btc_px > 0.0):
            # Fail-closed: cannot beta-hedge without a valid live BTC price at bar t.
            continue

        alt_weights: Dict[int, float] = {}
        for coin, coin_events in events_by_coin.items():
            pos = col_to_pos[coin]
            c_px = px_vals[i, pos]
            if not (math.isfinite(c_px) and c_px > 0.0):
                continue

            raw_sig = 0.0
            for ev in coin_events:
                # STRICT POINT-IN-TIME CAUSALITY GATE: ignore unannounced events.
                if ev.announced_at > t:
                    continue

                delta_days = (t - ev.unlock_time).total_seconds() / 86_400.0
                size_conv = min(1.0, ev.unlock_pct_float / cfg.ref_unlock_pct_float) * min(
                    1.0, math.sqrt(ev.liquidity_ratio / cfg.ref_liquidity_ratio)
                )

                if -cfg.pre_start_days <= delta_days <= -cfg.pre_end_days:
                    # Pre-unlock supply overhang -> SHORT.
                    raw_sig -= mc * size_conv
                elif cfg.post_start_days <= delta_days <= cfg.post_end_days:
                    # Conditional post-unlock short-covering rebound -> LONG iff deeply negative pre-unlock funding.
                    if f_clean is not None and coin in f_clean.columns:
                        win_start = ev.unlock_time - rebound_lb
                        win_end = min(t, ev.unlock_time)
                        if win_start <= win_end:
                            f_slice = f_clean.loc[win_start:win_end, coin].replace(
                                [np.inf, -np.inf], np.nan
                            ).dropna()
                            if not f_slice.empty:
                                pre_daily_funding = float(f_slice.mean()) * bars_per_day
                                if (
                                    math.isfinite(pre_daily_funding)
                                    and pre_daily_funding <= cfg.rebound_funding_threshold_daily
                                ):
                                    fund_conv = min(
                                        1.0,
                                        abs(pre_daily_funding) / abs(cfg.rebound_funding_full_daily),
                                    )
                                    raw_sig += mc * size_conv * fund_conv

            clipped = max(-mc, min(mc, raw_sig))
            if abs(clipped) > _EPS:
                alt_weights[pos] = clipped

        if not alt_weights:
            continue

        # Exact BTC hedge neutralizing residual alt beta.
        port_beta_alts = sum(w * float(beta_vals[i, pos]) for pos, w in alt_weights.items())
        w_btc = -port_beta_alts

        # Uniform rescaling preserves exact beta-neutrality while enforcing BOTH caps.
        scale = 1.0
        if abs(w_btc) > hedge_cap:
            scale = min(scale, (hedge_cap / abs(w_btc)) * _CAP_GUARD)

        gross_raw = sum(abs(w) for w in alt_weights.values()) + abs(w_btc)
        if gross_raw * scale > mg:
            scale = min(scale, (mg / gross_raw) * _CAP_GUARD)

        for pos, w in alt_weights.items():
            out[i, pos] = w * scale
        out[i, btc_pos] = w_btc * scale

    return pd.DataFrame(out, index=orig_index, columns=cols, dtype=float)


# ---------------------------------------------------------------------------
# Pillar 4: Deterministic Lagged Portfolio Backtester & Regime Analytics
# ---------------------------------------------------------------------------


def _summarize_regime(
    net: pd.Series,
    gross: pd.Series,
    mask: pd.Series,
    bars_per_year: float,
) -> Dict[str, Any]:
    sub_net = net.loc[mask]
    sub_gross = gross.loc[mask]
    n = int(len(sub_net))
    if n == 0:
        return {
            "bars": 0,
            "mean_bar_return": 0.0,
            "total_net_pnl": 0.0,
            "sharpe": 0.0,
            "avg_gross": 0.0,
            "hit_rate": 0.0,
        }
    mean_r = float(sub_net.mean())
    sd = float(sub_net.std(ddof=1)) if n > 1 else 0.0
    sharpe = (mean_r / sd) * math.sqrt(bars_per_year) if sd > _EPS else 0.0
    active_sub = sub_net.loc[sub_gross > _EPS]
    hit_rate = float((active_sub > 0.0).mean()) if len(active_sub) > 0 else 0.0
    return {
        "bars": n,
        "mean_bar_return": _json_float(mean_r, 8),
        "total_net_pnl": _json_float(float(sub_net.sum()), 8),
        "sharpe": _json_float(sharpe, 4),
        "avg_gross": _json_float(float(sub_gross.mean()), 6),
        "hit_rate": _json_float(hit_rate, 6),
    }


def simulate_event_structural_portfolio(
    prices_df: pd.DataFrame,
    unlock_events: Union[Sequence[Mapping[str, Any]], pd.DataFrame],
    funding_df: Optional[pd.DataFrame] = None,
    config: Optional[Union[EventPortfolioConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Deterministic lagged backtester (`weights(t)` executed at `t+1`) with Hyperliquid costs.

    Accounting & realism (docs/GROUND_TRUTH.md §1.1, §2, §5):
      - Target weights `w(t)` are computed strictly causally at bar `t`'s close and executed
        to become `held(t+1) = w(t)` (plus optional `signal_lag` bars for degradation checks).
      - Turnover `|held(t) - held(t-1)|` is charged Hyperliquid base taker fee (`4.5 bp`)
        plus tiered spread/slippage (`2.0 bp` on BTC, `6.0 bp` on smaller alts), scaled by
        `cost_mult`.
      - Funding PnL follows APEX sign convention (`-held * funding_rate`, positive rate =>
        longs pay, shorts receive).
      - Causal delisting exits charge `delist_penalty_bp` (`100 bp`) on held positions whose
        price disappears at bar `t`.

    Returns a strictly JSON-safe dictionary containing performance, turnover, exposure,
    beta-neutrality, causal regime metrics, final weights, and per-bar ledger records.
    """
    cfg: EventPortfolioConfig = _coerce_config(config, EventPortfolioConfig)

    if cfg.taker_fee_bp < 0.0 or cfg.spread_slippage_bp < 0.0 or cfg.alt_extra_slippage_bp < 0.0:
        raise ValueError("Fee and slippage basis points must be >= 0")
    if cfg.delist_penalty_bp < 0.0 or cfg.cost_mult < 0.0:
        raise ValueError("delist_penalty_bp and cost_mult must be >= 0")
    if int(cfg.signal_lag) < 0:
        raise ValueError(f"signal_lag must be >= 0, got {cfg.signal_lag}")
    if not isinstance(prices_df, pd.DataFrame):
        raise TypeError(f"prices_df must be a pandas DataFrame, got {type(prices_df).__name__}")

    unlock_cfg = cfg.unlock_config if cfg.unlock_config is not None else UnlockFlowConfig()

    if prices_df.empty:
        return {
            "config": _serialize_portfolio_config(cfg),
            "metrics": {
                "bars": 0,
                "active_bars": 0,
                "bars_per_year": 365.0,
                "total_return": 0.0,
                "gross_return": 0.0,
                "ann_return": 0.0,
                "cagr": 0.0,
                "ann_vol": 0.0,
                "sharpe": 0.0,
                "sortino": 0.0,
                "max_drawdown": 0.0,
                "calmar": 0.0,
                "profit_factor": 0.0,
                "hit_rate": 0.0,
                "total_price_pnl": 0.0,
                "total_funding_pnl": 0.0,
                "total_cost": 0.0,
                "total_net_pnl": 0.0,
            },
            "turnover": {
                "total_turnover": 0.0,
                "avg_bar_turnover": 0.0,
                "ann_turnover": 0.0,
                "avg_gross_exposure": 0.0,
                "max_gross_exposure": 0.0,
                "avg_abs_net_exposure": 0.0,
                "max_abs_coin_weight": 0.0,
                "max_abs_ex_ante_beta": 0.0,
                "realized_btc_beta": 0.0,
            },
            "regimes": {},
            "final_weights": {},
            "bar_records": [],
        }

    norm_index = _normalize_index_utc(prices_df.index)
    px = prices_df.copy()
    px.index = norm_index
    bars_per_day = _infer_bars_per_day(norm_index, unlock_cfg.bars_per_day)
    bars_per_year = bars_per_day * 365.0

    f_aligned: Optional[pd.DataFrame] = None
    if funding_df is not None and not funding_df.empty:
        f_tmp = funding_df.copy()
        f_tmp.index = _normalize_index_utc(funding_df.index)
        f_aligned = f_tmp

    target_w = generate_unlock_flow_weights_causal(
        px,
        unlock_events=unlock_events,
        funding_df=f_aligned,
        btc_col=cfg.btc_col,
        max_coin=cfg.max_coin,
        max_gross=cfg.max_gross,
        config=unlock_cfg,
    )

    exec_target = target_w.shift(int(cfg.signal_lag)).fillna(0.0) if cfg.signal_lag > 0 else target_w
    # Strictly lagged execution: weights(t) become held positions on bar t+1.
    held = exec_target.shift(1).fillna(0.0)
    turnover_df = held.diff().abs().fillna(held.abs())

    # Price returns on alive transitions; missing/non-positive prices trigger causal delist exit.
    alive_now = px.notna() & (px > 0.0)
    alive_prev = alive_now.shift(1, fill_value=False)
    raw_ret = px.where(alive_now).pct_change(fill_method=None)
    ret = raw_ret.where(alive_now & alive_prev, 0.0).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)

    if f_aligned is not None:
        f_mat = f_aligned.reindex(index=norm_index, columns=px.columns).fillna(0.0)
    else:
        f_mat = pd.DataFrame(0.0, index=norm_index, columns=px.columns, dtype=float)
    # Sign convention: positive funding -> longs pay, shorts receive.
    funding_pnl = (-held * f_mat).sum(axis=1)

    # Per-side execution cost: Hyperliquid taker fee + spread/slippage (BTC vs alt tier).
    side_bp_vec = np.array(
        [
            (cfg.taker_fee_bp + cfg.spread_slippage_bp)
            if col == cfg.btc_col
            else (cfg.taker_fee_bp + cfg.spread_slippage_bp + cfg.alt_extra_slippage_bp)
            for col in px.columns
        ],
        dtype=float,
    ) * float(cfg.cost_mult)
    trade_cost = (turnover_df.to_numpy(dtype=float) * (side_bp_vec * 1e-4)).sum(axis=1)
    trade_cost_s = pd.Series(trade_cost, index=norm_index, dtype=float)

    delisted_now = (held.abs() > _EPS) & (~alive_now)
    delist_cost_s = (
        held.abs().where(delisted_now, 0.0) * (cfg.delist_penalty_bp * cfg.cost_mult * 1e-4)
    ).sum(axis=1)

    total_cost_s = trade_cost_s + delist_cost_s
    gross_bar_ret = price_pnl + funding_pnl
    net_bar_ret = gross_bar_ret - total_cost_s

    equity = (1.0 + net_bar_ret).cumprod()
    gross_equity = (1.0 + gross_bar_ret).cumprod()
    running_peak = equity.cummax()
    drawdown = 1.0 - equity / running_peak.replace(0.0, np.nan)
    max_dd = float(drawdown.fillna(0.0).max())

    gross_exp = held.abs().sum(axis=1)
    net_exp = held.sum(axis=1)
    bar_turnover = turnover_df.sum(axis=1)
    alt_cols = [c for c in px.columns if c != cfg.btc_col]
    alt_net_exp = held[alt_cols].sum(axis=1) if alt_cols else pd.Series(0.0, index=norm_index)

    # Causal ex-ante portfolio beta of held(t) = w(t-1) evaluated against betas(t-1).
    beta_window_bars = max(2, int(round(unlock_cfg.beta_window_days * bars_per_day)))
    betas = _causal_rolling_btc_beta(
        px,
        btc_col=cfg.btc_col,
        window_bars=beta_window_bars,
        min_periods=unlock_cfg.beta_min_periods,
        beta_clip=unlock_cfg.beta_clip,
    )
    betas_for_held = betas.shift(1 + int(cfg.signal_lag)).fillna(1.0)
    ex_ante_beta = (held * betas_for_held).sum(axis=1)

    n_bars = int(len(net_bar_ret))
    active_mask = gross_exp > _EPS
    active_bars = int(active_mask.sum())

    mean_r = float(net_bar_ret.mean()) if n_bars > 0 else 0.0
    sd_r = float(net_bar_ret.std(ddof=1)) if n_bars > 1 else 0.0
    ann_return = mean_r * bars_per_year
    ann_vol = sd_r * math.sqrt(bars_per_year)
    sharpe = (mean_r / sd_r) * math.sqrt(bars_per_year) if sd_r > _EPS else 0.0

    neg_returns = net_bar_ret.loc[net_bar_ret < 0.0]
    downside_dev = (
        math.sqrt(float((neg_returns ** 2).mean())) * math.sqrt(bars_per_year)
        if len(neg_returns) > 0
        else 0.0
    )
    sortino = (ann_return / downside_dev) if downside_dev > _EPS else 0.0

    total_return = float(equity.iloc[-1] - 1.0) if n_bars > 0 else 0.0
    gross_return = float(gross_equity.iloc[-1] - 1.0) if n_bars > 0 else 0.0
    years = n_bars / bars_per_year if bars_per_year > 0.0 else 0.0
    final_eq = float(equity.iloc[-1])
    cagr: Optional[float]
    if years > 0.0 and final_eq > 0.0:
        log_cagr = math.log(final_eq) / years
        cagr = math.expm1(log_cagr) if abs(log_cagr) < 500.0 else None
    else:
        cagr = -1.0 if final_eq <= 0.0 else 0.0
    calmar = (cagr / max_dd) if (cagr is not None and max_dd > _EPS) else 0.0

    pos_sum = float(net_bar_ret.loc[net_bar_ret > 0.0].sum())
    neg_sum = float(abs(net_bar_ret.loc[net_bar_ret < 0.0].sum()))
    profit_factor: Optional[float]
    if neg_sum > _EPS:
        profit_factor = pos_sum / neg_sum
    elif pos_sum > _EPS:
        profit_factor = None  # Undefined (infinite) when zero losing bars; None keeps strict JSON
    else:
        profit_factor = 0.0

    hit_rate = float((net_bar_ret.loc[active_mask] > 0.0).mean()) if active_bars > 0 else 0.0

    # Realized empirical beta of portfolio net returns vs BTC returns on active bars.
    realized_btc_beta = 0.0
    if cfg.btc_col in ret.columns and active_bars >= 2:
        r_b = ret.loc[active_mask, cfg.btc_col]
        r_p = net_bar_ret.loc[active_mask]
        var_b = float(r_b.var(ddof=1))
        if var_b > _EPS:
            realized_btc_beta = float(r_p.cov(r_b) / var_b)

    # Causal regime breakdown.
    regimes: Dict[str, Dict[str, Any]] = {
        "active": _summarize_regime(net_bar_ret, gross_exp, active_mask, bars_per_year),
        "flat": _summarize_regime(net_bar_ret, gross_exp, ~active_mask, bars_per_year),
        "net_short_alts": _summarize_regime(
            net_bar_ret, gross_exp, alt_net_exp < -_EPS, bars_per_year
        ),
        "net_long_alts": _summarize_regime(
            net_bar_ret, gross_exp, alt_net_exp > _EPS, bars_per_year
        ),
    }
    if cfg.btc_col in ret.columns:
        r_btc = ret[cfg.btc_col]
        regimes["btc_up"] = _summarize_regime(net_bar_ret, gross_exp, r_btc > 0.0, bars_per_year)
        regimes["btc_down"] = _summarize_regime(net_bar_ret, gross_exp, r_btc < 0.0, bars_per_year)
        vol_w = max(5, int(cfg.vol_regime_window))
        btc_vol_prev = r_btc.rolling(vol_w, min_periods=5).std().shift(1)
        btc_vol_med = btc_vol_prev.expanding(min_periods=5).median()
        regimes["high_vol"] = _summarize_regime(
            net_bar_ret, gross_exp, btc_vol_prev.notna() & (btc_vol_prev > btc_vol_med), bars_per_year
        )
        regimes["low_vol"] = _summarize_regime(
            net_bar_ret, gross_exp, btc_vol_prev.notna() & (btc_vol_prev <= btc_vol_med), bars_per_year
        )

    last_w = target_w.iloc[-1]
    final_weights = {
        str(c): _json_float(float(v), 8)
        for c, v in last_w.items()
        if abs(float(v)) > _EPS
    }

    bar_records: List[Dict[str, Any]] = []
    for idx_i, ts in enumerate(norm_index):
        bar_records.append(
            {
                "timestamp": ts.isoformat(),
                "price_pnl": _json_float(float(price_pnl.iloc[idx_i]), 8),
                "funding_pnl": _json_float(float(funding_pnl.iloc[idx_i]), 8),
                "cost": _json_float(float(total_cost_s.iloc[idx_i]), 8),
                "net": _json_float(float(net_bar_ret.iloc[idx_i]), 8),
                "equity": _json_float(float(equity.iloc[idx_i]), 8),
                "gross": _json_float(float(gross_exp.iloc[idx_i]), 6),
                "net_exposure": _json_float(float(net_exp.iloc[idx_i]), 6),
                "turnover": _json_float(float(bar_turnover.iloc[idx_i]), 6),
                "portfolio_beta": _json_float(float(ex_ante_beta.iloc[idx_i]), 8),
            }
        )

    return {
        "config": _serialize_portfolio_config(cfg),
        "metrics": {
            "bars": n_bars,
            "active_bars": active_bars,
            "bars_per_year": _json_float(bars_per_year, 2),
            "total_return": _json_float(total_return, 8),
            "gross_return": _json_float(gross_return, 8),
            "ann_return": _json_float(ann_return, 6),
            "cagr": _json_float(cagr, 6),
            "ann_vol": _json_float(ann_vol, 6),
            "sharpe": _json_float(sharpe, 4),
            "sortino": _json_float(sortino, 4),
            "max_drawdown": _json_float(max_dd, 6),
            "calmar": _json_float(calmar, 4),
            "profit_factor": _json_float(profit_factor, 4),
            "hit_rate": _json_float(hit_rate, 6),
            "total_price_pnl": _json_float(float(price_pnl.sum()), 8),
            "total_funding_pnl": _json_float(float(funding_pnl.sum()), 8),
            "total_cost": _json_float(float(total_cost_s.sum()), 8),
            "total_net_pnl": _json_float(float(net_bar_ret.sum()), 8),
        },
        "turnover": {
            "total_turnover": _json_float(float(bar_turnover.sum()), 6),
            "avg_bar_turnover": _json_float(float(bar_turnover.mean()), 6),
            "ann_turnover": _json_float(float(bar_turnover.mean() * bars_per_year), 4),
            "avg_gross_exposure": _json_float(float(gross_exp.mean()), 6),
            "max_gross_exposure": _json_float(float(gross_exp.max()), 6),
            "avg_abs_net_exposure": _json_float(float(net_exp.abs().mean()), 6),
            "max_abs_coin_weight": _json_float(float(target_w.abs().max().max()), 8),
            "max_abs_ex_ante_beta": _json_float(float(ex_ante_beta.abs().max()), 10),
            "realized_btc_beta": _json_float(realized_btc_beta, 6),
        },
        "regimes": regimes,
        "final_weights": final_weights,
        "bar_records": bar_records,
    }


def _serialize_portfolio_config(cfg: EventPortfolioConfig) -> Dict[str, Any]:
    d = asdict(cfg)
    if d.get("unlock_config") is None:
        d["unlock_config"] = asdict(UnlockFlowConfig())
    return d
