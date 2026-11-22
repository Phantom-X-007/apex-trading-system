"""Offline deterministic unit, causal-invariance, fee-sensitivity, null-control, and static-AST tests for
`apex/strategies/macro_cross_asset_alpha.py` (`docs/pending/STRAT_MACRO_CROSS_ASSET_ALPHA.md`, Edge #6).

Covers:
  1. Deterministic UTC session classification across all 5 sessions (`WEEKEND_CRYPTO_ONLY`, `ASIA`,
     `LONDON`, `NY_RTH`, `AFTER_HOURS`), boundary instants, tz-aware normalization, and epoch inputs.
  2. Cross-asset Risk-On / Neutral / Risk-Off macro regime filter: Risk-Off shock (`xyz:SP500` crash +
     `xyz:GOLD` surge) causally lowers `macro_score` and `risk_scale` in `[0.25, 1.0]`; Risk-On raises it.
  3. Funding-crowding brake strictly suppresses / blocks long exposure on extreme positive funding tops
     while preserving dollar neutrality and beta/coin/gross caps.
  4. Strict dollar neutrality (`|sum(w)| < 1e-10`), `max_coin = 0.05`, `max_gross = 2.0`, and beta-bound
     enforcement across both moderate and large universes (where `N * max_coin > max_gross`).
  5. Lagged execution (`weights(t)` executed at `t + 1`), signed funding accrual (`long pays positive`),
     HIP-3 growth (`0.9 / 0.3 bp`) vs. standard (`9.0 / 3.0 bp`) exact 10x fee sensitivity, session
     attribution, and strict RFC-8259 JSON-safe outputs (`allow_nan=False`).
  6. MANDATORY `docs/GROUND_TRUTH.md §0.6` lookahead shuffling test proving macro scores, spillover
     weights, breadth weights, and backtest outputs `<= t0` are bit-for-bit invariant when future bars
     `> t0` are scrambled (plus arrival-latency lag invariance and shuffled-label null control).
  7. Static AST audit verifying pure stdlib + numpy/pandas imports only and zero I/O, network, or signing.
"""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from typing import Tuple

import numpy as np
import pandas as pd
import pytest

from apex.strategies import macro_cross_asset_alpha as MCA


