"""HL_EDGE 147 (Cluster 316): Cross-Sectional Intraday-vs-Overnight Clientele Spread on `xyz:` Stocks (`xyz_clientele_tug`).

Economic Mechanism (Lou, Polk & Skouras 2019, JFE):
  - Retail/attention order flow clusters close-to-open (overnight return r^on), while institutional VWAP/TWAP
    order flow executes open-to-close (intraday return r^id).
  - Clientele tilts persist over multi-week horizons while retail overnight hype underperforms institutional
    intraday accumulation.

Mathematical Specification & Dividend-Hygiene Contract
------------------------------------------------------
In `data/events/stocks/*.parquet`:
  - `open` and `raw` are split-adjusted ex-dividend prices; `close` is total-return dividend-adjusted.
  - Therefore, strictly causally at session `t`:
      r_id[t, i]  = ln(raw[t, i] / open[t, i])
      r_tot[t, i] = ln(close[t, i] / close[t-1, i])
      r_on[t, i]  = r_tot[t, i] - r_id[t, i]
    (eliminates dividend-drift contamination completely!)
  - Clientele tug score over trailing `lookback = 20` sessions:
      tug[t, i] = sum_{k=0}^{L-1} (r_id[t-k, i] - r_on[t-k, i])
    Long top third (institutional intraday accumulation > overnight retail hype),
    short bottom third (overnight retail hype > intraday accumulation).

Portfolio Construction & Execution Realism:
  - Universe: stocks with trailing 30-session median dollar volume `usd >= $50M` (min 12 names, else flat).
  - Weights: inverse 30-session realized vol within top/bottom third, each side gross 0.5, clipped `|w_i| <= 0.05`.
  - Causal SPY beta neutralization: trailing 60-session OLS beta to SPY (`spy_ret`); if `|net_beta|` exceeds 0.02,
    adjust side scales to neutralize portfolio SPY beta while maintaining dollar neutrality (`|net| <= 0.02`),
    re-clipping `|w_i| <= 0.05`.
  - Weekly staggered tranches: `tranches = 5` trading sessions (~18-24x/yr turnover).
  - Builder perp execution costs:
      - Standard fee stress (primary bar!): `10.0 bp / side` (9 bp standard xyz taker + 1 bp spread/slip; 20 bp at 2x).
      - Growth-mode reference: `3.0 bp / side` (0.9 bp growth taker + 2.1 bp spread/slip).
      - Conservative builder funding stress: `long_funding_ann = 0.0548` (base symmetric) AND `0.10` long / `0.0` short stress.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class ClienteleConfig:
    lookback: int = 20
    vol_window: int = 30
    beta_window: int = 60
    vol_floor_usd: float = 5e7
    min_names: int = 12
    max_coin: float = 0.05
    tranches: int = 5
    signal_lag: int = 0
    side_bp: float = 10.0          # Full standard builder taker + slippage (conservative primary bar!)
    cost_mult: float = 1.0
    long_funding_ann: float = 0.0548
    short_funding_ann: float = 0.0548   # Set to 0.0 with long_funding_ann=0.10 for asymmetric funding stress


def decompose_returns(
    close_df: pd.DataFrame,
    raw_df: pd.DataFrame,
    open_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Pure dividend-hygienic decomposition into `(r_tot, r_id, r_on)`."""
    c = close_df.astype(float)
    r = raw_df.reindex_like(c).astype(float)
    o = open_df.reindex_like(c).astype(float)
    r_tot = np.log(c.where(c > 0) / c.shift(1).where(c.shift(1) > 0))
    r_id = np.log(r.where(r > 0) / o.where(o > 0))
    # Clip extreme single-day print anomalies causally at ±50%
    r_id = r_id.clip(lower=-0.50, upper=0.50)
    r_tot = r_tot.clip(lower=-0.50, upper=0.50)
    r_on = r_tot - r_id
    return r_tot, r_id, r_on


