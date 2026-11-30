"""AsiaBreakout: the overnight range resolves when European / US liquidity arrives.

Structural reason: Asian-session gold trades thin and mean-reverting inside a range; when London
and New York open, real order flow (physical hedgers, macro funds, CTA rebalancing) arrives and
the first decisive break of the overnight range tends to carry. One trade per day at most, so
costs are a small fraction of the move (unlike the M5 alphas that died on spread).

Entry (bar close, filled next open): between `entry_start` and `entry_end` GMT, the first close
beyond the Asia high/low (range built from `range_start` to `range_end` GMT) by `buffer_atr`×ATR.
Range must be compressed relative to ATR (`min_range_atr`..`max_range_atr`) — wide ranges have
already spent the move. Stop at the opposite range edge (capped at `max_stop_range`× range), TP
ladder in multiples of the stop, break-even after TP1, time stop after `hold_bars` (8 h at M5).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig


class AsiaBreakout(Alpha):
    name = "asia_breakout"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.8, "chaos": 0.6, "dead": 0.3}

    @classmethod
    def default_params(cls):
        return {"range_start": 0, "range_end": 7, "entry_start": 7, "entry_end": 14, "hold_bars": 96,
                "atr_n": 96, "buffer_atr": 0.1, "min_range_atr": 1.0, "max_range_atr": 6.0,
                "max_stop_range": 1.0, "tp_r": 1.5, "trade_days": [0, 1, 2, 3, 4]}

    def default_lifecycle(self) -> LifecycleConfig:
        return LifecycleConfig(tp_mults=[1.0, 2.0], tp_fracs=[0.5, 0.5], trail_after_tp=1, breakeven_after_tp=1,
                               exit_on_opposite=False, structure_exit=False,
                               max_bars=int(self.params["hold_bars"]))

    def search_space(self):
        return {"buffer_atr": (0.0, 0.5, "float"), "max_range_atr": (3.0, 10.0, "float"),
                "max_stop_range": (0.5, 1.0, "float"), "tp_r": (1.0, 3.0, "float")}

    def signals(self, df: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
        p = self.params
        out = self.empty(df)
        idx = df.index
        hour = idx.hour
        day = idx.normalize()
        a = ind.atr(df, int(p["atr_n"]))

        in_range = (hour >= p["range_start"]) & (hour < p["range_end"])
        rh = df["high"].where(in_range).groupby(day).cummax()
        rl = df["low"].where(in_range).groupby(day).cummin()
        # freeze the range once the range window closes: forward-fill within the day only
        rh = rh.groupby(day).ffill()
        rl = rl.groupby(day).ffill()
        width = rh - rl

        window = (hour >= p["entry_start"]) & (hour < p["entry_end"]) & np.isin(idx.dayofweek, list(p["trade_days"]))
        width_ok = (width >= p["min_range_atr"] * a) & (width <= p["max_range_atr"] * a)
        buf = p["buffer_atr"] * a
        up = window & width_ok & (df["close"] > rh + buf)
        dn = window & width_ok & (df["close"] < rl - buf)

        # first trigger per day per direction, and only the first direction that fires each day
        first_up = up & (up.astype(int).groupby(day).cumsum() == 1)
        first_dn = dn & (dn.astype(int).groupby(day).cumsum() == 1)
        any_before = (up | dn).astype(int).groupby(day).cumsum().shift(1, fill_value=0)
        any_before = any_before.where(day == pd.Series(day, index=idx).shift(1), 0)
        first_up &= any_before == 0
        first_dn &= any_before == 0

        side = np.where(first_up, 1, np.where(first_dn, -1, 0))
        px = df["close"]
        stop = np.where(side == 1, px - rl, np.where(side == -1, rh - px, np.nan))
        stop = np.minimum(stop, p["max_stop_range"] * width.to_numpy())
        stop = np.maximum(stop, 0.5 * a.to_numpy())   # never inside noise

        out["side"] = side
        out["strength"] = np.where(side != 0, 0.6, 0.0)
        out["stop_dist"] = stop
        out["tp_dist"] = stop * p["tp_r"]
        out["trail_dist"] = stop
        out["invalidation"] = np.where(side == 1, rl, np.where(side == -1, rh, np.nan))
        out.loc[out["side"] == 0, ["stop_dist", "tp_dist", "trail_dist"]] = np.nan
        out.loc[a.isna() | width.isna(), "side"] = 0
        return out


# ===========================================================================
# Wave 33-C opt-in infrastructure overlay (Lane A: offline, advisory, PAPER_SHADOW_ONLY)
# ---------------------------------------------------------------------------
# Nothing below places, signs, routes or cancels an order, and nothing here is imported by the live
# money path. The helper is opt-in (no existing function in this module changed), self-contained
# (stdlib only, zero `apex.live.*` import) and fail-closed: a missing (under `strict`), stale,
# future-dated, non-finite or `bool` telemetry block blocks risk-ADDING requests. `reduce_only`,
# `HALT`, `FLATTEN` and the other exit actions bypass every gate unconditionally. Rates, fees and bp
# thresholds are exact `Decimal`; see the helper docstring for the module-specific telemetry blocks.
# ===========================================================================
from decimal import Decimal as _W33_N, InvalidOperation as _W33InvalidOp  # noqa: E402

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.asia_breakout.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_HALF = _W33_N("0.5")
_W33_HUNDRED = _W33_N("100")
_W33_MAX_AGE_MS = 3_600_000
_W33_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_MAX_ABS = _W33_N("1e15")  # bound on any parsed number: keeps later arithmetic from overflowing
_W33_EXIT_ACTIONS = frozenset({"HALT", "FLATTEN", "REDUCE_ONLY", "REDUCE", "CLOSE", "EXIT"})


def _w33_val(value):
    """Strict finite `Decimal` or None: `bool`, None, NaN, +/-Inf and non-numeric input all fail closed."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, _W33_N):
            out = value
        elif isinstance(value, int):
            out = _W33_N(value)
        elif isinstance(value, float):
            out = _W33_N(repr(value))
        elif isinstance(value, str):
            text = value.strip()
            if not text or len(text) > 64:
                return None
            out = _W33_N(text)
        else:
            return None
    except (_W33InvalidOp, ValueError):
        return None
    return out if out.is_finite() and out.copy_abs() <= _W33_MAX_ABS else None