# ------------------------------------------------------------------------------------------------ Synthetic Data Helpers
def _synth_cross_asset_panel(
    *,
    n_hours: int = 240,
    n_alts: int = 16,
    start: str = "2026-06-08 00:00:00",  # Monday 00:00 UTC -> spans weekdays + full weekend + weekdays
    seed: int = 202606,
    inject_risk_off_at: int | None = None,
    weekend_crypto_surge: bool = False,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Generate deterministic hourly crypto + HIP-3 TradFi (`xyz:SP500`, `xyz:NVDA`, `xyz:GOLD`) panels."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n_hours, freq="h")
    sessions = MCA.classify_utc_sessions(idx).to_numpy()

    # Common macro risk factor + asset-specific innovations
    macro_f = rng.normal(0.00025, 0.0040, size=n_hours)
    btc_r = 1.6 * macro_f + rng.normal(0.0001, 0.0045, size=n_hours)
    eth_r = 1.9 * macro_f + rng.normal(0.0001, 0.0055, size=n_hours)
    sp_r = 0.85 * macro_f + rng.normal(0.0001, 0.0020, size=n_hours)
    nvda_r = 1.35 * macro_f + rng.normal(0.00015, 0.0035, size=n_hours)
    gld_r = -0.35 * macro_f + rng.normal(0.00005, 0.0018, size=n_hours)

    # Off-hours: dampen TradFi equity moves during weekend/after-hours to mimic stale oracle / thin book
    off_mask = np.isin(sessions, MCA.OFFHOURS_SESSIONS)
    sp_r[off_mask] *= 0.15
    nvda_r[off_mask] *= 0.15
    if weekend_crypto_surge:
        wk_mask = sessions == MCA.SESSION_WEEKEND
        btc_r[wk_mask] += 0.0035
        eth_r[wk_mask] += 0.0040

    if inject_risk_off_at is not None and 0 < inject_risk_off_at < n_hours:
        sl = slice(inject_risk_off_at, min(n_hours, inject_risk_off_at + 36))
        n_sh = sl.stop - sl.start
        sp_r[sl] = rng.normal(-0.0065, 0.0045, size=n_sh)
        nvda_r[sl] = rng.normal(-0.0090, 0.0065, size=n_sh)
        gld_r[sl] = rng.normal(+0.0045, 0.0025, size=n_sh)
        btc_r[sl] = rng.normal(-0.0085, 0.0075, size=n_sh)
        eth_r[sl] = rng.normal(-0.0105, 0.0090, size=n_sh)

    crypto_cols = ["BTC", "ETH"] + [f"ALT{i:02d}" for i in range(n_alts)]
    alt_betas = np.linspace(0.65, 1.85, n_alts)
    alt_drifts = np.linspace(-0.0004, 0.0007, n_alts)
    alt_r = btc_r[:, None] * alt_betas[None, :] + alt_drifts[None, :] + rng.normal(
        0.0, 0.0065, size=(n_hours, n_alts)
    )

    c_rets = np.column_stack([btc_r, eth_r, alt_r])
    prices_arr = 100.0 * np.exp(np.cumsum(c_rets, axis=0))
    prices_arr[:, 0] *= 700.0  # BTC ~ 70,000
    prices_arr[:, 1] *= 30.0   # ETH ~ 3,000
    prices_df = pd.DataFrame(prices_arr, index=idx, columns=crypto_cols)

    macro_df = pd.DataFrame(
        {
            "xyz:SP500": 5800.0 * np.exp(np.cumsum(sp_r)),
            "xyz:NVDA": 140.0 * np.exp(np.cumsum(nvda_r)),
            "xyz:GOLD": 2700.0 * np.exp(np.cumsum(gld_r)),
        },
        index=idx,
    )

    # Hourly funding rates: base resting rate ~ 0.0000125/h plus mild cross-sectional variation
    fund_arr = 0.0000125 + rng.normal(0.0, 0.000015, size=(n_hours, len(crypto_cols)))
    funding_df = pd.DataFrame(fund_arr, index=idx, columns=crypto_cols)
    return prices_df, macro_df, funding_df


# ------------------------------------------------------------------------------------------------ 1. UTC Session Clock
def test_classify_utc_session_all_five_sessions_and_boundaries():
    # Exact boundary checks on Monday 2026-06-08 (weekday = 0)
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 0, 0, 0)) == MCA.SESSION_ASIA
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 6, 59, 59)) == MCA.SESSION_ASIA
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 7, 0, 0)) == MCA.SESSION_LONDON
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 13, 29, 59)) == MCA.SESSION_LONDON
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 13, 30, 0)) == MCA.SESSION_NY_RTH
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 19, 59, 59)) == MCA.SESSION_NY_RTH
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 20, 0, 0)) == MCA.SESSION_AFTER_HOURS
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 23, 59, 59)) == MCA.SESSION_AFTER_HOURS

    # Friday late after-hours -> Saturday/Sunday WEEKEND_CRYPTO_ONLY -> Monday ASIA
    assert MCA.classify_utc_session(datetime(2026, 6, 12, 23, 0, 0)) == MCA.SESSION_AFTER_HOURS
    assert MCA.classify_utc_session(datetime(2026, 6, 13, 0, 0, 0)) == MCA.SESSION_WEEKEND
    assert MCA.classify_utc_session(datetime(2026, 6, 13, 15, 0, 0)) == MCA.SESSION_WEEKEND
    assert MCA.classify_utc_session(datetime(2026, 6, 14, 14, 0, 0)) == MCA.SESSION_WEEKEND
    assert MCA.classify_utc_session(datetime(2026, 6, 14, 23, 59, 59)) == MCA.SESSION_WEEKEND
    assert MCA.classify_utc_session(datetime(2026, 6, 15, 0, 0, 0)) == MCA.SESSION_ASIA

    # Timezone-aware normalization: 10:00 EDT (UTC-4) == 14:00 UTC -> NY_RTH; 22:00 UTC+8 (Bali) == 14:00 UTC -> NY_RTH
    edt = timezone(timedelta(hours=-4))
    bali = timezone(timedelta(hours=8))
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 10, 0, tzinfo=edt)) == MCA.SESSION_NY_RTH
    assert MCA.classify_utc_session(datetime(2026, 6, 8, 22, 0, tzinfo=bali)) == MCA.SESSION_NY_RTH

    # String, pd.Timestamp, np.datetime64, epoch seconds and epoch milliseconds
    assert MCA.classify_utc_session("2026-06-08T08:15:00Z") == MCA.SESSION_LONDON
    assert MCA.classify_utc_session(pd.Timestamp("2026-06-08 15:00:00+00:00")) == MCA.SESSION_NY_RTH
    assert MCA.classify_utc_session(np.datetime64("2026-06-13T12:00:00")) == MCA.SESSION_WEEKEND
    epoch_s = datetime(2026, 6, 8, 16, 0, 0, tzinfo=timezone.utc).timestamp()
    assert MCA.classify_utc_session(epoch_s) == MCA.SESSION_NY_RTH
    assert MCA.classify_utc_session(int(epoch_s * 1000)) == MCA.SESSION_NY_RTH

    # Full 7-day hourly coverage hits all 5 sessions with exact expected hour counts
    week_idx = pd.date_range("2026-06-08 00:00:00", periods=168, freq="h")
    counts = MCA.classify_utc_sessions(week_idx).value_counts().to_dict()
    assert set(counts.keys()) == set(MCA.ALL_SESSIONS)
    assert counts[MCA.SESSION_WEEKEND] == 48
    assert counts[MCA.SESSION_ASIA] == 5 * 7
    assert counts[MCA.SESSION_LONDON] == 5 * 7      # hours 07, 08, 09, 10, 11, 12, 13 (13:00 < 13:30)
    assert counts[MCA.SESSION_NY_RTH] == 5 * 6      # hours 14, 15, 16, 17, 18, 19
    assert counts[MCA.SESSION_AFTER_HOURS] == 5 * 4  # hours 20, 21, 22, 23


