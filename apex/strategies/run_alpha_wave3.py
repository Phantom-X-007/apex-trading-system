"""Registered deterministic study runner for Alpha Wave 3: HL_EDGE 149-151 (Clusters 318-320).

Studies:
  - 149 / C318 `carry_maker_bounded`:           Bounded passive ALO execution with hard 15 bp arrival-anchored
                                                adverse-drift abort cap on real Hyperliquid tape.
  - 150 / C319 `funding_dispersion_carry`:      Regime-scaled live-observable (`shift(1)`) lagged Binance carry
                                                that steps to cash when trailing funding spread < cost hurdle.
  - 151 / C320 `low_turnover_xs_vol_carry_blend`: Low-turnover (<20x/yr) netted slow lagged carry + slow 60/120d
                                                vol-managed trend/breakout with strictly causal t-1 vol target,
                                                market vol-spike damping, and iterative drawdown throttle.

Strictly dev-only by default (`--open-holdout` refuses unless every registered dev bar passes and the
single-use HoldoutGuard marker does not yet exist). Read-only access to `--data-root`.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex.strategies import HoldoutGuard, deterministic_perm_seed
from apex.strategies import carry_maker24 as M24
from apex.strategies import carry_maker_bounded as CMB
from apex.strategies import funding_dispersion_carry as FDC
from apex.strategies import low_turnover_blend as LTB
from apex.strategies import portfolio_blender as PB
from apex.strategies.funding_persistence import (
    DELIST_PENALTY_BP,
    PERP_TAKER_BP,
    SLIP_LARGE_BP,
    SLIP_SMALL_BP,
)
from apex.trials import REGISTRY_TRIALS

DEV_CRYPTO_START = pd.Timestamp("2022-03-01")
DEV_CRYPTO_END = pd.Timestamp("2024-12-31")
HOLD_CRYPTO_START = pd.Timestamp("2025-01-01")
HOLD_CRYPTO_END = pd.Timestamp("2026-09-30")

TAPE_COINS: Tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "AAVE", "AVAX", "SUI", "LINK")


def _cut(d: dict, end: pd.Timestamp) -> dict:
    return {k: (v.loc[:end] if isinstance(v, (pd.DataFrame, pd.Series)) else v) for k, v in d.items()}


def _cagr(r: pd.Series, ann_factor: float = 365.0) -> float:
    clean = r.dropna()
    if len(clean) == 0:
        return 0.0
    eq = float((1.0 + clean).prod())
    if eq <= 0.0:
        return -1.0
    return round(eq ** (ann_factor / float(len(clean))) - 1.0, 5)


def _stats_for(net: pd.Series, *, ann_factor: float = 365.0) -> dict:
    st = PB.validate_strategy(net, n_trials=REGISTRY_TRIALS, ann_factor=ann_factor)
    st["cagr"] = _cagr(net, ann_factor=ann_factor)
    return st


def _xs_perm_control_sharpes(
    w_real: pd.DataFrame,
    P: pd.DataFrame,
    F: pd.DataFrame,
    large: pd.DataFrame,
    *,
    tag: str,
    n_draws: int = 50,
    time_shift: bool = False,
) -> Tuple[float, float]:
    """Deterministic permutation control over identical universe, gross, turnover, and costs.

    When `time_shift=True`, applies BOTH a circular time-shift `k in [30, T-30]` AND a cross-sectional
    coin permutation, breaking both market timing and cross-sectional selection while preserving
    exact gross exposure, turnover, and cost drag.
    """
    ret = P.reindex_like(w_real).astype(float).pct_change(fill_method=None).fillna(0.0).to_numpy(dtype=float)
    f_arr = F.reindex_like(w_real).astype(float).fillna(0.0).to_numpy(dtype=float)
    side_bp = np.where(large.reindex_like(w_real).fillna(False).to_numpy(dtype=bool), SLIP_LARGE_BP, SLIP_SMALL_BP) + PERP_TAKER_BP
    w_arr = w_real.to_numpy(dtype=float)
    n_rows, n_cols = w_arr.shape
    if n_rows < 10 or n_cols < 2:
        return 0.0, 0.0

    min_shift = min(30, max(1, n_rows // 6))
    max_shift = max(min_shift + 1, n_rows - min_shift)
    srs: List[float] = []
    for draw in range(n_draws):
        rng = np.random.default_rng(deterministic_perm_seed(tag, draw))
        perm = rng.permutation(n_cols)
        wp = w_arr[:, perm]
        if time_shift:
            shift = int(rng.integers(min_shift, max_shift))
            wp = np.roll(wp, shift, axis=0)
        held = np.vstack([np.zeros((1, n_cols)), wp[:-1]])
        turn = np.abs(np.vstack([wp[:1], np.diff(wp, axis=0)]))
        net = (held * ret).sum(axis=1) + (-held * f_arr).sum(axis=1) - (turn * side_bp * 1e-4).sum(axis=1)
        sd = float(np.std(net, ddof=1))
        srs.append(float(np.mean(net)) / sd * math.sqrt(365.0) if sd > 1e-12 else 0.0)
    return round(float(np.mean(srs)), 4), round(float(np.std(srs, ddof=1)), 4)


def _timing_shift_control_sharpes(
    w_base: pd.DataFrame,
    scale: pd.Series,
    P: pd.DataFrame,
    F: pd.DataFrame,
    large: pd.DataFrame,
    *,
    tag: str,
    no_trade_band: float = 0.0025,
    max_coin: float = 0.05,
    n_draws: int = 50,
) -> Tuple[float, float]:
    """Random-timing scaler control: circularly shifts `scale` across time while keeping real `w_base`."""
    from apex.strategies.regime_overlays import apply_no_trade_band

    s_arr = scale.reindex(w_base.index).fillna(0.0).to_numpy(dtype=float)
    n_rows = len(s_arr)
    if n_rows < 20:
        return 0.0, 0.0
    min_shift = min(30, max(1, n_rows // 6))
    max_shift = max(min_shift + 1, n_rows - min_shift)
    alive = P.reindex_like(w_base).notna() & (P.reindex_like(w_base) > 0.0)
    srs: List[float] = []
    for draw in range(n_draws):
        rng = np.random.default_rng(deterministic_perm_seed(tag, draw))
        shift = int(rng.integers(min_shift, max_shift))
        s_rot = pd.Series(np.roll(s_arr, shift), index=w_base.index)
        w_try = w_base.mul(s_rot, axis=0)
        if no_trade_band > 0.0:
            w_try = apply_no_trade_band(w_try, band=no_trade_band, max_coin=max_coin)
        w_try = w_try.where(alive, 0.0)
        bt = FDC.backtest_weights(w_try, P, F, large, cost_mult=1.0)
        r = bt["net"].to_numpy(dtype=float)
        sd = float(np.std(r, ddof=1))
        srs.append(float(np.mean(r)) / sd * math.sqrt(365.0) if sd > 1e-12 else 0.0)
    return round(float(np.mean(srs)), 4), round(float(np.std(srs, ddof=1)), 4)


# ------------------------------------------------------------------------------------------------ Data loaders (READ-ONLY)
def load_binance_universe(data_root: Path = Path("data")) -> dict:
    """Load full Binance USD-M perp archive (`data_root/universe/*.parquet`, delisted coins included)."""
    u_dir = Path(data_root) / "universe"
    if not u_dir.exists():
        raise FileNotFoundError(f"Binance universe directory not found: {u_dir}")
    pp, vp, fp = {}, {}, {}
    for p in sorted(u_dir.glob("*.parquet")):
        df = pd.read_parquet(p, columns=["close", "qvol", "funding"])
        if len(df) < 35:
            continue
        df.index = pd.to_datetime(df.index).tz_localize(None).normalize()
        df = df[~df.index.duplicated(keep="last")]
        pp[p.stem] = df["close"].astype(float)
        vp[p.stem] = df["qvol"].astype(float)
        fp[p.stem] = df["funding"].astype(float)
    P = pd.DataFrame(pp).sort_index()
    V = pd.DataFrame(vp).reindex_like(P)
    F = pd.DataFrame(fp).reindex_like(P)
    return {"P": P, "V": V, "F": F}


# ------------------------------------------------------------------------------------------------ Study 149 (Cluster 318)
def _merge_coin_events(cb: pd.DataFrame, ct: pd.DataFrame) -> List[M24.TapeEvent]:
    """Merge 1-second BBO quotes and deduplicated trade prints strictly in non-decreasing exchange event time."""
    bbo_ts = cb["time"].to_numpy(dtype=np.int64)
    bbo_bid = cb["bid"].to_numpy(dtype=float)
    bbo_bsz = cb["bid_sz"].to_numpy(dtype=float)
    bbo_ask = cb["ask"].to_numpy(dtype=float)
    bbo_asz = cb["ask_sz"].to_numpy(dtype=float)

    t_ts = ct["time"].to_numpy(dtype=np.int64)
    t_px = ct["px"].to_numpy(dtype=float)
    t_sz = ct["sz"].to_numpy(dtype=float)
    t_sd = np.where(ct["side"].astype(str).str.upper().isin(["B", "BUY"]), 1, -1)

    evs: List[M24.TapeEvent] = []
    bi, ti = 0, 0
    nb, nt = len(bbo_ts), len(t_ts)
    if nb == 0:
        return evs
    # Advance to first valid BBO quote before emitting any trade
    while bi < nb and not (math.isfinite(bbo_bid[bi]) and math.isfinite(bbo_ask[bi]) and bbo_bid[bi] > 0 and bbo_ask[bi] > bbo_bid[bi]):
        bi += 1
    if bi >= nb:
        return evs
    start_ts = bbo_ts[bi]
    while ti < nt and t_ts[ti] < start_ts:
        ti += 1

    cur_b, cur_bs, cur_a, cur_as = bbo_bid[bi], bbo_bsz[bi], bbo_ask[bi], bbo_asz[bi]
    evs.append(M24.TapeEvent(int(bbo_ts[bi]), cur_b, cur_bs, cur_a, cur_as))
    bi += 1

    while bi < nb or ti < nt:
        take_b = bi < nb and (ti >= nt or bbo_ts[bi] <= t_ts[ti])
        if take_b:
            nb_b, nb_bs, nb_a, nb_as = bbo_bid[bi], bbo_bsz[bi], bbo_ask[bi], bbo_asz[bi]
            if math.isfinite(nb_b) and math.isfinite(nb_a) and nb_b > 0 and nb_a > nb_b:
                cur_b, cur_bs, cur_a, cur_as = nb_b, nb_bs, nb_a, nb_as
                evs.append(M24.TapeEvent(int(bbo_ts[bi]), cur_b, cur_bs, cur_a, cur_as))
            bi += 1
        else:
            px, sz = float(t_px[ti]), float(t_sz[ti])
            if math.isfinite(px) and math.isfinite(sz) and px > 0 and sz > 0:
                evs.append(M24.TapeEvent(int(t_ts[ti]), cur_b, cur_bs, cur_a, cur_as, px, sz, int(t_sd[ti])))
            ti += 1
    return evs


def run_carry_maker_bounded(
    tape_root: Path,
    coins: Sequence[str] = TAPE_COINS,
    order_usd: float = 10_000.0,
    cfg: CMB.BoundedMakerConfig = CMB.BoundedMakerConfig(),
) -> dict:
    """HL_EDGE 149 (Cluster 318): Evaluate `carry_maker_bounded` on ALL available real HL tape days."""
    from apex.tape_io import hour_paths, read_path

    tape_root = Path(tape_root)
    bbo_dir = tape_root / "bbo"
    trd_dir = tape_root / "trades"
    if not bbo_dir.exists() or not trd_dir.exists():
        return {"study": "carry_maker_bounded", "cluster": 318, "trials": REGISTRY_TRIALS, "n_windows": 0, "pass": False}

    all_days = sorted(p.name for p in bbo_dir.iterdir() if p.is_dir())
    hours_needed = int(math.ceil(cfg.horizon_s / 3600.0)) + 1  # +1h buffer for 5m post-fill markout
    coin_set = set(coins)
    m24_cfg = M24.Maker24Config(horizon_s=cfg.horizon_s)  # apples-to-apples matched horizon unbounded baseline

    reports: List[dict] = []
    days_used: List[str] = []

    for day in all_days:
        b_paths = hour_paths(tape_root, "bbo", day=day)
        t_paths = hour_paths(tape_root, "trades", day=day)
        b_by_h = {p.name[:2]: p for p in b_paths}
        t_by_h = {p.name[:2]: p for p in t_paths}
        common_h = sorted(set(b_by_h) & set(t_by_h))
        if len(common_h) < int(math.ceil(cfg.horizon_s / 3600.0)):
            continue
        use_h = common_h[:hours_needed]

        bbo_parts, trd_parts = [], []
        for h in use_h:
            try:
                df_b = read_path(b_by_h[h])
                df_b = df_b[df_b["coin"].isin(coin_set)]
                if len(df_b):
                    bbo_parts.append(df_b[["time", "coin", "bid", "bid_sz", "ask", "ask_sz"]])
            except Exception:
                continue
            try:
                df_t = read_path(t_by_h[h])
                df_t = df_t[df_t["coin"].isin(coin_set)]
                if len(df_t):
                    keep_cols = [c for c in ("time", "coin", "side", "px", "sz", "tid") if c in df_t.columns]
                    trd_parts.append(df_t[keep_cols])
            except Exception:
                continue

        if not bbo_parts or not trd_parts:
            continue

        bbo_all = pd.concat(bbo_parts, ignore_index=True)
        trd_all = CMB.dedupe_trades_frame(pd.concat(trd_parts, ignore_index=True))
        day_added = False

        for coin in coins:
            cb = bbo_all[bbo_all["coin"] == coin].sort_values("time", kind="mergesort")
            ct = trd_all[trd_all["coin"] == coin].sort_values("time", kind="mergesort")
            if len(cb) < 100 or len(ct) < 20:
                continue
            evs = _merge_coin_events(cb, ct)
            if len(evs) < 50:
                continue
            mid0 = 0.5 * (evs[0].bid + evs[0].ask)
            if not (math.isfinite(mid0) and mid0 > 0):
                continue
            qty = float(order_usd) / mid0
            for side in (1, -1):
                rep = CMB.simulate_bounded_maker(coin, side, qty, evs, cfg)
                rep_unb = M24.simulate_maker24(coin, side, qty, evs, m24_cfg)
                reports.append({
                    "day": day,
                    "coin": coin,
                    "side": side,
                    "maker_ratio": round(rep.maker_ratio, 4),
                    "reprices": rep.reprices,
                    "aborted": int(rep.aborted),
                    "timed_out": int(rep.timed_out),
                    "passive_is_bp": rep.passive_is_bp,
                    "taker_is_bp": rep.immediate_taker_is_bp,
                    "savings_bp": rep.savings_bp,
                    "adverse_markout_bp": rep.adverse_markout_bp,
                    "exec_time_s": rep.exec_time_s,
                    "unb_savings_bp": rep_unb.savings_bp,
                    "unb_maker_ratio": round(rep_unb.maker_ratio, 4),
                    "unb_reprices": rep_unb.reprices,
                })
                day_added = True
        if day_added:
            days_used.append(day)

    if not reports:
        return {"study": "carry_maker_bounded", "cluster": 318, "trials": REGISTRY_TRIALS, "n_windows": 0, "pass": False}

    df_r = pd.DataFrame(reports)
    sav = df_r["savings_bp"].to_numpy(dtype=float)
    unb_sav = df_r["unb_savings_bp"].to_numpy(dtype=float)
    diff_sav = sav - unb_sav

    mean_sav = float(np.mean(sav))
    sd_sav = float(np.std(sav, ddof=1)) if len(sav) > 1 else 0.0
    t_stat = mean_sav / (sd_sav / math.sqrt(len(sav))) if sd_sav > 1e-12 else 0.0

    unb_mean = float(np.mean(unb_sav))
    unb_sd = float(np.std(unb_sav, ddof=1)) if len(unb_sav) > 1 else 0.0
    unb_t = unb_mean / (unb_sd / math.sqrt(len(unb_sav))) if unb_sd > 1e-12 else 0.0

    diff_mean = float(np.mean(diff_sav))
    diff_sd = float(np.std(diff_sav, ddof=1)) if len(diff_sav) > 1 else 0.0
    diff_t = diff_mean / (diff_sd / math.sqrt(len(diff_sav))) if diff_sd > 1e-12 else 0.0

    boot = CMB.day_clustered_bootstrap_ci(df_r, value_col="savings_bp", day_col="day", n_boot=2000, seed=20261121)
    cvar5 = CMB.tail_cvar_5pct(sav)
    unb_cvar5 = CMB.tail_cvar_5pct(unb_sav)

    buy_sav = float(df_r[df_r["side"] == 1]["savings_bp"].mean())
    sell_sav = float(df_r[df_r["side"] == -1]["savings_bp"].mean())
    mr = float(df_r["maker_ratio"].mean())
    mk = df_r["adverse_markout_bp"].dropna()
    mean_mk = round(float(mk.mean()), 3) if len(mk) else float("nan")

    passed = bool(
        mean_sav > 1.5
        and t_stat >= 2.0
        and boot["ci_low_95"] > 0.0
        and mr >= 0.60
        and buy_sav > 0.0
        and sell_sav > 0.0
        and mean_sav > unb_mean
        and cvar5 > unb_cvar5
    )

    return {
        "study": "carry_maker_bounded",
        "cluster": 318,
        "trials": REGISTRY_TRIALS,
        "days_tested": len(days_used),
        "days_span": f"{days_used[0]}..{days_used[-1]}",
        "n_windows": int(len(df_r)),
        "mean_savings_bp": round(mean_sav, 3),
        "median_savings_bp": round(float(np.median(sav)), 3),
        "sd_savings_bp": round(sd_sav, 3),
        "t_stat": round(t_stat, 3),
        "bootstrap_95ci": boot,
        "cvar_5pct_savings_bp": cvar5,
        "mean_maker_ratio": round(mr, 4),
        "abort_rate": round(float(df_r["aborted"].mean()), 4),
        "timeout_rate": round(float(df_r["timed_out"].mean()), 4),
        "mean_reprices": round(float(df_r["reprices"].mean()), 3),
        "mean_exec_time_s": round(float(df_r["exec_time_s"].mean()), 2),
        "mean_passive_is_bp": round(float(df_r["passive_is_bp"].mean()), 3),
        "mean_taker_is_bp": round(float(df_r["taker_is_bp"].mean()), 3),
        "mean_adverse_markout_5m_bp": mean_mk,
        "buy_mean_savings_bp": round(buy_sav, 3),
        "sell_mean_savings_bp": round(sell_sav, 3),
        "matched_unbounded_maker24": {
            "mean_savings_bp": round(unb_mean, 3),
            "median_savings_bp": round(float(np.median(unb_sav)), 3),
            "t_stat": round(unb_t, 3),
            "cvar_5pct_savings_bp": unb_cvar5,
            "mean_maker_ratio": round(float(df_r["unb_maker_ratio"].mean()), 4),
            "mean_reprices": round(float(df_r["unb_reprices"].mean()), 3),
            "paired_diff_mean_bp": round(diff_mean, 3),
            "paired_diff_t_stat": round(diff_t, 3),
        },
        "pass": passed,
    }


# ------------------------------------------------------------------------------------------------ Study 150 (Cluster 319)
def run_funding_dispersion_carry(
    data: dict,
    *,
    open_holdout: bool = False,
    reports_dir: Path = Path("reports"),
) -> dict:
    """HL_EDGE 150 (Cluster 319): Regime-Scaled Live-Observable Lagged Carry."""
    d_dev = _cut(data, DEV_CRYPTO_END)
    cfg = FDC.DispersionCarryConfig()

    w_base_d, y_ann_d, large_d = FDC.build_base_lagged_carry(d_dev["P"], d_dev["V"], d_dev["F"], cfg)
    w_d, bt_d, scale_d = FDC.backtest(d_dev["P"], d_dev["V"], d_dev["F"], cfg, apply_scaler=True)
    _, bt_d2, _ = FDC.backtest(d_dev["P"], d_dev["V"], d_dev["F"], FDC.DispersionCarryConfig(cost_mult=2.0), apply_scaler=True)
    _, bt_dl, _ = FDC.backtest(d_dev["P"], d_dev["V"], d_dev["F"], FDC.DispersionCarryConfig(signal_lag=1), apply_scaler=True)

    w_u, bt_u, _ = FDC.backtest(d_dev["P"], d_dev["V"], d_dev["F"], cfg, apply_scaler=False)
    _, bt_u2, _ = FDC.backtest(d_dev["P"], d_dev["V"], d_dev["F"], FDC.DispersionCarryConfig(cost_mult=2.0), apply_scaler=False)

    sl = slice(DEV_CRYPTO_START, DEV_CRYPTO_END)
    w_ds, bt_ds, scale_ds = w_d.loc[sl], bt_d.loc[sl], scale_d.loc[sl]
    bt_d2s, bt_dls = bt_d2.loc[sl], bt_dl.loc[sl]
    bt_us, bt_u2s = bt_u.loc[sl], bt_u2.loc[sl]

    st = _stats_for(bt_ds["net"])
    st_2x = _stats_for(bt_d2s["net"])
    st_late = _stats_for(bt_dls["net"])
    st_u = _stats_for(bt_us["net"])
    st_u2 = _stats_for(bt_u2s["net"])

    turn_s = round(float(bt_ds["turnover"].mean() * 365.0), 2)
    turn_u = round(float(bt_us["turnover"].mean() * 365.0), 2)
    turn_red = round((1.0 - turn_s / turn_u) * 100.0, 2) if turn_u > 0 else 0.0

    xs_m, xs_sd = _xs_perm_control_sharpes(
        w_ds, d_dev["P"].loc[sl], d_dev["F"].loc[sl], large_d.loc[sl],
        tag="fdc_xs_dev", n_draws=50, time_shift=False,
    )
    tm_m, tm_sd = _timing_shift_control_sharpes(
        w_base_d.loc[sl], scale_ds, d_dev["P"].loc[sl], d_dev["F"].loc[sl], large_d.loc[sl],
        tag="fdc_tm_dev", no_trade_band=cfg.no_trade_band, max_coin=cfg.max_coin, n_draws=50,
    )

    dev_pass = bool(
        st["sharpe"] >= 0.75
        and st["newey_west_t"] >= 2.0
        and st_2x["sharpe"] > 0.0
        and st_late["sharpe"] > 0.0
        and st["max_dd"] < 0.15
        and st["sharpe"] > st_u["sharpe"]
        and turn_red >= 15.0
        and st["sharpe"] > xs_m + 2.0 * xs_sd
        and st["sharpe"] > tm_m
    )

    out = {
        "study": "funding_dispersion_carry",
        "cluster": 319,
        "trials": REGISTRY_TRIALS,
        "n_coins": int(d_dev["P"].shape[1]),
        "dev": {
            "period": f"{DEV_CRYPTO_START.date()}..{DEV_CRYPTO_END.date()}",
            "stats": st,
            "double_cost_sharpe": st_2x["sharpe"],
            "late_1d_sharpe": st_late["sharpe"],
            "unscaled_stats": st_u,
            "unscaled_double_cost_sharpe": st_u2["sharpe"],
            "sharpe_delta_vs_unscaled": round(st["sharpe"] - st_u["sharpe"], 4),
            "ann_turnover": turn_s,
            "unscaled_ann_turnover": turn_u,
            "turnover_reduction_pct": turn_red,
            "avg_gross": round(float(bt_ds["gross"].mean()), 4),
            "unscaled_avg_gross": round(float(bt_us["gross"].mean()), 4),
            "mean_scale": round(float(scale_ds.mean()), 4),
            "pct_days_in_cash": round(float((scale_ds <= 1e-9).mean() * 100.0), 2),
            "median_ann_spread": round(float(y_ann_d.loc[sl].median()), 4),
            "xs_control_mean": xs_m,
            "xs_control_sd": xs_sd,
            "timing_control_mean": tm_m,
            "timing_control_sd": tm_sd,
            "pass": dev_pass,
        },
        "holdout": None,
    }

    if open_holdout:
        HoldoutGuard(reports_dir / "funding_dispersion_carry_holdout_opened.txt", "funding_dispersion_carry").open_once(dev_pass)
        d_all = _cut(data, HOLD_CRYPTO_END)
        _, bt_h, scale_h = FDC.backtest(d_all["P"], d_all["V"], d_all["F"], cfg, apply_scaler=True)
        _, bt_h2, _ = FDC.backtest(d_all["P"], d_all["V"], d_all["F"], FDC.DispersionCarryConfig(cost_mult=2.0), apply_scaler=True)
        _, bt_hl, _ = FDC.backtest(d_all["P"], d_all["V"], d_all["F"], FDC.DispersionCarryConfig(signal_lag=1), apply_scaler=True)
        _, bt_hu, _ = FDC.backtest(d_all["P"], d_all["V"], d_all["F"], cfg, apply_scaler=False)
        hsl = slice(HOLD_CRYPTO_START, HOLD_CRYPTO_END)
        sh = _stats_for(bt_h.loc[hsl]["net"])
        sh2 = _stats_for(bt_h2.loc[hsl]["net"])
        shl = _stats_for(bt_hl.loc[hsl]["net"])
        shu = _stats_for(bt_hu.loc[hsl]["net"])
        out["holdout"] = {
            "period": f"{HOLD_CRYPTO_START.date()}..{HOLD_CRYPTO_END.date()}",
            "stats": sh,
            "double_cost_sharpe": sh2["sharpe"],
            "late_1d_sharpe": shl["sharpe"],
            "unscaled_stats": shu,
            "ann_turnover": round(float(bt_h.loc[hsl]["turnover"].mean() * 365.0), 2),
            "unscaled_ann_turnover": round(float(bt_hu.loc[hsl]["turnover"].mean() * 365.0), 2),
            "mean_scale": round(float(scale_h.loc[hsl].mean()), 4),
            "pass": bool(sh["sharpe"] >= 0.50 and sh2["sharpe"] > 0.0 and shl["sharpe"] > 0.0 and sh["max_dd"] < 0.15),
        }
    return out


# ------------------------------------------------------------------------------------------------ Study 151 (Cluster 320)
def run_low_turnover_blend(
    data: dict,
    *,
    open_holdout: bool = False,
    reports_dir: Path = Path("reports"),
) -> dict:
    """HL_EDGE 151 (Cluster 320): Low-Turnover Lagged Carry + Slow Vol-Managed Trend/Breakout Netted Book."""
    d_dev = _cut(data, DEV_CRYPTO_END)
    cfg = LTB.LowTurnoverBlendConfig()

    w_d, bt_d, diag_d = LTB.backtest(d_dev["P"], d_dev["V"], d_dev["F"], cfg)
    _, bt_d2, _ = LTB.backtest(d_dev["P"], d_dev["V"], d_dev["F"], LTB.LowTurnoverBlendConfig(cost_mult=2.0))
    _, bt_dl, _ = LTB.backtest(d_dev["P"], d_dev["V"], d_dev["F"], LTB.LowTurnoverBlendConfig(signal_lag=1))

    sl = slice(DEV_CRYPTO_START, DEV_CRYPTO_END)
    w_ds = w_d.loc[sl]
    bt_ds = bt_d.loc[sl]
    bt_d2s = bt_d2.loc[sl]
    bt_dls = bt_dl.loc[sl]

    st = _stats_for(bt_ds["net"])
    st_2x = _stats_for(bt_d2s["net"])
    st_late = _stats_for(bt_dls["net"])

    r_carry = diag_d["bt_carry"]["net"].loc[sl]
    r_trend = diag_d["bt_trend"]["net"].loc[sl]
    st_carry = _stats_for(r_carry)
    st_trend = _stats_for(r_trend)
    sleeve_corr = round(float(r_carry.corr(r_trend)), 4) if (r_carry.std() > 1e-12 and r_trend.std() > 1e-12) else 0.0

    netted_turn_tot = float(bt_ds["turnover"].sum())
    unnetted_turn_tot = float(diag_d["unnetted_turnover"].loc[sl].sum())
    turn_red_pct = round((1.0 - netted_turn_tot / unnetted_turn_tot) * 100.0, 2) if unnetted_turn_tot > 0 else 0.0
    ann_turn = round(float(bt_ds["turnover"].mean() * 365.0), 2)

    ctrl_m, ctrl_sd = _xs_perm_control_sharpes(
        w_ds, d_dev["P"].loc[sl], d_dev["F"].loc[sl], diag_d["large"].loc[sl],
        tag="ltb_matched_dev", n_draws=50, time_shift=True,
    )
    xs_m, xs_sd = _xs_perm_control_sharpes(
        w_ds, d_dev["P"].loc[sl], d_dev["F"].loc[sl], diag_d["large"].loc[sl],
        tag="ltb_xs_dev", n_draws=50, time_shift=False,
    )

    # Purged/embargoed walk-forward fold OOS Sharpes over dev window
    wf_splits = PB.purged_walk_forward_splits(len(bt_ds), train_bars=180, test_bars=120, embargo_bars=14)
    wf_fold_srs = [
        PB.validate_strategy(bt_ds["net"].iloc[list(te)], n_trials=REGISTRY_TRIALS)["sharpe"]
        for _, te in wf_splits
    ]

    stress = PB.stress_destroy(w_ds, d_dev["P"].loc[sl], d_dev["V"].loc[sl], d_dev["F"].loc[sl])

    dev_pass = bool(
        st["sharpe"] >= 0.80
        and st["newey_west_t"] >= 2.0
        and st["max_dd"] <= 0.15
        and ann_turn < 20.0
        and st_2x["sharpe"] > 0.40
        and st_late["sharpe"] > 0.40
        and st["sharpe"] > ctrl_m + 2.0 * ctrl_sd
        and turn_red_pct > 0.0
    )

    out = {
        "study": "low_turnover_xs_vol_carry_blend",
        "cluster": 320,
        "trials": REGISTRY_TRIALS,
        "n_coins": int(d_dev["P"].shape[1]),
        "dev": {
            "period": f"{DEV_CRYPTO_START.date()}..{DEV_CRYPTO_END.date()}",
            "stats": st,
            "double_cost_sharpe": st_2x["sharpe"],
            "late_1d_sharpe": st_late["sharpe"],
            "ann_turnover": ann_turn,
            "unnetted_ann_turnover": round(float(diag_d["unnetted_turnover"].loc[sl].mean() * 365.0), 2),
            "turnover_reduction_pct": turn_red_pct,
            "avg_gross": round(float(bt_ds["gross"].mean()), 4),
            "avg_abs_net": round(float(bt_ds["net_exposure"].abs().mean()), 4),
            "mean_overlay_scale": round(float(diag_d["m_eff"].loc[sl].mean()), 4),
            "min_dd_throttle": round(float(diag_d["m_dd"].loc[sl].min()), 4),
            "sleeve_stats": {
                "slow_carry": {"sharpe": st_carry["sharpe"], "ann_return": st_carry["ann_return"], "max_dd": st_carry["max_dd"], "ann_turnover": round(float(diag_d["bt_carry"]["turnover"].loc[sl].mean() * 365.0), 2)},
                "slow_vol_trend": {"sharpe": st_trend["sharpe"], "ann_return": st_trend["ann_return"], "max_dd": st_trend["max_dd"], "ann_turnover": round(float(diag_d["bt_trend"]["turnover"].loc[sl].mean() * 365.0), 2)},
                "sleeve_corr": sleeve_corr,
            },
            "matched_control_mean": ctrl_m,
            "matched_control_sd": ctrl_sd,
            "xs_control_mean": xs_m,
            "xs_control_sd": xs_sd,
            "purged_wf_fold_sharpes": wf_fold_srs,
            "stress": {k: {"sharpe": v["sharpe"], "max_dd": v["max_dd"], "ann_return": v["ann_return"]} for k, v in stress.items()},
            "pass": dev_pass,
        },
        "holdout": None,
    }

    if open_holdout:
        HoldoutGuard(reports_dir / "low_turnover_xs_vol_carry_blend_holdout_opened.txt", "low_turnover_xs_vol_carry_blend").open_once(dev_pass)
        d_all = _cut(data, HOLD_CRYPTO_END)
        _, bt_h, diag_h = LTB.backtest(d_all["P"], d_all["V"], d_all["F"], cfg)
        _, bt_h2, _ = LTB.backtest(d_all["P"], d_all["V"], d_all["F"], LTB.LowTurnoverBlendConfig(cost_mult=2.0))
        _, bt_hl, _ = LTB.backtest(d_all["P"], d_all["V"], d_all["F"], LTB.LowTurnoverBlendConfig(signal_lag=1))
        hsl = slice(HOLD_CRYPTO_START, HOLD_CRYPTO_END)
        sh = _stats_for(bt_h.loc[hsl]["net"])
        sh2 = _stats_for(bt_h2.loc[hsl]["net"])
        shl = _stats_for(bt_hl.loc[hsl]["net"])
        h_net_t = float(bt_h.loc[hsl]["turnover"].sum())
        h_unn_t = float(diag_h["unnetted_turnover"].loc[hsl].sum())
        out["holdout"] = {
            "period": f"{HOLD_CRYPTO_START.date()}..{HOLD_CRYPTO_END.date()}",
            "stats": sh,
            "double_cost_sharpe": sh2["sharpe"],
            "late_1d_sharpe": shl["sharpe"],
            "ann_turnover": round(float(bt_h.loc[hsl]["turnover"].mean() * 365.0), 2),
            "turnover_reduction_pct": round((1.0 - h_net_t / h_unn_t) * 100.0, 2) if h_unn_t > 0 else 0.0,
            "pass": bool(sh["sharpe"] >= 0.50 and sh2["sharpe"] > 0.0 and shl["sharpe"] > 0.0 and sh["max_dd"] <= 0.15),
        }
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Run registered Alpha Wave 3 studies (HL_EDGE 149-151, dev-only by default).")
    ap.add_argument("--study", choices=["all", "carry_maker_bounded", "funding_dispersion_carry", "low_turnover_xs_vol_carry_blend"], default="all")
    ap.add_argument("--data-root", type=Path, default=Path("data"))
    ap.add_argument("--reports-dir", type=Path, default=Path("reports"))
    ap.add_argument("--open-holdout", action="store_true", help="Open single-use holdout ONLY if every dev bar passes.")
    ap.add_argument("--out", type=Path, default=Path("reports/alpha_wave3_results.json"))
    args = ap.parse_args(argv)

    args.reports_dir.mkdir(parents=True, exist_ok=True)
    res: Dict[str, dict] = {}
    targets = (
        ["carry_maker_bounded", "funding_dispersion_carry", "low_turnover_xs_vol_carry_blend"]
        if args.study == "all"
        else [args.study]
    )

    univ_data: Optional[dict] = None
    for name in targets:
        if name == "carry_maker_bounded":
            res[name] = run_carry_maker_bounded(args.data_root / "hl" / "tape")
        elif name == "funding_dispersion_carry":
            if univ_data is None:
                univ_data = load_binance_universe(args.data_root)
            res[name] = run_funding_dispersion_carry(univ_data, open_holdout=args.open_holdout, reports_dir=args.reports_dir)
        elif name == "low_turnover_xs_vol_carry_blend":
            if univ_data is None:
                univ_data = load_binance_universe(args.data_root)
            res[name] = run_low_turnover_blend(univ_data, open_holdout=args.open_holdout, reports_dir=args.reports_dir)

    txt = json.dumps(res, indent=2, default=str)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(txt, encoding="utf-8")
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
