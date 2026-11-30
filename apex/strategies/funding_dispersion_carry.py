"""HL_EDGE 150 (Cluster 319): Regime-Scaled Live-Observable Lagged Carry (`funding_dispersion_carry`).

Mathematical Specification
--------------------------
Problem:
  Live-observable carry (`cap_study` HL_EDGE 119: 1-day-lagged 7-day Binance funding `shift(1)`)
  bleeds taker + slippage turnover during compressed funding regimes when cross-sectional
  funding dispersion collapses near Binance's flat +0.01%/8h (+10.95%/yr) floor.

Mechanism (Strictly Causal, Live-Observable):
  At UTC close `t`, using ONLY `P[:t]`, `V[:t]`, and 1-day-lagged funding `F_obs = F.shift(1 + signal_lag)`:
    1. Eligible universe: top 50 liquid coins by trailing 30-day median USD volume (`>= $500k`),
       finite positive close, finite 30-day volatility, and finite 7-day mean `f7_obs`.
    2. Base dollar-neutral lagged carry (`w_base`): short top third / long bottom third by `f7_obs`,
       inverse-vol weighted (`0.5` gross per leg, `1.0x` gross), clipped at `max_coin = 0.05`,
       dollar-neutralized and net-capped, smoothed across a 7-tranche weekday glide.
    3. Cross-sectional funding dispersion yield (annualized at 0.5 gross per leg):
         Y_t = 182.5 * max(0, mean(top_third f7_obs) - mean(bottom_third f7_obs)).
       Smoothed causally via 14-day EMA (`adjust=False`):
         Y_tilde_t = EMA_14(Y_t).
       Mapped smoothly across `[y_floor_ann = 0.06, y_full_ann = 0.18]` (~2x to 6x friction hurdle)
       into `[0.0, 1.0]` with causal hysteresis deadband (`0.15`), so the portfolio steps cleanly
       to cash (`0.0`) when carry dispersion does not clear trading costs without chattering.
    4. Final weights: `apply_no_trade_band(w_base * scale, band=0.0025, max_coin=0.05)` masked to `P > 0`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

from apex.risk_guardrails import enforce_carry_net_caps
from apex.strategies.funding_persistence import (
    DELIST_PENALTY_BP,
    PERP_TAKER_BP,
    SLIP_LARGE_BP,
    SLIP_SMALL_BP,
)
from apex.strategies.regime_overlays import apply_no_trade_band


@dataclass(frozen=True)
class DispersionCarryConfig:
    funding_window: int = 7
    funding_min_periods: int = 5
    live_funding_lag: int = 1        # live-observable 1-day Binance archive lag (cap_study 119)
    vol_window: int = 30
    vol_min_periods: int = 10
    top_n: int = 50
    vol_floor_usd: float = 5e5
    gross_target: float = 1.0
    max_coin: float = 0.05           # mainnet pilot 5% per-coin cap
    max_net_dollar: float = 0.25
    max_net_alts: float = 0.25
    tranches: int = 7
    no_trade_band: float = 0.0025    # PASSED C190 deadband
    spread_ema_span: int = 14
    spread_ema_min_periods: int = 5
    y_floor_ann: float = 0.06        # 6%/yr gross portfolio carry (~2x annual cost hurdle -> 0.0 cash)
    y_full_ann: float = 0.18         # 18%/yr gross portfolio carry (~6x annual cost hurdle -> 1.0 full)
    scale_deadband: float = 0.15     # scalar hysteresis band preventing whole-book micro-churn
    cost_mult: float = 1.0
    signal_lag: int = 0              # 1 for 1d-extra-late stress (total funding lag = 2)


def eligible_universe_median(
    V: pd.DataFrame,
    P: pd.DataFrame,
    *,
    top_n: int = 50,
    floor_usd: float = 5e5,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Strictly causal trailing 30-day median USD volume eligibility and top-10 liquidity tier mask."""
    v30 = V.reindex_like(P).rolling(30, min_periods=10).median()
    ranks = v30.rank(axis=1, ascending=False, method="first")
    alive = P.notna() & (P > 0)
    elig = (v30 >= floor_usd) & (ranks <= top_n) & alive
    large = (v30 >= floor_usd) & (ranks <= 10)
    return elig.fillna(False), large.fillna(False)