# ------------------------------------------------------------------------------------------------ 2. Macro Regime Filter
def test_macro_regime_risk_off_shock_causally_lowers_risk_scale():
    n = 160
    idx = pd.date_range("2026-06-01 00:00:00", periods=n, freq="h")
    rng = np.random.default_rng(77)

    # Phase 1 (bars 0..99): Risk-On (SP500 & BTC rising steadily, Gold flat/soft, calm vol)
    f1 = rng.normal(0.0012, 0.0015, size=100)
    sp_r1 = 1.0 * f1 + rng.normal(0.0005, 0.0010, size=100)
    btc_r1 = 1.8 * f1 + rng.normal(0.0008, 0.0025, size=100)
    gld_r1 = -0.3 * f1 + rng.normal(-0.0002, 0.0010, size=100)

    # Phase 2 (bars 100..159): Risk-Off shock (SP500 crash + Gold safe-haven surge + vol spike)
    f2 = rng.normal(-0.0065, 0.0055, size=60)
    sp_r2 = 1.0 * f2 + rng.normal(-0.0025, 0.0030, size=60)
    btc_r2 = 1.5 * f2 + rng.normal(-0.0035, 0.0050, size=60)
    gld_r2 = -0.6 * f2 + rng.normal(+0.0035, 0.0020, size=60)

    btc = pd.Series(70_000.0 * np.exp(np.cumsum(np.concatenate([btc_r1, btc_r2]))), index=idx)
    sp500 = pd.Series(5_800.0 * np.exp(np.cumsum(np.concatenate([sp_r1, sp_r2]))), index=idx)
    gold = pd.Series(2_700.0 * np.exp(np.cumsum(np.concatenate([gld_r1, gld_r2]))), index=idx)

    reg = MCA.compute_macro_regime_causal(btc, sp500, gold, window=48)

    # Strict output bounds on ALL rows (including warmup)
    assert (reg["macro_score"] >= -1.0).all() and (reg["macro_score"] <= 1.0).all()
    assert (reg["risk_scale"] >= 0.25).all() and (reg["risk_scale"] <= 1.0).all()
    assert reg["macro_score"].notna().all() and reg["risk_scale"].notna().all()
    assert set(reg["regime"].unique()).issubset({MCA.REGIME_RISK_ON, MCA.REGIME_NEUTRAL, MCA.REGIME_RISK_OFF})

    # Pre-shock Risk-On slice (bars 60..99) vs post-shock Risk-Off slice (bars 112..159)
    calm = reg.iloc[60:100]
    shock = reg.iloc[112:160]

    assert float(calm["macro_score"].mean()) > 0.35
    assert float(shock["macro_score"].mean()) < -0.55
    assert float(calm["risk_scale"].mean()) > 0.75
    assert float(shock["risk_scale"].mean()) < 0.45
    assert float(shock["risk_scale"].min()) < 0.35
    assert float(shock["gold_safe_haven_ratio"].mean()) > 1.05
    assert float(calm["gold_safe_haven_ratio"].mean()) < 1.00
    assert float(shock["eq_crypto_corr"].mean()) > 0.50
    assert (calm["regime"] == MCA.REGIME_RISK_ON).mean() > 0.85
    assert (shock["regime"] == MCA.REGIME_RISK_OFF).mean() > 0.90

    # Pure SP500 crash + Gold surge even when BTC is completely flat must STILL reduce risk_scale
    btc_flat = pd.Series(70_000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.002, size=n))), index=idx)
    reg_flat_btc = MCA.compute_macro_regime_causal(btc_flat, sp500, gold, window=48)
    assert float(reg_flat_btc["risk_scale"].iloc[112:160].mean()) < float(
        reg_flat_btc["risk_scale"].iloc[60:100].mean()
    ) - 0.15


