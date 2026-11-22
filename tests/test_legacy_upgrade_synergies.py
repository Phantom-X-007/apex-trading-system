"""Comprehensive deterministic offline verification suite for `apex.strategies.legacy_upgrade_synergies`.

Verifies all 5 Composable Legacy-to-Frontier Upgrade Combos against `docs/GROUND_TRUTH.md` §0, §1, §4, §5, §6:
  1. Bit-for-bit lookahead shuffling invariance (`GROUND_TRUTH.md §0.6`) across ALL 5 evaluators.
  2. Exact additive telescoping lever attribution (`sum(lever_uplifts) == cumulative_pnl_uplift` within `1e-9`).
  3. Economic alpha & risk-improvement proofs for Carry v2, Weekend Fade v2, Trend v2, Unlock v2, and Superstack.
  4. Hard mainnet pilot risk caps (`max_coin <= 0.05`, `max_gross <= 2.0`, `|net| <= 0.25`) on every bar.
  5. Positive Central-Book internal netting fee savings (`netted_turnover < sum_sleeve_turnover`).
  6. Honest rejection (`REJECT_NO_EDGE`) whenever synthetic costs/adverse selection erase upgrade edge.
  7. Strict RFC-8259 JSON serialization (`json.dumps(..., allow_nan=False)`) with `advisory_only=True`.
  8. AST zero-network, zero-file-I/O, zero-signing/key purity audit.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
from typing import Dict, Tuple

import numpy as np
import pandas as pd
import pytest

from apex.strategies.legacy_upgrade_synergies import (
    PILOT_MAX_COIN,
    PILOT_MAX_GROSS,
    PILOT_MAX_NET,
    VERDICT_KEEP,
    VERDICT_REJECT,
    CarryV2Config,
    SuperstackConfig,
    SynergyStackResult,
    TrendV2Config,
    UnlockV2Config,
    UpgradeComparisonReport,
    WeekendFadeV2Config,
    evaluate_carry_v2_upgrade_causal,
    evaluate_trend_v2_causal,
    evaluate_unlock_v2_causal,
    evaluate_weekend_fade_v2_causal,
    extract_weekend_fade_events_causal,
    run_all_weather_superstack_audit,
)


# ---------------------------------------------------------------------------
# Deterministic Synthetic Market Data Generators
# ---------------------------------------------------------------------------

def _make_carry_dataset(
    n_bars: int = 240,
    n_coins: int = 12,
    seed: int = 101,
) -> Dict[str, object]:
    """Synthetic carry market with persistent funding dispersion, realistic rank-boundary churn, short squeezes, and idle margin."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n_bars, freq="1D")
    coins = [f"COIN{i:02d}" for i in range(n_coins)]

    # Base daily funding rates: persistent core spread plus realistic transient daily signal jitter
    # around the quantile boundaries (mirroring APEX's documented 45-65x/yr unsmoothed carry churn).
    base_fund = np.linspace(-0.00030, 0.00090, n_coins)
    fund_noise = rng.normal(0.0, 0.00030, size=(n_bars, n_coins))
    fund = np.clip(base_fund[None, :] + fund_noise, -0.0015, 0.0030)

    # Noisy daily Binance signal funding causes high-frequency boundary rank flickers in unsmoothed baseline
    sig_fund = fund + rng.normal(0.0, 0.0016, size=(n_bars, n_coins))

    # Returns: moderate common factor + low idiosyncratic dispersion (market-neutral carry coins)
    mkt = rng.normal(0.0003, 0.012, size=n_bars)
    betas = np.ones(n_coins, dtype=float)
    rets = mkt[:, None] * betas[None, :] + rng.normal(0.0, 0.0035, size=(n_bars, n_coins))

    # Inject 4 realistic short-squeeze episodes on crowded short coins (9..11):
    # Liquidation magnet spikes on bar `t`, and violent short-squeeze rally hits bars `t+1` and `t+2`.
    liq_mag = rng.uniform(0.0, 0.30, size=(n_bars, n_coins))
    tox = rng.uniform(0.10, 0.25, size=(n_bars, n_coins))
    squeeze_starts = (40, 90, 140, 190)
    for t_sq in squeeze_starts:
        if t_sq + 3 < n_bars:
            for c_idx in (9, 10, 11):
                fund[t_sq - 6 : t_sq + 1, c_idx] = 0.0016
                sig_fund[t_sq - 6 : t_sq + 1, c_idx] = 0.0022
                liq_mag[t_sq, c_idx] = 2.4
                liq_mag[t_sq + 1, c_idx] = 2.2
                tox[t_sq : t_sq + 2, c_idx] = 0.85
                rets[t_sq + 1, c_idx] += 0.14
                rets[t_sq + 2, c_idx] += 0.09

    prices = 100.0 * np.cumprod(1.0 + rets, axis=0)
    hype_fund = pd.Series(
        0.00045 + rng.normal(0.0, 0.00010, size=n_bars),
        index=idx,
        name="HYPE_funding",
    )
    # Realistic HL slippage tiers (GROUND_TRUTH.md §1.1: 2 bp large-cap, 6 bp mid/small alts)
    tier_spread = np.where(np.arange(n_coins) < 4, 2.0, 6.0)
    spread = pd.DataFrame(
        np.broadcast_to(tier_spread[None, :], (n_bars, n_coins)).copy(),
        index=idx,
        columns=coins,
    )

    return {
        "prices": pd.DataFrame(prices, index=idx, columns=coins),
        "funding_rates": pd.DataFrame(fund, index=idx, columns=coins),
        "signal_funding": pd.DataFrame(sig_fund, index=idx, columns=coins),
        "hype_funding": hype_fund,
        "liquidation_magnet": pd.DataFrame(liq_mag, index=idx, columns=coins),
        "spread_bp": spread,
        "toxicity": pd.DataFrame(tox, index=idx, columns=coins),
    }


