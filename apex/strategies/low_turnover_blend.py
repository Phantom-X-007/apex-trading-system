"""HL_EDGE 151 (Cluster 320): Low-Turnover Lagged Carry + Slow Vol-Managed Trend/Breakout Netted Book (`low_turnover_xs_vol_carry_blend`).

Mathematical Specification
--------------------------
Addresses the exact bottlenecks of Wave 1 `core_netted_combo` (HL_EDGE 144: dev SR 0.7908,
2x-cost SR 0.5325, DD 16.07% vs <15%, high carry/mom turnover):

  1. Sleeve A — Slow Live-Observable Carry (`build_slow_carry_weights`):
       - 14-day rolling mean of 1-day-lagged Binance funding (`F.shift(1 + signal_lag)`).
       - Top/bottom third on trailing 30d median-volume top-50 universe (`>= $500k`),
         inverse 30d log-return vol weighted (`0.5` gross/leg), 5% per-coin cap, dollar-neutral,
         smoothed via 14-day causal rolling mean glide.
  2. Sleeve B — Slow Volatility-Managed Trend & Breakout (`build_slow_vol_trend_weights`):
       - Multi-horizon vol-scaled log returns `z_60`, `z_120` (clipped [-2, 2]) and 60d Donchian
         channel position `b_60 in [-1, 1]` (shifted by `signal_lag`).
       - 50% time-series vol-managed trend+breakout (`0.5 * tanh(z_slow) + 0.5 * b_60`, normalized
         by full-universe inverse-vol budget so choppy markets naturally scale toward cash) +
         50% cross-sectional slow 60d/120d dollar-neutral momentum (`top/bottom third`).
       - Clipped to 5% per coin, smoothed via 14-day causal rolling mean glide.
  3. Component C — Strictly Causal `t - 1` Cross-Sleeve Netting & Risk Overlay (`build_blended_weights`):
       - Causal `t - 1` risk-parity sleeve allocation (`alpha_A, alpha_B in [0.25, 0.75]`, 7d EMA).
       - Pre-execution cross-sleeve coin netting: `w_net = alpha_A * w_A + alpha_B * w_B`.
       - Strictly `t - 1` portfolio vol targeting (`target_vol_ann = 0.08`, 30d realized vol, floor 0.04).
       - Strictly `t - 1` market vol-spike de-risking (`mkt_vol_10 / mkt_vol_180 > 1.5`).
       - Strictly `t - 1` iterative drawdown throttle on realized overlay-scaled equity (`5% -> 12%` DD).
       - Scalar deadband (`0.10`), pilot caps (`5%` coin, `2.0x` gross), and final causal `0.40%`
         no-trade band so total annualized turnover stays strictly `< 20x/yr`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Dict, Tuple

import numpy as np
import pandas as pd

from apex.risk_guardrails import enforce_carry_net_caps
from apex.strategies.funding_dispersion_carry import backtest_weights, eligible_universe_median
from apex.strategies.funding_persistence import (
    DELIST_PENALTY_BP,
    PERP_TAKER_BP,
    SLIP_LARGE_BP,
    SLIP_SMALL_BP,
)
from apex.strategies.regime_overlays import apply_no_trade_band


@dataclass(frozen=True)
class LowTurnoverBlendConfig:
    top_n: int = 50
    vol_floor_usd: float = 5e5
    max_coin: float = 0.05
    max_gross: float = 2.0
    max_net_dollar: float = 0.25
    max_net_alts: float = 0.25
    # Sleeve A: slow live-observable carry
    carry_funding_window: int = 14
    carry_funding_min_periods: int = 7
    carry_live_lag: int = 1
    carry_vol_window: int = 30
    carry_glide_days: int = 14
    # Sleeve B: slow vol-managed trend/breakout + slow XS momentum
    trend_fast_d: int = 60
    trend_slow_d: int = 120
    donchian_d: int = 60
    trend_vol_window: int = 30
    trend_xs_weight: float = 0.50
    trend_glide_days: int = 14
    # Component C: strictly causal t-1 risk parity + vol target + vol-spike + DD throttle
    sleeve_vol_window: int = 60
    sleeve_vol_min_periods: int = 20
    sleeve_alloc_ema: int = 7
    min_sleeve_share: float = 0.25
    max_sleeve_share: float = 0.75
    target_vol_ann: float = 0.08
    port_vol_window: int = 30
    port_vol_min_periods: int = 15
    vol_floor_ann: float = 0.04
    mkt_vol_fast: int = 10
    mkt_vol_slow: int = 180
    spike_ratio_thresh: float = 1.5
    spike_min_scale: float = 0.35
    dd_start: float = 0.05
    dd_full: float = 0.12
    dd_min_scale: float = 0.25
    min_port_scale: float = 0.20
    max_port_scale: float = 1.50
    scale_deadband: float = 0.10
    final_no_trade_band: float = 0.004
    cost_mult: float = 1.0
    signal_lag: int = 0


def build_slow_carry_weights(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: LowTurnoverBlendConfig = LowTurnoverBlendConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Sleeve A: strictly causal slow 14d-smoothed live-observable lagged carry with 14d glide."""
    if P.empty:
        return pd.DataFrame(index=P.index, columns=P.columns, dtype=float), pd.DataFrame(False, index=P.index, columns=P.columns)

    elig, large = eligible_universe_median(V, P, top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    total_lag = int(cfg.carry_live_lag) + int(cfg.signal_lag)
    f_obs = F.reindex_like(P).shift(total_lag) if total_lag > 0 else F.reindex_like(P)
    f_slow = f_obs.rolling(cfg.carry_funding_window, min_periods=cfg.carry_funding_min_periods).mean()

    log_ret = np.log(P.where(P > 0)).diff()
    dvol = log_ret.rolling(cfg.carry_vol_window, min_periods=10).std().clip(lower=0.005)

    e_arr = elig.to_numpy(dtype=bool)
    f_arr = f_slow.to_numpy(dtype=float)
    v_arr = dvol.to_numpy(dtype=float)
    cols = list(P.columns)
    n_rows, n_cols = f_arr.shape
    raw_arr = np.zeros((n_rows, n_cols), dtype=float)

    for i in range(n_rows):
        ok = e_arr[i] & np.isfinite(f_arr[i]) & np.isfinite(v_arr[i]) & (v_arr[i] > 0.0)
        idx = np.flatnonzero(ok)
        k = len(idx) // 3
        if k < 3:
            continue
        vals = f_arr[i, idx]
        order = np.argsort(vals, kind="mergesort")
        longs = idx[order[:k]]
        shorts = idx[order[-k:]]
        inv_l = 1.0 / v_arr[i, longs]
        inv_s = 1.0 / v_arr[i, shorts]
        sum_l, sum_s = float(np.sum(inv_l)), float(np.sum(inv_s))
        if sum_l <= 0.0 or sum_s <= 0.0:
            continue

        w_row = np.zeros(n_cols, dtype=float)
        w_row[longs] = np.minimum(cfg.max_coin, 0.5 * inv_l / sum_l)
        w_row[shorts] = -np.minimum(cfg.max_coin, 0.5 * inv_s / sum_s)
        pos_s = float(w_row[w_row > 0].sum())
        neg_s = float(-w_row[w_row < 0].sum())
        sm = min(pos_s, neg_s)
        if sm <= 1e-9:
            continue
        w_row[w_row > 0] *= sm / pos_s
        w_row[w_row < 0] *= sm / neg_s

        nz = np.flatnonzero(np.abs(w_row) > 1e-12)
        w_dict: Dict[str, float] = {cols[j]: float(w_row[j]) for j in nz}
        w_dict, _ = enforce_carry_net_caps(
            w_dict, max_net_dollar=cfg.max_net_dollar, max_net_alts=cfg.max_net_alts
        )
        for j in nz:
            raw_arr[i, j] = w_dict.get(cols[j], 0.0)

    w_df = pd.DataFrame(raw_arr, index=P.index, columns=P.columns)
    if cfg.carry_glide_days > 1:
        w_df = w_df.rolling(cfg.carry_glide_days, min_periods=1).mean()
    alive = P.notna() & (P > 0)
    return w_df.where(alive, 0.0), large


def build_slow_vol_trend_weights(
    P: pd.DataFrame,
    V: pd.DataFrame,
    cfg: LowTurnoverBlendConfig = LowTurnoverBlendConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Sleeve B: strictly causal slow 60d/120d vol-managed trend/breakout (50% TS + 50% XS), 14d glide."""
    if P.empty:
        return pd.DataFrame(index=P.index, columns=P.columns, dtype=float), pd.DataFrame(False, index=P.index, columns=P.columns)

    elig, large = eligible_universe_median(V, P, top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    log_p = np.log(P.where(P > 0))
    log_ret = log_p.diff()
    dvol = log_ret.rolling(cfg.trend_vol_window, min_periods=10).std().clip(lower=0.005)

    z_fast = ((log_p - log_p.shift(cfg.trend_fast_d)) / (dvol * math.sqrt(float(cfg.trend_fast_d)))).clip(-2.0, 2.0)
    z_slow_raw = ((log_p - log_p.shift(cfg.trend_slow_d)) / (dvol * math.sqrt(float(cfg.trend_slow_d)))).clip(-2.0, 2.0)
    # Fall back cleanly to z_fast when a coin has >= 60d but < 120d history
    z_comb = 0.5 * (z_fast + z_slow_raw.where(z_slow_raw.notna(), z_fast))

    hi = P.rolling(cfg.donchian_d, min_periods=max(20, cfg.donchian_d // 2)).max()
    lo = P.rolling(cfg.donchian_d, min_periods=max(20, cfg.donchian_d // 2)).min()
    b_don = (2.0 * (P - lo) / ((hi - lo) + 1e-12) - 1.0).clip(-1.0, 1.0)
    s_ts = (0.5 * np.tanh(z_comb) + 0.5 * b_don).clip(-1.0, 1.0)

    if cfg.signal_lag > 0:
        z_comb = z_comb.shift(cfg.signal_lag)
        s_ts = s_ts.shift(cfg.signal_lag)

    e_arr = elig.to_numpy(dtype=bool)
    z_arr = z_comb.to_numpy(dtype=float)
    ts_arr = s_ts.to_numpy(dtype=float)
    v_arr = dvol.to_numpy(dtype=float)
    n_rows, n_cols = z_arr.shape
    raw_arr = np.zeros((n_rows, n_cols), dtype=float)

    xs_w = float(np.clip(cfg.trend_xs_weight, 0.0, 1.0))
    ts_w = 1.0 - xs_w

    for i in range(n_rows):
        ok = e_arr[i] & np.isfinite(z_arr[i]) & np.isfinite(ts_arr[i]) & np.isfinite(v_arr[i]) & (v_arr[i] > 0.0)
        idx = np.flatnonzero(ok)
        k = len(idx) // 3
        if k < 3:
            continue

        inv_all = 1.0 / v_arr[i, idx]
        inv_sum = float(np.sum(inv_all))
        if inv_sum <= 0.0:
            continue

        w_row = np.zeros(n_cols, dtype=float)

        # 1. Time-series vol-managed trend + Donchian leg (budget = ts_w, naturally de-levers in chop)
        if ts_w > 0.0:
            w_ts = ts_w * ts_arr[i, idx] * (inv_all / inv_sum)
            w_row[idx] += np.clip(w_ts, -cfg.max_coin, cfg.max_coin)

        # 2. Cross-sectional slow momentum leg (budget = xs_w, dollar-neutral)
        if xs_w > 0.0:
            vals = z_arr[i, idx]
            order = np.argsort(vals, kind="mergesort")
            shorts = idx[order[:k]]
            longs = idx[order[-k:]]
            inv_l = 1.0 / v_arr[i, longs]
            inv_s = 1.0 / v_arr[i, shorts]
            sum_l, sum_s = float(np.sum(inv_l)), float(np.sum(inv_s))
            if sum_l > 0.0 and sum_s > 0.0:
                w_xs = np.zeros(n_cols, dtype=float)
                half_xs = 0.5 * xs_w
                w_xs[longs] = np.minimum(cfg.max_coin, half_xs * inv_l / sum_l)
                w_xs[shorts] = -np.minimum(cfg.max_coin, half_xs * inv_s / sum_s)
                pos_s = float(w_xs[w_xs > 0].sum())
                neg_s = float(-w_xs[w_xs < 0].sum())
                sm = min(pos_s, neg_s)
                if sm > 1e-9:
                    w_xs[w_xs > 0] *= sm / pos_s
                    w_xs[w_xs < 0] *= sm / neg_s
                    w_row += w_xs

        raw_arr[i] = np.clip(w_row, -cfg.max_coin, cfg.max_coin)

    w_df = pd.DataFrame(raw_arr, index=P.index, columns=P.columns)
    if cfg.trend_glide_days > 1:
        w_df = w_df.rolling(cfg.trend_glide_days, min_periods=1).mean()
    alive = P.notna() & (P > 0)
    return w_df.where(alive, 0.0), large


def _causal_sleeve_shares(
    r_a: pd.Series,
    r_b: pd.Series,
    cfg: LowTurnoverBlendConfig,
) -> pd.DataFrame:
    """Strictly t-1 causal inverse-volatility risk-parity shares bounded in [min_share, max_share]."""
    ra_lag = r_a.shift(1)
    rb_lag = r_b.shift(1)
    va = ra_lag.rolling(cfg.sleeve_vol_window, min_periods=cfg.sleeve_vol_min_periods).std()
    vb = rb_lag.rolling(cfg.sleeve_vol_window, min_periods=cfg.sleeve_vol_min_periods).std()

    inv_a = (1.0 / va.replace(0.0, np.nan)).where(va > 1e-9)
    inv_b = (1.0 / vb.replace(0.0, np.nan)).where(vb > 1e-9)
    tot = inv_a + inv_b
    raw_a = (inv_a / tot).clip(lower=cfg.min_sleeve_share, upper=cfg.max_sleeve_share).fillna(0.5)
    alpha_a = raw_a.ewm(span=cfg.sleeve_alloc_ema, min_periods=1, adjust=False).mean()
    alpha_a = alpha_a.clip(lower=cfg.min_sleeve_share, upper=cfg.max_sleeve_share)
    alpha_b = 1.0 - alpha_a
    return pd.DataFrame({"slow_carry": alpha_a, "slow_vol_trend": alpha_b}, index=r_a.index)


def _causal_market_vol_spike_scale(
    P: pd.DataFrame,
    elig: pd.DataFrame,
    cfg: LowTurnoverBlendConfig,
) -> pd.Series:
    """Strictly t-1 causal market volatility-spike damping factor in [spike_min_scale, 1.0]."""
    log_ret = np.log(P.where(P > 0)).diff()
    mkt_ret = log_ret.where(elig).mean(axis=1).shift(1)  # strictly through t - 1!
    v_fast = mkt_ret.rolling(cfg.mkt_vol_fast, min_periods=max(5, cfg.mkt_vol_fast // 2)).std()
    v_slow = mkt_ret.rolling(cfg.mkt_vol_slow, min_periods=30).std().replace(0.0, np.nan)
    ratio = (v_fast / v_slow).fillna(1.0)
    thresh = float(cfg.spike_ratio_thresh)
    denom = np.maximum(thresh, ratio.to_numpy(dtype=float))
    scale = np.clip(thresh / denom, cfg.spike_min_scale, 1.0)
    return pd.Series(scale, index=P.index, name="m_spike")


def build_blended_weights(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: LowTurnoverBlendConfig = LowTurnoverBlendConfig(),
) -> Tuple[pd.DataFrame, dict]:
    """Full pure causal pipeline: slow carry + slow vol trend + t-1 risk parity + t-1 vol/spike/DD overlay.

    Returns `(w_final, diagnostics)` where diagnostics includes sleeve weights, causal allocations,
    overlay multipliers, top-10 mask, and apples-to-apples cross-sleeve netting metrics.
    """
    if P.empty:
        empty = pd.DataFrame(index=P.index, columns=P.columns, dtype=float)
        return empty, {}

    elig, large = eligible_universe_median(V, P, top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    w_carry, _ = build_slow_carry_weights(P, V, F, cfg)
    w_trend, _ = build_slow_vol_trend_weights(P, V, cfg)

    # Standalone causal sleeve net returns (for t-1 risk parity allocation)
    bt_carry = backtest_weights(w_carry, P, F, large, cost_mult=cfg.cost_mult)
    bt_trend = backtest_weights(w_trend, P, F, large, cost_mult=cfg.cost_mult)

    alloc = _causal_sleeve_shares(bt_carry["net"], bt_trend["net"], cfg)
    w_net_raw = w_carry.mul(alloc["slow_carry"], axis=0) + w_trend.mul(alloc["slow_vol_trend"], axis=0)

    # Unscaled netted portfolio returns (for strictly t-1 portfolio vol targeting)
    bt_net_raw = backtest_weights(w_net_raw, P, F, large, cost_mult=cfg.cost_mult)
    rv_port_lag = bt_net_raw["net"].shift(1).rolling(
        cfg.port_vol_window, min_periods=cfg.port_vol_min_periods
    ).std() * math.sqrt(365.0)
    eff_vol = rv_port_lag.clip(lower=cfg.vol_floor_ann)
    m_vol = (cfg.target_vol_ann / eff_vol).clip(lower=cfg.min_port_scale, upper=cfg.max_port_scale).fillna(1.0)

    m_spike = _causal_market_vol_spike_scale(P, elig, cfg)

    # Single strictly-causal forward pass combining t-1 drawdown throttle + scalar deadband + caps + final no-trade band
    w_net_arr = w_net_raw.fillna(0.0).to_numpy(dtype=float)
    ret_arr = P.pct_change(fill_method=None).fillna(0.0).to_numpy(dtype=float)
    f_arr = F.reindex_like(P).fillna(0.0).to_numpy(dtype=float)
    alive_arr = (P.notna() & (P > 0.0)).to_numpy(dtype=bool)
    side_bp_arr = (
        np.where(large.to_numpy(dtype=bool), SLIP_LARGE_BP, SLIP_SMALL_BP) + PERP_TAKER_BP
    ) * float(cfg.cost_mult)
    delist_mult = DELIST_PENALTY_BP * float(cfg.cost_mult) * 1e-4

    m_vol_arr = m_vol.to_numpy(dtype=float)
    m_spike_arr = m_spike.to_numpy(dtype=float)
    n_rows, n_cols = w_net_arr.shape

    w_final_arr = np.zeros((n_rows, n_cols), dtype=float)
    m_dd_arr = np.ones(n_rows, dtype=float)
    m_eff_arr = np.ones(n_rows, dtype=float)

    eq_lag = 1.0
    peak_lag = 1.0
    prev_scale = 1.0
    prev_w = np.zeros(n_cols, dtype=float)
    dd_span = max(1e-9, float(cfg.dd_full) - float(cfg.dd_start))
    band = max(0.0, float(cfg.final_no_trade_band))

    for i in range(n_rows):
        # Update lagged realized equity strictly through bar i - 1 (depends ONLY on bars <= i - 1!)
        if i >= 1:
            held_prev = w_final_arr[i - 2] if i >= 2 else np.zeros(n_cols, dtype=float)
            turn_prev = np.abs(w_final_arr[i - 1] - held_prev)
            pnl_prev = float(np.dot(held_prev, ret_arr[i - 1]))
            fund_prev = float(np.dot(-held_prev, f_arr[i - 1]))
            cost_prev = float(np.dot(turn_prev, side_bp_arr[i - 1]) * 1e-4)
            delist_prev = float(np.sum(np.abs(held_prev) * (~alive_arr[i - 1])) * delist_mult)
            net_prev = pnl_prev + fund_prev - cost_prev - delist_prev
            eq_lag = max(1e-9, eq_lag * (1.0 + net_prev))
            if eq_lag > peak_lag:
                peak_lag = eq_lag

        dd_lag = max(0.0, 1.0 - eq_lag / peak_lag) if peak_lag > 0.0 else 0.0
        if dd_lag <= cfg.dd_start:
            m_dd = 1.0
        else:
            frac = (dd_lag - cfg.dd_start) / dd_span
            m_dd = float(np.clip(1.0 - (1.0 - cfg.dd_min_scale) * frac, cfg.dd_min_scale, 1.0))
        m_dd_arr[i] = m_dd

        raw_scale = float(np.clip(m_vol_arr[i] * m_spike_arr[i] * m_dd, cfg.min_port_scale, cfg.max_port_scale))
        if abs(raw_scale - prev_scale) > cfg.scale_deadband or raw_scale <= cfg.min_port_scale + 1e-12:
            cur_scale = raw_scale
        else:
            cur_scale = prev_scale
        prev_scale = cur_scale
        m_eff_arr[i] = cur_scale

        tgt = np.clip(w_net_arr[i] * cur_scale, -cfg.max_coin, cfg.max_coin)
        tgt = np.where(alive_arr[i], tgt, 0.0)
        gross = float(np.sum(np.abs(tgt)))
        if gross > cfg.max_gross and gross > 0.0:
            tgt = tgt * (cfg.max_gross / gross)

        # Causal final no-trade band (exits to 0, delisted coins, and cap breaches always trade)
        if band > 0.0:
            diff = np.abs(tgt - prev_w)
            must_trade = (tgt == 0.0) | (~alive_arr[i]) | (diff > band) | (np.abs(prev_w) > cfg.max_coin + 1e-12)
            cur_w = np.where(must_trade, tgt, prev_w)
        else:
            cur_w = tgt
        cur_w = np.where(alive_arr[i], cur_w, 0.0)
        w_final_arr[i] = cur_w
        prev_w = cur_w

    w_final = pd.DataFrame(w_final_arr, index=P.index, columns=P.columns)
    m_eff = pd.Series(m_eff_arr, index=P.index, name="m_eff")
    m_dd_s = pd.Series(m_dd_arr, index=P.index, name="m_dd")

    # Apples-to-apples unnetted turnover (identical sleeve shares, identical overlay scale, identical band!)
    alive = P.notna() & (P > 0.0)
    w_a_scaled = w_carry.mul(alloc["slow_carry"] * m_eff, axis=0).clip(-cfg.max_coin, cfg.max_coin).where(alive, 0.0)
    w_b_scaled = w_trend.mul(alloc["slow_vol_trend"] * m_eff, axis=0).clip(-cfg.max_coin, cfg.max_coin).where(alive, 0.0)
    if band > 0.0:
        w_a_scaled = apply_no_trade_band(w_a_scaled, band=band, max_coin=cfg.max_coin).where(alive, 0.0)
        w_b_scaled = apply_no_trade_band(w_b_scaled, band=band, max_coin=cfg.max_coin).where(alive, 0.0)
    unnetted_turn = (
        w_a_scaled.diff().abs().fillna(w_a_scaled.abs()).sum(axis=1)
        + w_b_scaled.diff().abs().fillna(w_b_scaled.abs()).sum(axis=1)
    )

    diag = {
        "w_carry": w_carry,
        "w_trend": w_trend,
        "bt_carry": bt_carry,
        "bt_trend": bt_trend,
        "alloc": alloc,
        "m_vol": m_vol,
        "m_spike": m_spike,
        "m_dd": m_dd_s,
        "m_eff": m_eff,
        "large": large,
        "unnetted_turnover": unnetted_turn,
    }
    return w_final, diag


def backtest(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: LowTurnoverBlendConfig = LowTurnoverBlendConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Run full causal low-turnover multi-sleeve netted blend and return `(w_final, bt, diag)`."""
    w_final, diag = build_blended_weights(P, V, F, cfg)
    bt = backtest_weights(w_final, P, F, diag["large"], cost_mult=cfg.cost_mult)
    return w_final, bt, diag


EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
WAVE33_INFRA_UPGRADED = True


def _wave33_box_multiplier(stress_bp: Decimal) -> Decimal:
    """R2 thresholds use the box spread over the Treasury bill rate."""
    if stress_bp >= 130:
        return Decimal("0.25")
    if stress_bp >= 100:
        return Decimal("0.50")
    if stress_bp >= 60:
        return Decimal("0.75")
    return Decimal(1)


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Apply a 4x ATR stop and causal BTC, R2 and BOCPD sizing before crossing.

    ATR is in price units. BTC below MA200 caps exposure at half. The
    tighter BTC/R2 cap is then reduced by the BOCPD break posterior.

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

    try:
        entry = number("entry_px", 0)
        mark = number("mark_px", 0)
        atr = number("atr", 0)
        side = integer("side", -1, 1)
        btc = number("btc_px", 0)
        ma = number("btc_ma200", 0)
        box_stress = number("box_stress_bp")
        shock = number("break_probability", 0, 1)
        desired = number("desired_qty")
        opposing = number("opposing_qty", 0)
        if min(entry, mark, atr, btc, ma) <= 0 or side == 0:
            raise ValueError("prices, ATR and direction")
        stop = entry - side * 4 * atr
        if side * (mark - stop) <= 0:
            return {"allowed": False, "reason": "ATR_STOP", "stop_px": stop}
        if shock == 1:
            return {"allowed": False, "reason": "BOCPD_SHOCK"}
        trend_cap = Decimal("0.5" if btc < ma else "1")
        multiplier = min(trend_cap, _wave33_box_multiplier(box_stress)) * (1 - shock)
        sized = desired * multiplier
        cross = min(abs(sized), opposing)
        return {
            "allowed": True, "reason": "PASS", "stop_px": stop,
            "size_multiplier": multiplier, "cross_qty": cross,
            "external_qty": sized - cross.copy_sign(sized),
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