# ------------------------------------------------------------------------------------------------ 3. Funding-Crowding Brake
def test_funding_crowding_brake_suppresses_and_blocks_extreme_positive_funding_longs():
    prices_df, _, funding_base = _synth_cross_asset_panel(n_hours=120, n_alts=14, seed=404)

    # Plant ALT00 as the dominant upside breadth leader (would normally be max-capped long!)
    idx = prices_df.index
    boost = np.exp(np.linspace(0.0, 0.45, len(idx)))
    prices_df = prices_df.copy()
    prices_df["ALT00"] = prices_df["ALT00"] * boost

    # Case A: Mild normal funding -> ALT00 is strongly long
    w_calm = MCA.compute_breadth_rotation_weights_causal(
        prices_df,
        funding_df=funding_base,
        btc_col="BTC",
        max_coin=0.05,
        max_gross=2.0,
    )
    assert float(w_calm["ALT00"].iloc[50:].mean()) > 0.03

    # Case B: Intermediate crowding funding (0.0002/h, midway between 0.0001 thresh & 0.0003 hard cap)
    funding_mid = funding_base.copy()
    funding_mid.loc[idx[40:], "ALT00"] = 0.0002
    w_mid = MCA.compute_breadth_rotation_weights_causal(
        prices_df,
        funding_df=funding_mid,
        btc_col="BTC",
        max_coin=0.05,
        max_gross=2.0,
    )
    # Upper box cap is 0.5 * 0.05 = 0.025 and long weight strictly smaller than calm baseline
    assert float(w_mid["ALT00"].iloc[50:].max()) <= 0.025 + 1e-12
    assert float(w_mid["ALT00"].iloc[50:].mean()) < float(w_calm["ALT00"].iloc[50:].mean())

    # Case C: Extreme hyper-crowded positive funding (0.0008/h >> 0.0003 hard cap) -> ZERO longs allowed!
    funding_extreme = funding_base.copy()
    funding_extreme.loc[idx[40:], "ALT00"] = 0.0008
    w_ext = MCA.compute_breadth_rotation_weights_causal(
        prices_df,
        funding_df=funding_extreme,
        btc_col="BTC",
        max_coin=0.05,
        max_gross=2.0,
    )
    assert float(w_ext["ALT00"].iloc[46:].max()) <= 1e-12  # Strictly refuses to hold ANY long!
    # Neutrality and hard caps still strictly satisfied under asymmetric funding brake
    assert float(w_ext.sum(axis=1).abs().max()) < 1e-10
    assert float(w_ext.abs().max().max()) <= 0.05 + 1e-12
    assert float(w_ext.abs().sum(axis=1).max()) <= 2.0 + 1e-10


# ------------------------------------------------------------------------------------------------ 4. Caps & Neutrality
def test_strict_dollar_neutrality_max_coin_max_gross_and_macro_dampener():
    # Large 60-coin universe where 60 * 0.05 = 3.0 > max_gross = 2.0 so BOTH caps are stress-tested
    prices_big, _, funding_big = _synth_cross_asset_panel(n_hours=96, n_alts=58, seed=505)
    idx = prices_big.index

    # Pass a two-phase macro risk_scale (1.0 Risk-On first half, 0.30 Risk-Off second half)
    risk_scale = pd.Series(
        np.where(np.arange(len(idx)) < 60, 1.0, 0.30),
        index=idx,
    )
    w = MCA.compute_breadth_rotation_weights_causal(
        prices_big,
        funding_df=funding_big,
        btc_col="BTC",
        max_coin=0.05,
        max_gross=2.0,
        macro_risk_scale=risk_scale,
    )

    # Hard single-coin cap (0.05) and portfolio gross cap (2.0) on EVERY bar
    assert float(w.abs().max().max()) <= 0.05 + 1e-12
    gross = w.abs().sum(axis=1)
    assert float(gross.max()) <= 2.0 + 1e-10

    # Strict dollar neutrality on EVERY bar
    assert float(w.sum(axis=1).abs().max()) < 1e-10

    # Macro Risk-Off dampener strictly cuts gross exposure below risk_scale * max_gross
    high_gross = float(gross.iloc[30:60].mean())
    low_gross = float(gross.iloc[60:].mean())
    assert high_gross > 1.30
    assert float(gross.iloc[60:].max()) <= 0.30 * 2.0 + 1e-10
    assert low_gross < 0.45 * high_gross