def _make_weekend_fade_dataset(n_weekends: int = 70, seed: int = 202) -> pd.DataFrame:
    """Synthetic HIP-3 weekend fade dataset separating thin-crowd overshoots vs macro-news shocks."""
    rng = np.random.default_rng(seed)
    start_sun = pd.Timestamp("2025-01-05 20:00:00")
    symbols = ("xyz:NVDA", "xyz:SP500", "xyz:GOLD")
    rows = []

    for w in range(n_weekends):
        entry_ts = start_sun + pd.Timedelta(days=7 * w)
        exit_ts = entry_ts + pd.Timedelta(hours=8)
        for sym in symbols:
            is_macro_shock = rng.random() < 0.35
            direction = 1.0 if rng.random() < 0.5 else -1.0
            if is_macro_shock:
                # Real weekend news shock: deep book, high vol regime, large move -> CONTINUES Monday!
                wk_move = direction * rng.uniform(0.032, 0.055)
                vol_z = rng.uniform(2.2, 3.8)
                depth = rng.uniform(6_000_000.0, 14_000_000.0)
                day_vol = depth * 6.0
                rv = rng.uniform(0.012, 0.018)
                # Continuation hurts fade position (-direction)
                fade_ret = direction * rng.uniform(0.018, 0.040) + rng.normal(0.0, 0.003)
            else:
                # Thin-crowd weekend overshoot: calm vol regime, thin depth, moderate move -> REVERTS Monday!
                wk_move = direction * rng.uniform(0.013, 0.024)
                vol_z = rng.uniform(-0.6, 0.6)
                depth = rng.uniform(250_000.0, 900_000.0)
                day_vol = rng.uniform(1_500_000.0, 3_500_000.0)
                rv = rng.uniform(0.014, 0.022)
                # Reversion profits fade position (-direction)
                fade_ret = -direction * rng.uniform(0.010, 0.022) + rng.normal(0.0, 0.0025)

            rows.append(
                {
                    "weekend_id": entry_ts.strftime("%Y-%m-%d"),
                    "entry_time": entry_ts,
                    "exit_time": exit_ts,
                    "symbol": sym,
                    "weekend_move": wk_move,
                    "fade_return": fade_ret,
                    "realized_vol": rv,
                    "daily_volume_usd": day_vol,
                    "liquidity_depth_usd": depth,
                    "vol_regime_z": vol_z,
                    "funding_8h": 0.00005,
                    "is_growth_mode": False,
                }
            )
    return pd.DataFrame(rows)


def _make_trend_dataset(n_bars: int = 240, n_coins: int = 8, seed: int = 303) -> Dict[str, pd.DataFrame]:
    """Synthetic trend market with bull trends (+high perp funding), crash cascade out of bull, and multi-day whipsaw chop."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n_bars, freq="1D")
    coins = [f"TRD{i:02d}" for i in range(n_coins)]

    rets = np.zeros((n_bars, n_coins), dtype=float)
    perp_fund = np.full((n_bars, n_coins), 0.00025, dtype=float)  # ~9% APR baseline
    fut_roll = np.full((n_bars, n_coins), 0.00022, dtype=float)   # ~8% APR quarterly roll

    for t in range(n_bars):
        if t < 85:
            # Clean bull trend with crowded long perp funding (~75% APR) while future roll stays ~10% APR
            rets[t] = 0.0075 + rng.normal(0.0, 0.0065, size=n_coins)
            perp_fund[t] = 0.0021
            fut_roll[t] = 0.00028
        elif t < 93:
            # Sudden liquidation crash cascade hitting right out of the bull trend (blindsides long trend book!)
            rets[t] = -0.055 + rng.normal(0.0, 0.010, size=n_coins)
            perp_fund[t] = -0.0001
            fut_roll[t] = 0.0001
        elif t < 175:
            # Multi-day false-breakout choppy whipsaw (7 days up, 7 days down — classic trend killer, low ER!)
            cycle_pos = (t - 93) % 14
            sign = 1.0 if cycle_pos < 7 else -1.0
            rets[t] = sign * 0.014 + rng.normal(0.0, 0.005, size=n_coins)
            perp_fund[t] = 0.00025
            fut_roll[t] = 0.00024
        else:
            # Second clean uptrend with elevated perp funding
            rets[t] = 0.0070 + rng.normal(0.0, 0.0065, size=n_coins)
            perp_fund[t] = 0.0019
            fut_roll[t] = 0.00026

    prices = 100.0 * np.cumprod(1.0 + rets, axis=0)
    return {
        "prices": pd.DataFrame(prices, index=idx, columns=coins),
        "perp_funding": pd.DataFrame(perp_fund, index=idx, columns=coins),
        "future_roll_cost": pd.DataFrame(fut_roll, index=idx, columns=coins),
    }


def _make_unlock_dataset(n_bars: int = 180, n_alts: int = 8, seed: int = 404) -> Dict[str, pd.DataFrame]:
    """Synthetic raging BTC bull rally (+80%+) with high-beta unlock alts + one toxic negative-funding alt."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n_bars, freq="1D")
    cols = ["BTC"] + [f"ALT{i:02d}" for i in range(n_alts)]

    # Raging BTC bull rally (+0.45%/day drift => ~+120% cumulative)
    btc_r = 0.0045 + rng.normal(0.0, 0.018, size=n_bars)
    rets = np.zeros((n_bars, 1 + n_alts), dtype=float)
    rets[:, 0] = btc_r

    unlock = np.zeros((n_bars, 1 + n_alts), dtype=float)
    fund = np.full((n_bars, 1 + n_alts), 0.00018, dtype=float)

    betas = np.array([1.0, 1.5, 1.6, 1.4, 1.7, 1.5, 1.6, 1.3, 1.4])
    for j in range(1, 1 + n_alts):
        rets[:, j] = betas[j] * btc_r + rng.normal(0.0, 0.010, size=n_bars)

    # Staggered pre-announced 14-day unlock windows for ALT00..ALT05 with real idiosyncratic supply drag
    for j in range(1, 7):
        start = 25 + (j - 1) * 20
        end = min(n_bars - 1, start + 24)
        unlock[start:end, j] = 0.06  # 6% float unlocking
        # Idiosyncratic negative alpha on unlock coins (-0.38%/day relative to BTC beta!)
        rets[start + 1 : end + 1, j] -= 0.0038

    # ALT06 has upcoming unlocks BUT deeply negative funding (-180% APR) that wipes out its modest unlock alpha
    unlock[40:140, 7] = 0.03
    fund[35:145, 7] = -0.0050  # -182.5% APR (short pays 0.50%/day!)
    rets[41:141, 7] -= 0.0012  # smaller than funding drag -> must be vetoed!

    prices = 100.0 * np.cumprod(1.0 + rets, axis=0)
    return {
        "prices": pd.DataFrame(prices, index=idx, columns=cols),
        "unlock_schedule": pd.DataFrame(unlock, index=idx, columns=cols),
        "funding_rates": pd.DataFrame(fund, index=idx, columns=cols),
    }