def funding_dispersion_scale(
    y_ann: pd.Series,
    cfg: DispersionCarryConfig = DispersionCarryConfig(),
) -> pd.Series:
    """Strictly causal smooth cost-hurdle exposure scaler in [0.0, 1.0] with hysteresis deadband."""
    if y_ann.empty:
        return pd.Series(dtype=float, index=y_ann.index, name="dispersion_scale")
    y_ema = y_ann.astype(float).ewm(
        span=cfg.spread_ema_span,
        min_periods=cfg.spread_ema_min_periods,
        adjust=False,
    ).mean()
    denom = max(1e-9, float(cfg.y_full_ann) - float(cfg.y_floor_ann))
    s_raw = ((y_ema - float(cfg.y_floor_ann)) / denom).clip(lower=0.0, upper=1.0).fillna(0.0)

    raw_arr = s_raw.to_numpy(dtype=float)
    out = np.zeros(len(raw_arr), dtype=float)
    prev = 0.0
    band = max(0.0, float(cfg.scale_deadband))
    for i in range(len(raw_arr)):
        sr = float(raw_arr[i])
        if not math.isfinite(sr) or sr <= 0.0:
            cur = 0.0
        elif sr >= 1.0:
            cur = 1.0
        elif abs(sr - prev) > band:
            cur = sr
        else:
            cur = prev
        out[i] = cur
        prev = cur
    return pd.Series(out, index=y_ann.index, name="dispersion_scale")