# ------------------------------------------------------------------------------------------------ 5. HIP-3 Fee Sensitivity, Lag & JSON
def test_hip3_growth_vs_standard_fee_sensitivity_lag_funding_and_json_safety():
    prices_df, macro_df, funding_df = _synth_cross_asset_panel(
        n_hours=240,
        n_alts=14,
        seed=808,
        weekend_crypto_surge=True,
    )

    res_growth = MCA.simulate_macro_cross_asset(
        prices_df,
        macro_df,
        funding_df=funding_df,
        config={"hip3_fee_tier": "growth", "execution_mode": "taker"},
    )
    res_std = MCA.simulate_macro_cross_asset(
        prices_df,
        macro_df,
        funding_df=funding_df,
        config={"hip3_fee_tier": "standard", "execution_mode": "taker"},
    )

    s_g = res_growth["summary"]
    s_s = res_std["summary"]

    # Exact HIP-3 fee schedule constants from GROUND_TRUTH.md §1.1
    assert s_g["crypto_fee_bp"] == pytest.approx(4.5)
    assert s_g["hip3_fee_bp"] == pytest.approx(0.9)
    assert s_s["hip3_fee_bp"] == pytest.approx(9.0)

    # Sleeve 1 actively traded HIP-3 markets -> identical gross PnL & turnover, EXACT 10x HIP-3 fee ratio!
    assert s_g["hip3_turnover"] > 0.1
    assert s_g["hip3_turnover"] == pytest.approx(s_s["hip3_turnover"], rel=1e-12)
    assert s_g["total_gross_pnl"] == pytest.approx(s_s["total_gross_pnl"], rel=1e-12)
    assert s_g["crypto_fee_cost"] == pytest.approx(s_s["crypto_fee_cost"], rel=1e-12)
    assert s_s["hip3_fee_cost"] == pytest.approx(10.0 * s_g["hip3_fee_cost"], rel=1e-12)
    assert s_s["total_net_pnl"] < s_g["total_net_pnl"]

    # Maker tier check: 0.3 bp growth vs 3.0 bp standard (exact 10x) and 1.5 bp crypto maker
    res_g_mk = MCA.simulate_macro_cross_asset(
        prices_df, macro_df, funding_df=funding_df, config={"hip3_fee_tier": "growth", "execution_mode": "maker"}
    )
    res_s_mk = MCA.simulate_macro_cross_asset(
        prices_df, macro_df, funding_df=funding_df, config={"hip3_fee_tier": "standard", "execution_mode": "maker"}
    )
    assert res_g_mk["summary"]["crypto_fee_bp"] == pytest.approx(1.5)
    assert res_g_mk["summary"]["hip3_fee_bp"] == pytest.approx(0.3)
    assert res_s_mk["summary"]["hip3_fee_bp"] == pytest.approx(3.0)
    assert res_s_mk["summary"]["hip3_fee_cost"] == pytest.approx(10.0 * res_g_mk["summary"]["hip3_fee_cost"], rel=1e-12)

    # Strict lagged execution check: held_weights(t) == weights(t - 1) identically
    pd.testing.assert_frame_equal(
        res_growth["held_weights"].iloc[1:].reset_index(drop=True),
        res_growth["weights"].iloc[:-1].reset_index(drop=True),
        check_exact=True,
    )
    assert float(res_growth["held_weights"].iloc[0].abs().sum()) == 0.0

    # Combined portfolio hard caps & neutrality hold across all bars
    assert s_g["max_abs_coin_weight"] <= 0.05 + 1e-12
    assert s_g["max_gross_exposure"] <= 2.0 + 1e-10
    assert s_g["max_abs_net_exposure"] < 1e-10

    # Off-hours freeze check: HIP-3 target weights during WEEKEND_CRYPTO_ONLY / AFTER_HOURS are strictly 0
    ts = res_growth["timeseries"]
    hip3_cols = [c for c in res_growth["weights"].columns if MCA.is_hip3_symbol(c)]
    off_rows = ts["session"].isin(MCA.OFFHOURS_SESSIONS)
    assert float(res_growth["weights"].loc[off_rows, hip3_cols].abs().max().max()) == 0.0

    # Session attribution sums identically to total net PnL and bar count
    attr = res_growth["session_attribution"]
    assert set(attr.keys()) == set(MCA.ALL_SESSIONS)
    assert sum(v["bars"] for v in attr.values()) == len(prices_df)
    assert sum(v["net_pnl"] for v in attr.values()) == pytest.approx(s_g["total_net_pnl"], abs=1e-12)

    # Funding sign verification: uniform positive funding on a net-long leg pays funding (-held * f)
    f_pos = pd.DataFrame(0.001, index=prices_df.index, columns=prices_df.columns)
    res_dn_f = MCA.simulate_macro_cross_asset(
        prices_df,
        macro_df,
        funding_df=f_pos,
        config={"enable_spillover_sleeve": False, "dollar_neutral": True},
    )
    # On an exact dollar-neutral book, uniform constant funding cancels to ~0 across longs & shorts!
    assert abs(res_dn_f["summary"]["total_funding_pnl"]) < 1e-12

    # Strict RFC-8259 JSON serializability (no NaN, no Infinity, no numpy scalars)
    dumped_summary = json.dumps(res_growth["summary"], allow_nan=False)
    dumped_attr = json.dumps(res_growth["session_attribution"], allow_nan=False)
    dumped_full = json.dumps(MCA.result_to_json_dict(res_growth, include_timeseries=True), allow_nan=False)
    assert len(dumped_summary) > 100 and len(dumped_attr) > 100 and len(dumped_full) > 500


