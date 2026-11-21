"""Registered deterministic study runner for HL_EDGE 146-148 (Clusters 315-317).

Studies:
  - 146 / C315 `spot_perp_basis_resid`: Unclamped perp-spot basis residualized vs clamped funding (474 Binance coins, 2022-2026).
  - 147 / C316 `xyz_clientele_tug`:     Lou-Polk-Skouras intraday-minus-overnight clientele spread on 70 `xyz:` stocks (2007-2026).
  - 148 / C317 `l1_qp_netted`:          Garleanu-Pedersen L1-cost-penalized Ledoit-Wolf QP vs equal-risk netted carry+unlock baseline.

Enforces single-use HoldoutGuard: locked holdouts open ONCE and ONLY if every registered dev bar passes.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from apex.strategies import HoldoutGuard, deterministic_perm_seed
from apex.strategies import l1_qp_optimizer as QP
from apex.strategies import portfolio_blender as PB
from apex.strategies import regime_overlays as RO
from apex.strategies import spot_perp_basis as SPB
from apex.strategies import xyz_clientele_tug as XCT
from apex.trials import REGISTRY_TRIALS

DEV_CRYPTO_START = pd.Timestamp("2022-03-01")
DEV_CRYPTO_END = pd.Timestamp("2024-12-31")
HOLD_CRYPTO_START = pd.Timestamp("2025-01-01")
HOLD_CRYPTO_END = pd.Timestamp("2026-09-30")

DEV_XYZ_START = pd.Timestamp("2007-01-03")
DEV_XYZ_END = pd.Timestamp("2018-12-31")
HOLD_XYZ_START = pd.Timestamp("2019-01-01")
HOLD_XYZ_END = pd.Timestamp("2026-09-30")


def _cut(d: dict, end: pd.Timestamp) -> dict:
    return {k: (v.loc[:end] if isinstance(v, (pd.DataFrame, pd.Series)) else v) for k, v in d.items()}


def _perm_control_sharpes(
    w_real: pd.DataFrame,
    P: pd.DataFrame,
    F: Optional[pd.DataFrame],
    side_bp: np.ndarray,
    *,
    tag: str,
    ann_factor: float = 365.0,
    n_draws: int = 50,
    long_fund_daily: float = 0.0,
    short_fund_daily: float = 0.0,
) -> Tuple[float, float]:
    """Deterministic cross-sectional weight-permutation control over exact same universe & costs."""
    ret = P.reindex_like(w_real).astype(float).pct_change(fill_method=None).fillna(0.0).to_numpy(dtype=float)
    f_arr = F.reindex_like(w_real).astype(float).fillna(0.0).to_numpy(dtype=float) if F is not None else None
    w_arr = w_real.to_numpy(dtype=float)
    n_rows, n_cols = w_arr.shape
    srs = []
    for draw in range(n_draws):
        rng = np.random.default_rng(deterministic_perm_seed(tag, draw))
        perm = rng.permutation(n_cols)
        wp = w_arr[:, perm]
        held = np.vstack([np.zeros((1, n_cols)), wp[:-1]])
        turn = np.abs(np.vstack([wp[:1], np.diff(wp, axis=0)]))
        price_pnl = (held * ret).sum(axis=1)
        if f_arr is not None:
            fund_pnl = (-held * f_arr).sum(axis=1)
        else:
            fund_pnl = np.maximum(-held, 0.0).sum(axis=1) * short_fund_daily - np.maximum(held, 0.0).sum(axis=1) * long_fund_daily
        cost = (turn * side_bp * 1e-4).sum(axis=1)
        net = price_pnl + fund_pnl - cost
        sd = float(np.std(net, ddof=1))
        srs.append(float(np.mean(net)) / sd * math.sqrt(ann_factor) if sd > 1e-12 else 0.0)
    return round(float(np.mean(srs)), 4), round(float(np.std(srs, ddof=1)), 4)


def _stats_for(net: pd.Series, *, ann_factor: float) -> dict:
    st = PB.validate_strategy(net, n_trials=REGISTRY_TRIALS, ann_factor=ann_factor)
    return st


# ------------------------------------------------------------------------------------------------ loaders (PC data/)
def load_binance_spot_perp(data_root: Path = Path("data")) -> dict:
    """Load overlapping Binance perp (`data/universe`) and spot (`data/binance_spot`) daily panels."""
    u_dir = data_root / "universe"
    s_dir = data_root / "binance_spot"
    u_files = {p.stem: p for p in u_dir.glob("*.parquet")}
    s_files = {p.stem: p for p in s_dir.glob("*.parquet")}
    common = sorted(set(u_files) & set(s_files))
    pp, vp, fp, ps = {}, {}, {}, {}
    for sym in common:
        du = pd.read_parquet(u_files[sym], columns=["close", "qvol", "funding"])
        ds = pd.read_parquet(s_files[sym], columns=["close"])
        if len(du) < 35 or len(ds) < 35:
            continue
        du.index = pd.to_datetime(du.index).tz_localize(None).normalize()
        ds.index = pd.to_datetime(ds.index).tz_localize(None).normalize()
        du = du[~du.index.duplicated(keep="last")]
        ds = ds[~ds.index.duplicated(keep="last")]
        pp[sym] = du["close"]
        vp[sym] = du["qvol"]
        fp[sym] = du["funding"]
        ps[sym] = ds["close"]
    P_perp = pd.DataFrame(pp).sort_index()
    V_perp = pd.DataFrame(vp).reindex_like(P_perp)
    F_perp = pd.DataFrame(fp).reindex_like(P_perp)
    P_spot = pd.DataFrame(ps).reindex(P_perp.index)
    return {"P_perp": P_perp, "V_perp": V_perp, "F_perp": F_perp, "P_spot": P_spot}


def load_xyz_stocks(data_root: Path = Path("data")) -> dict:
    """Load 70 `xyz` single-stock histories (`data/events/stocks`) and SPY daily returns (`data/etf/SPY_D1.csv`)."""
    st_dir = data_root / "events" / "stocks"
    close_d, raw_d, open_d, usd_d = {}, {}, {}, {}
    for p in sorted(st_dir.glob("*.parquet")):
        df = pd.read_parquet(p)
        if not {"close", "raw", "open", "usd"}.issubset(df.columns):
            continue
        if df["open"].notna().sum() < 200 or df["close"].notna().sum() < 200:
            continue
        df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
        df = df[~df.index.duplicated(keep="last")]
        sym = p.stem
        close_d[sym] = df["close"]
        raw_d[sym] = df["raw"]
        open_d[sym] = df["open"]
        usd_d[sym] = df["usd"]
    close_df = pd.DataFrame(close_d).sort_index()
    raw_df = pd.DataFrame(raw_d).reindex_like(close_df)
    open_df = pd.DataFrame(open_d).reindex_like(close_df)
    usd_df = pd.DataFrame(usd_d).reindex_like(close_df)

    spy_path = data_root / "etf" / "SPY_D1.csv"
    spy_ret = None
    if spy_path.exists():
        spy = pd.read_csv(spy_path)
        tcol = "time" if "time" in spy.columns else spy.columns[0]
        spy[tcol] = pd.to_datetime(spy[tcol]).dt.tz_localize(None).dt.normalize()
        spy = spy.drop_duplicates(subset=[tcol], keep="last").set_index(tcol).sort_index()
        spy_ret = spy["close"].astype(float).pct_change(fill_method=None)
    return {"close": close_df, "raw": raw_df, "open": open_df, "usd": usd_df, "spy_ret": spy_ret}


def load_universe_and_unlocks(data_root: Path = Path("data")) -> dict:
    """Load Binance perp universe (`data/universe`) + unlock schedules (`data/unlocks`) for `l1_qp_netted`."""
    u_dir = data_root / "universe"
    un_dir = data_root / "unlocks"
    pp, vp, fp = {}, {}, {}
    for p in sorted(u_dir.glob("*.parquet")):
        df = pd.read_parquet(p, columns=["close", "qvol", "funding"])
        if len(df) < 40:
            continue
        df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
        df = df[~df.index.duplicated(keep="last")]
        pp[p.stem] = df["close"]
        vp[p.stem] = df["qvol"]
        fp[p.stem] = df["funding"]
    P = pd.DataFrame(pp).sort_index()
    V = pd.DataFrame(vp).reindex_like(P)
    F = pd.DataFrame(fp).reindex_like(P)

    # Map unlock coin tickers (e.g. ARB -> ARBUSDT) strictly causally: trailing 30d supply dilution rate
    unlock_rate = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    for p in sorted(un_dir.glob("*.parquet")):
        sym = f"{p.stem}USDT"
        if sym not in P.columns:
            continue
        du = pd.read_parquet(p)
        if "unlocked" not in du.columns or len(du) < 10:
            continue
        du.index = pd.to_datetime(du.index).tz_localize(None).normalize()
        du = du[~du.index.duplicated(keep="last")].sort_index()
        s = du["unlocked"].astype(float).reindex(P.index).ffill()
        # Trailing 30-day supply dilution (past-only: unlocked[t]/unlocked[t-30] - 1)
        dil = (s / s.shift(30).replace(0.0, np.nan) - 1.0).clip(lower=0.0, upper=1.0).fillna(0.0)
        unlock_rate[sym] = dil
    return {"P": P, "V": V, "F": F, "unlock_dil": unlock_rate}


# ------------------------------------------------------------------------------------------------ Study 146 (C315)
def run_spot_perp_basis(data: dict, *, open_holdout: bool = False, reports_dir: Path = Path("reports")) -> dict:
    """HL_EDGE 146 (Cluster 315): Cross-Sectional Unclamped Perp-Spot Basis Residual."""
    d_dev = _cut(data, DEV_CRYPTO_END)
    cfg = SPB.BasisResidConfig()
    w_d, bt_d = SPB.backtest(d_dev["P_perp"], d_dev["P_spot"], d_dev["V_perp"], d_dev["F_perp"], cfg)
    _, bt_d2 = SPB.backtest(d_dev["P_perp"], d_dev["P_spot"], d_dev["V_perp"], d_dev["F_perp"], SPB.BasisResidConfig(cost_mult=2.0))
    _, bt_dl = SPB.backtest(d_dev["P_perp"], d_dev["P_spot"], d_dev["V_perp"], d_dev["F_perp"], SPB.BasisResidConfig(signal_lag=1))

    w_ds = w_d.loc[DEV_CRYPTO_START:DEV_CRYPTO_END]
    bt_ds = bt_d.loc[DEV_CRYPTO_START:DEV_CRYPTO_END]
    bt_d2s = bt_d2.loc[DEV_CRYPTO_START:DEV_CRYPTO_END]
    bt_dls = bt_dl.loc[DEV_CRYPTO_START:DEV_CRYPTO_END]

    st = _stats_for(bt_ds["net"], ann_factor=365.0)
    st_2x = _stats_for(bt_d2s["net"], ann_factor=365.0)
    st_late = _stats_for(bt_dls["net"], ann_factor=365.0)

    _, large_d = SPB.build_weights(d_dev["P_perp"], d_dev["P_spot"], d_dev["V_perp"], d_dev["F_perp"], cfg)
    side_bp_d = np.where(large_d.loc[DEV_CRYPTO_START:DEV_CRYPTO_END].to_numpy(), SPB.SLIP_LARGE_BP, SPB.SLIP_SMALL_BP) + SPB.PERP_TAKER_BP
    ctrl_m, ctrl_sd = _perm_control_sharpes(
        w_ds, d_dev["P_perp"].loc[DEV_CRYPTO_START:DEV_CRYPTO_END], d_dev["F_perp"].loc[DEV_CRYPTO_START:DEV_CRYPTO_END],
        side_bp_d, tag="spb_dev", ann_factor=365.0,
    )

    # Check correlation against simple 7d carry benchmark on identical dev dates
    f7 = d_dev["F_perp"][w_ds.columns].rolling(7, min_periods=3).mean()
    carry_w = (-f7.rank(axis=1, pct=True) + 0.5).div(50.0).clip(-0.05, 0.05).rolling(7, min_periods=1).mean()
    carry_net = (carry_w.shift(1).fillna(0.0) * d_dev["P_perp"][w_ds.columns].pct_change(fill_method=None).fillna(0.0)).sum(axis=1)
    carry_net = carry_net.loc[DEV_CRYPTO_START:DEV_CRYPTO_END]
    corr_carry = round(float(bt_ds["net"].corr(carry_net)), 4) if float(carry_net.std()) > 1e-12 else 0.0

    dev_pass = bool(
        st["sharpe"] >= 0.75
        and st["newey_west_t"] >= 2.0
        and st_2x["sharpe"] > 0.0
        and st_late["sharpe"] > 0.0
        and st["sharpe"] > ctrl_m + 2.0 * ctrl_sd
        and st["max_dd"] < 0.20
        and abs(corr_carry) < 0.40
    )

    out = {
        "study": "spot_perp_basis_resid", "cluster": 315, "trials": REGISTRY_TRIALS,
        "n_coins": int(w_ds.shape[1]),
        "dev": {
            "period": f"{DEV_CRYPTO_START.date()}..{DEV_CRYPTO_END.date()}",
            "stats": st, "double_cost_sharpe": st_2x["sharpe"], "late_1d_sharpe": st_late["sharpe"],
            "control_mean": ctrl_m, "control_sd": ctrl_sd,
            "corr_vs_carry": corr_carry,
            "avg_gross": round(float(bt_ds["gross"].mean()), 4),
            "ann_turnover": round(float(bt_ds["turnover"].mean() * 365.0), 2),
            "pass": dev_pass,
        },
        "holdout": None,
    }
    if open_holdout:
        HoldoutGuard(reports_dir / "spot_perp_basis_resid_holdout_opened.txt", "spot_perp_basis_resid").open_once(dev_pass)
        d_all = _cut(data, HOLD_CRYPTO_END)
        w_h, bt_h = SPB.backtest(d_all["P_perp"], d_all["P_spot"], d_all["V_perp"], d_all["F_perp"], cfg)
        _, bt_h2 = SPB.backtest(d_all["P_perp"], d_all["P_spot"], d_all["V_perp"], d_all["F_perp"], SPB.BasisResidConfig(cost_mult=2.0))
        _, bt_hl = SPB.backtest(d_all["P_perp"], d_all["P_spot"], d_all["V_perp"], d_all["F_perp"], SPB.BasisResidConfig(signal_lag=1))
        bh = bt_h.loc[HOLD_CRYPTO_START:HOLD_CRYPTO_END]
        bh2 = bt_h2.loc[HOLD_CRYPTO_START:HOLD_CRYPTO_END]
        bhl = bt_hl.loc[HOLD_CRYPTO_START:HOLD_CRYPTO_END]
        sh = _stats_for(bh["net"], ann_factor=365.0)
        sh2 = _stats_for(bh2["net"], ann_factor=365.0)
        shl = _stats_for(bhl["net"], ann_factor=365.0)
        out["holdout"] = {
            "period": f"{HOLD_CRYPTO_START.date()}..{HOLD_CRYPTO_END.date()}",
            "stats": sh, "double_cost_sharpe": sh2["sharpe"], "late_1d_sharpe": shl["sharpe"],
            "avg_gross": round(float(bh["gross"].mean()), 4),
            "ann_turnover": round(float(bh["turnover"].mean() * 365.0), 2),
            "pass": bool(sh["sharpe"] >= 0.50 and sh2["sharpe"] > 0.0 and shl["sharpe"] > 0.0 and sh["max_dd"] < 0.20),
        }
    return out


# ------------------------------------------------------------------------------------------------ Study 147 (C316)
def run_xyz_clientele_tug(data: dict, *, open_holdout: bool = False, reports_dir: Path = Path("reports")) -> dict:
    """HL_EDGE 147 (Cluster 316): Lou-Polk-Skouras Intraday-vs-Overnight Clientele Spread on `xyz:` Stocks."""
    d_dev = _cut(data, DEV_XYZ_END)
    cfg_std = XCT.ClienteleConfig(side_bp=10.0)
    w_d, bt_d = XCT.backtest(d_dev["close"], d_dev["raw"], d_dev["open"], d_dev["usd"], spy_ret=d_dev["spy_ret"], cfg=cfg_std)
    _, bt_d2 = XCT.backtest(d_dev["close"], d_dev["raw"], d_dev["open"], d_dev["usd"], spy_ret=d_dev["spy_ret"], cfg=XCT.ClienteleConfig(side_bp=10.0, cost_mult=2.0))
    _, bt_dl = XCT.backtest(d_dev["close"], d_dev["raw"], d_dev["open"], d_dev["usd"], spy_ret=d_dev["spy_ret"], cfg=XCT.ClienteleConfig(side_bp=10.0, signal_lag=1))
    _, bt_dg = XCT.backtest(d_dev["close"], d_dev["raw"], d_dev["open"], d_dev["usd"], spy_ret=d_dev["spy_ret"], cfg=XCT.ClienteleConfig(side_bp=3.0))
    _, bt_df = XCT.backtest(d_dev["close"], d_dev["raw"], d_dev["open"], d_dev["usd"], spy_ret=d_dev["spy_ret"], cfg=XCT.ClienteleConfig(side_bp=10.0, long_funding_ann=0.10, short_funding_ann=0.0))

    w_ds = w_d.loc[DEV_XYZ_START:DEV_XYZ_END]
    bt_ds = bt_d.loc[DEV_XYZ_START:DEV_XYZ_END]
    bt_d2s = bt_d2.loc[DEV_XYZ_START:DEV_XYZ_END]
    bt_dls = bt_dl.loc[DEV_XYZ_START:DEV_XYZ_END]
    bt_dgs = bt_dg.loc[DEV_XYZ_START:DEV_XYZ_END]
    bt_dfs = bt_df.loc[DEV_XYZ_START:DEV_XYZ_END]

    st = _stats_for(bt_ds["net"], ann_factor=252.0)
    st_2x = _stats_for(bt_d2s["net"], ann_factor=252.0)
    st_late = _stats_for(bt_dls["net"], ann_factor=252.0)
    st_growth = _stats_for(bt_dgs["net"], ann_factor=252.0)
    st_fund = _stats_for(bt_dfs["net"], ann_factor=252.0)

    side_bp_arr = np.full(w_ds.shape, cfg_std.side_bp, dtype=float)
    ctrl_m, ctrl_sd = _perm_control_sharpes(
        w_ds, d_dev["close"].loc[DEV_XYZ_START:DEV_XYZ_END], None, side_bp_arr,
        tag="xct_dev", ann_factor=252.0,
        long_fund_daily=cfg_std.long_funding_ann / 252.0,
        short_fund_daily=cfg_std.short_funding_ann / 252.0,
    )

    dev_pass = bool(
        st["sharpe"] >= 0.75
        and st["newey_west_t"] >= 2.0
        and st_2x["sharpe"] > 0.0
        and st_late["sharpe"] > 0.0
        and st["sharpe"] > ctrl_m + 2.0 * ctrl_sd
        and st["max_dd"] < 0.20
    )
    out = {
        "study": "xyz_clientele_tug", "cluster": 316, "trials": REGISTRY_TRIALS,
        "n_stocks": int(w_ds.shape[1]),
        "dev": {
            "period": f"{DEV_XYZ_START.date()}..{DEV_XYZ_END.date()}",
            "stats": st, "double_cost_sharpe": st_2x["sharpe"], "late_1d_sharpe": st_late["sharpe"],
            "growth_3bp_sharpe": st_growth["sharpe"], "asym_funding_10pct_sharpe": st_fund["sharpe"],
            "control_mean": ctrl_m, "control_sd": ctrl_sd,
            "avg_gross": round(float(bt_ds["gross"].mean()), 4),
            "ann_turnover": round(float(bt_ds["turnover"].mean() * 252.0), 2),
            "pass": dev_pass,
        },
        "holdout": None,
    }
    if open_holdout:
        HoldoutGuard(reports_dir / "xyz_clientele_tug_holdout_opened.txt", "xyz_clientele_tug").open_once(dev_pass)
        d_all = _cut(data, HOLD_XYZ_END)
        _, bt_h = XCT.backtest(d_all["close"], d_all["raw"], d_all["open"], d_all["usd"], spy_ret=d_all["spy_ret"], cfg=cfg_std)
        _, bt_h2 = XCT.backtest(d_all["close"], d_all["raw"], d_all["open"], d_all["usd"], spy_ret=d_all["spy_ret"], cfg=XCT.ClienteleConfig(side_bp=10.0, cost_mult=2.0))
        _, bt_hl = XCT.backtest(d_all["close"], d_all["raw"], d_all["open"], d_all["usd"], spy_ret=d_all["spy_ret"], cfg=XCT.ClienteleConfig(side_bp=10.0, signal_lag=1))
        _, bt_hg = XCT.backtest(d_all["close"], d_all["raw"], d_all["open"], d_all["usd"], spy_ret=d_all["spy_ret"], cfg=XCT.ClienteleConfig(side_bp=3.0))
        _, bt_hf = XCT.backtest(d_all["close"], d_all["raw"], d_all["open"], d_all["usd"], spy_ret=d_all["spy_ret"], cfg=XCT.ClienteleConfig(side_bp=10.0, long_funding_ann=0.10, short_funding_ann=0.0))
        bh = bt_h.loc[HOLD_XYZ_START:HOLD_XYZ_END]
        sh = _stats_for(bh["net"], ann_factor=252.0)
        sh2 = _stats_for(bt_h2.loc[HOLD_XYZ_START:HOLD_XYZ_END]["net"], ann_factor=252.0)
        shl = _stats_for(bt_hl.loc[HOLD_XYZ_START:HOLD_XYZ_END]["net"], ann_factor=252.0)
        shg = _stats_for(bt_hg.loc[HOLD_XYZ_START:HOLD_XYZ_END]["net"], ann_factor=252.0)
        shf = _stats_for(bt_hf.loc[HOLD_XYZ_START:HOLD_XYZ_END]["net"], ann_factor=252.0)
        out["holdout"] = {
            "period": f"{HOLD_XYZ_START.date()}..{HOLD_XYZ_END.date()}",
            "stats": sh, "double_cost_sharpe": sh2["sharpe"], "late_1d_sharpe": shl["sharpe"],
            "growth_3bp_sharpe": shg["sharpe"], "asym_funding_10pct_sharpe": shf["sharpe"],
            "avg_gross": round(float(bh["gross"].mean()), 4),
            "ann_turnover": round(float(bh["turnover"].mean() * 252.0), 2),
            "pass": bool(sh["sharpe"] >= 0.50 and sh2["sharpe"] > 0.0 and shl["sharpe"] > 0.0 and shf["sharpe"] > 0.0 and sh["max_dd"] < 0.20),
        }
    return out


# ------------------------------------------------------------------------------------------------ Study 148 (C317)
def _build_carry_unlock_alpha_and_baseline(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, unlock_dil: pd.DataFrame, *, signal_lag: int = 0) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Build strictly causal 50/50 carry + past-dilution alpha AND the matched equal-risk netted baseline."""
    f7 = F.fillna(0.0).rolling(7, min_periods=3).mean()
    # Cross-sectional z-score of -f7 (short high funding, long low funding) and -unlock_dil (short high dilution)
    v30 = V.rolling(30, min_periods=10).median()
    ranks = v30.rank(axis=1, ascending=False, method="min")
    elig = (v30 >= 5e5) & (ranks <= 50) & P.notna() & (P > 0)
    large = (ranks <= 10).fillna(False)

    def _cs_z(df: pd.DataFrame) -> pd.DataFrame:
        m = df.where(elig)
        mu = m.mean(axis=1)
        sd = m.std(axis=1).replace(0.0, np.nan)
        return m.sub(mu, axis=0).div(sd, axis=0).clip(-3.0, 3.0)

    z_carry = _cs_z(-f7)
    z_dil = _cs_z(-unlock_dil).fillna(0.0)
    alpha = (0.7 * z_carry + 0.3 * z_dil).where(elig)
    if signal_lag > 0:
        alpha = alpha.shift(signal_lag)

    # Equal-risk netted baseline: top/bottom third inverse-vol, 5% cap, 7-tranche, 0.25% deadband (exact C190 baseline)
    ret = P.pct_change(fill_method=None)
    vol = ret.rolling(30, min_periods=10).std().clip(lower=0.005)
    a_arr = alpha.to_numpy(dtype=float)
    v_arr = vol.to_numpy(dtype=float)
    e_arr = elig.fillna(False).to_numpy(dtype=bool)
    n_rows, n_cols = a_arr.shape
    base_raw = np.zeros((n_rows, n_cols), dtype=float)
    for i in range(n_rows):
        ok = e_arr[i] & np.isfinite(a_arr[i]) & np.isfinite(v_arr[i])
        if ok.sum() < 12:
            continue
        idx = np.flatnonzero(ok)
        vals = a_arr[i, idx]
        inv_v = 1.0 / v_arr[i, idx]
        q_lo, q_hi = np.quantile(vals, 1.0 / 3.0), np.quantile(vals, 2.0 / 3.0)
        longs, shorts = idx[vals >= q_hi], idx[vals <= q_lo]
        if len(longs) < 3 or len(shorts) < 3:
            continue
        w_row = np.zeros(n_cols, dtype=float)
        wl, ws = inv_v[vals >= q_hi], inv_v[vals <= q_lo]
        w_row[longs] = 0.5 * wl / np.sum(wl)
        w_row[shorts] = -0.5 * ws / np.sum(ws)
        w_row = np.clip(w_row, -0.05, 0.05)
        pos_s, neg_s = float(w_row[w_row > 0].sum()), float(-w_row[w_row < 0].sum())
        sm = min(pos_s, neg_s)
        if sm > 1e-9:
            w_row[w_row > 0] *= sm / pos_s
            w_row[w_row < 0] *= sm / neg_s
            base_raw[i] = w_row
    base_w = pd.DataFrame(base_raw, index=P.index, columns=P.columns).rolling(7, min_periods=1).mean()
    base_w = RO.apply_no_trade_band(base_w, band=0.0025).clip(-0.05, 0.05)
    return alpha, base_w, large