def _w33_get(obj, key, default=None):
    """Read `key` from a mapping, or the attribute of that name from an object; never raises."""
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except (TypeError, ValueError):
            return default
    return getattr(obj, key, default)


def _w33_is_map(obj):
    return callable(getattr(obj, "get", None)) and callable(getattr(obj, "keys", None))


def _w33_ts(value):
    """Strict integer epoch-ms or None (no `bool`, no floats, bounded)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _W33_MAX_TS_MS else None


def _w33_check_age(max_age_ms):
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms <= 0:
        raise ValueError("max_age_ms must be a positive int (milliseconds)")
    return max_age_ms


def _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons):
    """The named telemetry block when present and fresh. A stale / future-dated / un-stamped block is a
    fail-closed reason; a missing one is a reason only under `strict`."""
    block = _w33_get(ctx, name)
    tag = name.upper()
    if block is None:
        if strict:
            reasons.append("W33_MISSING_" + tag)
        return None
    ts = _w33_ts(_w33_get(block, "ts_ms")) if _w33_is_map(block) else None
    if ts is None or now_ms is None or ts > now_ms or now_ms - ts > max_age_ms:
        reasons.append("W33_STALE_OR_INVALID_" + tag)
        return None
    return block


def _w33_risk_reducing(ctx):
    """True for `reduce_only=True` (a strict bool) or an exit action: such requests are never gated."""
    if _w33_get(ctx, "reduce_only") is True:
        return True
    action = _w33_get(ctx, "action")
    return isinstance(action, str) and action.strip().upper() in _W33_EXIT_ACTIONS


def _w33_symbol(signal, ctx):
    for src in (ctx, signal):
        for key in ("symbol", "pair"):
            value = _w33_get(src, key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
    return None


def _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict):
    """O4 manipulation-radar self-defence (no hold in an attacked market), Drift hard-block and the
    Kamino 0 bp flash-fee refusal. Returns fail-closed reasons for a risk-adding request."""
    reasons = []
    if strict and symbol is None:
        reasons.append("W33_MISSING_SYMBOL")
    o4 = _w33_block(ctx, "o4", now_ms, max_age_ms, strict, reasons)
    if o4 is not None:
        symbols = _w33_get(o4, "symbols")
        if not isinstance(symbols, (list, tuple, set, frozenset)) or not all(isinstance(s, str) for s in symbols):
            reasons.append("W33_INVALID_O4")
        elif symbol is not None and symbol in {s.strip().upper() for s in symbols}:
            reasons.append("W33_O4_APEX_SELF_DEFENCE_NO_HOLD")
    for key in ("venue", "flash_lender"):
        name = _w33_get(ctx, key)
        if isinstance(name, str) and "drift" in name.strip().lower():
            reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
            break
    lender = _w33_get(ctx, "flash_lender")
    if isinstance(lender, str) and "kamino" in lender.strip().lower():
        fee = _w33_val(_w33_get(ctx, "flash_fee_bp"))
        if fee is None or fee < _W33_ONE:
            reasons.append("W33_KAMINO_ZERO_BP_REFUSED")
    return reasons


def _w33_opt(src, key, default):
    """Optional numeric field: a missing key takes `default`, a present-but-invalid one returns None."""
    raw = _w33_get(src, key)
    return default if raw is None else _w33_val(raw)

_W33_BOX_TIERS = (
    (_W33_N("130"), _W33_N("0.25"), "CRISIS"),
    (_W33_N("100"), _W33_N("0.50"), "STRESS"),
    (_W33_N("60"), _W33_N("0.75"), "ELEVATED"),
)
_W33_BOX_NO_FINANCE_BP = _W33_N("100")


def _w33_box(ctx, now_ms, max_age_ms, strict, reasons, require_european=False):
    """R2 box-stress throttle (`box_stress` block) -> (multiplier, stress_bp, tier, financing_allowed).
    stress = (box rate - T-bill rate) in bp: >= 60 -> 0.75x, >= 100 -> 0.50x (no new box financing),
    >= 130 -> 0.25x. A block that names a non-European exercise style, or omits it when
    `require_european`, is refused; a malformed one yields a zero multiplier."""
    block = _w33_block(ctx, "box_stress", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None, None, True
    style = _w33_get(block, "exercise_style")
    venue = _w33_get(block, "venue")
    if isinstance(venue, str) and "drift" in venue.strip().lower():
        reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
        return _W33_ZERO, None, None, False
    if (style is not None or require_european) and not (
        isinstance(style, str) and style.strip().upper() == "EUROPEAN"
    ):
        reasons.append("W33_BOX_NOT_EUROPEAN")
        return _W33_ZERO, None, None, False
    stress = _w33_val(_w33_get(block, "stress_bp"))
    if stress is None:
        rate = _w33_val(_w33_get(block, "box_rate_ann_pct"))
        bill = _w33_val(_w33_get(block, "tbill_rate_ann_pct"))
        stress = None if rate is None or bill is None else (rate - bill) * _W33_HUNDRED
    if stress is None:
        reasons.append("W33_INVALID_BOX_STRESS")
        return _W33_ZERO, None, None, False
    for floor, mult, tier in _W33_BOX_TIERS:
        if stress >= floor:
            return mult, stress, tier, stress < _W33_BOX_NO_FINANCE_BP
    return _W33_ONE, stress, "NORMAL", True

_W33_BTC_MULT = {
    "BULL_CALM": _W33_ONE,
    "BULL_VOLATILE": _W33_N("0.85"),
    "BULL_STALLING": _W33_N("0.70"),
    "BEAR_CALM": _W33_N("0.50"),
    "BEAR_VOLATILE": _W33_N("0.25"),
}


def _w33_btc(ctx, now_ms, max_age_ms, strict, reasons):
    """BTC-MA200 regime throttle for LONG risk (`btc_regime` block) -> (long_multiplier, regime).
    Needs `btc_close_usd` and `btc_ma200_usd`; `btc_ma200_slope`, `realized_vol_30d_ann` and
    `median_vol_365d_ann` refine the regime and, when absent, the gate is the plain MA200 test
    (above 1.00, below 0.50). Shorts are not throttled."""
    block = _w33_block(ctx, "btc_regime", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    close = _w33_val(_w33_get(block, "btc_close_usd"))
    ma200 = _w33_val(_w33_get(block, "btc_ma200_usd"))
    if close is None or ma200 is None or close <= _W33_ZERO or ma200 <= _W33_ZERO:
        reasons.append("W33_INVALID_BTC_REGIME")
        return _W33_ZERO, None
    slope = _w33_val(_w33_get(block, "btc_ma200_slope"))
    vol = _w33_val(_w33_get(block, "realized_vol_30d_ann"))
    median = _w33_val(_w33_get(block, "median_vol_365d_ann"))
    high_vol = vol is not None and median is not None and median > _W33_ZERO and vol > median
    if close > ma200:
        regime = "BULL_STALLING" if slope is not None and slope <= _W33_ZERO else (
            "BULL_VOLATILE" if high_vol else "BULL_CALM")
    else:
        regime = "BEAR_VOLATILE" if high_vol else "BEAR_CALM"
    return _W33_BTC_MULT[regime], regime


def _w33_btc_rows(index, ctx, now_ms, max_age_ms, strict, reasons):
    """Per-bar LONG multiplier from the `btc_regime` snapshot and/or `btc_close`, a daily BTC close Series
    indexed by when each value became KNOWN (bar-close availability). The series is lagged one
    observation, its 200-observation MA needs a full window, and an unknown regime fails closed (0)."""
    rows = np.ones(len(index), dtype=float)
    snapshot, _regime = _w33_btc(ctx, now_ms, max_age_ms, strict, reasons)
    rows = rows * float(snapshot)
    series = _w33_get(ctx, "btc_close")
    if series is None:
        return rows
    ok = hasattr(series, "index") and isinstance(series.index, pd.DatetimeIndex) and series.index.is_monotonic_increasing
    if not ok:
        reasons.append("W33_INVALID_BTC_CLOSE_SERIES")
        return np.zeros(len(index), dtype=float)
    try:
        px = pd.to_numeric(series, errors="coerce").astype(float)
        px = px.where(np.isfinite(px) & (px > 0.0)).shift(1)
        known = pd.DataFrame({"c": px, "ma": px.rolling(200, min_periods=200).mean()}).reindex(index, method="ffill")
    except (TypeError, ValueError):
        reasons.append("W33_INVALID_BTC_CLOSE_SERIES")
        return np.zeros(len(index), dtype=float)
    unknown = (known["c"].isna() | known["ma"].isna()).to_numpy()
    below = (known["c"] <= known["ma"]).to_numpy()
    series_rows = np.where(unknown, 0.0, np.where(below, float(_W33_HALF), 1.0))
    return np.minimum(rows, series_rows)

_W33_S3_MIN_DRIFT_BP = _W33_N("2.0")
_W33_S3_MIN_T = _W33_N("1.5")


def _w33_s3_read(ctx, now_ms, max_age_ms, strict, reasons):
    """S3 session-drift telemetry (`session_drift` block: `net_drift_bp`, `t_stat`, optional
    `random_session_control_bp`) -> (drift, t, control) or None."""
    block = _w33_block(ctx, "session_drift", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return None
    drift = _w33_val(_w33_get(block, "net_drift_bp"))
    t_stat = _w33_val(_w33_get(block, "t_stat"))
    control = _w33_opt(block, "random_session_control_bp", _W33_ZERO)
    if drift is None or t_stat is None or control is None:
        reasons.append("W33_INVALID_SESSION_DRIFT")
        return None
    return drift, t_stat, control


def _w33_s3_state(s3, side):
    """ALIGNED / NEUTRAL / ADVERSE for a trade of `side` (+1 long, -1 short) against the session drift."""
    drift, t_stat, control = (x * side for x in s3)
    if drift >= _W33_S3_MIN_DRIFT_BP and t_stat >= _W33_S3_MIN_T and drift > control:
        return "ALIGNED"
    if drift <= -_W33_S3_MIN_DRIFT_BP and t_stat <= -_W33_S3_MIN_T:
        return "ADVERSE"
    return "NEUTRAL"


# Base-tier Hyperliquid (maker, taker) fees in bp (docs/GROUND_TRUTH.md section 1.1). HIP-3 standard is
# 2x core, growth mode removes 90%; spot is 4 / 7 bp.
_W33_HL_FEE_BP = {
    "HL_PERP": (_W33_N("1.5"), _W33_N("4.5")),
    "HL_HIP3_STANDARD": (_W33_N("3"), _W33_N("9")),
    "HL_HIP3_GROWTH": (_W33_N("0.3"), _W33_N("0.9")),
    "HL_SPOT": (_W33_N("4"), _W33_N("7")),
}
_W33_EDGE_TO_COST = _W33_N("1.65")  # edge must beat 1.65 x round-trip cost (intraday breadth engine's ratio)


def _w33_cost_gate(ctx, reasons):
    """HL cancel-priority ALO cost gate (`cost_gate` config: `market_class`, `route` ALO | TAKER,
    `slippage_bp`, `adverse_bp`, `cancel_priority_capture` in [0, 1], `edge_to_cost_ratio`). ALO pays maker
    fees plus the adverse selection the free cancel does not dodge; TAKER pays taker fees and slippage.
    Returns the cost record or None (absent config, or invalid -> fail-closed reason)."""
    cfg = _w33_get(ctx, "cost_gate")
    if cfg is None:
        return None
    market = _w33_get(cfg, "market_class")
    route = _w33_get(cfg, "route", "ALO")
    market = market.strip().upper() if isinstance(market, str) else None
    route = route.strip().upper() if isinstance(route, str) else None
    fees = _W33_HL_FEE_BP.get(market)
    slip = _w33_opt(cfg, "slippage_bp", _W33_ZERO)
    adverse = _w33_opt(cfg, "adverse_bp", _W33_ZERO)
    capture = _w33_opt(cfg, "cancel_priority_capture", _W33_ZERO)
    ratio = _w33_opt(cfg, "edge_to_cost_ratio", _W33_EDGE_TO_COST)
    if (
        fees is None or route not in ("ALO", "TAKER") or slip is None or adverse is None or capture is None
        or ratio is None or slip < _W33_ZERO or adverse < _W33_ZERO or not (_W33_ZERO <= capture <= _W33_ONE)
        or ratio <= _W33_ZERO
    ):
        reasons.append("W33_INVALID_COST_GATE")
        return None
    alo_cost = 2 * fees[0] + adverse * (_W33_ONE - capture)
    taker_cost = 2 * fees[1] + 2 * slip
    cost = alo_cost if route == "ALO" else taker_cost
    return {
        "market_class": market,
        "route": route,
        "alo_round_trip_cost_bp": alo_cost,
        "taker_round_trip_cost_bp": taker_cost,
        "round_trip_cost_bp": cost,
        "edge_to_cost_ratio": ratio,
        "required_edge_bp": ratio * cost,
    }


def _w33_frame_check(sig, df, max_age_ms):
    _w33_check_age(max_age_ms)
    if not (hasattr(sig, "columns") and hasattr(df, "columns")) or "side" not in sig.columns:
        raise ValueError("expected the signal frame (with a 'side' column) and its OHLC frame")
    if not sig.index.equals(df.index):
        raise ValueError("the signal frame and the OHLC frame must share one index")


def _w33_frame_exempt(out):
    """Exit / reduce-only request: the frame is returned unchanged and only tagged."""
    out.attrs["wave33_overlay"] = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
        "risk_reducing": True,
        "reasons": (),
    }
    return out


def _w33_frame_apply(out, reasons, row_mult, row_veto, stop_cap=None, notes=(), extra=None, size_cap=None):
    """Apply the per-row gates to a COPY of an entry frame (research floats at the pandas boundary).
    A vetoed entry becomes side 0 with NaN distances; a live one is sized by `row_mult`, optionally capped at
    `size_cap`, and its stop is tightened to `stop_cap` (never loosened; filled in when the frame has none)."""
    side = out["side"].to_numpy()
    entry = side != 0
    mult = np.asarray(row_mult, dtype=float)
    veto = np.asarray(row_veto, dtype=bool) | bool(reasons) | ~(mult > 0.0)
    cap = None
    if stop_cap is not None:
        cap = np.asarray(stop_cap, dtype=float)
        veto = veto | ~(np.isfinite(cap) & (cap > 0.0))
    veto = veto & entry
    live = entry & ~veto
    base = out["size_mult"].to_numpy(dtype=float) if "size_mult" in out.columns else np.ones(len(out))
    sized = base * mult
    if size_cap is not None:
        sized = np.minimum(sized, float(size_cap))
    out["size_mult"] = np.where(live, sized, base)
    if cap is not None and "stop_dist" in out.columns:
        stop = out["stop_dist"].to_numpy(dtype=float)
        tight = np.where(np.isfinite(stop) & (stop > 0.0), np.minimum(stop, cap), cap)
        out["stop_dist"] = np.where(live, tight, stop)
    elif cap is not None:
        out["stop_dist"] = np.where(live, cap, np.nan)
    out["side"] = np.where(veto, 0, side)
    for col in ("stop_dist", "tp_dist", "trail_dist"):
        if col in out.columns:
            out[col] = np.where(veto, np.nan, out[col].to_numpy(dtype=float))
    if "strength" in out.columns:
        out["strength"] = np.where(veto, 0.0, out["strength"].to_numpy(dtype=float))
    out["w33_blocked"] = veto
    out["w33_size_mult"] = np.where(entry, np.where(veto, 0.0, mult), 1.0)
    info = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
        "risk_reducing": False,
        "reasons": tuple(dict.fromkeys([*reasons, *notes])),
        "entries": int(entry.sum()),
        "blocked_entries": int(veto.sum()),
    }
    if extra:
        info.update(extra)
    out.attrs["wave33_overlay"] = info
    return out

_W33_ATR_STOP_MULT = _W33_N("4")


def _w33_atr_cap(df):
    """Disaster-stop cap = 4 x ATR(20) at each bar's close (causal; NaN while the ATR warms up)."""
    return (ind.atr(df, 20) * float(_W33_ATR_STOP_MULT)).to_numpy(dtype=float)


