"""Offline deterministic unit & property tests for the Event & Structural-Flow Alpha Engine.

Verifies every requirement in docs/pending/STRAT_EVENT_STRUCTURAL_ALPHA.md and
docs/GROUND_TRUTH.md (§0, §1, §4, §5, §6):
  1. Cross-venue 8h-vs-1h funding-clock micro-cycle exact math & fee/snapback hurdle rejection
  2. New-listing perp basis & funding convergence liquidity/spread/manipulation filters & sizing
  3. Token-unlock event causality (`announced_at > t` strictly ignored before announcement)
  4. Exact simultaneous beta-neutrality, per-coin cap, and gross cap enforcement
  5. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 lookahead shuffling test (bit-for-bit invariance
     for all weights & backtest rows <= t0 when future bars > t0 are scrambled) + shuffled control
  6. Lagged execution (`weights(t)` executed at `t+1`), Hyperliquid 4.5 bp taker fees,
     funding sign convention, delisting exit penalty, and strict fee/slippage monotonicity
  7. AST zero-network / zero-signing / zero-I/O purity audit and strict JSON safety
"""
from __future__ import annotations

import ast
import inspect
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.strategies import event_structural_alpha as esa


# ---------------------------------------------------------------------------
# Synthetic deterministic fixtures
# ---------------------------------------------------------------------------