def build_base_lagged_carry(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: DispersionCarryConfig = DispersionCarryConfig(),
) -> Tuple[pd.DataFrame, pd.Series, pd.DataFrame]:
    """Compute strictly causal 7-tranche lagged carry weights, annualized spread series, and top-10 mask."""
    if P.empty:
        empty_w = pd.DataFrame(index=P.index, columns=P.columns, dtype=float)
        empty_y = pd.Series(index=P.index, dtype=float, name="y_ann")
        empty_l = pd.DataFrame(False, index=P.index, columns=P.columns)
        return empty_w, empty_y, empty_l

    elig, large = eligible_universe_median(V, P, top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    total_lag = int(cfg.live_funding_lag) + int(cfg.signal_lag)
    f_obs = F.reindex_like(P).shift(total_lag) if total_lag > 0 else F.reindex_like(P)
    f7 = f_obs.rolling(cfg.funding_window, min_periods=cfg.funding_min_periods).mean()

    log_ret = np.log(P.where(P > 0)).diff()
    dvol = log_ret.rolling(cfg.vol_window, min_periods=cfg.vol_min_periods).std().clip(lower=0.005)

    e_arr = elig.to_numpy(dtype=bool)
    f_arr = f7.to_numpy(dtype=float)
    v_arr = dvol.to_numpy(dtype=float)
    cols = list(P.columns)
    n_rows, n_cols = f_arr.shape

    raw_arr = np.zeros((n_rows, n_cols), dtype=float)
    y_ann_arr = np.full(n_rows, np.nan, dtype=float)
    half_gross = 0.5 * float(cfg.gross_target)

    for i in range(n_rows):
        ok = e_arr[i] & np.isfinite(f_arr[i]) & np.isfinite(v_arr[i]) & (v_arr[i] > 0.0)
        idx = np.flatnonzero(ok)
        k = len(idx) // 3
        if k < 3:
            continue
        vals = f_arr[i, idx]
        # Stable sort so ties break deterministically by column index
        order = np.argsort(vals, kind="mergesort")
        long_pos = order[:k]
        short_pos = order[-k:]
        longs = idx[long_pos]
        shorts = idx[short_pos]

        spread_daily = float(np.mean(vals[short_pos]) - np.mean(vals[long_pos]))
        y_ann_arr[i] = max(0.0, 182.5 * spread_daily)

        inv_l = 1.0 / v_arr[i, longs]
        inv_s = 1.0 / v_arr[i, shorts]
        sum_l, sum_s = float(np.sum(inv_l)), float(np.sum(inv_s))
        if sum_l <= 0.0 or sum_s <= 0.0:
            continue

        w_row = np.zeros(n_cols, dtype=float)
        w_row[longs] = np.minimum(cfg.max_coin, half_gross * inv_l / sum_l)
        w_row[shorts] = -np.minimum(cfg.max_coin, half_gross * inv_s / sum_s)

        pos_s = float(w_row[w_row > 0].sum())
        neg_s = float(-w_row[w_row < 0].sum())
        sm = min(pos_s, neg_s)
        if sm <= 1e-9:
            continue
        w_row[w_row > 0] *= sm / pos_s
        w_row[w_row < 0] *= sm / neg_s

        # Enforce net dollar & alt caps via APEX risk guardrails
        nz = np.flatnonzero(np.abs(w_row) > 1e-12)
        w_dict: Dict[str, float] = {cols[j]: float(w_row[j]) for j in nz}
        w_dict, _ = enforce_carry_net_caps(
            w_dict, max_net_dollar=cfg.max_net_dollar, max_net_alts=cfg.max_net_alts
        )
        for j in nz:
            raw_arr[i, j] = w_dict.get(cols[j], 0.0)

    w_raw = pd.DataFrame(raw_arr, index=P.index, columns=P.columns)
    if cfg.tranches > 1:
        parts = []
        for day in range(cfg.tranches):
            mask = pd.Series(w_raw.index.dayofweek == (day % 7), index=w_raw.index)
            parts.append(w_raw.where(mask, np.nan).ffill().fillna(0.0))
        w_base = sum(parts) / float(cfg.tranches)
    else:
        w_base = w_raw

    alive = P.notna() & (P > 0)
    w_base = w_base.where(alive, 0.0)
    y_ann = pd.Series(y_ann_arr, index=P.index, name="y_ann")
    return w_base, y_ann, large


def build_weights(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: DispersionCarryConfig = DispersionCarryConfig(),
    *,
    apply_scaler: bool = True,
) -> Tuple[pd.DataFrame, pd.Series, pd.DataFrame]:
    """Pure causal signal-to-weight function for regime-scaled (or unscaled baseline) lagged carry."""
    w_base, y_ann, large = build_base_lagged_carry(P, V, F, cfg)
    if apply_scaler:
        scale = funding_dispersion_scale(y_ann, cfg)
    else:
        scale = pd.Series(1.0, index=P.index, name="dispersion_scale")
    w_scaled = w_base.mul(scale, axis=0)
    if cfg.no_trade_band > 0:
        w_scaled = apply_no_trade_band(w_scaled, band=cfg.no_trade_band, max_coin=cfg.max_coin)
    alive = P.notna() & (P > 0)
    w_final = w_scaled.where(alive, 0.0)
    return w_final, scale, large


def backtest_weights(
    w: pd.DataFrame,
    P: pd.DataFrame,
    F: pd.DataFrame,
    large: pd.DataFrame,
    *,
    cost_mult: float = 1.0,
) -> pd.DataFrame:
    """Strictly causal daily backtest with realistic HL taker fees, tiered slippage, funding, and delist exit."""
    P_c = P.reindex_like(w)
    F_c = F.reindex_like(w).fillna(0.0)
    large_c = large.reindex_like(w).fillna(False)

    held = w.shift(1).fillna(0.0)
    turnover = w.diff().abs().fillna(w.abs())
    ret = P_c.pct_change(fill_method=None).fillna(0.0)

    price_pnl = (held * ret).sum(axis=1)
    funding_pnl = (-held * F_c).sum(axis=1)

    side_bp = pd.DataFrame(
        np.where(large_c.to_numpy(), SLIP_LARGE_BP, SLIP_SMALL_BP) + PERP_TAKER_BP,
        index=w.index,
        columns=w.columns,
    ) * float(cost_mult)
    trade_cost = (turnover * side_bp * 1e-4).sum(axis=1)

    delisted = (held.abs() > 0.0) & (P_c.isna() | (P_c <= 0.0))
    delist_cost = (held.abs().where(delisted, 0.0) * (DELIST_PENALTY_BP * float(cost_mult) * 1e-4)).sum(axis=1)

    net = price_pnl + funding_pnl - trade_cost - delist_cost
    return pd.DataFrame(
        {
            "price_pnl": price_pnl,
            "funding_pnl": funding_pnl,
            "cost": trade_cost + delist_cost,
            "net": net,
            "gross": held.abs().sum(axis=1),
            "net_exposure": held.sum(axis=1),
            "turnover": turnover.sum(axis=1),
        },
        index=w.index,
    )


def backtest(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: DispersionCarryConfig = DispersionCarryConfig(),
    *,
    apply_scaler: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    """Run full causal build + backtest returning `(weights, bt_frame, scale_series)`."""
    w, scale, large = build_weights(P, V, F, cfg, apply_scaler=apply_scaler)
    bt = backtest_weights(w, P, F, large, cost_mult=cfg.cost_mult)
    return w, bt, scale


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   R2 Box-Stress (>=100/130 bp) Throttle + 4x ATR Stop +
#   Binance Funding Re-Rank + HL ALO Gate + O4 Veto
# ---------------------------------------------------------------------------

_W33_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_W33_D0 = Decimal("0")
_W33_D1 = Decimal("1")
_W33_D2 = Decimal("2")
_W33_Q4 = Decimal("0.0001")
_W33_Q6 = Decimal("0.000001")

_W33_ATR_STOP_MULT_4X = Decimal("4")
_W33_MIN_STOP_PCT = Decimal("0.03")
_W33_MAX_STOP_PCT = Decimal("0.35")
_W33_FALLBACK_STOP_PCT = Decimal("0.20")
_W33_BOX_ELEVATED_BP = Decimal("60")
_W33_BOX_STRESS_BP = Decimal("100")
_W33_BOX_CRISIS_BP = Decimal("130")
_W33_DISPERSION_FLOOR_ANN_BPS = Decimal("600")
_W33_MAX_CANCEL_PRIORITY_RTT_MS = Decimal("40")
_W33_O4_VETO_SCORE = Decimal("0.70")
_W33_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "STOP_EXIT",
    "CLOSE",
    "DELEVER",
    "RISK_REDUCTION",
})


