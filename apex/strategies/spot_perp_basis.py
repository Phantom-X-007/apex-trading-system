"""HL_EDGE 146 (Cluster 315): Cross-Sectional Unclamped Perp-Spot Basis Residual (`spot_perp_basis_resid`).

Mathematical Specification
--------------------------
Data contract (daily UTC close, strictly causal at bar t):
  - `P_perp[t, i]` : Binance USDT perp close price (includes delisted coins from `data/universe/*.parquet`).
  - `V_perp[t, i]` : Binance USDT perp daily quote volume (`qvol`).
  - `F_perp[t, i]` : Daily perp funding rate sum (long pays positive; `funding` col in `data/universe`).
  - `P_spot[t, i]` : Matched Binance USDT spot close price (`data/binance_spot/*.parquet`).

Causal multiplier / ticker-collision filter:
  - At bar `t`, compute `raw_basis[t, i] = ln(P_perp[t, i] / P_spot[t, i])`.
  - Coin `i` is scale-matched at bar `t` iff trailing 30-day median `|median_{30d}(raw_basis)| < 0.05`
    (causally excludes `1000PEPEUSDT` vs `PEPEUSDT` or broken ticker collisions without future peeking).

Signal (unclamped basis orthogonalized to clamped trailing funding):
  - Trailing 7-day mean basis:   `b_7[t, i] = mean(raw_basis[t-6 : t+1, i])`
  - Trailing 7-day mean funding: `f_7[t, i] = mean(F_perp[t-6 : t+1, i])`
  - Cross-sectional OLS residual at each bar `t` over eligible liquid coins (`top_n=100`, `vol_floor=$500k`):
      `resid_basis[t, i] = b_7[t, i] - (a_t + beta_t * f_7[t, i])`
    (falls back to cross-sectional demeaned `b_7` if `Var(f_7) < 1e-16`).
  - Signal: `s[t, i] = -resid_basis[t, i]` (long discounted perp vs spot, short rich unclamped basis).
  - Optional `signal_lag` (0 live same-day UTC close; 1 for mandatory 1-day-late stress).

Portfolio Construction:
  - Among eligible scale-matched coins (min 12 active coins, else flat):
      Long top third (`q >= 2/3`), short bottom third (`q <= 1/3`), weighted by inverse 30-day realized vol,
      each side normalized to gross 0.5 (dollar-neutral total gross 1.0 before cap), clipped to `|w_i| <= max_coin (0.05)`,
      re-centered so net = 0, then held in 7-day staggered tranches (1/7 rolling mean -> ~52x/yr turnover ceiling).
  - Execution realism:
      Held weight `w[t-1]` earns `P_perp[t]/P_perp[t-1] - 1` minus `w[t-1] * F_perp[t]` (long pays positive).
      Turnover `|w[t] - w[t-1]|` pays `4.5 bp taker + 2 bp (top 10) / 6 bp (other)` slippage (scaled by `cost_mult`).
      Delisting penalty: `100 bp * |w[t-1]|` if held coin disappears (`P_perp[t]` NaN or <= 0).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Tuple

import numpy as np
import pandas as pd

PERP_TAKER_BP = 4.5
SLIP_LARGE_BP = 2.0
SLIP_SMALL_BP = 6.0
DELIST_PENALTY_BP = 100.0


@dataclass(frozen=True)
class BasisResidConfig:
    basis_window: int = 7
    vol_window: int = 30
    scale_window: int = 30
    scale_max_abs: float = 0.05
    top_n: int = 100
    vol_floor_usd: float = 5e5
    min_coins: int = 12
    max_coin: float = 0.05
    tranches: int = 7
    signal_lag: int = 0
    cost_mult: float = 1.0


def eligible_universe(
    V: pd.DataFrame,
    raw_basis: pd.DataFrame,
    cfg: BasisResidConfig = BasisResidConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Strictly causal liquid + scale-matched mask and top-10 large-cap liquidity tier."""
    v30 = V.rolling(cfg.vol_window, min_periods=10).median()
    ranks = v30.rank(axis=1, ascending=False, method="min")
    med_b = raw_basis.rolling(cfg.scale_window, min_periods=10).median()
    scale_ok = med_b.abs() < cfg.scale_max_abs
    elig = (v30 >= cfg.vol_floor_usd) & (ranks <= cfg.top_n) & scale_ok
    large = ranks <= 10
    return elig.fillna(False), large.fillna(False)