def _w33_edge_blocked(out, df, gate):
    """True where the target distance (bp of close) does not beat the ALO / taker cost gate."""
    close = df["close"].to_numpy(dtype=float)
    target = out["tp_dist"].to_numpy(dtype=float)
    with np.errstate(divide="ignore", invalid="ignore"):
        edge_bp = target / close * 1e4
    return ~(np.isfinite(edge_bp) & (edge_bp > float(gate["required_edge_bp"])))


def apply_wave33_infra_overlay(sig, df, ctx=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for `AsiaBreakout.signals(df, ctx)` output. Returns a COPY of `sig`; the inputs
    are never mutated and `signals()` itself is unchanged.

    `ctx` keys (all optional; a present-but-bad block fails closed, a missing one only under `strict`):
      * `now_ms` (int) and per-block `ts_ms` for the freshness check (`max_age_ms`, default 1 h);
      * `session_drift`: S3 Asia-session drift (`net_drift_bp`, `t_stat`, `random_session_control_bp`). A break
        that agrees with the drift (>= 2.0 bp, t >= 1.5, above the control) keeps its size, an unconfirmed one
        is halved, one against a significant adverse drift (<= -2.0 bp, t <= -1.5) is vetoed;
      * `btc_regime` (snapshot) and/or `btc_close` (availability-indexed daily Series): BTC-MA200 LONG throttle;
      * `box_stress`: R2 box-stress throttle (0.75x / 0.50x / 0.25x at 60 / 100 / 130 bp);
      * `cost_gate`: HL ALO cost gate, the target distance in bp of close must beat `edge_to_cost_ratio` x the
        round-trip cost (a necessary condition, not an expected-value estimate);
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes.
    Every live entry also gets its stop tightened to at most 4 x ATR(20) (the range stop is never loosened).
    `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) returns the frame untouched."""
    _w33_frame_check(sig, df, max_age_ms)
    out = sig.copy()
    ctx = {} if ctx is None else ctx
    if _w33_risk_reducing(ctx):
        return _w33_frame_exempt(out)
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, _w33_symbol(None, ctx), now_ms, max_age_ms, strict)
    box_mult, _stress, _tier, _financing = _w33_box(ctx, now_ms, max_age_ms, strict, reasons)
    btc_rows = _w33_btc_rows(out.index, ctx, now_ms, max_age_ms, strict, reasons)
    s3 = _w33_s3_read(ctx, now_ms, max_age_ms, strict, reasons)
    gate = _w33_cost_gate(ctx, reasons)
    side = out["side"].to_numpy()
    row_mult = np.where(side == 1, btc_rows, 1.0) * float(box_mult)
    row_veto = np.zeros(len(out), dtype=bool)
    notes = []
    if s3 is not None:
        for sgn, label in ((1, "LONG"), (-1, "SHORT")):
            state = _w33_s3_state(s3, sgn)
            rows = side == sgn
            if state == "ADVERSE":
                row_veto |= rows
                if rows.any():
                    notes.append("W33_S3_ADVERSE_SESSION_DRIFT_" + label)
            elif state == "NEUTRAL":
                row_mult = np.where(rows, row_mult * float(_W33_HALF), row_mult)
    if gate is not None:
        row_veto |= _w33_edge_blocked(out, df, gate)
    return _w33_frame_apply(out, reasons, row_mult, row_veto, _w33_atr_cap(df), notes)
