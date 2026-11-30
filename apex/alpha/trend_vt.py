"""TrendVT: volatility-targeted time-series momentum on higher timeframes (H1–D1).

Structural reason: time-series momentum is the best-documented premium across asset classes
(slow information diffusion, hedging flows, CTA herding). It is an autocorrelation effect at
1–3 month spans, so it needs few trades and survives costs that kill M5 systems.

Signal: sign of a blend of normalised returns over three lookbacks (fast/mid/slow, in bars).
Enter when the blended sign flips and |score| clears `entry_z`; reverse on the opposite flip.
While the state persists the entry re-arms every `rearm_bars` bars, so a trailing-stop exit in a
long trend is re-entered (the engine ignores same-direction signals while a position is open).
Exit is a wide chandelier trail (`trail_atr`×ATR) from entry; no fixed target, so winners run.
Size is volatility-targeted: size_mult = target_vol / realised_vol, clamped, so each sleeve
contributes similar risk across calm and wild regimes.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig


class TrendVT(Alpha):
    name = "trend_vt"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 0.6, "chaos": 0.6, "dead": 0.5}

    @classmethod
    def default_params(cls):
        return {"lb_fast": 30, "lb_mid": 90, "lb_slow": 250, "vol_n": 60, "atr_n": 20,
                "entry_z": 0.25, "stop_atr": 3.0, "trail_atr": 4.0, "vol_target_mult": 1.0,
                "size_min": 0.25, "size_max": 2.0, "rearm_bars": 5}

    def default_lifecycle(self) -> LifecycleConfig:
        # no TP (target placed far beyond reach), trail from entry, flip on opposite signal
        return LifecycleConfig(tp_mults=[1.0], tp_fracs=[1.0], trail_after_tp=0, exit_on_opposite=True,
                               reverse_on_opposite=True, structure_exit=False)

    def search_space(self):
        return {"lb_mid": (40, 120, "int"), "entry_z": (0.0, 0.6, "float"),
                "stop_atr": (2.0, 5.0, "float"), "trail_atr": (2.5, 7.0, "float")}

    def score(self, close: pd.Series) -> pd.Series:
        p = self.params
        r = np.log(close).diff()
        vol = r.rolling(int(p["vol_n"]), min_periods=int(p["vol_n"]) // 2).std()
        parts = []
        for k in ("lb_fast", "lb_mid", "lb_slow"):
            n = int(p[k])
            parts.append((np.log(close) - np.log(close.shift(n))) / (vol * np.sqrt(n)))
        return pd.concat(parts, axis=1).clip(-3, 3).mean(axis=1)

    def signals(self, df: pd.DataFrame, ctx: pd.DataFrame) -> pd.DataFrame:
        p = self.params
        out = self.empty(df)
        z = self.score(df["close"])
        a = ind.atr(df, int(p["atr_n"]))
        state = np.where(z > p["entry_z"], 1, np.where(z < -p["entry_z"], -1, 0))
        state = pd.Series(state, index=df.index).replace(0, np.nan).ffill().fillna(0)
        flip = state.ne(state.shift(1)) & state.ne(0)
        if p["rearm_bars"]:
            run_id = flip.cumsum()
            age = state.groupby(run_id).cumcount()
            flip |= state.ne(0) & (age > 0) & (age % int(p["rearm_bars"]) == 0)

        r = np.log(df["close"]).diff()
        rv = r.rolling(int(p["vol_n"]), min_periods=int(p["vol_n"]) // 2).std()
        size = (rv.rolling(1000, min_periods=200).median() * p["vol_target_mult"] / rv).clip(p["size_min"], p["size_max"])

        side = np.where(flip, state, 0).astype(int)
        out["side"] = side
        out["strength"] = np.where(side != 0, np.clip(np.abs(z) / 2, 0.1, 1.0), 0.0)
        out["stop_dist"] = p["stop_atr"] * a
        out["tp_dist"] = 100.0 * a
        out["trail_dist"] = p["trail_atr"] * a
        out["size_mult"] = size.fillna(1.0)
        out.loc[out["side"] == 0, ["stop_dist", "tp_dist", "trail_dist"]] = np.nan
        out.loc[a.isna() | z.isna(), "side"] = 0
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

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.trend_vt.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_HALF = _W33_N("0.5")
_W33_HUNDRED = _W33_N("100")
_W33_MAX_AGE_MS = 3_600_000
_W33_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_MAX_ABS = _W33_N("1e15")  # bound on any parsed number: keeps later arithmetic from overflowing
_W33_MIN_SIZE_MULT = _W33_N("0.15")  # floor of the BOCPD / conformal engines' size multiplier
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

_W33_BOCPD_STATE_MULT = {
    "STABLE": _W33_ONE,
    "TRANSITION_WATCH": _W33_N("0.75"),
    "POST_SHOCK_STABILIZING": _W33_HALF,
    "CHANGEPOINT_TRIGGER": _W33_N("0.25"),
}


def _w33_unc(ctx, name, now_ms, max_age_ms, strict, reasons, veto_on_trigger=False):
    """BOCPD / adaptive-conformal uncertainty sizing (`name` block) -> (multiplier, state). The engine's own
    `recommended_size_multiplier` (bounded [0.15, 1.00]) wins; a bare BOCPD `state` falls back to a fixed
    table. An unknown state or an out-of-range multiplier fails closed; with `veto_on_trigger` a
    CHANGEPOINT_TRIGGER state blocks risk-adding requests."""
    block = _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    state = _w33_get(block, "state")
    state = state.strip().upper() if isinstance(state, str) else None
    mult = _w33_val(_w33_get(block, "recommended_size_multiplier"))
    if mult is None:
        mult = _W33_BOCPD_STATE_MULT.get(state)
    if mult is None or not (_W33_MIN_SIZE_MULT <= mult <= _W33_ONE):
        reasons.append("W33_INVALID_" + name.upper())
        return _W33_ZERO, state
    if veto_on_trigger and state == "CHANGEPOINT_TRIGGER":
        reasons.append("W33_" + name.upper() + "_CHANGEPOINT_TRIGGER")
        return _W33_ZERO, state
    return mult, state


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


def apply_wave33_infra_overlay(sig, df, ctx=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS, size_max=2.0):
    """Opt-in Wave 33 overlay for `TrendVT.signals(df, ctx)` output. Returns a COPY of `sig`.

    `ctx` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `btc_regime` (snapshot) and/or `btc_close` (availability-indexed daily Series): BTC-MA200 LONG throttle;
      * `box_stress`: R2 box-stress throttle (0.75x / 0.50x / 0.25x at 60 / 100 / 130 bp);
      * `conformal`: adaptive-conformal uncertainty. Caps the volatility-target `size_mult` at
        `size_max` x the conformal multiplier (`size_max` is the sleeve's `size_max`, default 2.0);
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes.
    Every live entry's stop is tightened to at most 4 x ATR(20) (the sleeve's 3 x ATR stop is kept). The
    chandelier trail is unchanged. `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) returns the frame
    untouched."""
    _w33_frame_check(sig, df, max_age_ms)
    if isinstance(size_max, bool) or not isinstance(size_max, (int, float)) or not 0.0 < float(size_max) < float("inf"):
        raise ValueError("size_max must be a finite positive number")
    out = sig.copy()
    ctx = {} if ctx is None else ctx
    if _w33_risk_reducing(ctx):
        return _w33_frame_exempt(out)
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, _w33_symbol(None, ctx), now_ms, max_age_ms, strict)
    box_mult, _stress, _tier, _financing = _w33_box(ctx, now_ms, max_age_ms, strict, reasons)
    btc_rows = _w33_btc_rows(out.index, ctx, now_ms, max_age_ms, strict, reasons)
    conformal_mult, _ = _w33_unc(ctx, "conformal", now_ms, max_age_ms, strict, reasons)
    side = out["side"].to_numpy()
    row_mult = np.where(side == 1, btc_rows, 1.0) * float(box_mult)
    size_cap = float(size_max) * float(conformal_mult)
    return _w33_frame_apply(
        out, reasons, row_mult, np.zeros(len(out), dtype=bool), _w33_atr_cap(df), size_cap=size_cap,
    )