def _w33_dec(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, np.integer)):
        dec = Decimal(int(value))
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {value!r}") from exc
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(repr(fv))
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and dec < _W33_D0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and dec == _W33_D0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return _W33_D0 if dec == _W33_D0 else dec


def _w33_dec_str(val: Decimal, q: Decimal = _W33_Q6) -> str:
    with localcontext(_W33_CTX):
        qv = val.quantize(q, rounding=ROUND_HALF_EVEN)
    if qv == _W33_D0:
        return "0"
    s = format(qv, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _w33_check_clock(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "CLOCK_NOT_SUPPLIED"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
    age_ms = now_ms - telemetry_ts_ms
    if age_ms < 0:
        return False, age_ms, "FUTURE_TELEMETRY_FAIL_CLOSED"
    if age_ms > max_age_ms:
        return False, age_ms, "STALE_TELEMETRY_FAIL_CLOSED"
    return True, age_ms, "FRESH"


def _w33_rerank_binance_funding(coin: str, rates: Mapping[str, Any]) -> Optional[Decimal]:
    cleaned: List[Tuple[str, Decimal]] = []
    for k, v in rates.items():
        sym = str(k or "").strip().upper()
        if sym:
            cleaned.append((sym, _w33_dec(v, f"binance_funding_rates[{sym}]", allow_negative=True)))
    if len(cleaned) < 2:
        return None
    lookup = dict(cleaned)
    sym_t = coin.strip().upper()
    if sym_t not in lookup:
        return None
    rv = lookup[sym_t]
    n = len(cleaned)
    less = sum(1 for _, x in cleaned if x < rv)
    equal = sum(1 for _, x in cleaned if x == rv)
    with localcontext(_W33_CTX):
        midrank = (Decimal(less) + Decimal("0.5") * Decimal(equal - 1)) / Decimal(n - 1)
        return (_W33_D1 - _W33_D2 * midrank).quantize(_W33_Q6, rounding=ROUND_HALF_EVEN)


def apply_wave33_infra_overlay(
    *,
    coin: str,
    side: int,
    entry_px: Any,
    base_notional_usd: Any = Decimal("10000"),
    atr20: Optional[Any] = None,
    box_spread_over_tbill_bp: Optional[Any] = Decimal("30"),
    dispersion_yield_ann_bps: Any = Decimal("1500"),
    binance_funding_rates: Optional[Mapping[str, Any]] = None,
    binance_rank_score: Optional[Any] = None,
    expected_carry_bp: Any = Decimal("12.0"),
    hl_maker_fee_bp: Any = Decimal("1.5"),
    tokyo_rtt_ms: Any = Decimal("12.0"),
    post_only_alo: bool = True,
    o4_manipulation_veto: bool = False,
    o4_manipulation_score: Any = Decimal("0"),
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `funding_dispersion_carry`.

    Enforces:
      - R2 box-stress throttle (>=60 bp 0.75x, >=100 bp 0.50x, >=130 bp 0.25x)
      - 4x ATR(20) stop width & exact stop price
      - Binance cross-venue funding re-rank alignment
      - HL ALO post-only maker cost gate (with cancel-priority RTT check)
      - O4 manipulation veto & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: funding_dispersion_carry refuses live=True")
    if not isinstance(reduce_only, bool) or not isinstance(post_only_alo, bool) or not isinstance(o4_manipulation_veto, bool):
        raise ValueError("reduce_only, post_only_alo, and o4_manipulation_veto must be bool")
    sym = str(coin or "").strip().upper()
    if not sym:
        raise ValueError("coin must be a non-empty string")
    if isinstance(side, bool) or side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")

    px = _w33_dec(entry_px, "entry_px", allow_negative=False, allow_zero=False)
    notional = _w33_dec(base_notional_usd, "base_notional_usd", allow_negative=False)
    atr_d = None if atr20 is None else _w33_dec(atr20, "atr20", allow_negative=False, allow_zero=False)
    box_bp = None if box_spread_over_tbill_bp is None else _w33_dec(box_spread_over_tbill_bp, "box_spread_over_tbill_bp", allow_negative=True)
    disp_ann = _w33_dec(dispersion_yield_ann_bps, "dispersion_yield_ann_bps", allow_negative=False)
    exp_carry = _w33_dec(expected_carry_bp, "expected_carry_bp", allow_negative=True)
    maker_bp = _w33_dec(hl_maker_fee_bp, "hl_maker_fee_bp", allow_negative=False)
    rtt = _w33_dec(tokyo_rtt_ms, "tokyo_rtt_ms", allow_negative=False, allow_zero=False)
    o4_score = _w33_dec(o4_manipulation_score, "o4_manipulation_score", allow_negative=False)
    if o4_score > _W33_D1:
        raise ValueError(f"o4_manipulation_score must be in [0, 1], got {o4_score!r}")

    rank_d: Optional[Decimal] = None
    if binance_rank_score is not None:
        rank_d = _w33_dec(binance_rank_score, "binance_rank_score", allow_negative=True)
        if rank_d < Decimal("-1") or rank_d > _W33_D1:
            raise ValueError(f"binance_rank_score must lie in [-1, 1], got {rank_d!r}")
    elif binance_funding_rates is not None:
        rank_d = _w33_rerank_binance_funding(sym, binance_funding_rates)

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    with localcontext(_W33_CTX):
        if atr_d is None:
            stop_width = _W33_FALLBACK_STOP_PCT
            stop_source = "WARMUP_FALLBACK_20PCT"
        else:
            raw_sw = (_W33_ATR_STOP_MULT_4X * atr_d) / px
            stop_width = max(_W33_MIN_STOP_PCT, min(_W33_MAX_STOP_PCT, raw_sw))
            stop_source = "ATR20_4X"
        stop_px = px * (_W33_D1 - stop_width) if side > 0 else px * (_W33_D1 + stop_width)

        if box_bp is None:
            stress_regime = "MISSING_BOX_STRESS_FAIL_CLOSED"
            stress_mult = Decimal("0.50")
        elif box_bp >= _W33_BOX_CRISIS_BP:
            stress_regime = "CRISIS"
            stress_mult = Decimal("0.25")
        elif box_bp >= _W33_BOX_STRESS_BP:
            stress_regime = "STRESS"
            stress_mult = Decimal("0.50")
        elif box_bp >= _W33_BOX_ELEVATED_BP:
            stress_regime = "ELEVATED"
            stress_mult = Decimal("0.75")
        else:
            stress_regime = "NORMAL"
            stress_mult = _W33_D1

        maker_rt_bp = _W33_D2 * maker_bp
        net_carry_after_alo_bp = exp_carry - maker_rt_bp

    rank_aligned = True if rank_d is None else ((side > 0 and rank_d > _W33_D0) or (side < 0 and rank_d < _W33_D0))
    o4_triggered = bool(o4_manipulation_veto or o4_score >= _W33_O4_VETO_SCORE)
    cancel_priority_ok = bool(post_only_alo and rtt <= _W33_MAX_CANCEL_PRIORITY_RTT_MS)

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if o4_triggered:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")
    if disp_ann < _W33_DISPERSION_FLOOR_ANN_BPS:
        raw_vetoes.append("DISPERSION_YIELD_BELOW_FRICTION_FLOOR")
    if not rank_aligned:
        raw_vetoes.append("BINANCE_FUNDING_RERANK_DISAGREES")
    if not post_only_alo:
        raw_vetoes.append("HL_ALO_POST_ONLY_REQUIRED")
    if rtt > _W33_MAX_CANCEL_PRIORITY_RTT_MS:
        raw_vetoes.append("CANCEL_PRIORITY_RTT_EXCEEDED")
    if net_carry_after_alo_bp <= _W33_D0:
        raw_vetoes.append("CARRY_BELOW_ALO_MAKER_RT_FEE")

    if risk_red:
        allowed = True
        eff_mult = _W33_D1
        tif = "Ioc"
        eff_post_only = False
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult = stress_mult if allowed else _W33_D0
        tif = "Alo"
        eff_post_only = True
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "POST_ALO_DISPERSION_CARRY" if allowed else "BLOCKED_ENTRY"

    with localcontext(_W33_CTX):
        eff_notional = notional * eff_mult

    return {
        "strategy": "funding_dispersion_carry",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "coin": sym,
        "side": int(side),
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "tif": tif,
        "post_only": eff_post_only,
        "box_stress_regime": stress_regime,
        "box_spread_over_tbill_bp": None if box_bp is None else _w33_dec_str(box_bp, _W33_Q4),
        "dispersion_yield_ann_bps": _w33_dec_str(disp_ann, _W33_Q4),
        "stop_source": stop_source,
        "stop_width_pct": _w33_dec_str(stop_width, _W33_Q6),
        "stop_px": _w33_dec_str(stop_px, _W33_Q6),
        "binance_rank_score": None if rank_d is None else _w33_dec_str(rank_d, _W33_Q6),
        "binance_rank_aligned": rank_aligned,
        "cancel_priority_active": cancel_priority_ok,
        "maker_rt_fee_bp": _w33_dec_str(maker_rt_bp, _W33_Q4),
        "net_carry_after_alo_bp": _w33_dec_str(net_carry_after_alo_bp, _W33_Q4),
        "o4_veto_active": o4_triggered,
        "effective_size_mult": _w33_dec_str(eff_mult, _W33_Q4),
        "base_notional_usd": _w33_dec_str(notional, _W33_Q4),
        "effective_notional_usd": _w33_dec_str(eff_notional, _W33_Q4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }
