"""Deterministic, registered study runner for HL_EDGE sections 142-145 (clusters 311-314).

Enforces strict research discipline:
  - Development-only by default (`--open-holdout` required to read any holdout).
  - Single-use `HoldoutGuard` writes `reports/<study>_holdout_opened.txt` BEFORE reading any holdout row
    and refuses if development did not pass OR if the marker already exists.
  - Reports Newey-West HAC t-stat (lag 7), PSR, DSR at `apex.trials.REGISTRY_TRIALS`, double-cost,
    1-day-late, 50-draw shuffled-signal control, and 4-regime hostile stress destruction.
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from apex.strategies import HoldoutGuard, deterministic_perm_seed
from apex.strategies import carry_maker24 as M24
from apex.strategies import funding_persistence as FP
from apex.strategies import orthogonal_factors as OF
from apex.strategies import portfolio_blender as PB
from apex.trials import REGISTRY_TRIALS

DEV_CARRY_START = pd.Timestamp("2024-02-01")
DEV_CARRY_END = pd.Timestamp("2025-11-30")
HOLD_CARRY_START = pd.Timestamp("2025-12-01")

DEV_ORTH_START = pd.Timestamp("2023-06-13")
DEV_ORTH_END = pd.Timestamp("2025-06-30")
HOLD_ORTH_START = pd.Timestamp("2025-07-01")


def _cut(d: dict, end: pd.Timestamp) -> dict:
    return {k: (v.loc[:end] if isinstance(v, pd.DataFrame) else v) for k, v in d.items()}


def _shuffled_control_sharpes(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    w_real: pd.DataFrame,
    start: pd.Timestamp,
    end: pd.Timestamp,
    *,
    tag: str,
    n_draws: int = 50,
) -> Tuple[float, float]:
    """Cross-sectional permutation control: shuffles each day's coin weights across active coins."""
    P_s, V_s, F_s, w_s = P.loc[start:end], V.loc[start:end], F.loc[start:end], w_real.loc[start:end]
    _, large = FP.eligible_universe(V_s, top_n=50, floor_usd=5e5)
    ret = P_s.pct_change(fill_method=None).fillna(0.0).to_numpy(dtype=float)
    f_arr = F_s.reindex_like(P_s).fillna(0.0).to_numpy(dtype=float)
    bp = np.where(large.to_numpy(), FP.SLIP_LARGE_BP, FP.SLIP_SMALL_BP) + FP.PERP_TAKER_BP
    w_arr = w_s.to_numpy(dtype=float)
    n_rows, n_cols = w_arr.shape

    srs = []
    for draw in range(n_draws):
        rng = np.random.default_rng(deterministic_perm_seed(tag, draw))
        perm = rng.permutation(n_cols)
        wp = w_arr[:, perm]
        held = np.vstack([np.zeros((1, n_cols)), wp[:-1]])
        turn = np.abs(np.vstack([wp[:1], np.diff(wp, axis=0)]))
        net = (held * ret).sum(axis=1) + (-held * f_arr).sum(axis=1) - (turn * bp * 1e-4).sum(axis=1)
        sd = float(np.std(net, ddof=1))
        srs.append(float(np.mean(net)) / sd * math.sqrt(365.0) if sd > 1e-12 else 0.0)
    return round(float(np.mean(srs)), 4), round(float(np.std(srs, ddof=1)), 4)


def run_funding_persistence(data: dict, *, open_holdout: bool = False, reports_dir: Path = Path("reports")) -> dict:
    """HL_EDGE 142 (Cluster 311): FIR Beta-Neutral Carry."""
    d_dev = _cut(data, DEV_CARRY_END)
    cfg = FP.FIRConfig()
    w_dev = FP.build_weights(d_dev["P"], d_dev["V"], d_dev["BF"], cfg)
    bt_dev = FP.backtest(d_dev["P"], d_dev["V"], d_dev["F"], cfg)
    # Use BF as signal input and HL F as paid funding! Recompute exact funding-paid PnL:
    def _eval(d_sub: dict, c: FP.FIRConfig, start: pd.Timestamp, end: pd.Timestamp) -> Tuple[pd.DataFrame, pd.DataFrame]:
        w = FP.build_weights(d_sub["P"], d_sub["V"], d_sub["BF"], c)
        _, large = FP.eligible_universe(d_sub["V"].reindex_like(d_sub["P"]), top_n=c.top_n, floor_usd=c.vol_floor_usd)
        held = w.shift(1).fillna(0.0)
        turn = w.diff().abs().fillna(w.abs())
        ret = d_sub["P"].pct_change(fill_method=None).fillna(0.0)
        price_pnl = (held * ret).sum(axis=1)
        fund_pnl = (-held * d_sub["F"].reindex_like(d_sub["P"]).fillna(0.0)).sum(axis=1)
        side_bp = pd.DataFrame(
            np.where(large.to_numpy(), FP.SLIP_LARGE_BP, FP.SLIP_SMALL_BP) + FP.PERP_TAKER_BP,
            index=d_sub["P"].index, columns=d_sub["P"].columns,
        ) * float(c.cost_mult)
        cost = (turn * side_bp * 1e-4).sum(axis=1)
        delisted = (held.abs() > 0) & (d_sub["P"].isna() | (d_sub["P"] <= 0))
        dcost = (held.abs().where(delisted, 0.0) * (FP.DELIST_PENALTY_BP * c.cost_mult * 1e-4)).sum(axis=1)
        bt = pd.DataFrame({
            "price_pnl": price_pnl, "funding_pnl": fund_pnl, "cost": cost + dcost,
            "net": price_pnl + fund_pnl - cost - dcost, "gross": held.abs().sum(axis=1), "turnover": turn.sum(axis=1),
        }, index=d_sub["P"].index)
        return w.loc[start:end], bt.loc[start:end]

    w_d, bt_d = _eval(d_dev, cfg, DEV_CARRY_START, DEV_CARRY_END)
    _, bt_d2 = _eval(d_dev, FP.FIRConfig(cost_mult=2.0), DEV_CARRY_START, DEV_CARRY_END)
    _, bt_dl = _eval(d_dev, FP.FIRConfig(signal_lag=1), DEV_CARRY_START, DEV_CARRY_END)

    st = PB.validate_strategy(bt_d["net"], n_trials=REGISTRY_TRIALS)
    st_2x = PB.validate_strategy(bt_d2["net"], n_trials=REGISTRY_TRIALS)
    st_late = PB.validate_strategy(bt_dl["net"], n_trials=REGISTRY_TRIALS)
    ctrl_m, ctrl_sd = _shuffled_control_sharpes(d_dev["P"], d_dev["V"], d_dev["F"], w_d, DEV_CARRY_START, DEV_CARRY_END, tag="fir_dev")
    stress = PB.stress_destroy(w_d, d_dev["P"].loc[DEV_CARRY_START:DEV_CARRY_END], d_dev["V"].loc[DEV_CARRY_START:DEV_CARRY_END], d_dev["F"].loc[DEV_CARRY_START:DEV_CARRY_END])

    dev_pass = bool(
        st["sharpe"] >= 0.75
        and st["newey_west_t"] >= 2.0
        and st_2x["sharpe"] > 0.0
        and st_late["sharpe"] > 0.0
        and st["sharpe"] > ctrl_m + 2.0 * ctrl_sd
        and st["max_dd"] < 0.20
    )
    out = {
        "study": "funding_persistence", "cluster": 311, "trials": REGISTRY_TRIALS,
        "dev": {
            "period": f"{DEV_CARRY_START.date()}..{DEV_CARRY_END.date()}",
            "stats": st, "double_cost_sharpe": st_2x["sharpe"], "late_1d_sharpe": st_late["sharpe"],
            "control_mean": ctrl_m, "control_sd": ctrl_sd,
            "avg_gross": round(float(bt_d["gross"].mean()), 4),
            "ann_turnover": round(float(bt_d["turnover"].mean() * 365.0), 2),
            "stress": {k: {"sharpe": v["sharpe"], "max_dd": v["max_dd"], "ann_return": v["ann_return"]} for k, v in stress.items()},
            "pass": dev_pass,
        },
        "holdout": None,
    }
    if open_holdout:
        HoldoutGuard(reports_dir / "funding_persistence_holdout_opened.txt", "funding_persistence").open_once(dev_pass)
        end_all = data["P"].index.max()
        w_h, bt_h = _eval(data, cfg, HOLD_CARRY_START, end_all)
        _, bt_h2 = _eval(data, FP.FIRConfig(cost_mult=2.0), HOLD_CARRY_START, end_all)
        _, bt_hl = _eval(data, FP.FIRConfig(signal_lag=1), HOLD_CARRY_START, end_all)
        sh = PB.validate_strategy(bt_h["net"], n_trials=REGISTRY_TRIALS)
        sh_2x = PB.validate_strategy(bt_h2["net"], n_trials=REGISTRY_TRIALS)
        sh_l = PB.validate_strategy(bt_hl["net"], n_trials=REGISTRY_TRIALS)
        out["holdout"] = {
            "period": f"{HOLD_CARRY_START.date()}..{end_all.date()}",
            "stats": sh, "double_cost_sharpe": sh_2x["sharpe"], "late_1d_sharpe": sh_l["sharpe"],
            "pass": bool(sh["sharpe"] >= 0.50 and sh_2x["sharpe"] > 0.0 and sh_l["sharpe"] > 0.0 and sh["max_dd"] < 0.15),
        }
    return out