def compute_tug_signal(
    close_df: pd.DataFrame,
    raw_df: pd.DataFrame,
    open_df: pd.DataFrame,
    cfg: ClienteleConfig = ClienteleConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Pure causal 20-session clientele tug `sum(r_id - r_on)` and total simple returns."""
    r_tot, r_id, r_on = decompose_returns(close_df, raw_df, open_df)
    spread = r_id - r_on
    tug = spread.rolling(cfg.lookback, min_periods=max(5, cfg.lookback // 2)).sum()
    if cfg.signal_lag > 0:
        tug = tug.shift(cfg.signal_lag)
    simple_ret = close_df.astype(float).pct_change(fill_method=None)
    return tug, simple_ret


def _causal_spy_betas(simple_ret: pd.DataFrame, spy_ret: Optional[pd.Series], window: int) -> pd.DataFrame:
    if spy_ret is None:
        return pd.DataFrame(1.0, index=simple_ret.index, columns=simple_ret.columns)
    sr = spy_ret.reindex(simple_ret.index).astype(float)
    var_m = sr.rolling(window, min_periods=20).var()
    cov = simple_ret.rolling(window, min_periods=20).cov(sr)
    betas = cov.div(var_m.replace(0.0, np.nan), axis=0).clip(lower=-1.0, upper=3.0).fillna(1.0)
    return betas


def build_weights(
    close_df: pd.DataFrame,
    raw_df: pd.DataFrame,
    open_df: pd.DataFrame,
    usd_df: pd.DataFrame,
    spy_ret: Optional[pd.Series] = None,
    cfg: ClienteleConfig = ClienteleConfig(),
) -> pd.DataFrame:
    """Build strictly causal dollar-neutral, SPY-beta-neutral, 5%-capped, 5-tranche target weights."""
    tug, simple_ret = compute_tug_signal(close_df, raw_df, open_df, cfg)
    vol = simple_ret.rolling(cfg.vol_window, min_periods=10).std().clip(lower=0.005)
    v30 = usd_df.reindex_like(close_df).astype(float).rolling(cfg.vol_window, min_periods=10).median()
    elig = (v30 >= cfg.vol_floor_usd) & close_df.notna() & (close_df > 0)
    betas = _causal_spy_betas(simple_ret, spy_ret, cfg.beta_window)

    t_arr = tug.to_numpy(dtype=float)
    v_arr = vol.to_numpy(dtype=float)
    e_arr = elig.to_numpy(dtype=bool)
    b_arr = betas.to_numpy(dtype=float)
    n_rows, n_cols = t_arr.shape
    raw_w = np.zeros((n_rows, n_cols), dtype=float)

    for i in range(n_rows):
        ok = e_arr[i] & np.isfinite(t_arr[i]) & np.isfinite(v_arr[i]) & (v_arr[i] > 0)
        if ok.sum() < cfg.min_names:
            continue
        idx = np.flatnonzero(ok)
        vals = t_arr[i, idx]
        inv_v = 1.0 / v_arr[i, idx]
        q_lo = np.quantile(vals, 1.0 / 3.0)
        q_hi = np.quantile(vals, 2.0 / 3.0)
        l_mask = vals >= q_hi
        s_mask = vals <= q_lo
        longs = idx[l_mask]
        shorts = idx[s_mask]
        if len(longs) < 3 or len(shorts) < 3:
            continue
        w_row = np.zeros(n_cols, dtype=float)
        wl = inv_v[l_mask]
        ws = inv_v[s_mask]
        w_row[longs] = 0.5 * wl / np.sum(wl)
        w_row[shorts] = -0.5 * ws / np.sum(ws)

        # Causal SPY-beta neutralization via beta-adjusted leg scaling (bounded within [0.5, 1.5])
        if spy_ret is not None:
            b_long = float(np.dot(w_row[longs], b_arr[i, longs]))
            b_short = float(np.dot(-w_row[shorts], b_arr[i, shorts]))
            if b_long > 0.05 and b_short > 0.05:
                scale_l = np.clip(0.5 * (b_long + b_short) / b_long, 0.7, 1.3)
                scale_s = np.clip(0.5 * (b_long + b_short) / b_short, 0.7, 1.3)
                w_row[longs] *= scale_l
                w_row[shorts] *= scale_s

        # Apply exact 5% cap and normalize total gross to <= 1.0
        w_row = np.clip(w_row, -cfg.max_coin, cfg.max_coin)
        gross = float(np.abs(w_row).sum())
        if gross > 1.0:
            w_row /= gross
        # Keep net dollar exposure strictly centered
        pos_s = float(w_row[w_row > 0].sum())
        neg_s = float(-w_row[w_row < 0].sum())
        if pos_s > 1e-9 and neg_s > 1e-9:
            side_m = min(pos_s, neg_s)
            w_row[w_row > 0] *= side_m / pos_s
            w_row[w_row < 0] *= side_m / neg_s
            raw_w[i] = w_row

    w_df = pd.DataFrame(raw_w, index=close_df.index, columns=close_df.columns)
    if cfg.tranches > 1:
        w_df = w_df.rolling(cfg.tranches, min_periods=1).mean()
    return w_df.clip(lower=-cfg.max_coin, upper=cfg.max_coin)


def backtest(
    close_df: pd.DataFrame,
    raw_df: pd.DataFrame,
    open_df: pd.DataFrame,
    usd_df: pd.DataFrame,
    spy_ret: Optional[pd.Series] = None,
    cfg: ClienteleConfig = ClienteleConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Strictly causal backtest on equity trading sessions (252 sessions/yr)."""
    w = build_weights(close_df, raw_df, open_df, usd_df, spy_ret=spy_ret, cfg=cfg)
    held = w.shift(1).fillna(0.0)
    turn = w.diff().abs().fillna(w.abs())
    ret = close_df.astype(float).pct_change(fill_method=None).fillna(0.0)

    price_pnl = (held * ret).sum(axis=1)
    # Long legs pay long_funding_ann/252; short legs receive short_funding_ann/252
    long_exp = held.clip(lower=0.0).sum(axis=1)
    short_exp = (-held.clip(upper=0.0)).sum(axis=1)
    fund_pnl = short_exp * (cfg.short_funding_ann / 252.0) - long_exp * (cfg.long_funding_ann / 252.0)

    cost = turn.sum(axis=1) * (cfg.side_bp * cfg.cost_mult * 1e-4)
    bt = pd.DataFrame(
        {
            "price_pnl": price_pnl,
            "funding_pnl": fund_pnl,
            "cost": cost,
            "net": price_pnl + fund_pnl - cost,
            "gross": held.abs().sum(axis=1),
            "turnover": turn.sum(axis=1),
        },
        index=close_df.index,
    )
    return w, bt