def _make_superstack_dataset(n_bars: int = 180, n_coins: int = 16, seed: int = 505) -> Dict[str, object]:
    """Multi-sleeve legacy + frontier dataset with opposing coin exposures, regime shifts, and sleeve drift."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n_bars, freq="1D")
    coins = [f"SYM{i:02d}" for i in range(n_coins)]

    # Multi-regime market return path: CALM -> TREND -> STRESS -> CHOPPY -> CALM
    mkt_r = np.zeros(n_bars, dtype=float)
    for t in range(n_bars):
        if t < 50:
            mkt_r[t] = rng.normal(0.0005, 0.009)
        elif t < 95:
            mkt_r[t] = 0.0065 + rng.normal(0.0, 0.011)
        elif t < 120:
            mkt_r[t] = -0.012 + rng.normal(0.0, 0.042)  # Stress liquidation shock!
        elif t < 150:
            mkt_r[t] = (0.018 if t % 2 == 0 else -0.018) + rng.normal(0.0, 0.007)
        else:
            mkt_r[t] = rng.normal(0.0008, 0.009)

    asset_r = mkt_r[:, None] * np.linspace(0.8, 1.3, n_coins)[None, :] + rng.normal(0.0, 0.014, size=(n_bars, n_coins))
    fund = np.full((n_bars, n_coins), 0.0003, dtype=float)

    # Create 9 realistic legacy + frontier sleeves with opposing coin weights on shared coins (drives internal netting!)
    def _rand_sleeve(alpha_edge: np.ndarray, sign_bias: np.ndarray) -> Tuple[pd.DataFrame, pd.Series]:
        # Oscillating target weights that deliberately exceed pilot coin caps before netting
        w = np.zeros((n_bars, n_coins), dtype=float)
        for t in range(n_bars):
            phase = math.sin(0.25 * t + float(sign_bias[0]))
            base = sign_bias * (0.045 + 0.025 * phase) + rng.normal(0.0, 0.012, size=n_coins)
            w[t] = np.clip(base, -0.07, 0.07)
        return pd.DataFrame(w, index=idx, columns=coins), pd.Series(alpha_edge, index=idx)

    s_vec_a = np.where(np.arange(n_coins) % 2 == 0, 1.0, -1.0)
    s_vec_b = -s_vec_a  # Directly opposes Sleeve A on shared coins -> guaranteed internal netting!
    s_vec_c = np.where(np.arange(n_coins) % 3 == 0, 1.0, -0.5)

    # Crisis convexity for vol_gamma_scalp & flashloan_oev during stress bars [95..120]
    stress_alpha = np.where((np.arange(n_bars) >= 95) & (np.arange(n_bars) < 120), 0.0045, 0.0004)
    calm_carry_alpha = np.where((np.arange(n_bars) >= 95) & (np.arange(n_bars) < 120), -0.0018, 0.0010)
    trend_alpha = np.where((np.arange(n_bars) >= 50) & (np.arange(n_bars) < 95), 0.0022, 0.0003)
    # Degrading sleeve in second half to trigger online drift throttle
    drifting_alpha = np.where(np.arange(n_bars) >= 85, -0.0028, 0.0005)

    sleeve_weights: Dict[str, pd.DataFrame] = {}
    sleeve_extra: Dict[str, pd.Series] = {}

    specs = [
        ("hl_core_v2_turbo", calm_carry_alpha, s_vec_a),
        ("weekend_fade_v2_meta", np.full(n_bars, 0.0007), s_vec_b),
        ("bayes_trend_v2_smart", trend_alpha, s_vec_c),
        ("unlock_v2_beta_neutral", np.full(n_bars, 0.0006), -s_vec_c),
        ("multi_venue_basis", calm_carry_alpha * 0.9, s_vec_b),
        ("peg_lst_pendle", np.full(n_bars, 0.0005), s_vec_a * 0.6),
        ("vol_gamma_scalp", stress_alpha, s_vec_b * 0.5),
        ("crypto_6factor", drifting_alpha, s_vec_a * 0.8),
        ("flashloan_oev", stress_alpha * 1.1, np.zeros(n_coins)),
    ]
    for name, extra, sb in specs:
        w_df, ex_s = _rand_sleeve(extra, sb)
        if name == "flashloan_oev":
            w_df = pd.DataFrame(0.0, index=idx, columns=coins)
        sleeve_weights[name] = w_df
        sleeve_extra[name] = ex_s

    return {
        "asset_returns": pd.DataFrame(asset_r, index=idx, columns=coins),
        "funding_rates": pd.DataFrame(fund, index=idx, columns=coins),
        "market_returns": pd.Series(mkt_r, index=idx, name="BTC"),
        "sleeve_weights": sleeve_weights,
        "sleeve_extra_returns": sleeve_extra,
    }


# ---------------------------------------------------------------------------
# 1. Combo 1 — hl_core_v2_turbo
# ---------------------------------------------------------------------------

def test_carry_v2_exact_4_lever_decomposition_and_uplift() -> None:
    ds = _make_carry_dataset()
    rep = evaluate_carry_v2_upgrade_causal(
        ds["prices"],
        ds["funding_rates"],
        signal_funding=ds["signal_funding"],
        hype_funding=ds["hype_funding"],
        liquidation_magnet=ds["liquidation_magnet"],
        spread_bp=ds["spread_bp"],
        toxicity=ds["toxicity"],
        config=CarryV2Config(periods_per_year=365.0),
    )

    assert isinstance(rep, UpgradeComparisonReport)
    assert rep.advisory_only is True
    assert rep.combo_id == "hl_core_v2_turbo"
    assert rep.baseline_name == "hl_core_baseline"

    expected_levers = {
        "collateral_yield_uplift",
        "squeeze_veto_uplift",
        "turnover_smoothing_uplift",
        "maker_execution_uplift",
    }
    assert set(rep.lever_attribution.keys()) == expected_levers

    # Exact additive decomposition within 1e-9 (both cumulative and bar-by-bar)
    lever_sum = sum(rep.lever_attribution.values())
    assert abs(lever_sum - rep.cumulative_pnl_uplift) < 1e-9
    bar_diff = rep.upgraded_returns - rep.baseline_returns
    bar_lever_sum = rep.lever_pnl_frame.sum(axis=1)
    assert np.max(np.abs((bar_lever_sum - bar_diff).to_numpy())) < 1e-12

    # Every single one of the 4 orthogonal levers contributes strictly positive uplift
    for lever_name in expected_levers:
        assert rep.lever_attribution[lever_name] > 0.0, f"{lever_name} was not positive: {rep.lever_attribution}"

    # Turnover cut by >= 30%, net Sharpe improved, drawdown improved, and verdict KEEP_UPGRADE
    assert rep.turnover_reduction_pct >= 30.0
    assert rep.upgraded_metrics.net_sharpe > rep.baseline_metrics.net_sharpe + 0.25
    assert rep.upgraded_metrics.max_drawdown < rep.baseline_metrics.max_drawdown
    assert rep.diagnostics["squeeze_veto_coin_bars"] > 0
    assert rep.diagnostics["max_coin_weight"] <= PILOT_MAX_COIN + 1e-9
    assert rep.diagnostics["max_gross_leverage"] <= PILOT_MAX_GROSS + 1e-9
    assert rep.verdict == VERDICT_KEEP


# ---------------------------------------------------------------------------
# 2. Combo 2 — weekend_fade_v2_meta
# ---------------------------------------------------------------------------

def test_weekend_fade_v2_meta_cuts_macro_shocks_and_extracts_exact_utc_windows() -> None:
    events = _make_weekend_fade_dataset(n_weekends=75, seed=202)
    rep = evaluate_weekend_fade_v2_causal(events, config=WeekendFadeV2Config())

    assert rep.advisory_only is True
    assert rep.combo_id == "weekend_fade_v2_meta"
    assert abs(sum(rep.lever_attribution.values()) - rep.cumulative_pnl_uplift) < 1e-9
    assert rep.diagnostics["meta_vetoed_trades"] > 0
    assert rep.diagnostics["meta_full_sized_trades"] > 0
    assert rep.upgraded_metrics.net_sharpe > rep.baseline_metrics.net_sharpe + 0.20
    assert rep.upgraded_metrics.max_drawdown < rep.baseline_metrics.max_drawdown
    assert rep.verdict == VERDICT_KEEP

    # Zero contemporaneous within-weekend leakage test:
    # Mutating xyz:GOLD's fade_return on weekend 40 must NOT alter xyz:NVDA's weight on weekend 40!
    events_mut = events.copy()
    target_ts = sorted(events_mut["entry_time"].unique())[40]
    mask = (events_mut["entry_time"] == target_ts) & (events_mut["symbol"] == "xyz:GOLD")
    events_mut.loc[mask, "fade_return"] = -0.95
    rep_mut = evaluate_weekend_fade_v2_causal(events_mut, config=WeekendFadeV2Config())
    assert np.array_equal(
        rep.upgraded_weights.iloc[:41].to_numpy(),
        rep_mut.upgraded_weights.iloc[:41].to_numpy(),
    )

    # Also verify exact Sat 00:00 -> Sun 20:00 -> Mon 04:00 UTC extractor on open-labelled 4h candles
    # (GROUND_TRUTH.md §2: 4h bar opened at Sun 16:00 closes at Sun 20:00; Mon 00:00 closes at Mon 04:00)
    idx_4h = pd.date_range("2025-01-01 00:00:00", periods=240, freq="4h")
    px = np.full(len(idx_4h), 100.0, dtype=float)
    for i, ts in enumerate(idx_4h):
        if ts.dayofweek == 6 and ts.hour == 16:  # [Sun 16:00, Sun 20:00) closes at Sun 20:00 +3% overshoot
            px[i] = 103.0
        elif ts.dayofweek == 0 and ts.hour == 0:  # [Mon 00:00, Mon 04:00) closes at Mon 04:00 at 101.0
            px[i] = 101.0
    ohlcv = pd.DataFrame({"close": px, "volume": np.full(len(idx_4h), 25_000.0)}, index=idx_4h)
    extracted = extract_weekend_fade_events_causal({"xyz:SP500": ohlcv})
    assert len(extracted) >= 4
    assert np.allclose(extracted["weekend_move"].to_numpy(), 0.03, atol=1e-9)
    assert np.allclose(extracted["fade_return"].to_numpy(), 101.0 / 103.0 - 1.0, atol=1e-9)


# ---------------------------------------------------------------------------
# 3. Combo 3 — bayes_trend_v2_smart
# ---------------------------------------------------------------------------

def test_trend_v2_funding_router_chop_and_crash_defense() -> None:
    ds = _make_trend_dataset()
    rep = evaluate_trend_v2_causal(
        ds["prices"],
        ds["perp_funding"],
        ds["future_roll_cost"],
        config=TrendV2Config(lookbacks=(10, 20, 40), periods_per_year=365.0),
    )

    assert rep.advisory_only is True
    assert rep.combo_id == "bayes_trend_v2_smart"
    assert set(rep.lever_attribution.keys()) == {
        "chop_regime_uplift",
        "crash_defense_uplift",
        "funding_router_uplift",
    }
    assert abs(sum(rep.lever_attribution.values()) - rep.cumulative_pnl_uplift) < 1e-9
    bar_diff = rep.upgraded_returns - rep.baseline_returns
    assert np.max(np.abs((rep.lever_pnl_frame.sum(axis=1) - bar_diff).to_numpy())) < 1e-12

    # Funding router saves exact carry when perp funding spikes above future roll
    assert rep.lever_attribution["funding_router_uplift"] > 0.0
    assert rep.diagnostics["raw_funding_carry_saved"] > 0.0
    assert rep.diagnostics["long_bars_routed_to_future"] > 0

    # Chop down-weighting cuts whipsaw losses & crash defense compresses drawdown
    assert rep.lever_attribution["chop_regime_uplift"] > 0.0
    assert rep.diagnostics["min_crash_scale"] < 0.85
    assert rep.upgraded_metrics.net_sharpe > rep.baseline_metrics.net_sharpe + 0.15
    assert rep.upgraded_metrics.max_drawdown < rep.baseline_metrics.max_drawdown
    assert rep.verdict == VERDICT_KEEP


# ---------------------------------------------------------------------------
# 4. Combo 4 — unlock_v2_beta_neutral
# ---------------------------------------------------------------------------

def test_unlock_v2_beta_neutral_removes_btc_rally_loss_and_filters_toxic_funding() -> None:
    ds = _make_unlock_dataset()
    rep = evaluate_unlock_v2_causal(
        ds["prices"],
        ds["unlock_schedule"],
        ds["funding_rates"],
        btc_col="BTC",
        config=UnlockV2Config(periods_per_year=365.0, neutralize_mode="btc"),
    )

    assert rep.advisory_only is True
    assert rep.combo_id == "unlock_v2_beta_neutral"
    assert set(rep.lever_attribution.keys()) == {"funding_filter_uplift", "beta_neutralization_uplift"}
    assert abs(sum(rep.lever_attribution.values()) - rep.cumulative_pnl_uplift) < 1e-9

    # Baseline gets crushed by raging BTC rally; upgraded strips beta & preserves idiosyncratic unlock alpha!
    assert rep.baseline_metrics.total_return < 0.0
    assert rep.upgraded_metrics.total_return > 0.0
    assert rep.upgraded_metrics.max_drawdown < rep.baseline_metrics.max_drawdown * 0.50
    assert abs(rep.diagnostics["upgraded_realized_btc_beta"]) < 0.25 * abs(rep.diagnostics["baseline_realized_btc_beta"])
    assert rep.diagnostics["funding_vetoed_coin_bars"] > 0
    assert rep.lever_attribution["funding_filter_uplift"] > 0.0
    assert rep.lever_attribution["beta_neutralization_uplift"] > 0.0
    assert rep.verdict == VERDICT_KEEP

    # Also verify causal PCA market-factor neutralization mode
    rep_pca = evaluate_unlock_v2_causal(
        ds["prices"],
        ds["unlock_schedule"],
        ds["funding_rates"],
        btc_col="BTC",
        config=UnlockV2Config(periods_per_year=365.0, neutralize_mode="pca"),
    )
    assert abs(sum(rep_pca.lever_attribution.values()) - rep_pca.cumulative_pnl_uplift) < 1e-9
    assert rep_pca.upgraded_metrics.max_drawdown < rep_pca.baseline_metrics.max_drawdown * 0.60


# ---------------------------------------------------------------------------
# 5. Combo 5 — apex_all_weather_superstack (all 5 combos + netting + pilot caps)
# ---------------------------------------------------------------------------

def test_all_weather_superstack_enforces_pilot_caps_netting_and_ranks_all_5_combos() -> None:
    carry_ds = _make_carry_dataset()
    wk_ds = _make_weekend_fade_dataset()
    trd_ds = _make_trend_dataset()
    unl_ds = _make_unlock_dataset()
    ss_ds = _make_superstack_dataset()

    res = run_all_weather_superstack_audit(
        ss_ds["asset_returns"],
        ss_ds["sleeve_weights"],
        ss_ds["market_returns"],
        funding_rates=ss_ds["funding_rates"],
        sleeve_extra_returns=ss_ds["sleeve_extra_returns"],
        carry_kwargs={**carry_ds, "config": CarryV2Config(periods_per_year=365.0)},
        weekend_kwargs={"events": wk_ds, "config": WeekendFadeV2Config()},
        trend_kwargs={**trd_ds, "config": TrendV2Config(lookbacks=(10, 20, 40), periods_per_year=365.0)},
        unlock_kwargs={**unl_ds, "btc_col": "BTC", "config": UnlockV2Config(periods_per_year=365.0)},
        config=SuperstackConfig(periods_per_year=365.0),
    )

    assert isinstance(res, SynergyStackResult)
    assert res.advisory_only is True

    # All 5 combos evaluated and transparently ranked
    expected_combos = {
        "hl_core_v2_turbo",
        "weekend_fade_v2_meta",
        "bayes_trend_v2_smart",
        "unlock_v2_beta_neutral",
        "apex_all_weather_superstack",
    }
    assert set(res.combo_reports.keys()) == expected_combos
    assert len(res.upgrade_rankings) == 5
    assert {r["combo_id"] for r in res.upgrade_rankings} == expected_combos

    # Hard GROUND_TRUTH.md §4 pilot caps enforced on EVERY SINGLE BAR
    w_net = res.netted_weights.to_numpy(dtype=float)
    assert res.pilot_caps_enforced is True
    assert float(np.max(np.abs(w_net))) <= PILOT_MAX_COIN + 1e-9
    assert float(np.max(np.sum(np.abs(w_net), axis=1))) <= PILOT_MAX_GROSS + 1e-9
    assert float(np.max(np.abs(np.sum(w_net, axis=1)))) <= PILOT_MAX_NET + 1e-9

    # Exact Central-Book internal netting proof: netted_turnover < sum_sleeve_turnover
    assert res.netted_gross_turnover < res.unnetted_gross_turnover
    assert res.avoided_turnover > 0.0
    assert res.netting_efficiency_pct > 10.0
    assert res.internal_netting_fee_savings > 0.0
    assert res.superstack_report.lever_attribution["internal_netting_uplift"] > 0.0

    # Exact 3-lever superstack attribution within 1e-9
    ss_rep = res.superstack_report
    assert abs(sum(ss_rep.lever_attribution.values()) - ss_rep.cumulative_pnl_uplift) < 1e-9
    assert ss_rep.upgraded_metrics.net_sharpe > ss_rep.baseline_metrics.net_sharpe
    assert ss_rep.verdict == VERDICT_KEEP

    # Diversification ratio > 1.0, valid symmetric correlation matrix, online drift throttle active
    assert res.diversification_ratio > 1.0
    assert res.drift_throttle_active_bars > 0
    assert abs(sum(res.regime_shares.values()) - 1.0) < 1e-6
    for s1, row in res.correlation_matrix.items():
        assert abs(row[s1] - 1.0) < 1e-9
        for s2, val in row.items():
            assert -1.0 - 1e-9 <= val <= 1.0 + 1e-9
            assert abs(val - res.correlation_matrix[s2][s1]) < 1e-9


# ---------------------------------------------------------------------------
# 6. Mandatory GROUND_TRUTH.md §0.6 Bit-for-Bit Lookahead Shuffling Invariance (ALL 5 COMBOS)
# ---------------------------------------------------------------------------

def test_bit_for_bit_lookahead_shuffling_invariance_all_5_combos() -> None:
    """Mutating/shuffling ALL inputs strictly after `cut` must change ZERO outputs at `<= cut` bit-for-bit."""
    rng = np.random.default_rng(999)

    # --- Combo 1: hl_core_v2_turbo ---
    c_ds = _make_carry_dataset(n_bars=120, seed=11)
    cut1 = 70
    c_rep_orig = evaluate_carry_v2_upgrade_causal(
        c_ds["prices"], c_ds["funding_rates"],
        signal_funding=c_ds["signal_funding"], hype_funding=c_ds["hype_funding"],
        liquidation_magnet=c_ds["liquidation_magnet"], spread_bp=c_ds["spread_bp"],
        toxicity=c_ds["toxicity"], config=CarryV2Config(periods_per_year=365.0),
    )
    c_px_mut = c_ds["prices"].copy()
    c_px_mut.iloc[cut1 + 1 :] = c_px_mut.iloc[cut1 + 1 :].to_numpy() * rng.uniform(0.2, 8.0, size=c_px_mut.iloc[cut1 + 1 :].shape)
    c_f_mut = c_ds["funding_rates"].copy()
    c_f_mut.iloc[cut1 + 1 :] = rng.normal(0.05, 0.03, size=c_f_mut.iloc[cut1 + 1 :].shape)
    c_sf_mut = c_ds["signal_funding"].copy()
    c_sf_mut.iloc[cut1 + 1 :] = rng.normal(-0.04, 0.02, size=c_sf_mut.iloc[cut1 + 1 :].shape)
    c_hf_mut = c_ds["hype_funding"].copy()
    c_hf_mut.iloc[cut1 + 1 :] = -0.09
    c_liq_mut = c_ds["liquidation_magnet"].copy()
    c_liq_mut.iloc[cut1 + 1 :] = 9.9
    c_tox_mut = c_ds["toxicity"].copy()
    c_tox_mut.iloc[cut1 + 1 :] = 0.99

    c_rep_mut = evaluate_carry_v2_upgrade_causal(
        c_px_mut, c_f_mut, signal_funding=c_sf_mut, hype_funding=c_hf_mut,
        liquidation_magnet=c_liq_mut, spread_bp=c_ds["spread_bp"],
        toxicity=c_tox_mut, config=CarryV2Config(periods_per_year=365.0),
    )
    assert np.array_equal(c_rep_orig.baseline_weights.iloc[: cut1 + 1].to_numpy(), c_rep_mut.baseline_weights.iloc[: cut1 + 1].to_numpy())
    assert np.array_equal(c_rep_orig.upgraded_weights.iloc[: cut1 + 1].to_numpy(), c_rep_mut.upgraded_weights.iloc[: cut1 + 1].to_numpy())
    assert np.array_equal(c_rep_orig.baseline_returns.iloc[: cut1 + 1].to_numpy(), c_rep_mut.baseline_returns.iloc[: cut1 + 1].to_numpy())
    assert np.array_equal(c_rep_orig.upgraded_returns.iloc[: cut1 + 1].to_numpy(), c_rep_mut.upgraded_returns.iloc[: cut1 + 1].to_numpy())
    assert np.array_equal(c_rep_orig.lever_pnl_frame.iloc[: cut1 + 1].to_numpy(), c_rep_mut.lever_pnl_frame.iloc[: cut1 + 1].to_numpy())

    # --- Combo 2: weekend_fade_v2_meta ---
    wk_df = _make_weekend_fade_dataset(n_weekends=50, seed=22)
    cut2 = 30
    wk_rep_orig = evaluate_weekend_fade_v2_causal(wk_df, config=WeekendFadeV2Config())
    wk_mut = wk_df.copy()
    cut_ts = sorted(wk_mut["entry_time"].unique())[cut2]
    fut_mask = wk_mut["entry_time"] > cut_ts
    wk_mut.loc[fut_mask, "fade_return"] = rng.uniform(-0.8, 0.8, size=int(fut_mask.sum()))
    wk_mut.loc[fut_mask, "weekend_move"] = rng.uniform(-0.25, 0.25, size=int(fut_mask.sum()))
    wk_mut.loc[fut_mask, "vol_regime_z"] = rng.uniform(-2.0, 9.0, size=int(fut_mask.sum()))
    wk_mut.loc[fut_mask, "liquidity_depth_usd"] = rng.uniform(1e4, 1e9, size=int(fut_mask.sum()))
    wk_rep_mut = evaluate_weekend_fade_v2_causal(wk_mut, config=WeekendFadeV2Config())
    assert np.array_equal(wk_rep_orig.upgraded_weights.iloc[: cut2 + 1].to_numpy(), wk_rep_mut.upgraded_weights.iloc[: cut2 + 1].to_numpy())
    assert np.array_equal(wk_rep_orig.upgraded_returns.iloc[: cut2 + 1].to_numpy(), wk_rep_mut.upgraded_returns.iloc[: cut2 + 1].to_numpy())
    assert np.array_equal(wk_rep_orig.lever_pnl_frame.iloc[: cut2 + 1].to_numpy(), wk_rep_mut.lever_pnl_frame.iloc[: cut2 + 1].to_numpy())

    # --- Combo 3: bayes_trend_v2_smart ---
    tr_ds = _make_trend_dataset(n_bars=150, seed=33)
    cut3 = 90
    tr_cfg = TrendV2Config(lookbacks=(10, 20, 40), periods_per_year=365.0)
    tr_rep_orig = evaluate_trend_v2_causal(tr_ds["prices"], tr_ds["perp_funding"], tr_ds["future_roll_cost"], config=tr_cfg)
    tr_px_mut = tr_ds["prices"].copy()
    tr_px_mut.iloc[cut3 + 1 :] = tr_px_mut.iloc[cut3 + 1 :].to_numpy() * rng.uniform(0.1, 12.0, size=tr_px_mut.iloc[cut3 + 1 :].shape)
    tr_pf_mut = tr_ds["perp_funding"].copy()
    tr_pf_mut.iloc[cut3 + 1 :] = rng.normal(-0.02, 0.05, size=tr_pf_mut.iloc[cut3 + 1 :].shape)
    tr_fr_mut = tr_ds["future_roll_cost"].copy()
    tr_fr_mut.iloc[cut3 + 1 :] = rng.normal(0.03, 0.02, size=tr_fr_mut.iloc[cut3 + 1 :].shape)
    tr_rep_mut = evaluate_trend_v2_causal(tr_px_mut, tr_pf_mut, tr_fr_mut, config=tr_cfg)
    assert np.array_equal(tr_rep_orig.baseline_weights.iloc[: cut3 + 1].to_numpy(), tr_rep_mut.baseline_weights.iloc[: cut3 + 1].to_numpy())
    assert np.array_equal(tr_rep_orig.upgraded_weights.iloc[: cut3 + 1].to_numpy(), tr_rep_mut.upgraded_weights.iloc[: cut3 + 1].to_numpy())
    assert np.array_equal(tr_rep_orig.upgraded_returns.iloc[: cut3 + 1].to_numpy(), tr_rep_mut.upgraded_returns.iloc[: cut3 + 1].to_numpy())
    assert np.array_equal(tr_rep_orig.lever_pnl_frame.iloc[: cut3 + 1].to_numpy(), tr_rep_mut.lever_pnl_frame.iloc[: cut3 + 1].to_numpy())

    # --- Combo 4: unlock_v2_beta_neutral ---
    un_ds = _make_unlock_dataset(n_bars=140, seed=44)
    cut4 = 85
    un_cfg = UnlockV2Config(periods_per_year=365.0)
    un_rep_orig = evaluate_unlock_v2_causal(un_ds["prices"], un_ds["unlock_schedule"], un_ds["funding_rates"], config=un_cfg)
    un_px_mut = un_ds["prices"].copy()
    un_px_mut.iloc[cut4 + 1 :] = un_px_mut.iloc[cut4 + 1 :].to_numpy() * rng.uniform(0.15, 9.0, size=un_px_mut.iloc[cut4 + 1 :].shape)
    un_sc_mut = un_ds["unlock_schedule"].copy()
    un_sc_mut.iloc[cut4 + 1 :] = rng.uniform(0.0, 0.25, size=un_sc_mut.iloc[cut4 + 1 :].shape)
    un_f_mut = un_ds["funding_rates"].copy()
    un_f_mut.iloc[cut4 + 1 :] = rng.normal(-0.03, 0.02, size=un_f_mut.iloc[cut4 + 1 :].shape)
    un_rep_mut = evaluate_unlock_v2_causal(un_px_mut, un_sc_mut, un_f_mut, config=un_cfg)
    assert np.array_equal(un_rep_orig.baseline_weights.iloc[: cut4 + 1].to_numpy(), un_rep_mut.baseline_weights.iloc[: cut4 + 1].to_numpy())
    assert np.array_equal(un_rep_orig.upgraded_weights.iloc[: cut4 + 1].to_numpy(), un_rep_mut.upgraded_weights.iloc[: cut4 + 1].to_numpy())
    assert np.array_equal(un_rep_orig.upgraded_returns.iloc[: cut4 + 1].to_numpy(), un_rep_mut.upgraded_returns.iloc[: cut4 + 1].to_numpy())
    assert np.array_equal(un_rep_orig.lever_pnl_frame.iloc[: cut4 + 1].to_numpy(), un_rep_mut.lever_pnl_frame.iloc[: cut4 + 1].to_numpy())

    # --- Combo 5: apex_all_weather_superstack ---
    ss_ds = _make_superstack_dataset(n_bars=140, seed=55)
    cut5 = 85
    ss_cfg = SuperstackConfig(periods_per_year=365.0)
    ss_orig = run_all_weather_superstack_audit(
        ss_ds["asset_returns"], ss_ds["sleeve_weights"], ss_ds["market_returns"],
        funding_rates=ss_ds["funding_rates"], sleeve_extra_returns=ss_ds["sleeve_extra_returns"],
        config=ss_cfg,
    )
    ss_ar_mut = ss_ds["asset_returns"].copy()
    ss_ar_mut.iloc[cut5 + 1 :] = rng.normal(0.0, 0.20, size=ss_ar_mut.iloc[cut5 + 1 :].shape)
    ss_mk_mut = ss_ds["market_returns"].copy()
    ss_mk_mut.iloc[cut5 + 1 :] = rng.normal(-0.15, 0.25, size=len(ss_mk_mut.iloc[cut5 + 1 :]))
    ss_sw_mut = {}
    for k, df_w in ss_ds["sleeve_weights"].items():
        w_m = df_w.copy()
        w_m.iloc[cut5 + 1 :] = rng.uniform(-0.1, 0.1, size=w_m.iloc[cut5 + 1 :].shape)
        ss_sw_mut[k] = w_m
    ss_ex_mut = {}
    for k, s_ex in ss_ds["sleeve_extra_returns"].items():
        e_m = s_ex.copy()
        e_m.iloc[cut5 + 1 :] = rng.normal(-0.08, 0.05, size=len(e_m.iloc[cut5 + 1 :]))
        ss_ex_mut[k] = e_m

    ss_mut = run_all_weather_superstack_audit(
        ss_ar_mut, ss_sw_mut, ss_mk_mut,
        funding_rates=ss_ds["funding_rates"], sleeve_extra_returns=ss_ex_mut,
        config=ss_cfg,
    )
    assert np.array_equal(ss_orig.netted_weights.iloc[: cut5 + 1].to_numpy(), ss_mut.netted_weights.iloc[: cut5 + 1].to_numpy())
    assert np.array_equal(ss_orig.sleeve_weights_history.iloc[: cut5 + 1].to_numpy(), ss_mut.sleeve_weights_history.iloc[: cut5 + 1].to_numpy())
    assert np.array_equal(
        ss_orig.superstack_report.upgraded_returns.iloc[: cut5 + 1].to_numpy(),
        ss_mut.superstack_report.upgraded_returns.iloc[: cut5 + 1].to_numpy(),
    )
    assert np.array_equal(
        ss_orig.superstack_report.lever_pnl_frame.iloc[: cut5 + 1].to_numpy(),
        ss_mut.superstack_report.lever_pnl_frame.iloc[: cut5 + 1].to_numpy(),
    )


# ---------------------------------------------------------------------------
# 7. Honest Rejection Protocol (REJECT_NO_EDGE when costs erase edge)
# ---------------------------------------------------------------------------

def test_honest_rejection_when_costs_or_adverse_selection_erase_edge() -> None:
    # Case A: Carry v2 with punishing maker adverse selection + negative net collateral yield -> REJECT_NO_EDGE
    c_ds = _make_carry_dataset(n_bars=120, seed=701)
    # Zero out squeeze shocks so squeeze veto adds nothing, crank collateral fee & maker adverse selection
    zero_liq = pd.DataFrame(0.0, index=c_ds["prices"].index, columns=c_ds["prices"].columns)
    rep_carry_bad = evaluate_carry_v2_upgrade_causal(
        c_ds["prices"],
        c_ds["funding_rates"],
        signal_funding=c_ds["funding_rates"],
        hype_funding=c_ds["hype_funding"],
        liquidation_magnet=zero_liq,
        toxicity=pd.DataFrame(0.40, index=c_ds["prices"].index, columns=c_ds["prices"].columns),
        config=CarryV2Config(
            tbill_yield_apr=0.0,
            collateral_fee_apr=0.08,       # collateral drag wipes out yield
            maker_adverse_scale_bp=120.0,  # toxic maker fills lose heavily
            gp_alpha=1.0,
            no_trade_band=0.0,
            periods_per_year=365.0,
        ),
    )
    assert rep_carry_bad.verdict == VERDICT_REJECT
    assert rep_carry_bad.cumulative_pnl_uplift < 0.0
    assert "negative_net_pnl_uplift" in rep_carry_bad.verdict_reasons

    # Case B: Trend v2 when choppy sideways market + extreme fees leave upgraded Net Sharpe <= 0 -> REJECT_NO_EDGE
    rng_b = np.random.default_rng(702)
    idx_b = pd.date_range("2025-01-01", periods=140, freq="1D")
    cols_b = [f"CHOP{i}" for i in range(6)]
    r_b = rng_b.normal(0.0, 0.015, size=(140, 6))
    px_b = pd.DataFrame(100.0 * np.cumprod(1.0 + r_b, axis=0), index=idx_b, columns=cols_b)
    zf_b = pd.DataFrame(0.0001, index=idx_b, columns=cols_b)
    rep_trend_bad = evaluate_trend_v2_causal(
        px_b,
        zf_b,
        zf_b,
        config=TrendV2Config(
            lookbacks=(10, 20, 40),
            cost_mult=25.0,  # high trading friction erases any residual edge
            periods_per_year=365.0,
        ),
    )
    assert rep_trend_bad.verdict == VERDICT_REJECT
    assert "non_positive_upgraded_sharpe" in rep_trend_bad.verdict_reasons

    # Case C: Weekend Fade v2 when extreme builder fees erase profitability -> REJECT_NO_EDGE
    wk_ds = _make_weekend_fade_dataset(n_weekends=60, seed=703)
    rep_wk_bad = evaluate_weekend_fade_v2_causal(
        wk_ds,
        config=WeekendFadeV2Config(cost_mult=25.0),
    )
    assert rep_wk_bad.verdict == VERDICT_REJECT
    assert "non_positive_upgraded_sharpe" in rep_wk_bad.verdict_reasons

    # Case D: Unlock v2 when hedge fees are huge and BTC crashes (hedge hurts!) -> REJECT_NO_EDGE
    u_ds = _make_unlock_dataset(n_bars=120, seed=704)
    # Invert BTC/prices into a bear market so unhedged short unlock already wins and pricey long BTC hedge loses
    u_px_bear = 100.0 / (u_ds["prices"] / 100.0)
    rep_un_bad = evaluate_unlock_v2_causal(
        u_px_bear,
        u_ds["unlock_schedule"],
        pd.DataFrame(0.0002, index=u_px_bear.index, columns=u_px_bear.columns),
        btc_col="BTC",
        config=UnlockV2Config(hedge_taker_fee_bp=250.0, periods_per_year=365.0),
    )
    assert rep_un_bad.verdict == VERDICT_REJECT
    assert rep_un_bad.cumulative_pnl_uplift < 0.0


# ---------------------------------------------------------------------------
# 8. Strict RFC-8259 JSON Serialization (allow_nan=False) & AST Purity Audit
# ---------------------------------------------------------------------------

def test_strict_json_serialization_and_advisory_only() -> None:
    carry_ds = _make_carry_dataset(n_bars=90, seed=801)
    wk_ds = _make_weekend_fade_dataset(n_weekends=40, seed=802)
    trd_ds = _make_trend_dataset(n_bars=120, seed=803)
    unl_ds = _make_unlock_dataset(n_bars=90, seed=804)
    ss_ds = _make_superstack_dataset(n_bars=100, seed=805)

    res = run_all_weather_superstack_audit(
        ss_ds["asset_returns"],
        ss_ds["sleeve_weights"],
        ss_ds["market_returns"],
        funding_rates=ss_ds["funding_rates"],
        sleeve_extra_returns=ss_ds["sleeve_extra_returns"],
        carry_kwargs={**carry_ds, "config": CarryV2Config(periods_per_year=365.0)},
        weekend_kwargs={"events": wk_ds, "config": WeekendFadeV2Config()},
        trend_kwargs={**trd_ds, "config": TrendV2Config(lookbacks=(10, 20, 40), periods_per_year=365.0)},
        unlock_kwargs={**unl_ds, "btc_col": "BTC", "config": UnlockV2Config(periods_per_year=365.0)},
        config=SuperstackConfig(periods_per_year=365.0),
    )

    payload = res.to_dict()
    assert payload["advisory_only"] is True
    for cid, rep_dict in payload["combo_reports"].items():
        assert rep_dict["advisory_only"] is True, f"{cid} missing advisory_only=True"

    encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
    decoded = json.loads(encoded)
    assert decoded["advisory_only"] is True
    assert len(decoded["upgrade_rankings"]) == 5
    assert math.isfinite(decoded["diversification_ratio"])


def test_ast_zero_network_io_signing_purity() -> None:
    mod_path = Path(__file__).resolve().parents[1] / "apex" / "strategies" / "legacy_upgrade_synergies.py"
    source = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(mod_path))

    forbidden_modules = {
        "requests", "urllib", "http", "httpx", "aiohttp", "socket", "ssl", "websockets",
        "ccxt", "subprocess", "os", "pathlib", "shutil", "tempfile", "io", "sqlite3",
        "eth_account", "web3", "hmac", "secrets", "ftplib", "smtplib",
    }
    forbidden_calls = {"open", "exec", "eval", "__import__", "compile"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                assert root_mod not in forbidden_modules, f"forbidden import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                root_mod = node.module.split(".")[0]
                assert root_mod not in forbidden_modules, f"forbidden from-import: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"forbidden builtin call: {node.func.id}"


def test_shuffled_labels_null_control_and_no_trigger_graceful_handling() -> None:
    """GROUND_TRUTH.md §6.5: randomly shuffled future returns produce zero fabricated edge."""
    rng = np.random.default_rng(1234)
    wk_df = _make_weekend_fade_dataset(n_weekends=70, seed=910)
    # Shuffle realized fade_return independently of features (destroying the economic mechanism)
    wk_null = wk_df.copy()
    wk_null["fade_return"] = rng.normal(0.0, 0.015, size=len(wk_null))
    rep_null = evaluate_weekend_fade_v2_causal(wk_null, config=WeekendFadeV2Config())
    assert abs(sum(rep_null.lever_attribution.values()) - rep_null.cumulative_pnl_uplift) < 1e-9
    assert rep_null.verdict == VERDICT_REJECT

    # Zero-trigger weekend fade dataset (all moves below 1% threshold) stays strictly JSON-safe
    wk_quiet = wk_df.copy()
    wk_quiet["weekend_move"] = 0.002
    rep_quiet = evaluate_weekend_fade_v2_causal(wk_quiet, config=WeekendFadeV2Config())
    assert rep_quiet.diagnostics["total_triggered_trades"] == 0
    assert rep_quiet.verdict == VERDICT_REJECT
    json.dumps(rep_quiet.to_dict(), allow_nan=False)


def test_extreme_pilot_cap_stress_and_config_validation() -> None:
    """Hard pilot caps (5% coin, 2.0x gross, 0.25x net) hold even under extreme 10x sleeve targets."""
    rng = np.random.default_rng(2026)
    idx = pd.date_range("2025-01-01", periods=60, freq="1D")
    coins = [f"C{i:02d}" for i in range(50)]
    ar = pd.DataFrame(rng.normal(0.0, 0.015, size=(60, 50)), index=idx, columns=coins)
    mkt = pd.Series(rng.normal(0.0, 0.015, size=60), index=idx)

    # Deliberately massive directional weights across 50 coins (+0.80 long bias per coin!)
    sw = {
        "hl_core_v2_turbo": pd.DataFrame(rng.uniform(0.20, 0.80, size=(60, 50)), index=idx, columns=coins),
        "bayes_trend_v2_smart": pd.DataFrame(rng.uniform(-0.15, 0.45, size=(60, 50)), index=idx, columns=coins),
    }
    res = run_all_weather_superstack_audit(ar, sw, mkt, config=SuperstackConfig(periods_per_year=365.0))
    w = res.netted_weights.to_numpy(dtype=float)
    assert res.pilot_caps_enforced is True
    assert float(np.max(np.abs(w))) <= PILOT_MAX_COIN + 1e-12
    assert float(np.max(np.sum(np.abs(w), axis=1))) <= PILOT_MAX_GROSS + 1e-12
    assert float(np.max(np.abs(np.sum(w, axis=1)))) <= PILOT_MAX_NET + 1e-12
    json.dumps(res.to_dict(), allow_nan=False)

    # Defensive config validation
    with pytest.raises(ValueError):
        CarryV2Config(max_coin=0.0)
    with pytest.raises(ValueError):
        WeekendFadeV2Config(p_veto=0.70, p_full=0.60)
    with pytest.raises(ValueError):
        TrendV2Config(er_low=0.60, er_high=0.40)
    with pytest.raises(ValueError):
        UnlockV2Config(neutralize_mode="invalid")
    with pytest.raises(ValueError):
        SuperstackConfig(dd_start=0.15, dd_hard=0.10)