def run_orthogonal_factors(data: dict, *, open_holdout: bool = False, reports_dir: Path = Path("reports")) -> dict:
    """HL_EDGE 143 (Cluster 312): BTC/ETH-Orthogonal Residual Momentum + Idiosyncratic Low-Vol."""
    d_dev = _cut(data, DEV_ORTH_END)
    cfg = OF.OrthogonalConfig()
    w_d = OF.build_orthogonal_weights(d_dev["P"], d_dev["V"], cfg).loc[DEV_ORTH_START:DEV_ORTH_END]
    bt_d = OF.backtest_orthogonal(d_dev["P"], d_dev["V"], d_dev["F"], cfg).loc[DEV_ORTH_START:DEV_ORTH_END]
    bt_d2 = OF.backtest_orthogonal(d_dev["P"], d_dev["V"], d_dev["F"], OF.OrthogonalConfig(cost_mult=2.0)).loc[DEV_ORTH_START:DEV_ORTH_END]
    bt_dl = OF.backtest_orthogonal(d_dev["P"], d_dev["V"], d_dev["F"], OF.OrthogonalConfig(signal_lag=1)).loc[DEV_ORTH_START:DEV_ORTH_END]

    st = PB.validate_strategy(bt_d["net"], n_trials=REGISTRY_TRIALS)
    st_2x = PB.validate_strategy(bt_d2["net"], n_trials=REGISTRY_TRIALS)
    st_late = PB.validate_strategy(bt_dl["net"], n_trials=REGISTRY_TRIALS)
    ctrl_m, ctrl_sd = _shuffled_control_sharpes(d_dev["P"], d_dev["V"], d_dev["F"], w_d, DEV_ORTH_START, DEV_ORTH_END, tag="orth_dev")
    stress = PB.stress_destroy(w_d, d_dev["P"].loc[DEV_ORTH_START:DEV_ORTH_END], d_dev["V"].loc[DEV_ORTH_START:DEV_ORTH_END], d_dev["F"].loc[DEV_ORTH_START:DEV_ORTH_END])

    dev_pass = bool(
        st["sharpe"] >= 0.75
        and st["newey_west_t"] >= 2.0
        and st_2x["sharpe"] > 0.0
        and st_late["sharpe"] > 0.0
        and st["sharpe"] > ctrl_m + 2.0 * ctrl_sd
        and st["max_dd"] < 0.20
    )
    out = {
        "study": "orthogonal_factors", "cluster": 312, "trials": REGISTRY_TRIALS,
        "dev": {
            "period": f"{DEV_ORTH_START.date()}..{DEV_ORTH_END.date()}",
            "stats": st, "double_cost_sharpe": st_2x["sharpe"], "late_1d_sharpe": st_late["sharpe"],
            "control_mean": ctrl_m, "control_sd": ctrl_sd,
            "avg_gross": round(float(bt_d["gross"].mean()), 4),
            "ann_turnover": round(float(bt_d["turnover"].mean() * 365.0), 2),
            "stress": {k: {"sharpe": v["sharpe"], "max_dd": v["max_dd"], "ann_return": v["ann_return"]} for k, v in stress.items()},
            "pass": dev_pass,
        },
        "holdout": None,
    }
    if open_holdout:
        HoldoutGuard(reports_dir / "orthogonal_factors_holdout_opened.txt", "orthogonal_factors").open_once(dev_pass)
        end_all = data["P"].index.max()
        bt_h = OF.backtest_orthogonal(data["P"], data["V"], data["F"], cfg).loc[HOLD_ORTH_START:end_all]
        bt_h2 = OF.backtest_orthogonal(data["P"], data["V"], data["F"], OF.OrthogonalConfig(cost_mult=2.0)).loc[HOLD_ORTH_START:end_all]
        bt_hl = OF.backtest_orthogonal(data["P"], data["V"], data["F"], OF.OrthogonalConfig(signal_lag=1)).loc[HOLD_ORTH_START:end_all]
        sh = PB.validate_strategy(bt_h["net"], n_trials=REGISTRY_TRIALS)
        sh_2x = PB.validate_strategy(bt_h2["net"], n_trials=REGISTRY_TRIALS)
        sh_l = PB.validate_strategy(bt_hl["net"], n_trials=REGISTRY_TRIALS)
        out["holdout"] = {
            "period": f"{HOLD_ORTH_START.date()}..{end_all.date()}",
            "stats": sh, "double_cost_sharpe": sh_2x["sharpe"], "late_1d_sharpe": sh_l["sharpe"],
            "pass": bool(sh["sharpe"] >= 0.50 and sh_2x["sharpe"] > 0.0 and sh_l["sharpe"] > 0.0 and sh["max_dd"] < 0.15),
        }
    return out