def run_l1_qp_netted(data: dict, *, open_holdout: bool = False, reports_dir: Path = Path("reports")) -> dict:
    """HL_EDGE 148 (Cluster 317): L1-Cost-Penalized Ledoit-Wolf QP vs Equal-Risk Netted Baseline."""
    d_dev = _cut(data, DEV_CRYPTO_END)
    alpha_d, base_w_d, large_d = _build_carry_unlock_alpha_and_baseline(d_dev["P"], d_dev["V"], d_dev["F"], d_dev["unlock_dil"])
    alpha_dl, _, _ = _build_carry_unlock_alpha_and_baseline(d_dev["P"], d_dev["V"], d_dev["F"], d_dev["unlock_dil"], signal_lag=1)

    cfg = QP.QPConfig()
    w_qp_d, large_qp_d = QP.build_qp_weights(alpha_d, d_dev["P"], d_dev["V"], cfg)
    w_qp_dl, _ = QP.build_qp_weights(alpha_dl, d_dev["P"], d_dev["V"], cfg)

    bt_qp = QP.backtest_weights(w_qp_d, d_dev["P"], d_dev["F"], large_qp_d, cost_mult=1.0).loc[DEV_CRYPTO_START:DEV_CRYPTO_END]
    bt_qp2 = QP.backtest_weights(w_qp_d, d_dev["P"], d_dev["F"], large_qp_d, cost_mult=2.0).loc[DEV_CRYPTO_START:DEV_CRYPTO_END]
    bt_qpl = QP.backtest_weights(w_qp_dl, d_dev["P"], d_dev["F"], large_qp_d, cost_mult=1.0).loc[DEV_CRYPTO_START:DEV_CRYPTO_END]
    bt_base = QP.backtest_weights(base_w_d, d_dev["P"], d_dev["F"], large_d, cost_mult=1.0).loc[DEV_CRYPTO_START:DEV_CRYPTO_END]

    st_qp = _stats_for(bt_qp["net"], ann_factor=365.0)
    st_qp2 = _stats_for(bt_qp2["net"], ann_factor=365.0)
    st_qpl = _stats_for(bt_qpl["net"], ann_factor=365.0)
    st_base = _stats_for(bt_base["net"], ann_factor=365.0)

    diff_stats = _stats_for(bt_qp["net"] - bt_base["net"], ann_factor=365.0)
    turn_qp = round(float(bt_qp["turnover"].mean() * 365.0), 2)
    turn_base = round(float(bt_base["turnover"].mean() * 365.0), 2)
    sr_delta = round(st_qp["sharpe"] - st_base["sharpe"], 4)

    dev_pass = bool(
        st_qp["sharpe"] >= 1.50
        and sr_delta >= 0.15
        and st_qp["max_dd"] < min(0.15, st_base["max_dd"])
        and turn_qp < turn_base
        and st_qp2["sharpe"] > 0.0
        and st_qpl["sharpe"] > 0.0
        and diff_stats["newey_west_t"] >= 2.0
    )

    out = {
        "study": "l1_qp_netted", "cluster": 317, "trials": REGISTRY_TRIALS,
        "dev": {
            "period": f"{DEV_CRYPTO_START.date()}..{DEV_CRYPTO_END.date()}",
            "qp_stats": st_qp, "base_stats": st_base,
            "sharpe_delta": sr_delta, "diff_nw_t": diff_stats["newey_west_t"],
            "double_cost_sharpe": st_qp2["sharpe"], "late_1d_sharpe": st_qpl["sharpe"],
            "qp_ann_turnover": turn_qp, "base_ann_turnover": turn_base,
            "turnover_reduction_pct": round((1.0 - turn_qp / turn_base) * 100.0, 2) if turn_base > 0 else 0.0,
            "qp_avg_gross": round(float(bt_qp["gross"].mean()), 4),
            "base_avg_gross": round(float(bt_base["gross"].mean()), 4),
            "pass": dev_pass,
        },
        "holdout": None,
    }
    if open_holdout:
        HoldoutGuard(reports_dir / "l1_qp_netted_holdout_opened.txt", "l1_qp_netted").open_once(dev_pass)
        d_all = _cut(data, HOLD_CRYPTO_END)
        alpha_a, base_w_a, large_a = _build_carry_unlock_alpha_and_baseline(d_all["P"], d_all["V"], d_all["F"], d_all["unlock_dil"])
        alpha_al, _, _ = _build_carry_unlock_alpha_and_baseline(d_all["P"], d_all["V"], d_all["F"], d_all["unlock_dil"], signal_lag=1)
        w_qp_a, large_qp_a = QP.build_qp_weights(alpha_a, d_all["P"], d_all["V"], cfg)
        w_qp_al, _ = QP.build_qp_weights(alpha_al, d_all["P"], d_all["V"], cfg)
        bh = QP.backtest_weights(w_qp_a, d_all["P"], d_all["F"], large_qp_a, cost_mult=1.0).loc[HOLD_CRYPTO_START:HOLD_CRYPTO_END]
        bh2 = QP.backtest_weights(w_qp_a, d_all["P"], d_all["F"], large_qp_a, cost_mult=2.0).loc[HOLD_CRYPTO_START:HOLD_CRYPTO_END]
        bhl = QP.backtest_weights(w_qp_al, d_all["P"], d_all["F"], large_qp_a, cost_mult=1.0).loc[HOLD_CRYPTO_START:HOLD_CRYPTO_END]
        bb = QP.backtest_weights(base_w_a, d_all["P"], d_all["F"], large_a, cost_mult=1.0).loc[HOLD_CRYPTO_START:HOLD_CRYPTO_END]
        sh = _stats_for(bh["net"], ann_factor=365.0)
        sh2 = _stats_for(bh2["net"], ann_factor=365.0)
        shl = _stats_for(bhl["net"], ann_factor=365.0)
        sb = _stats_for(bb["net"], ann_factor=365.0)
        out["holdout"] = {
            "period": f"{HOLD_CRYPTO_START.date()}..{HOLD_CRYPTO_END.date()}",
            "qp_stats": sh, "base_stats": sb,
            "sharpe_delta": round(sh["sharpe"] - sb["sharpe"], 4),
            "double_cost_sharpe": sh2["sharpe"], "late_1d_sharpe": shl["sharpe"],
            "qp_ann_turnover": round(float(bh["turnover"].mean() * 365.0), 2),
            "base_ann_turnover": round(float(bb["turnover"].mean() * 365.0), 2),
            "pass": bool(sh["sharpe"] >= 0.75 and sh["sharpe"] > sb["sharpe"] and sh2["sharpe"] > 0.0 and shl["sharpe"] > 0.0),
        }
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Run registered HL_EDGE 146-148 studies (dev-only by default)")
    ap.add_argument("study", choices=["spot_perp_basis_resid", "xyz_clientele_tug", "l1_qp_netted", "all"])
    ap.add_argument("--data-root", type=Path, default=Path("data"))
    ap.add_argument("--reports-dir", type=Path, default=Path("reports"))
    ap.add_argument("--open-holdout", action="store_true")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    args.reports_dir.mkdir(parents=True, exist_ok=True)
    res: Dict[str, dict] = {}
    targets = ["spot_perp_basis_resid", "xyz_clientele_tug", "l1_qp_netted"] if args.study == "all" else [args.study]
    for name in targets:
        if name == "spot_perp_basis_resid":
            d = load_binance_spot_perp(args.data_root)
            res[name] = run_spot_perp_basis(d, open_holdout=args.open_holdout, reports_dir=args.reports_dir)
        elif name == "xyz_clientele_tug":
            d = load_xyz_stocks(args.data_root)
            res[name] = run_xyz_clientele_tug(d, open_holdout=args.open_holdout, reports_dir=args.reports_dir)
        elif name == "l1_qp_netted":
            d = load_universe_and_unlocks(args.data_root)
            res[name] = run_l1_qp_netted(d, open_holdout=args.open_holdout, reports_dir=args.reports_dir)
    txt = json.dumps(res, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(txt, encoding="utf-8")
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