# ------------------------------------------------------------------------------------------------ 6. Mandatory Lookahead Test
def test_mandatory_ground_truth_0_6_bit_for_bit_lookahead_shuffling_invariance():
    """MANDATORY `docs/GROUND_TRUTH.md §0.6` lookahead shuffling test.

    Scrambling ALL prices, macro series, and funding strictly after cutoff `t0` must leave every
    macro score, regime, risk_scale, spillover weight, breadth weight, and simulated PnL at `<= t0`
    BIT-FOR-BIT IDENTICAL (`check_exact=True`).
    """
    prices_df, macro_df, funding_df = _synth_cross_asset_panel(
        n_hours=240,
        n_alts=14,
        seed=909,
        inject_risk_off_at=100,
        weekend_crypto_surge=True,
    )

    t0 = prices_df.index[150]
    fut_mask = prices_df.index > t0
    rng = np.random.default_rng(1337)

    # Aggressively scramble & shock ALL bars strictly after t0
    prices_mut = prices_df.copy()
    macro_mut = macro_df.copy()
    funding_mut = funding_df.copy()

    n_fut = int(fut_mask.sum())
    perm = rng.permutation(n_fut)
    prices_mut.loc[fut_mask] = prices_df.loc[fut_mask].to_numpy()[perm] * rng.uniform(0.20, 4.0, size=(n_fut, prices_df.shape[1]))
    macro_mut.loc[fut_mask] = macro_df.loc[fut_mask].to_numpy()[perm] * rng.uniform(0.30, 3.0, size=(n_fut, macro_df.shape[1]))
    funding_mut.loc[fut_mask] = rng.normal(0.005, 0.01, size=(n_fut, funding_df.shape[1]))

    # 1. Macro regime filter bit-for-bit invariance <= t0
    reg1 = MCA.compute_macro_regime_causal(prices_df["BTC"], macro_df["xyz:SP500"], macro_df["xyz:GOLD"], window=48)
    reg2 = MCA.compute_macro_regime_causal(prices_mut["BTC"], macro_mut["xyz:SP500"], macro_mut["xyz:GOLD"], window=48)
    pd.testing.assert_frame_equal(reg1.loc[:t0], reg2.loc[:t0], check_exact=True)

    # 2. Session spillover sleeve bit-for-bit invariance <= t0
    sp1 = MCA.compute_session_spillover_weights_causal(prices_df, macro_df, macro_regime_df=reg1)
    sp2 = MCA.compute_session_spillover_weights_causal(prices_mut, macro_mut, macro_regime_df=reg2)
    pd.testing.assert_frame_equal(sp1.loc[:t0], sp2.loc[:t0], check_exact=True)

    # 3. Breadth rotation sleeve bit-for-bit invariance <= t0
    bw1 = MCA.compute_breadth_rotation_weights_causal(
        prices_df, funding_df=funding_df, macro_risk_scale=reg1["risk_scale"]
    )
    bw2 = MCA.compute_breadth_rotation_weights_causal(
        prices_mut, funding_df=funding_mut, macro_risk_scale=reg2["risk_scale"]
    )
    pd.testing.assert_frame_equal(bw1.loc[:t0], bw2.loc[:t0], check_exact=True)

    # 4. Arrival-latency invariance when funding_lag=1: mutating funding AT t0 cannot move weights AT t0
    fund_at_t0 = funding_df.copy()
    fund_at_t0.loc[t0] = 0.05
    bw_lag1 = MCA.compute_breadth_rotation_weights_causal(
        prices_df, funding_df=funding_df, config={"funding_lag": 1}
    )
    bw_lag2 = MCA.compute_breadth_rotation_weights_causal(
        prices_df, funding_df=fund_at_t0, config={"funding_lag": 1}
    )
    pd.testing.assert_frame_equal(bw_lag1.loc[:t0], bw_lag2.loc[:t0], check_exact=True)

    # 5. Full multi-sleeve lagged backtester bit-for-bit invariance <= t0
    sim1 = MCA.simulate_macro_cross_asset(prices_df, macro_df, funding_df=funding_df)
    sim2 = MCA.simulate_macro_cross_asset(prices_mut, macro_mut, funding_df=funding_mut)
    pd.testing.assert_frame_equal(sim1["macro_regime"].loc[:t0], sim2["macro_regime"].loc[:t0], check_exact=True)
    pd.testing.assert_frame_equal(sim1["weights"].loc[:t0], sim2["weights"].loc[:t0], check_exact=True)
    pd.testing.assert_frame_equal(sim1["held_weights"].loc[:t0], sim2["held_weights"].loc[:t0], check_exact=True)
    pd.testing.assert_frame_equal(sim1["timeseries"].loc[:t0], sim2["timeseries"].loc[:t0], check_exact=True)


def test_shuffled_label_null_control_produces_zero_gross_and_negative_net_sharpe():
    """Verify shuffled cross-sectional future returns produce zero gross alpha and negative net Sharpe."""
    prices_df, _, funding_df = _synth_cross_asset_panel(n_hours=200, n_alts=14, seed=202611)
    weights = MCA.compute_breadth_rotation_weights_causal(prices_df, funding_df=funding_df)
    held = weights.shift(1).fillna(0.0).to_numpy(dtype=float)
    turn = weights.shift(1).fillna(0.0).diff().abs().fillna(weights.shift(1).fillna(0.0).abs()).to_numpy(dtype=float)
    rets = prices_df.pct_change(fill_method=None).fillna(0.0).to_numpy(dtype=float)

    # Side cost: 4.5 bp taker + 6.0 bp slip = 10.5 bp
    cost = np.sum(turn, axis=1) * (10.5 / 10_000.0)
    n_draws = 50
    null_gross_means = []
    null_net_sharpes = []
    for d in range(n_draws):
        g = np.random.default_rng(7000 + d)
        r_shuf = rets.copy()
        for t in range(len(rets)):
            r_shuf[t] = r_shuf[t, g.permutation(rets.shape[1])]
        gp = np.sum(held * r_shuf, axis=1)[40:]
        npnl = gp - cost[40:]
        null_gross_means.append(float(np.mean(gp)))
        sd = float(np.std(npnl, ddof=1))
        null_net_sharpes.append(float(np.mean(npnl) / sd * math.sqrt(8760.0)) if sd > 1e-12 else 0.0)

    mean_gross = float(np.mean(null_gross_means))
    se_gross = float(np.std(null_gross_means, ddof=1) / math.sqrt(n_draws))
    assert abs(mean_gross) < 4.0 * max(se_gross, 1e-5)
    assert float(np.mean(null_net_sharpes)) < 0.0


# ------------------------------------------------------------------------------------------------ 7. Static AST Audit
def test_ast_zero_io_network_signing_audit():
    mod_path = Path(MCA.__file__).resolve()
    src = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    allowed_imports = {"__future__", "dataclasses", "datetime", "math", "typing", "numpy", "pandas"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module.split(".")[0])

    assert imported <= allowed_imports, f"Disallowed imports found: {imported - allowed_imports}"

    forbidden_builtins = {"open", "exec", "eval", "__import__", "compile", "input", "print"}
    forbidden_attrs = {
        "read_csv",
        "to_csv",
        "read_parquet",
        "to_parquet",
        "read_json",
        "to_json",
        "read_pickle",
        "to_pickle",
        "read_text",
        "write_text",
        "read_bytes",
        "write_bytes",
        "system",
        "popen",
        "urlopen",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in forbidden_builtins:
                raise AssertionError(f"Forbidden builtin call {node.func.id!r} in pure strategy module")
            if isinstance(node.func, ast.Attribute) and node.func.attr in forbidden_attrs:
                raise AssertionError(f"Forbidden I/O attribute call .{node.func.attr}() in pure strategy module")

    # Strip module docstring before scanning executable code for banned tokens
    lines = src.splitlines()
    doc_end = tree.body[0].end_lineno if (tree.body and isinstance(tree.body[0], ast.Expr)) else 0
    code_only = "\n".join(lines[doc_end:])
    for banned in (
        "requests",
        "urllib",
        "http",
        "socket",
        "subprocess",
        "ccxt",
        "pathlib",
        "shutil",
        "os.",
        "sys.",
        "private_key",
        "mnemonic",
        "wallet",
        "eth_account",
        "web3",
        "sign_transaction",
        "HL_EDGE.md",
        "trials.py",
        "state/",
        "data/",
    ):
        assert banned not in code_only, f"Forbidden token {banned!r} found in executable code"


# ------------------------------------------------------------------------------------------------ 8. Edge Cases & Hygiene
def test_edge_cases_empty_short_constant_and_invalid_inputs():
    empty_df = pd.DataFrame(index=pd.DatetimeIndex([]), columns=["BTC", "ETH"])
    empty_s = pd.Series(dtype=float, index=pd.DatetimeIndex([]))

    reg_e = MCA.compute_macro_regime_causal(empty_s, empty_s, empty_s, window=48)
    assert len(reg_e) == 0

    w_e = MCA.compute_breadth_rotation_weights_causal(empty_df)
    assert w_e.shape == (0, 2)

    # Constant flat TradFi prices (zero variance) must not produce NaN in macro_score or risk_scale
    idx = pd.date_range("2026-06-08 00:00:00", periods=80, freq="h")
    flat_s = pd.Series(100.0, index=idx)
    reg_flat = MCA.compute_macro_regime_causal(flat_s, flat_s, flat_s, window=24)
    assert reg_flat["macro_score"].notna().all()
    assert reg_flat["risk_scale"].notna().all()
    assert (reg_flat["risk_scale"] >= 0.25).all() and (reg_flat["risk_scale"] <= 1.0).all()

    # Non-monotonic index must raise ValueError cleanly (no silent causal corruption)
    bad_idx = pd.DatetimeIndex(["2026-06-08 02:00:00", "2026-06-08 01:00:00"])
    bad_s = pd.Series([100.0, 101.0], index=bad_idx)
    with pytest.raises(ValueError):
        MCA.compute_macro_regime_causal(bad_s, bad_s, bad_s, window=4)

    with pytest.raises(ValueError):
        MCA.MacroCrossAssetConfig(hip3_fee_tier="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        MCA.MacroCrossAssetConfig(max_coin=-0.01)
    with pytest.raises(ValueError):
        MCA.MacroCrossAssetConfig(funding_crowd_threshold=0.0005, funding_hard_cap=0.0002)


# ------------------------------------------------------------------------------------------------ 9. Beta Bounds, Breadth Rotation & Stress
def test_beta_bound_exact_neutrality_funding_sign_and_stress_modes():
    prices_df, macro_df, funding_df = _synth_cross_asset_panel(
        n_hours=168, n_alts=16, seed=612, weekend_crypto_surge=True
    )

    # 1. Exact beta-neutrality (max_net_beta = 0.0) & bounded beta (max_net_beta = 0.15)
    w_zero_beta = MCA.compute_breadth_rotation_weights_causal(
        prices_df,
        funding_df=funding_df,
        max_coin=0.05,
        max_gross=2.0,
        config={"max_net_beta": 0.0, "vol_window": 24},
    )
    rets = prices_df.pct_change(fill_method=None)
    btc_r = rets["BTC"]
    for i in range(30, len(prices_df)):
        win_r = rets.iloc[i - 23 : i + 1].fillna(0.0)
        b_vec = win_r["BTC"].to_numpy()
        b_c = b_vec - b_vec.mean()
        var_b = float(np.dot(b_c, b_c))
        m_c = win_r.to_numpy() - win_r.to_numpy().mean(axis=0, keepdims=True)
        betas = np.clip((b_c[:, None] * m_c).sum(axis=0) / var_b, -2.0, 4.0)
        betas[0] = 1.0
        w_row = w_zero_beta.iloc[i].to_numpy()
        assert abs(float(np.sum(w_row))) < 1e-10
        assert abs(float(np.dot(betas, w_row))) < 1e-7
        assert float(np.max(np.abs(w_row))) <= 0.05 + 1e-12

    # 2. Direct funding sign check: positive funding on a LONG pays negative PnL (-held * funding)
    f_all_pos = pd.DataFrame(0.0005, index=prices_df.index, columns=prices_df.columns)
    res_long_bias = MCA.simulate_macro_cross_asset(
        prices_df,
        macro_df,
        funding_df=f_all_pos,
        config={"enable_spillover_sleeve": False, "dollar_neutral": False, "max_net_beta": 5.0},
    )
    # Check per-bar accounting identity: funding_pnl[t] == -sum(held[t] * f[t])
    held_mat = res_long_bias["held_weights"][prices_df.columns].to_numpy()
    expected_fpnl = -np.sum(held_mat * f_all_pos.to_numpy(), axis=1)
    np.testing.assert_allclose(res_long_bias["timeseries"]["funding_pnl"].to_numpy(), expected_fpnl, atol=1e-13)

    # 3. 2x cost stress and 1-bar-late execution stress
    res_1x = MCA.simulate_macro_cross_asset(prices_df, macro_df, funding_df=funding_df, config={"cost_mult": 1.0})
    res_2x = MCA.simulate_macro_cross_asset(prices_df, macro_df, funding_df=funding_df, config={"cost_mult": 2.0})
    assert res_2x["summary"]["total_cost"] == pytest.approx(2.0 * res_1x["summary"]["total_cost"], rel=1e-12)
    assert res_2x["summary"]["total_net_pnl"] < res_1x["summary"]["total_net_pnl"]

    res_late = MCA.simulate_macro_cross_asset(prices_df, macro_df, funding_df=funding_df, config={"signal_lag": 1})
    pd.testing.assert_frame_equal(
        res_late["held_weights"].iloc[2:].reset_index(drop=True),
        res_late["weights"].iloc[:-2].reset_index(drop=True),
        check_exact=True,
    )
    assert float(res_late["held_weights"].iloc[:2].abs().sum().sum()) == 0.0

    # 4. Sparse macro_df (missing weekend rows -> strictly causal ffill alignment, zero lookahead)
    wk_mask = MCA.classify_utc_sessions(macro_df.index) == MCA.SESSION_WEEKEND
    macro_weekday_only = macro_df.loc[~wk_mask]
    res_sparse = MCA.simulate_macro_cross_asset(prices_df, macro_weekday_only, funding_df=funding_df)
    assert res_sparse["summary"]["n_bars"] == len(prices_df)
    assert json.dumps(res_sparse["summary"], allow_nan=False)

    # 5. Embedded macro columns inside prices_df trigger automatic Risk-Off dampening
    prices_with_macro = pd.concat([prices_df, macro_df[["xyz:SP500", "xyz:GOLD"]]], axis=1)
    w_auto = MCA.compute_breadth_rotation_weights_causal(prices_with_macro, funding_df=funding_df)
    # HIP-3 macro columns stay zero in the crypto breadth sleeve while crypto caps/neutrality hold
    assert float(w_auto[["xyz:SP500", "xyz:GOLD"]].abs().max().max()) == 0.0
    assert float(w_auto.sum(axis=1).abs().max()) < 1e-10
    assert float(w_auto.abs().max().max()) <= 0.05 + 1e-12