def run_core_netted_combo(data: dict, *, open_holdout: bool = False, reports_dir: Path = Path("reports")) -> dict:
    """HL_EDGE 144 (Cluster 313): Risk-Parity Netted Blend of `funding_persistence` + `orthogonal_factors`."""
    d_dev = _cut(data, DEV_CARRY_END)

    def _run_span(d_sub: dict, start: pd.Timestamp, end: pd.Timestamp, *, cost_mult: float = 1.0, signal_lag: int = 0):
        c_fir = FP.FIRConfig(cost_mult=cost_mult, signal_lag=signal_lag)
        c_orth = OF.OrthogonalConfig(cost_mult=cost_mult, signal_lag=signal_lag)
        w_fir = FP.build_weights(d_sub["P"], d_sub["V"], d_sub["BF"], c_fir)
        # Standalone FIR returns (paid HL funding F)
        _, large = FP.eligible_universe(d_sub["V"].reindex_like(d_sub["P"]), top_n=50, floor_usd=5e5)
        bp = pd.DataFrame(np.where(large.to_numpy(), FP.SLIP_LARGE_BP, FP.SLIP_SMALL_BP) + FP.PERP_TAKER_BP, index=d_sub["P"].index, columns=d_sub["P"].columns) * cost_mult
        ret = d_sub["P"].pct_change(fill_method=None).fillna(0.0)
        f_hl = d_sub["F"].reindex_like(d_sub["P"]).fillna(0.0)
        h_f = w_fir.shift(1).fillna(0.0)
        r_fir = (h_f * ret).sum(axis=1) + (-h_f * f_hl).sum(axis=1) - (w_fir.diff().abs().fillna(w_fir.abs()) * bp * 1e-4).sum(axis=1)

        w_orth = OF.build_orthogonal_weights(d_sub["P"], d_sub["V"], c_orth)
        r_orth = OF.backtest_orthogonal(d_sub["P"], d_sub["V"], d_sub["F"], c_orth)["net"]

        bt_b, syn = PB.backtest_blended(
            d_sub["P"], d_sub["V"], d_sub["F"],
            {"funding_persistence": w_fir, "orthogonal_factors": w_orth},
            {"funding_persistence": r_fir, "orthogonal_factors": r_orth},
            PB.BlendConfig(cost_mult=cost_mult),
        )
        return bt_b.loc[start:end], syn, r_fir.loc[start:end], r_orth.loc[start:end]

    bt_d, syn_d, r_fir_d, r_orth_d = _run_span(d_dev, DEV_CARRY_START, DEV_CARRY_END)
    bt_d2, _, _, _ = _run_span(d_dev, DEV_CARRY_START, DEV_CARRY_END, cost_mult=2.0)
    bt_dl, _, _, _ = _run_span(d_dev, DEV_CARRY_START, DEV_CARRY_END, signal_lag=1)

    st = PB.validate_strategy(bt_d["net"], n_trials=REGISTRY_TRIALS)
    st_2x = PB.validate_strategy(bt_d2["net"], n_trials=REGISTRY_TRIALS)
    st_late = PB.validate_strategy(bt_dl["net"], n_trials=REGISTRY_TRIALS)
    st_fir = PB.validate_strategy(r_fir_d, n_trials=REGISTRY_TRIALS)
    st_orth = PB.validate_strategy(r_orth_d, n_trials=REGISTRY_TRIALS)
    avg_comp_sr = 0.5 * (st_fir["sharpe"] + st_orth["sharpe"])

    dev_pass = bool(
        st["sharpe"] >= 0.75
        and st["newey_west_t"] >= 2.0
        and st_2x["sharpe"] > 0.0
        and st_late["sharpe"] > 0.0
        and syn_d["turnover_reduction_pct"] > 0.0
        and st["max_dd"] < 0.15
        and st["sharpe"] > avg_comp_sr
    )
    out = {
        "study": "core_netted_combo", "cluster": 313, "trials": REGISTRY_TRIALS,
        "dev": {
            "period": f"{DEV_CARRY_START.date()}..{DEV_CARRY_END.date()}",
            "stats": st, "double_cost_sharpe": st_2x["sharpe"], "late_1d_sharpe": st_late["sharpe"],
            "component_sharpes": {"funding_persistence": st_fir["sharpe"], "orthogonal_factors": st_orth["sharpe"], "avg": round(avg_comp_sr, 4)},
            "turnover_reduction_pct": syn_d["turnover_reduction_pct"],
            "pass": dev_pass,
        },
        "holdout": None,
    }
    if open_holdout:
        HoldoutGuard(reports_dir / "core_netted_combo_holdout_opened.txt", "core_netted_combo").open_once(dev_pass)
        end_all = data["P"].index.max()
        bt_h, syn_h, _, _ = _run_span(data, HOLD_CARRY_START, end_all)
        bt_h2, _, _, _ = _run_span(data, HOLD_CARRY_START, end_all, cost_mult=2.0)
        bt_hl, _, _, _ = _run_span(data, HOLD_CARRY_START, end_all, signal_lag=1)
        sh = PB.validate_strategy(bt_h["net"], n_trials=REGISTRY_TRIALS)
        sh_2x = PB.validate_strategy(bt_h2["net"], n_trials=REGISTRY_TRIALS)
        sh_l = PB.validate_strategy(bt_hl["net"], n_trials=REGISTRY_TRIALS)
        out["holdout"] = {
            "period": f"{HOLD_CARRY_START.date()}..{end_all.date()}",
            "stats": sh, "double_cost_sharpe": sh_2x["sharpe"], "late_1d_sharpe": sh_l["sharpe"],
            "turnover_reduction_pct": syn_h["turnover_reduction_pct"],
            "pass": bool(sh["sharpe"] >= 0.50 and sh_2x["sharpe"] > 0.0 and sh_l["sharpe"] > 0.0 and sh["max_dd"] < 0.15),
        }
    return out


