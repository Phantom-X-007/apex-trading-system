"""FramaRegime: a port of FRAMA-V3 (Adaptive Regime FRAMA).

ADX(14) > threshold → trending: follow price vs FRAMA(16).
Otherwise           → ranging : fade Fisher-transform extremes.
Events fire on regime-specific crosses (the EA re-entered every bar while the state held,
which churns; crosses keep the same thesis with discrete, labelable events).

Exits are FRAMA-V3's partial scheme expressed in ATR: TP1 30 %, TP2 30 %, final 40 %,
break-even after TP1, 20 % giveback profit-lock.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..features import indicators as ind
from .base import Alpha, LifecycleConfig


class FramaRegime(Alpha):
    name = "frama_regime"
    regime_affinity = {"trend_up": 1.0, "trend_down": 1.0, "range": 1.0, "chaos": 0.3, "dead": 0.0}

    @classmethod
    def default_params(cls):
        return {"adx_n": 14, "adx_th": 25.0, "frama_n": 16, "fisher_n": 10, "fisher_ob": 1.0, "fisher_os": -1.0,
                "atr_n": 14, "sl_atr": 1.5, "tp_atr": 2.25, "trail_atr": 2.0, "rsi_filter": False, "rsi_n": 14,
                "htf_rule": "1h"}

    def default_lifecycle(self):
        # TP distances relative to tp_dist (=2.25 ATR): 2.25, 3.75, 6.0 ATR → mults 1.0, 1.667, 2.667
        return LifecycleConfig(tp_mults=[1.0, 1.6667, 2.6667], tp_fracs=[0.3, 0.3, 0.4], trail_after_tp=2,
                               breakeven_after_tp=1, profit_lock_giveback=0.2, profit_lock_min_r=1.5,
                               exit_on_opposite=True, structure_exit=False)

    def search_space(self):
        return {"adx_th": (18.0, 35.0, "float"), "frama_n": (8, 40, "int"), "fisher_n": (6, 30, "int"),
                "fisher_ob": (0.6, 2.0, "float"), "sl_atr": (0.8, 3.0, "float"), "tp_atr": (1.0, 4.0, "float"),
                "trail_atr": (1.0, 4.0, "float")}

    def signals(self, df, ctx):
        p = self.params
        out = self.empty(df)
        a, _, _ = ind.adx(df, int(p["adx_n"]))
        f, _ = ind.frama(df, int(p["frama_n"]))
        fi = ind.fisher(df, int(p["fisher_n"]))
        atr = ind.atr_wilder(df, int(p["atr_n"]))
        c = df["close"]
        trending = a > p["adx_th"]
        # higher-timeframe FRAMA confirmation (the EA's placeholder, implemented properly and causally)
        htf = df.resample(p["htf_rule"], label="right", closed="right").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        hf, _ = ind.frama(htf, int(p["frama_n"]))
        htf_up = (htf["close"] > hf).astype(float).reindex(df.index, method="ffill").fillna(0.0) > 0
        htf_dn = (htf["close"] < hf).astype(float).reindex(df.index, method="ffill").fillna(0.0) > 0

        above = c > f
        t_long = trending & above & ~above.shift(1, fill_value=False) & htf_up
        t_short = trending & ~above & above.shift(1, fill_value=False) & htf_dn
        os_ = fi < p["fisher_os"]
        ob_ = fi > p["fisher_ob"]
        r_long = ~trending & os_ & ~os_.shift(1, fill_value=False)
        r_short = ~trending & ob_ & ~ob_.shift(1, fill_value=False)
        if p["rsi_filter"]:
            r = ind.rsi(c, int(p["rsi_n"]))
            t_long &= r > 50
            t_short &= r < 50
        long_ = t_long | r_long
        short = t_short | r_short
        side = np.where(long_, 1, np.where(short, -1, 0))
        out["side"] = side
        out["strength"] = np.where(side != 0, np.where(trending, (a / 50).clip(0, 1), (fi.abs() / 3).clip(0, 1)), 0.0)
        out["stop_dist"] = atr * p["sl_atr"]
        out["tp_dist"] = atr * p["tp_atr"]
        out["trail_dist"] = atr * p["trail_atr"]
        out.loc[out["side"] == 0, ["stop_dist", "tp_dist", "trail_dist"]] = np.nan
        out.loc[atr.isna() | f.isna() | fi.isna(), "side"] = 0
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

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.frama_regime.v1"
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

_W33_POD_MODES = ("STANDALONE", "STACKED_FEDERATED")


def _w33_pod_ticket(ctx, strategy, symbol, side, size, reasons):
    """Pod metadata for the Center Book: `pod_mode` STANDALONE (strictly isolated, default) or
    STACKED_FEDERATED (joins the shared veto bus and internal netting). Metadata only; places nothing."""
    mode = _w33_get(ctx, "pod_mode")
    mode = "STANDALONE" if mode is None else mode
    if not isinstance(mode, str) or mode.strip().upper() not in _W33_POD_MODES:
        reasons.append("W33_INVALID_POD_MODE")
        mode = "STANDALONE"
    mode = mode.strip().upper()
    pod_id = _w33_get(ctx, "pod_id")
    if not isinstance(pod_id, str) or not pod_id.strip() or len(pod_id) > 64:
        pod_id = "POD_" + strategy.upper()
    federated = mode == "STACKED_FEDERATED"
    return {
        "pod_mode": mode,
        "pod_id": pod_id.strip(),
        "strategy": strategy,
        "symbol": symbol,
        "side": side,
        "size_multiplier": size,
        "center_book_eligible": federated,
        "veto_bus_member": federated,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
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


def apply_wave33_infra_overlay(sig, df, ctx=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for `FramaRegime.signals(df, ctx)` output. Returns a COPY of `sig`.

    `ctx` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `bocpd` and `conformal`: regime fusion. The size multiplier is the SMALLER of the BOCPD changepoint
        multiplier and the adaptive-conformal multiplier (uncertainty is not double-counted);
      * `box_stress`: R2 box-stress throttle (0.75x / 0.50x / 0.25x at 60 / 100 / 130 bp);
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes;
      * `pod_mode` (STANDALONE default | STACKED_FEDERATED), `pod_id`, `symbol`: Center Book pod ticket, written to
        `frame.attrs["wave33_overlay"]["pod_ticket"]` and the `w33_pod_mode` column. A STANDALONE pod stays
        strictly isolated; a STACKED_FEDERATED one is Center Book / veto-bus eligible.
    FRAMA keeps its own ATR stops. `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) returns the
    frame untouched."""
    _w33_frame_check(sig, df, max_age_ms)
    out = sig.copy()
    ctx = {} if ctx is None else ctx
    if _w33_risk_reducing(ctx):
        return _w33_frame_exempt(out)
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    symbol = _w33_symbol(None, ctx)
    reasons = _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    bocpd_mult, bocpd_state = _w33_unc(ctx, "bocpd", now_ms, max_age_ms, strict, reasons)
    conformal_mult, _ = _w33_unc(ctx, "conformal", now_ms, max_age_ms, strict, reasons)
    box_mult, _stress, _tier, _financing = _w33_box(ctx, now_ms, max_age_ms, strict, reasons)
    fused = min(bocpd_mult, conformal_mult) * box_mult
    ticket = _w33_pod_ticket(ctx, "frama_regime", symbol, None, fused, reasons)
    out = _w33_frame_apply(
        out, reasons, np.full(len(out), float(fused)), np.zeros(len(out), dtype=bool),
        extra={"pod_ticket": ticket, "bocpd_state": bocpd_state},
    )
    out["w33_pod_mode"] = np.where(out["w33_blocked"].to_numpy() | (out["side"].to_numpy() == 0), "", ticket["pod_mode"])
    return out
