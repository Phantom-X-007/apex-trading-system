"""SMC alphas: the Pine concepts (Mxwll Suite, TTrades Daily Bias, Enhanced confluence) codified causally."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig


class SmcPullback(Alpha):
    """Trade with daily bias + market-structure trend when price retraces into a live order block or
    fair-value gap and closes back out of it (rejection). Stop beyond the zone; the zone edge is the
    structural invalidation, so a close through it exits the trade (the crypto-bot's missing
    "structure-failure exit")."""

    name = "smc_pullback"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.6, "chaos": 0.2, "dead": 0.0}

    @classmethod
    def default_params(cls):
        return {"atr_n": 14, "stop_buffer_atr": 0.3, "min_stop_atr": 0.6, "rr_first": 1.5,
                "trail_atr": 2.0, "require_bias": True, "sessions": ["london", "ny", "nyl"]}

    def default_lifecycle(self):
        return LifecycleConfig(tp_mults=[1.0, 2.0, 3.0], tp_fracs=[0.4, 0.3, 0.3], trail_after_tp=1,
                               breakeven_after_tp=1, be_offset_r=0.05, exit_on_opposite=True, structure_exit=True)

    def search_space(self):
        return {"stop_buffer_atr": (0.1, 1.0, "float"), "rr_first": (1.0, 3.0, "float"), "trail_atr": (1.0, 4.0, "float")}

    def signals(self, df, ctx):
        p = self.params
        out = self.empty(df)
        atr = ind.atr_wilder(df, int(p["atr_n"]))
        o, h, l, c = df["open"], df["high"], df["low"], df["close"]
        trend = ctx["ms_trend"]
        bias = ctx["daily_bias"]
        in_sess = ctx["session"].isin(p["sessions"])

        bull_top = ctx["ob_bull_top"].fillna(ctx["fvg_bull_top"])
        bull_bot = ctx["ob_bull_bot"].fillna(ctx["fvg_bull_bot"])
        bear_top = ctx["ob_bear_top"].fillna(ctx["fvg_bear_top"])
        bear_bot = ctx["ob_bear_bot"].fillna(ctx["fvg_bear_bot"])

        long_ = (trend == 1) & (l <= bull_top) & (c > bull_top) & (c > o) & in_sess
        short = (trend == -1) & (h >= bear_bot) & (c < bear_bot) & (c < o) & in_sess
        if p["require_bias"]:
            long_ &= bias >= 0
            short &= bias <= 0
        side = np.where(long_, 1, np.where(short, -1, 0))

        buf = atr * p["stop_buffer_atr"]
        stop_long = (c - (bull_bot - buf)).clip(lower=atr * p["min_stop_atr"])
        stop_short = ((bear_top + buf) - c).clip(lower=atr * p["min_stop_atr"])
        stop = pd.Series(np.where(side == 1, stop_long, np.where(side == -1, stop_short, np.nan)), index=df.index)
        out["side"] = side
        out["strength"] = np.where(side != 0, 0.5 + 0.25 * (bias.abs() > 0) + 0.25 * (ctx["bos"] != 0).rolling(20).max().fillna(0), 0.0)
        out["stop_dist"] = stop
        out["tp_dist"] = stop * p["rr_first"]
        out["trail_dist"] = atr * p["trail_atr"]
        out["invalidation"] = np.where(side == 1, bull_bot, np.where(side == -1, bear_top, np.nan))
        out.loc[atr.isna(), "side"] = 0
        return out


class Confluence(Alpha):
    """The 'Enhanced ML Adaptive Strategy' Pine indicator as a strategy: SuperTrend direction, RSI side of 50,
    MACD above/below signal, EMA21/50 stack and EMA slope angle all agree. Event on the first agreeing bar."""

    name = "confluence"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.3, "chaos": 0.3, "dead": 0.0}

    @classmethod
    def default_params(cls):
        return {"atr_n": 14, "st_factor": 2.5, "rsi_n": 14, "ema_fast": 21, "ema_slow": 50, "slope_atr": 0.15,
                "sl_atr": 2.0, "tp_atr": 3.0, "trail_atr": 2.5}

    def default_lifecycle(self):
        return LifecycleConfig(tp_mults=[1.0, 2.0], tp_fracs=[0.5, 0.5], trail_after_tp=1, breakeven_after_tp=1,
                               exit_on_opposite=True, structure_exit=True)

    def search_space(self):
        return {"st_factor": (1.5, 4.0, "float"), "slope_atr": (0.0, 0.5, "float"), "sl_atr": (1.0, 3.5, "float"),
                "tp_atr": (1.0, 5.0, "float"), "trail_atr": (1.0, 4.0, "float")}

    def signals(self, df, ctx):
        p = self.params
        out = self.empty(df)
        c = df["close"]
        st, d = ind.supertrend(df, int(p["atr_n"]), float(p["st_factor"]))
        r = ind.rsi(c, int(p["rsi_n"]))
        m, s, _ = ind.macd(c)
        ef, es = ind.ema(c, int(p["ema_fast"])), ind.ema(c, int(p["ema_slow"]))
        atr = ind.atr_wilder(df, int(p["atr_n"]))
        # slope normalised by ATR so the 'angle' threshold is instrument-independent
        slope = (ef - ef.shift(10)) / 10 / atr
        bull = (d == 1) & (r > 50) & (m > s) & (ef > es) & (slope > p["slope_atr"])
        bear = (d == -1) & (r < 50) & (m < s) & (ef < es) & (slope < -p["slope_atr"])
        long_ = bull & ~bull.shift(1, fill_value=False)
        short = bear & ~bear.shift(1, fill_value=False)
        side = np.where(long_, 1, np.where(short, -1, 0))
        out["side"] = side
        out["strength"] = np.where(side != 0, (slope.abs() / 1.0).clip(0, 1), 0.0)
        out["stop_dist"] = atr * p["sl_atr"]
        out["tp_dist"] = atr * p["tp_atr"]
        out["trail_dist"] = atr * p["trail_atr"]
        out["invalidation"] = st.where(side != 0)
        out.loc[atr.isna() | st.isna(), "side"] = 0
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

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.smc.v1"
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

_W33_VPIN_ATTENUATE = _W33_N("0.60")
_W33_VPIN_VETO = _W33_N("0.80")


def _w33_vpin(ctx, now_ms, max_age_ms, strict, reasons):
    """Information-clock VPIN toxicity gate (`vpin` block, value in [0, 1]) -> (multiplier, vpin):
    >= 0.60 halves risk, >= 0.80 vetoes."""
    block = _w33_block(ctx, "vpin", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    vpin = _w33_val(_w33_get(block, "vpin"))
    if vpin is None or not (_W33_ZERO <= vpin <= _W33_ONE):
        reasons.append("W33_INVALID_VPIN")
        return _W33_ZERO, None
    if vpin >= _W33_VPIN_VETO:
        reasons.append("W33_VPIN_TOXIC_VETO")
        return _W33_ZERO, vpin
    return (_W33_HALF if vpin >= _W33_VPIN_ATTENUATE else _W33_ONE), vpin

_W33_MARKOUT_ATTENUATE_BP = _W33_N("3")
_W33_MARKOUT_VETO_BP = _W33_N("6")


def _w33_markout(ctx, now_ms, max_age_ms, strict, reasons):
    """Post-fill markout toxicity filter (`markout` block, `adverse_markout_bp` >= 0) -> (multiplier, bp):
    >= 3 bp halves risk, >= 6 bp vetoes."""
    block = _w33_block(ctx, "markout", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    adverse = _w33_val(_w33_get(block, "adverse_markout_bp"))
    if adverse is None or adverse < _W33_ZERO:
        reasons.append("W33_INVALID_MARKOUT")
        return _W33_ZERO, None
    if adverse >= _W33_MARKOUT_VETO_BP:
        reasons.append("W33_MARKOUT_TOXIC_VETO")
        return _W33_ZERO, adverse
    return (_W33_HALF if adverse >= _W33_MARKOUT_ATTENUATE_BP else _W33_ONE), adverse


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


def apply_wave33_infra_overlay(sig, df, ctx=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for `SmcPullback` / `Confluence` `.signals(df, ctx)` output. Returns a COPY of `sig`.

    `ctx` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `vpin`: information-clock VPIN toxicity (>= 0.60 halves risk, >= 0.80 vetoes);
      * `markout`: post-fill adverse markout in bp (>= 3 bp halves risk, >= 6 bp vetoes);
      * `btc_regime` (snapshot) and/or `btc_close` (availability-indexed daily Series): BTC-MA200 LONG throttle;
      * `box_stress`: R2 box-stress throttle (0.75x / 0.50x / 0.25x at 60 / 100 / 130 bp);
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes.
    Every live entry's stop is tightened to at most 4 x ATR(20) (the structural zone stop is never loosened).
    `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) returns the frame untouched."""
    _w33_frame_check(sig, df, max_age_ms)
    out = sig.copy()
    ctx = {} if ctx is None else ctx
    if _w33_risk_reducing(ctx):
        return _w33_frame_exempt(out)
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, _w33_symbol(None, ctx), now_ms, max_age_ms, strict)
    vpin_mult, _vpin = _w33_vpin(ctx, now_ms, max_age_ms, strict, reasons)
    markout_mult, _markout = _w33_markout(ctx, now_ms, max_age_ms, strict, reasons)
    box_mult, _stress, _tier, _financing = _w33_box(ctx, now_ms, max_age_ms, strict, reasons)
    btc_rows = _w33_btc_rows(out.index, ctx, now_ms, max_age_ms, strict, reasons)
    side = out["side"].to_numpy()
    row_mult = np.where(side == 1, btc_rows, 1.0) * float(vpin_mult * markout_mult * box_mult)
    return _w33_frame_apply(out, reasons, row_mult, np.zeros(len(out), dtype=bool), _w33_atr_cap(df))