def compute_basis_residual_signal(
    P_perp: pd.DataFrame,
    P_spot: pd.DataFrame,
    V_perp: pd.DataFrame,
    F_perp: pd.DataFrame,
    cfg: BasisResidConfig = BasisResidConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Pure causal computation of `-resid(b_7d ~ f_7d)` across eligible coins.

    Returns `(signal_df, elig_mask, large_mask)`.
    """
    common = P_perp.columns.intersection(P_spot.columns)
    Pp = P_perp[common].astype(float)
    Ps = P_spot[common].reindex(Pp.index).astype(float)
    Vp = V_perp[common].reindex(Pp.index).astype(float)
    Fp = F_perp[common].reindex(Pp.index).astype(float).fillna(0.0)

    ratio = Pp.where(Pp > 0) / Ps.where(Ps > 0)
    raw_basis = np.log(ratio.where(ratio > 0))
    # Clip extreme single-day print outliers causally at ±15% before 7d mean
    raw_basis_c = raw_basis.clip(lower=-0.15, upper=0.15)
    b7 = raw_basis_c.rolling(cfg.basis_window, min_periods=3).mean()
    f7 = Fp.rolling(cfg.basis_window, min_periods=3).mean()

    elig, large = eligible_universe(Vp, raw_basis, cfg)

    b_arr = b7.to_numpy(dtype=float)
    f_arr = f7.to_numpy(dtype=float)
    e_arr = elig.to_numpy(dtype=bool)
    n_rows, n_cols = b_arr.shape
    sig_arr = np.full((n_rows, n_cols), np.nan, dtype=float)

    for i in range(n_rows):
        ok = e_arr[i] & np.isfinite(b_arr[i]) & np.isfinite(f_arr[i])
        if ok.sum() < cfg.min_coins:
            continue
        y = b_arr[i, ok]
        x = f_arr[i, ok]
        xm = x - np.mean(x)
        ym = y - np.mean(y)
        denom = float(np.dot(xm, xm))
        if denom > 1e-16:
            beta = float(np.dot(xm, ym)) / denom
            resid = ym - beta * xm
        else:
            resid = ym
        sig_arr[i, ok] = -resid

    sig = pd.DataFrame(sig_arr, index=Pp.index, columns=common)
    if cfg.signal_lag > 0:
        sig = sig.shift(cfg.signal_lag)
    return sig, elig, large


def build_weights(
    P_perp: pd.DataFrame,
    P_spot: pd.DataFrame,
    V_perp: pd.DataFrame,
    F_perp: pd.DataFrame,
    cfg: BasisResidConfig = BasisResidConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Build strictly causal dollar-neutral, inverse-vol, 5%-capped, 7-tranche target weights."""
    sig, elig, large = compute_basis_residual_signal(P_perp, P_spot, V_perp, F_perp, cfg)
    common = sig.columns
    Pp = P_perp[common].astype(float)
    ret = Pp.pct_change(fill_method=None)
    vol = ret.rolling(cfg.vol_window, min_periods=10).std().clip(lower=0.005)

    s_arr = sig.to_numpy(dtype=float)
    v_arr = vol.to_numpy(dtype=float)
    e_arr = elig.to_numpy(dtype=bool)
    n_rows, n_cols = s_arr.shape
    raw_w = np.zeros((n_rows, n_cols), dtype=float)

    for i in range(n_rows):
        ok = e_arr[i] & np.isfinite(s_arr[i]) & np.isfinite(v_arr[i]) & (v_arr[i] > 0)
        if ok.sum() < cfg.min_coins:
            continue
        idx = np.flatnonzero(ok)
        vals = s_arr[i, idx]
        inv_v = 1.0 / v_arr[i, idx]
        q_lo = np.quantile(vals, 1.0 / 3.0)
        q_hi = np.quantile(vals, 2.0 / 3.0)
        longs = idx[vals >= q_hi]
        shorts = idx[vals <= q_lo]
        if len(longs) < 3 or len(shorts) < 3:
            continue
        w_row = np.zeros(n_cols, dtype=float)
        wl = inv_v[vals >= q_hi]
        ws = inv_v[vals <= q_lo]
        w_row[longs] = 0.5 * wl / np.sum(wl)
        w_row[shorts] = -0.5 * ws / np.sum(ws)
        # Apply exact 5% per-coin cap and maintain dollar neutrality
        w_row = np.clip(w_row, -cfg.max_coin, cfg.max_coin)
        pos_sum = float(w_row[w_row > 0].sum())
        neg_sum = float(-w_row[w_row < 0].sum())
        side_min = min(pos_sum, neg_sum)
        if side_min > 1e-9:
            w_row[w_row > 0] *= side_min / pos_sum
            w_row[w_row < 0] *= side_min / neg_sum
            raw_w[i] = w_row

    w_df = pd.DataFrame(raw_w, index=Pp.index, columns=common)
    if cfg.tranches > 1:
        w_df = w_df.rolling(cfg.tranches, min_periods=1).mean()
    # Final safety clip to max_coin
    w_df = w_df.clip(lower=-cfg.max_coin, upper=cfg.max_coin)
    return w_df, large


def backtest(
    P_perp: pd.DataFrame,
    P_spot: pd.DataFrame,
    V_perp: pd.DataFrame,
    F_perp: pd.DataFrame,
    cfg: BasisResidConfig = BasisResidConfig(),
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Strictly causal backtest returning `(weights_df, bt_df)`."""
    w, large = build_weights(P_perp, P_spot, V_perp, F_perp, cfg)
    common = w.columns
    Pp = P_perp[common].astype(float)
    Fp = F_perp[common].reindex(Pp.index).astype(float).fillna(0.0)

    held = w.shift(1).fillna(0.0)
    turn = w.diff().abs().fillna(w.abs())
    ret = Pp.pct_change(fill_method=None).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)
    fund_pnl = (-held * Fp).sum(axis=1)

    side_bp = pd.DataFrame(
        np.where(large.to_numpy(), SLIP_LARGE_BP, SLIP_SMALL_BP) + PERP_TAKER_BP,
        index=Pp.index,
        columns=common,
    ) * float(cfg.cost_mult)
    cost = (turn * side_bp * 1e-4).sum(axis=1)

    delisted = (held.abs() > 0) & (Pp.isna() | (Pp <= 0))
    dcost = (held.abs().where(delisted, 0.0) * (DELIST_PENALTY_BP * cfg.cost_mult * 1e-4)).sum(axis=1)

    bt = pd.DataFrame(
        {
            "price_pnl": price_pnl,
            "funding_pnl": fund_pnl,
            "cost": cost + dcost,
            "net": price_pnl + fund_pnl - cost - dcost,
            "gross": held.abs().sum(axis=1),
            "turnover": turn.sum(axis=1),
        },
        index=Pp.index,
    )
    return w, bt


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
    """Screen R1/R2 funding versus financing and model the H5/H6 window.

    The carry leg must capture its published settlement. The separate
    hedge clock may coincide (H5) or remain outside the hold (H6).
    Fee-tier volume is rolling 14-day Hyperliquid USD volume.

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
        financing = number("financing_annual_bp")
        funding = number("funding_benefit_annual_bp")
        stress = number("box_stress_bp")
        spot = number("spot_volume_14d_usd", 0)
        perp = number("perp_volume_14d_usd", 0)
        carry_settle = integer("carry_settlement_ms", 0)
        hedge_settle = integer("hedge_settlement_ms", 0)
        end = now_ms + integer("hold_ms", 1)
        captures_carry = now_ms < carry_settle <= end
        hedge_aligned = carry_settle == hedge_settle or end < hedge_settle
        if not captures_carry or not hedge_aligned:
            return {"allowed": False, "reason": "SETTLEMENT_CLOCK"}
        if stress >= 100:
            return {"allowed": False, "reason": "R2_BOX_STRESS"}
        spread = funding - financing
        return {
            "allowed": spread > 200, "reason": "PASS" if spread > 200 else "R1_R2_FINANCING_SPREAD",
            "financing_spread_bp": spread, "fee_tier_volume_usd": perp + 2 * spot,
            "hedge_settles": hedge_settle <= end, "size_multiplier": _wave33_box_multiplier(stress),
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