def run_carry_maker24_tape(
    tape_root: Path = Path("data/hl/tape"),
    coins: Sequence[str] = ("BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "AAVE", "AVAX", "SUI", "LINK"),
    order_usd: float = 10_000.0,
) -> dict:
    """HL_EDGE 145 (Cluster 314): Replay carry_maker24 over real recorded BBO + trade tape."""
    from apex.tape_io import read_path

    bbo_days = sorted({p.parent.name for p in (tape_root / "bbo").glob("*/*") if p.is_file()})
    # Use full days with >= 20 hours of BBO recorded
    good_days = [d for d in bbo_days if len(list((tape_root / "bbo" / d).glob("*"))) >= 20]
    cfg = M24.Maker24Config()
    coin_set = set(coins)
    reports: List[dict] = []

    for day in good_days:
        bbo_files = sorted((tape_root / "bbo" / day).glob("*"))
        trd_files = sorted((tape_root / "trades" / day).glob("*"))
        if not bbo_files or not trd_files:
            continue
        bbo_parts, trd_parts = [], []
        for f in bbo_files:
            try:
                df = read_path(f)
                df = df[df["coin"].isin(coin_set)]
                if len(df):
                    bbo_parts.append(df[["time", "coin", "bid", "bid_sz", "ask", "ask_sz"]])
            except Exception:
                continue
        for f in trd_files:
            try:
                df = read_path(f)
                df = df[df["coin"].isin(coin_set)]
                if len(df):
                    trd_parts.append(df[["time", "coin", "side", "px", "sz"]])
            except Exception:
                continue
        if not bbo_parts or not trd_parts:
            continue
        bbo_all = pd.concat(bbo_parts, ignore_index=True)
        trd_all = pd.concat(trd_parts, ignore_index=True)

        for coin in coins:
            cb = bbo_all[bbo_all["coin"] == coin].sort_values("time")
            ct = trd_all[trd_all["coin"] == coin].sort_values("time")
            if len(cb) < 100 or len(ct) < 20:
                continue
            # Thin BBO to 10-second cadence + all trade prints merged strictly by exchange event time
            cb_thin = cb.iloc[::10]
            first_bid = float(cb_thin["bid"].iloc[0])
            first_ask = float(cb_thin["ask"].iloc[0])
            if not (first_bid > 0 and first_ask > first_bid):
                continue
            mid0 = 0.5 * (first_bid + first_ask)
            qty = order_usd / mid0

            # Merge BBO quotes and trades into causal TapeEvents
            bbo_ts = cb_thin["time"].to_numpy(dtype=np.int64)
            bbo_bid = cb_thin["bid"].to_numpy(dtype=float)
            bbo_bsz = cb_thin["bid_sz"].to_numpy(dtype=float)
            bbo_ask = cb_thin["ask"].to_numpy(dtype=float)
            bbo_asz = cb_thin["ask_sz"].to_numpy(dtype=float)

            t_ts = ct["time"].to_numpy(dtype=np.int64)
            t_px = ct["px"].to_numpy(dtype=float)
            t_sz = ct["sz"].to_numpy(dtype=float)
            t_sd = np.where(ct["side"].astype(str).str.upper().isin(["B", "BUY"]), 1, -1)

            # Build merged event stream strictly sorted by timestamp
            evs: List[M24.TapeEvent] = []
            bi, ti = 0, 0
            cur_b, cur_bs, cur_a, cur_as = bbo_bid[0], bbo_bsz[0], bbo_ask[0], bbo_asz[0]
            nb, nt = len(bbo_ts), len(t_ts)
            while bi < nb or ti < nt:
                take_b = bi < nb and (ti >= nt or bbo_ts[bi] <= t_ts[ti])
                if take_b:
                    cur_b, cur_bs, cur_a, cur_as = bbo_bid[bi], bbo_bsz[bi], bbo_ask[bi], bbo_asz[bi]
                    if cur_b > 0 and cur_a > cur_b:
                        evs.append(M24.TapeEvent(int(bbo_ts[bi]), cur_b, cur_bs, cur_a, cur_as))
                    bi += 1
                else:
                    if cur_b > 0 and cur_a > cur_b:
                        evs.append(M24.TapeEvent(int(t_ts[ti]), cur_b, cur_bs, cur_a, cur_as, float(t_px[ti]), float(t_sz[ti]), int(t_sd[ti])))
                    ti += 1
            if len(evs) < 10:
                continue
            for side in (1, -1):
                rep = M24.simulate_maker24(coin, side, qty, evs, cfg)
                reports.append({
                    "day": day, "coin": coin, "side": side,
                    "maker_ratio": round(rep.maker_ratio, 4), "reprices": rep.reprices,
                    "passive_is_bp": rep.passive_is_bp, "taker_is_bp": rep.immediate_taker_is_bp,
                    "savings_bp": rep.savings_bp,
                })

    if not reports:
        return {"study": "carry_maker24", "cluster": 314, "n_windows": 0, "pass": False}
    df_r = pd.DataFrame(reports)
    sav = df_r["savings_bp"].to_numpy(dtype=float)
    mean_sav = float(np.mean(sav))
    sd_sav = float(np.std(sav, ddof=1)) if len(sav) > 1 else 0.0
    t_stat = mean_sav / (sd_sav / math.sqrt(len(sav))) if sd_sav > 1e-12 else 0.0
    buy_sav = float(df_r[df_r["side"] == 1]["savings_bp"].mean())
    sell_sav = float(df_r[df_r["side"] == -1]["savings_bp"].mean())
    mr = float(df_r["maker_ratio"].mean())
    passed = bool(mean_sav > 1.5 and t_stat >= 2.0 and mr >= 0.50 and buy_sav > 0.0 and sell_sav > 0.0)
    return {
        "study": "carry_maker24", "cluster": 314, "trials": REGISTRY_TRIALS,
        "days_tested": len(good_days), "n_windows": int(len(df_r)),
        "mean_savings_bp": round(mean_sav, 3), "median_savings_bp": round(float(np.median(sav)), 3),
        "t_stat": round(t_stat, 3), "mean_maker_ratio": round(mr, 4),
        "mean_passive_is_bp": round(float(df_r["passive_is_bp"].mean()), 3),
        "mean_taker_is_bp": round(float(df_r["taker_is_bp"].mean()), 3),
        "buy_mean_savings_bp": round(buy_sav, 3), "sell_mean_savings_bp": round(sell_sav, 3),
        "pass": passed,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Run registered HL_EDGE 142-145 studies (development-only by default).")
    ap.add_argument("--study", choices=["all", "funding_persistence", "orthogonal_factors", "core_netted_combo", "carry_maker24"], default="all")
    ap.add_argument("--open-holdout", action="store_true", help="Open single-use holdout ONLY if development passed.")
    ap.add_argument("--out", type=Path, default=Path("reports/strategies_sprint3_results.json"))
    args = ap.parse_args(argv)

    results: Dict[str, dict] = {}
    if args.study in ("all", "funding_persistence", "orthogonal_factors", "core_netted_combo"):
        from apex.cap_study import load_history
        data = load_history()
        if args.study in ("all", "funding_persistence"):
            results["funding_persistence"] = run_funding_persistence(data, open_holdout=args.open_holdout)
        if args.study in ("all", "orthogonal_factors"):
            results["orthogonal_factors"] = run_orthogonal_factors(data, open_holdout=args.open_holdout)
        if args.study in ("all", "core_netted_combo"):
            results["core_netted_combo"] = run_core_netted_combo(data, open_holdout=args.open_holdout)
    if args.study in ("all", "carry_maker24"):
        results["carry_maker24"] = run_carry_maker24_tape()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(json.dumps(results, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