def _make_synthetic_panel(
    n_days: int = 120,
    seed: int = 42,
    betas: dict[str, float] | None = None,
    start: str = "2025-01-01",
    freq: str = "D",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Build deterministic multi-coin price and funding panels with known BTC betas."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n_days, freq=freq)
    if betas is None:
        betas = {"ALT1": 1.5, "ALT2": 0.8, "ALT3": 2.1, "ALT4": 1.2}

    btc_ret = rng.normal(0.0005, 0.025, size=n_days)
    data = {"BTC": 50_000.0 * np.exp(np.cumsum(btc_ret))}
    for coin, beta in betas.items():
        idio = rng.normal(0.0, 0.012, size=n_days)
        data[coin] = 100.0 * np.exp(np.cumsum(beta * btc_ret + idio))

    prices_df = pd.DataFrame(data, index=idx, dtype=float)
    funding_df = pd.DataFrame(0.0003, index=idx, columns=prices_df.columns, dtype=float)
    return prices_df, funding_df


# ---------------------------------------------------------------------------
# 1. Cross-Venue Funding-Clock Settlement Micro-Cycle
# ---------------------------------------------------------------------------


def test_funding_clock_cycle_pre_settle_math_and_fee_snapback_rejection():
    # Positive 8h funding (50 bp) vs 1h funding (5 bp), 15 min before 8h settle:
    # Short 8h receives +50 bp, Long 1h pays 1 print = -5 bp -> gross capture = 45 bp.
    # Snapback = 0.65 * 45 = 29.25 bp; roundtrip cost = 12.0 bp -> net = +3.75 bp > 0.
    res_pos = esa.score_funding_clock_cycle(
        funding_8h=0.0050,
        funding_1h=0.0005,
        minutes_to_8h_settle=15.0,
        expected_snapback_frac=0.65,
        roundtrip_cost_bp=12.0,
    )
    assert res_pos["phase"] == "pre_settle"
    assert res_pos["take_trade"] is True
    assert res_pos["direction"] == -1  # SHORT 8h / LONG 1h
    assert res_pos["n_1h_prints"] == 1
    assert res_pos["expected_funding_capture_bp"] == pytest.approx(45.0)
    assert res_pos["predicted_snapback_bp"] == pytest.approx(29.25)
    assert res_pos["net_edge_bp"] == pytest.approx(3.75)
    assert res_pos["reject_reason"] is None
    # Clock-consistent annualisation: 8h * 3 * 365 vs 1h * 24 * 365
    assert res_pos["ann_funding_8h"] == pytest.approx(0.0050 * 3.0 * 365.0)
    assert res_pos["ann_funding_1h"] == pytest.approx(0.0005 * 24.0 * 365.0)
    json.dumps(res_pos, allow_nan=False)

    # Symmetric negative 8h funding (-50 bp vs -5 bp): LONG 8h / SHORT 1h (+1)
    res_neg = esa.score_funding_clock_cycle(
        funding_8h=-0.0050,
        funding_1h=-0.0005,
        minutes_to_8h_settle=15.0,
        expected_snapback_frac=0.65,
        roundtrip_cost_bp=12.0,
    )
    assert res_neg["take_trade"] is True
    assert res_neg["direction"] == 1
    assert res_neg["net_edge_bp"] == pytest.approx(3.75)

    # Snapback eats funding: expected_snapback_frac = 0.80 -> snapback 36 bp, remaining 9 bp < 12 bp cost
    res_snap = esa.score_funding_clock_cycle(
        funding_8h=0.0050,
        funding_1h=0.0005,
        minutes_to_8h_settle=15.0,
        expected_snapback_frac=0.80,
        roundtrip_cost_bp=12.0,
    )
    assert res_snap["take_trade"] is False
    assert res_snap["direction"] == 0
    assert res_snap["candidate_direction"] == -1
    assert res_snap["net_edge_bp"] == pytest.approx(-3.0)
    assert res_snap["reject_reason"] == "insufficient_net_edge"

    # Fee hurdle rejection: small funding (25 bp vs 5 bp -> 20 bp capture, 13 bp snapback, 7 bp < 12 bp cost)
    res_fee = esa.score_funding_clock_cycle(
        funding_8h=0.0025,
        funding_1h=0.0005,
        minutes_to_8h_settle=10.0,
        expected_snapback_frac=0.65,
        roundtrip_cost_bp=12.0,
    )
    assert res_fee["take_trade"] is False
    assert res_fee["direction"] == 0
    assert res_fee["net_edge_bp"] == pytest.approx(-5.0)
    assert res_fee["reject_reason"] == "insufficient_net_edge"

    # Adverse 1h carry (1h funding exceeds 8h print on same sign) strictly rejected
    res_adv = esa.score_funding_clock_cycle(
        funding_8h=0.0010,
        funding_1h=0.0015,
        minutes_to_8h_settle=10.0,
    )
    assert res_adv["take_trade"] is False
    assert res_adv["direction"] == 0
    assert res_adv["reject_reason"] == "adverse_1h_carry"
    assert res_adv["net_edge_bp"] < 0.0


def test_funding_clock_cycle_post_settle_inactive_monotonicity_and_validation():
    # Post-settlement reversal immediately after 8h settle (minutes=0 or 480):
    # Positive 8h funding -> post-settle snapback is LONG 8h / SHORT 1h (+1).
    post_0 = esa.score_funding_clock_cycle(0.0050, 0.0005, 0.0, 0.65, 12.0)
    post_480 = esa.score_funding_clock_cycle(0.0050, 0.0005, 480.0, 0.65, 12.0)
    assert post_0 == post_480
    assert post_0["phase"] == "post_settle"
    assert post_0["take_trade"] is True
    assert post_0["direction"] == 1
    assert post_0["expected_funding_capture_bp"] == 0.0
    assert post_0["predicted_snapback_bp"] == pytest.approx(29.25)
    assert post_0["net_edge_bp"] == pytest.approx(17.25)

    # Decays monotonically with elapsed post-settle minutes (both negative and wrap-around clocks)
    post_10 = esa.score_funding_clock_cycle(0.0050, 0.0005, -10.0, 0.65, 12.0)
    post_470 = esa.score_funding_clock_cycle(0.0050, 0.0005, 470.0, 0.65, 12.0)
    post_25 = esa.score_funding_clock_cycle(0.0050, 0.0005, -25.0, 0.65, 12.0)
    assert post_10 == post_470
    assert post_0["net_edge_bp"] > post_10["net_edge_bp"] > post_25["net_edge_bp"]
    assert post_25["take_trade"] is False
    assert post_25["direction"] == 0

    # Dead-zone outside pre/post windows is strictly inactive
    inactive = esa.score_funding_clock_cycle(0.0100, 0.0005, 200.0, 0.50, 10.0)
    assert inactive["phase"] == "inactive"
    assert inactive["take_trade"] is False
    assert inactive["direction"] == 0
    assert inactive["reject_reason"] == "outside_settlement_window"

    # Monotonicity in roundtrip_cost_bp and expected_snapback_frac
    cost_edges = [
        esa.score_funding_clock_cycle(0.0060, 0.0005, 15.0, 0.50, c)["net_edge_bp"]
        for c in (0.0, 5.0, 12.0, 25.0)
    ]
    assert all(cost_edges[i] > cost_edges[i + 1] for i in range(len(cost_edges) - 1))

    snap_edges = [
        esa.score_funding_clock_cycle(0.0060, 0.0005, 15.0, s, 12.0)["net_edge_bp"]
        for s in (0.0, 0.3, 0.65, 0.95)
    ]
    assert all(snap_edges[i] > snap_edges[i + 1] for i in range(len(snap_edges) - 1))

    # Zero funding signal and invalid inputs
    zero_res = esa.score_funding_clock_cycle(0.0, 0.0001, 15.0)
    assert zero_res["take_trade"] is False and zero_res["reject_reason"] == "zero_funding_signal"
    with pytest.raises(ValueError):
        esa.score_funding_clock_cycle(float("nan"), 0.0, 15.0)
    with pytest.raises(ValueError):
        esa.score_funding_clock_cycle(0.002, 0.0, 15.0, expected_snapback_frac=-0.1)
    with pytest.raises(ValueError):
        esa.score_funding_clock_cycle(0.002, 0.0, 15.0, roundtrip_cost_bp=-1.0)
    with pytest.raises(ValueError):
        esa.score_funding_clock_cycle(0.002, 0.0, 600.0)


# ---------------------------------------------------------------------------
# 2. New-Listing Perpetual Basis & Funding Convergence (T+0h..T+72h)
# ---------------------------------------------------------------------------


def test_new_listing_convergence_filters_illiquid_wide_and_manipulation_traps():
    # Clean liquid listing with +150 bp perp premium and +5 bp/h funding at T+6h -> SHORT perp
    clean = esa.score_new_listing_convergence(
        perp_px=1.0150,
        spot_px=1.0000,
        funding_1h=0.0005,
        hours_since_listing=6.0,
        book_depth_usd=800_000.0,
        spread_bp=12.0,
    )
    assert clean["take_trade"] is True
    assert clean["direction"] == -1
    assert -0.05 <= clean["weight"] < 0.0
    assert clean["stop_loss_perp_px"] == pytest.approx(1.0150 * 1.03)
    assert clean["ann_convergence_edge"] > 0.0
    assert clean["reject_reason"] is None
    json.dumps(clean, allow_nan=False)

    # Discount listing (-150 bp perp discount and -5 bp/h funding) -> LONG perp
    disc = esa.score_new_listing_convergence(
        perp_px=0.9850,
        spot_px=1.0000,
        funding_1h=-0.0005,
        hours_since_listing=6.0,
        book_depth_usd=800_000.0,
        spread_bp=12.0,
    )
    assert disc["take_trade"] is True
    assert disc["direction"] == 1
    assert 0.0 < disc["weight"] <= 0.05
    assert disc["stop_loss_perp_px"] == pytest.approx(0.9850 * 0.97)

    # Illiquid micro-cap trap: depth below min_book_depth_usd ($250k) -> hard reject
    thin = esa.score_new_listing_convergence(
        perp_px=1.0200,
        spot_px=1.0000,
        funding_1h=0.0010,
        hours_since_listing=4.0,
        book_depth_usd=50_000.0,
        spread_bp=10.0,
    )
    assert thin["take_trade"] is False
    assert thin["weight"] == 0.0
    assert thin["direction"] == 0
    assert thin["stop_loss_perp_px"] is None
    assert thin["reject_reason"] == "insufficient_book_depth"

    # Zero depth handled cleanly without ZeroDivisionError or Inf
    zero_depth = esa.score_new_listing_convergence(1.02, 1.0, 0.0005, 4.0, 0.0, 10.0)
    assert zero_depth["take_trade"] is False
    assert zero_depth["reject_reason"] == "insufficient_book_depth"
    json.dumps(zero_depth, allow_nan=False)

    # Wide spread trap (> 35 bp) -> hard reject
    wide = esa.score_new_listing_convergence(
        perp_px=1.0200,
        spot_px=1.0000,
        funding_1h=0.0010,
        hours_since_listing=4.0,
        book_depth_usd=600_000.0,
        spread_bp=60.0,
    )
    assert wide["take_trade"] is False
    assert wide["weight"] == 0.0
    assert wide["reject_reason"] == "excessive_spread"

    # Manipulation / squeeze trap: funding > 1%/h emergency threshold OR basis > 15%
    squeeze_f = esa.score_new_listing_convergence(1.02, 1.0, 0.025, 4.0, 1_000_000.0, 10.0)
    assert squeeze_f["take_trade"] is False and squeeze_f["reject_reason"] == "squeeze_or_manipulation_risk"
    squeeze_b = esa.score_new_listing_convergence(1.25, 1.0, 0.0005, 4.0, 1_000_000.0, 10.0)
    assert squeeze_b["take_trade"] is False and squeeze_b["reject_reason"] == "squeeze_or_manipulation_risk"

    # Past 72h listing window -> hard reject
    stale = esa.score_new_listing_convergence(1.02, 1.0, 0.0005, 73.0, 1_000_000.0, 10.0)
    assert stale["take_trade"] is False and stale["reject_reason"] == "outside_listing_window"

    # Tiny dislocation eaten by taker fees + spread -> hard reject
    tiny = esa.score_new_listing_convergence(1.0010, 1.0000, 0.00002, 10.0, 1_000_000.0, 12.0)
    assert tiny["take_trade"] is False and tiny["reject_reason"] == "insufficient_net_edge"


def test_new_listing_convergence_sizing_bounds_and_monotonicity():
    # Extreme valid dislocation stays strictly bounded by max_weight (default 0.05)
    huge = esa.score_new_listing_convergence(
        perp_px=1.10,
        spot_px=1.00,
        funding_1h=0.008,
        hours_since_listing=1.0,
        book_depth_usd=5_000_000.0,
        spread_bp=5.0,
    )
    assert huge["take_trade"] is True
    assert abs(huge["weight"]) <= 0.05

    # Higher spread monotonically lowers net_edge_bp and |weight|
    spreads = (2.0, 8.0, 18.0, 30.0)
    results = [
        esa.score_new_listing_convergence(1.02, 1.0, 0.0006, 6.0, 1_000_000.0, s)
        for s in spreads
    ]
    assert all(results[i]["net_edge_bp"] > results[i + 1]["net_edge_bp"] for i in range(len(results) - 1))
    assert all(abs(results[i]["weight"]) > abs(results[i + 1]["weight"]) for i in range(len(results) - 1))

    # Deeper book monotonically increases |weight| (up to full_depth_usd)
    depths = (300_000.0, 600_000.0, 1_000_000.0)
    d_res = [
        esa.score_new_listing_convergence(1.02, 1.0, 0.0006, 6.0, d, 10.0)
        for d in depths
    ]
    assert all(abs(d_res[i]["weight"]) < abs(d_res[i + 1]["weight"]) for i in range(len(d_res) - 1))

    # Dict config override & unknown key rejection
    custom = esa.score_new_listing_convergence(
        1.02, 1.0, 0.0005, 10.0, 500_000.0, 10.0, config={"max_weight": 0.02}
    )
    assert custom["take_trade"] is True and abs(custom["weight"]) <= 0.02
    with pytest.raises(ValueError, match="Unknown NewListingConfig"):
        esa.score_new_listing_convergence(1.02, 1.0, 0.0005, 10.0, 500_000.0, 10.0, config={"bogus": 1})


# ---------------------------------------------------------------------------
# 3. Token-Unlock Causality, Windows, Materiality, Beta-Neutrality & Caps
# ---------------------------------------------------------------------------


def test_unlock_event_announcement_causality_and_materiality_filters():
    prices_df, funding_df = _make_synthetic_panel(n_days=90, seed=7)
    idx = prices_df.index

    # Unlock at day 50; announced LATE at day 43 (inside the T-14d..T-1d window [36..49])!
    # Bars 36..42 MUST be strictly 0.0 because announced_at > t.
    # Bars 43..49 MUST be short (< 0). Bar 50 (cliff day) MUST be 0.0.
    unlock_ts = idx[50]
    announced_ts = idx[43]
    events = [
        {
            "coin": "ALT1",
            "unlock_time": unlock_ts,
            "announced_at": announced_ts,
            "unlock_pct_float": 5.0,
            "circulating_liquidity_ratio": 2.0,
        },
        # Retroactively backfilled event (announced AFTER unlock_time) must be invisible before announced_at!
        {
            "coin": "ALT2",
            "unlock_time": idx[40],
            "announced_at": idx[60],
            "unlock_pct_float": 6.0,
            "circulating_liquidity_ratio": 2.0,
        },
        # Undated event (missing announced_at) must be dropped fail-closed.
        {
            "coin": "ALT3",
            "unlock_time": idx[50],
            "unlock_pct_float": 8.0,
            "circulating_liquidity_ratio": 3.0,
        },
        # Below materiality threshold (< 2.0% float) -> ignored.
        {
            "coin": "ALT4",
            "unlock_time": idx[50],
            "announced_at": idx[10],
            "unlock_pct_float": 1.5,
            "circulating_liquidity_ratio": 3.0,
        },
    ]

    w = esa.generate_unlock_flow_weights_causal(
        prices_df, events, funding_df=funding_df, btc_col="BTC", max_coin=0.05, max_gross=2.0
    )

    # ALT1: strictly zero before announced_at (day 43), active short on days 43..49, flat on cliff day 50
    assert (w.loc[: idx[42], "ALT1"] == 0.0).all()
    assert (w.loc[idx[43] : idx[49], "ALT1"] < 0.0).all()
    assert w.loc[idx[50], "ALT1"] == 0.0
    # BTC hedge must be positive (long) when ALT1 is short
    assert (w.loc[idx[43] : idx[49], "BTC"] > 0.0).all()

    # ALT2 (retroactively announced at day 60, past T+7d of day 40): strictly zero everywhere
    assert (w["ALT2"] == 0.0).all()
    # ALT3 (missing announced_at): strictly zero everywhere
    assert (w["ALT3"] == 0.0).all()
    # ALT4 (unlock_pct_float = 1.5 < 2.0): strictly zero everywhere
    assert (w["ALT4"] == 0.0).all()

    # Low circulating_liquidity_ratio (< 0.50 via unlock_usd/adv_usd) is also filtered out
    low_liq_event = [
        {
            "coin": "ALT1",
            "unlock_time": unlock_ts,
            "announced_at": idx[10],
            "unlock_pct_float": 5.0,
            "unlock_usd": 1_000_000.0,
            "adv_usd": 5_000_000.0,  # ratio = 0.20 < 0.50
        }
    ]
    w_low = esa.generate_unlock_flow_weights_causal(prices_df, low_liq_event, funding_df=funding_df)
    assert (w_low == 0.0).all().all()


def test_unlock_post_rebound_conditional_on_deeply_negative_pre_funding():
    prices_df, funding_df = _make_synthetic_panel(n_days=90, seed=11)
    idx = prices_df.index
    unlock_ts = idx[50]

    events = [
        {
            "coin": "ALT1",
            "unlock_time": unlock_ts,
            "announced_at": idx[5],
            "unlock_pct_float": 5.0,
            "circulating_liquidity_ratio": 2.0,
        },
        {
            "coin": "ALT2",
            "unlock_time": unlock_ts,
            "announced_at": idx[5],
            "unlock_pct_float": 5.0,
            "circulating_liquidity_ratio": 2.0,
        },
    ]

    # ALT1 gets deeply negative pre-unlock funding (-15 bp/day in T-7d..T); ALT2 stays positive (+3 bp/day).
    funding_df.loc[idx[43] : idx[50], "ALT1"] = -0.0015
    funding_df.loc[idx[43] : idx[50], "ALT2"] = 0.0003

    w = esa.generate_unlock_flow_weights_causal(prices_df, events, funding_df=funding_df)

    # Pre-unlock (T-14..T-1 = idx[36..49]): both ALT1 and ALT2 are SHORT
    assert (w.loc[idx[36] : idx[49], "ALT1"] < 0.0).all()
    assert (w.loc[idx[36] : idx[49], "ALT2"] < 0.0).all()
    # Cliff day (T=0 = idx[50]): both flat
    assert w.loc[idx[50], "ALT1"] == 0.0
    assert w.loc[idx[50], "ALT2"] == 0.0
    # Post-unlock rebound (T+1..T+7 = idx[51..57]): ALT1 goes LONG (+), ALT2 stays flat (0.0)
    assert (w.loc[idx[51] : idx[57], "ALT1"] > 0.0).all()
    assert (w.loc[idx[51] : idx[57], "ALT2"] == 0.0).all()
    # BTC hedges ALT1 long with SHORT BTC
    assert (w.loc[idx[51] : idx[57], "BTC"] < 0.0).all()
    # After T+7d (idx[58..]): flat again
    assert (w.loc[idx[58] :, "ALT1"] == 0.0).all()

    # Without funding_df, post-unlock rebound never triggers
    w_nofund = esa.generate_unlock_flow_weights_causal(prices_df, events, funding_df=None)
    assert (w_nofund.loc[idx[51] : idx[57], "ALT1"] == 0.0).all()


def test_exact_beta_neutrality_per_coin_and_gross_cap_enforcement():
    betas_true = {f"ALT{i}": 0.6 + 0.35 * i for i in range(1, 7)}
    prices_df, funding_df = _make_synthetic_panel(n_days=100, seed=19, betas=betas_true)
    idx = prices_df.index

    # Simultaneous unlocks across 6 alts (some pre-unlock short, some post-unlock long)
    events = [
        {
            "coin": f"ALT{i}",
            "unlock_time": idx[60],
            "announced_at": idx[5],
            "unlock_pct_float": 6.0,
            "circulating_liquidity_ratio": 2.5,
        }
        for i in range(1, 5)
    ] + [
        {
            "coin": f"ALT{i}",
            "unlock_time": idx[50],
            "announced_at": idx[5],
            "unlock_pct_float": 6.0,
            "circulating_liquidity_ratio": 2.5,
        }
        for i in range(5, 7)
    ]
    funding_df.loc[idx[43] : idx[50], ["ALT5", "ALT6"]] = -0.0020

    # Test both default mainnet cap (max_coin=0.05, max_gross=2.0) and tight gross cap (max_gross=0.08)
    for max_coin, max_gross in [(0.05, 2.0), (0.05, 0.08), (0.03, 0.12)]:
        w = esa.generate_unlock_flow_weights_causal(
            prices_df,
            pd.DataFrame(events),
            funding_df=funding_df,
            btc_col="BTC",
            max_coin=max_coin,
            max_gross=max_gross,
        )
        assert w.abs().sum().sum() > 0.0

        # Exact per-coin cap on EVERY column (including BTC)
        assert float(w.abs().max().max()) <= max_coin + 1e-12
        # Exact gross cap on EVERY bar
        assert float(w.abs().sum(axis=1).max()) <= max_gross + 1e-12

        # Exact BTC beta-neutrality against causal rolling betas on EVERY bar
        causal_betas = esa._causal_rolling_btc_beta(prices_df, "BTC", window_bars=30, min_periods=10, beta_clip=3.0)
        port_beta = (w * causal_betas).sum(axis=1)
        assert float(port_beta.abs().max()) < 1e-12

    # Fail-closed when BTC price is missing/NaN on a bar: weights must go flat rather than unhedged
    px_gap = prices_df.copy()
    px_gap.loc[idx[52], "BTC"] = np.nan
    w_gap = esa.generate_unlock_flow_weights_causal(px_gap, events, funding_df=funding_df)
    assert (w_gap.loc[idx[52]] == 0.0).all()


# ---------------------------------------------------------------------------
# 4. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 Lookahead Shuffling & Control Tests
# ---------------------------------------------------------------------------


def test_lookahead_shuffling_invariance_bit_for_bit():
    """MANDATORY GROUND_TRUTH.md §0.6 / §6.5 lookahead shuffling test.

    Proves that scrambling prices, scrambling funding, and injecting future-announced
    unlock events strictly after cutoff `t0` leaves every target weight and simulated
    backtest row for `t <= t0` BIT-FOR-BIT IDENTICAL.
    """
    prices_df, funding_df = _make_synthetic_panel(n_days=120, seed=101)
    idx = prices_df.index
    t0_pos = 72
    t0 = idx[t0_pos]

    events = [
        {
            "coin": "ALT1",
            "unlock_time": idx[65],
            "announced_at": idx[10],
            "unlock_pct_float": 5.0,
            "circulating_liquidity_ratio": 2.0,
        },
        {
            "coin": "ALT2",
            "unlock_time": idx[80],
            "announced_at": idx[20],
            "unlock_pct_float": 4.0,
            "circulating_liquidity_ratio": 1.5,
        },
    ]
    # Deeply negative funding before ALT1 unlock so both pre-unlock and post-unlock rebound are active around t0.
    funding_df.loc[idx[58] : idx[65], "ALT1"] = -0.0018

    w_orig = esa.generate_unlock_flow_weights_causal(prices_df, events, funding_df=funding_df)
    sim_orig = esa.simulate_event_structural_portfolio(prices_df, events, funding_df=funding_df)

    # Adversarial future perturbation strictly for bars > t0
    rng = np.random.default_rng(999)
    px_adv = prices_df.copy()
    fund_adv = funding_df.copy()
    future_slice = idx[t0_pos + 1 :]
    n_fut = len(future_slice)

    for col in px_adv.columns:
        perm = rng.permutation(n_fut)
        shocks = rng.uniform(0.15, 6.5, size=n_fut)
        px_adv.loc[future_slice, col] = px_adv.loc[future_slice, col].to_numpy()[perm] * shocks
        fund_adv.loc[future_slice, col] = rng.uniform(-0.02, 0.02, size=n_fut)

    # Also add new events announced strictly AFTER t0 (even with unlock_time before t0!)
    events_adv = list(events) + [
        {
            "coin": "ALT3",
            "unlock_time": idx[75],
            "announced_at": idx[t0_pos + 1],
            "unlock_pct_float": 9.0,
            "circulating_liquidity_ratio": 4.0,
        },
        {
            "coin": "ALT4",
            "unlock_time": idx[60],
            "announced_at": idx[t0_pos + 5],
            "unlock_pct_float": 9.0,
            "circulating_liquidity_ratio": 4.0,
        },
    ]

    w_adv = esa.generate_unlock_flow_weights_causal(px_adv, events_adv, funding_df=fund_adv)
    sim_adv = esa.simulate_event_structural_portfolio(px_adv, events_adv, funding_df=fund_adv)

    # BIT-FOR-BIT invariance for every bar <= t0
    assert np.array_equal(w_orig.loc[:t0].to_numpy(), w_adv.loc[:t0].to_numpy())
    # Sanity check: future weights > t0 DID change (adversarial perturbation was material)
    assert not np.array_equal(w_orig.loc[future_slice].to_numpy(), w_adv.loc[future_slice].to_numpy())

    # Backtest bar records for all bars <= t0 are also bit-for-bit identical!
    assert sim_orig["bar_records"][: t0_pos + 1] == sim_adv["bar_records"][: t0_pos + 1]


def test_shuffled_unlock_dates_control_destroys_edge():
    """Shuffled-label control (GROUND_TRUTH.md §6.5): random unlock dates yield <= 0 net return."""
    rng = np.random.default_rng(2026)
    n_days = 240
    idx = pd.date_range("2025-01-01", periods=n_days, freq="D")
    coins = ["ALT1", "ALT2", "ALT3", "ALT4"]
    btc_r = rng.normal(0.0, 0.02, size=n_days)
    px = pd.DataFrame({"BTC": 50_000.0 * np.exp(np.cumsum(btc_r))}, index=idx)
    fund = pd.DataFrame(0.0002, index=idx, columns=["BTC"] + coins)

    true_events = []
    for k, c in enumerate(coins):
        r = 1.0 * btc_r + rng.normal(0.0, 0.004, size=n_days)
        u_pos = 60 + 35 * k
        # Embed genuine pre-unlock supply overhang drop (-1.2%/day) + deeply neg funding + post rebound (+1.2%/day)
        r[u_pos - 13 : u_pos] -= 0.012
        r[u_pos + 2 : u_pos + 8] += 0.012
        px[c] = 100.0 * np.exp(np.cumsum(r))
        fund.loc[idx[u_pos - 7 : u_pos + 1], c] = -0.0015
        true_events.append(
            {
                "coin": c,
                "unlock_time": idx[u_pos],
                "announced_at": idx[5],
                "unlock_pct_float": 5.0,
                "circulating_liquidity_ratio": 2.0,
            }
        )

    true_sim = esa.simulate_event_structural_portfolio(px, true_events, funding_df=fund)
    assert true_sim["metrics"]["total_return"] > 0.0
    assert true_sim["metrics"]["sharpe"] > 1.0

    # Shuffled-label control on pure noise world (no embedded unlock alpha): net return <= 0 due to costs
    px_noise, fund_noise = _make_synthetic_panel(n_days=240, seed=303)
    ctrl_returns = []
    for draw in range(25):
        drng = np.random.default_rng(1000 + draw)
        shuf_events = [
            {
                "coin": c,
                "unlock_time": idx[int(drng.integers(45, n_days - 20))],
                "announced_at": idx[5],
                "unlock_pct_float": 5.0,
                "circulating_liquidity_ratio": 2.0,
            }
            for c in coins
        ]
        ctrl_sim = esa.simulate_event_structural_portfolio(px_noise, shuf_events, funding_df=fund_noise)
        ctrl_returns.append(ctrl_sim["metrics"]["total_return"])
    assert float(np.mean(ctrl_returns)) <= 0.002
    assert true_sim["metrics"]["total_return"] > float(np.mean(ctrl_returns)) + 3.0 * float(np.std(ctrl_returns))


# ---------------------------------------------------------------------------
# 5. Lagged Execution, Exact Hyperliquid Costs, Funding Sign, Delist & Monotonicity
# ---------------------------------------------------------------------------


def test_backtester_strict_lagged_execution_exact_fees_funding_and_delist():
    idx = pd.date_range("2025-01-01", periods=30, freq="D")
    # Constant prices except a single +10% jump on ALT1 at day 10 (decision day) vs -10% drop at day 11 (held day)
    px = pd.DataFrame({"BTC": 100.0, "ALT1": 100.0}, index=idx)
    px.loc[idx[10], "ALT1"] = 110.0  # Happens BEFORE weight at day 10 is held -> must NOT affect PnL!
    px.loc[idx[11:], "ALT1"] = 99.0  # -10% return on day 11 (from 110 -> 99) while SHORT ALT1 is held!

    # Unlock at day 24 -> T-14d is day 10 (first non-zero target weight is at day 10 -> held at day 11!)
    events = [
        {
            "coin": "ALT1",
            "unlock_time": idx[24],
            "announced_at": idx[0],
            "unlock_pct_float": 5.0,
            "circulating_liquidity_ratio": 2.0,
        }
    ]
    # Funding: +0.01 (+1%) on ALT1 on day 11, 0 on BTC -> short ALT1 RECEIVES +0.01 * |w|
    fund = pd.DataFrame(0.0, index=idx, columns=["BTC", "ALT1"])
    fund.loc[idx[11], "ALT1"] = 0.01

    sim = esa.simulate_event_structural_portfolio(
        px,
        events,
        funding_df=fund,
        config={
            "taker_fee_bp": 4.5,
            "spread_slippage_bp": 2.0,
            "alt_extra_slippage_bp": 4.0,
            "max_coin": 0.05,
        },
    )
    recs = sim["bar_records"]

    # Day 10: target weight formed at close of day 10, so held on day 10 is STILL 0.0!
    assert recs[10]["gross"] == 0.0
    assert recs[10]["price_pnl"] == 0.0
    assert recs[10]["cost"] == 0.0

    # Day 11: held(11) = w(10) = {-0.05 ALT1, +0.05 BTC} (default beta=1.0 on flat history)
    # Price PnL = -0.05 * (99/110 - 1) + 0.05 * 0 = +0.005
    # Funding PnL = -(-0.05) * 0.01 = +0.0005 (short receives positive funding)
    # Entry cost = 0.05 * (4.5 + 2.0 + 4.0)e-4 + 0.05 * (4.5 + 2.0)e-4 = 0.05 * 17.0e-4 = 8.5e-5
    assert recs[11]["gross"] == pytest.approx(0.10)
    assert recs[11]["price_pnl"] == pytest.approx(0.005, abs=1e-8)
    assert recs[11]["funding_pnl"] == pytest.approx(0.0005, abs=1e-8)
    assert recs[11]["cost"] == pytest.approx(0.05 * (10.5 + 6.5) * 1e-4, abs=1e-8)
    assert recs[11]["net"] == pytest.approx(0.005 + 0.0005 - 0.05 * 17.0 * 1e-4, abs=1e-8)

    # Causal delist penalty: if ALT1 disappears (NaN) on day 12 while held = -0.05, pay 100 bp on 0.05
    px_delist = px.copy()
    px_delist.loc[idx[12:], "ALT1"] = np.nan
    sim_delist = esa.simulate_event_structural_portfolio(px_delist, events, funding_df=fund)
    assert sim_delist["bar_records"][12]["cost"] >= 0.05 * 100.0 * 1e-4 - 1e-9
    # And day 13 onward is flat (0.0) because ALT1 is no longer alive
    assert sim_delist["bar_records"][13]["gross"] == 0.0


def test_fee_and_slippage_monotonicity_regimes_and_json_safety():
    prices_df, funding_df = _make_synthetic_panel(n_days=110, seed=55)
    idx = prices_df.index
    events = [
        {
            "coin": "ALT1",
            "unlock_time": idx[55],
            "announced_at": idx[5],
            "unlock_pct_float": 5.0,
            "circulating_liquidity_ratio": 2.0,
        },
        {
            "coin": "ALT2",
            "unlock_time": idx[80],
            "announced_at": idx[10],
            "unlock_pct_float": 4.0,
            "circulating_liquidity_ratio": 1.8,
        },
    ]
    funding_df.loc[idx[48] : idx[55], "ALT1"] = -0.0016

    # Monotonicity in taker_fee_bp
    fee_costs, fee_rets = [], []
    for taker_bp in (0.0, 2.0, 4.5, 9.0, 20.0):
        res = esa.simulate_event_structural_portfolio(
            prices_df, events, funding_df=funding_df, config={"taker_fee_bp": taker_bp}
        )
        fee_costs.append(res["metrics"]["total_cost"])
        fee_rets.append(res["metrics"]["total_return"])
        # Strict JSON-safety check (zero NaN/Inf/numpy scalars)
        raw_json = json.dumps(res, allow_nan=False)
        assert isinstance(raw_json, str) and len(raw_json) > 100

    assert all(fee_costs[i] < fee_costs[i + 1] for i in range(len(fee_costs) - 1))
    assert all(fee_rets[i] > fee_rets[i + 1] for i in range(len(fee_rets) - 1))

    # Monotonicity in cost_mult (0.5x, 1.0x, 2.0x double-cost stress)
    mult_rets = [
        esa.simulate_event_structural_portfolio(
            prices_df, events, funding_df=funding_df, config={"cost_mult": cm}
        )["metrics"]["total_return"]
        for cm in (0.5, 1.0, 2.0, 3.0)
    ]
    assert all(mult_rets[i] > mult_rets[i + 1] for i in range(len(mult_rets) - 1))

    # Determinism & full regime structure
    r1 = esa.simulate_event_structural_portfolio(prices_df, events, funding_df=funding_df)
    r2 = esa.simulate_event_structural_portfolio(prices_df, events, funding_df=funding_df)
    assert r1 == r2
    assert r1["turnover"]["total_turnover"] > 0.0
    assert r1["turnover"]["max_abs_ex_ante_beta"] < 1e-10
    for key in ("active", "flat", "net_short_alts", "net_long_alts", "btc_up", "btc_down", "high_vol", "low_vol"):
        assert key in r1["regimes"]
        assert "sharpe" in r1["regimes"][key]

    # Empty DataFrame edge case is cleanly JSON-safe
    empty_res = esa.simulate_event_structural_portfolio(pd.DataFrame(), events)
    assert empty_res["metrics"]["bars"] == 0
    json.dumps(empty_res, allow_nan=False)

    # 1-bar-late signal_lag=1 stress hook shifts held exposure by exactly 1 bar
    sim_lag0 = esa.simulate_event_structural_portfolio(prices_df, events, funding_df=funding_df, config={"signal_lag": 0})
    sim_lag1 = esa.simulate_event_structural_portfolio(prices_df, events, funding_df=funding_df, config={"signal_lag": 1})
    first_active_0 = next(i for i, rec in enumerate(sim_lag0["bar_records"]) if rec["gross"] > 0.0)
    first_active_1 = next(i for i, rec in enumerate(sim_lag1["bar_records"]) if rec["gross"] > 0.0)
    assert first_active_1 == first_active_0 + 1
    assert sim_lag1["turnover"]["max_abs_ex_ante_beta"] < 1e-10


def test_unlock_hourly_frequency_and_tz_aware_timestamps():
    # Hourly UTC-aware panel (24 bars/day) verifies causal bars_per_day inference and tz normalization
    px_h, fund_h = _make_synthetic_panel(n_days=24 * 35, seed=77, betas={"ALT1": 1.3}, freq="h")
    px_h.index = px_h.index.tz_localize("UTC")
    fund_h.index = fund_h.index.tz_localize("UTC")
    # Convert daily funding rate to hourly per-bar rate: -0.0015/day => -0.0015 / 24 per hour
    fund_h["ALT1"] = 0.0003 / 24.0
    unlock_ts = px_h.index[24 * 25]
    fund_h.loc[unlock_ts - pd.Timedelta(days=7) : unlock_ts, "ALT1"] = -0.0015 / 24.0

    events = [
        {
            "coin": "ALT1",
            "unlock_time": unlock_ts.isoformat(),
            "announced_at": px_h.index[24 * 2].isoformat(),
            "unlock_pct_float": 5.0,
            "circulating_liquidity_ratio": 2.0,
        }
    ]
    w_h = esa.generate_unlock_flow_weights_causal(px_h, events, funding_df=fund_h)
    # Pre-unlock short active at T-5d, flat at cliff T=0, post-unlock rebound long active at T+3d
    assert w_h.loc[unlock_ts - pd.Timedelta(days=5), "ALT1"] < 0.0
    assert w_h.loc[unlock_ts, "ALT1"] == 0.0
    assert w_h.loc[unlock_ts + pd.Timedelta(days=3), "ALT1"] > 0.0
    assert float(w_h.abs().max().max()) <= 0.05 + 1e-12

    sim_h = esa.simulate_event_structural_portfolio(px_h, events, funding_df=fund_h)
    assert sim_h["metrics"]["bars_per_year"] == pytest.approx(8760.0)
    assert sim_h["turnover"]["max_abs_ex_ante_beta"] < 1e-10
    json.dumps(sim_h, allow_nan=False)


# ---------------------------------------------------------------------------
# 6. AST Zero-Network / Zero-Signing / Zero-I/O Purity Audit
# ---------------------------------------------------------------------------


def test_ast_zero_network_signing_and_io_purity():
    src_path = Path(inspect.getsourcefile(esa))
    tree = ast.parse(src_path.read_text(encoding="utf-8"))

    allowed_roots = {"__future__", "dataclasses", "math", "typing", "numpy", "pandas"}
    forbidden_calls = {"open", "eval", "exec", "__import__", "input", "breakpoint", "compile"}

    imported_roots: set[str] = set()
    called_names: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                # Reject pandas/file I/O methods like to_csv, read_parquet, to_json, etc.
                assert not node.func.attr.startswith(("read_", "to_csv", "to_parquet", "to_pickle", "to_hdf", "to_sql"))

    unexpected_imports = imported_roots - allowed_roots
    assert not unexpected_imports, f"Forbidden import(s) detected: {sorted(unexpected_imports)}"

    bad_calls = called_names & forbidden_calls
    assert not bad_calls, f"Forbidden I/O or dynamic call(s) detected: {sorted(bad_calls)}"
