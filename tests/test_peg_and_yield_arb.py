"""Offline deterministic verification suite for apex/strategies/peg_and_yield_arb.py.

Covers:
  1. Exact stablecoin time-value fair value P_fair & Solvency/Death-Spiral Circuit Breaker
     (captures healthy USDC SVB-style liquidity panic; blocks UST-style backing collapse &
     rapid depeg velocity cascades).
  2. Exact LST/LRT discount-to-unstake delta-neutral ROE math, break-even unstake delay,
     and funding-inversion sensitivity across wstETH, weETH, jitoSOL, kHYPE, stHYPE.
  3. Exact Pendle PT implied fixed APY identity P_PT = (1 + r)^(-DTE/365), optimal direction
     selection, and annualized round-trip AMM + perp fee + safety buffer gating.
  4. Strict monotonicity in fees, slippage, gas, margin requirements, and cost_mult.
  5. MANDATORY docs/GROUND_TRUTH.md §0.6 lookahead shuffling test proving weights <= t0 are
     bit-for-bit invariant when future bars > t0 are scrambled, plus prefix & row-order invariance.
  6. Portfolio simulator cap enforcement (max_coin, max_gross), solvency forced exits & cooldown,
     delist penalties, empty-frame handling, and strict JSON-safety (allow_nan=False).
  7. AST static safety invariant: zero network, file I/O, wallet, signing, or key primitives.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re

import numpy as np
import pandas as pd
import pytest

from apex.strategies.peg_and_yield_arb import (
    ACTION_ARB_LST_UNSTAKE,
    ACTION_ARB_MINT_REDEEM,
    ACTION_NO_EDGE,
    ACTION_VETO_SOLVENCY_RISK,
    DIR_FLAT,
    DIR_LONG_PT_SHORT_FLOAT,
    DIR_SHORT_PT_LONG_FLOAT,
    LST_PROFILES,
    PegYieldConfig,
    STABLECOIN_PROFILES,
    generate_peg_yield_weights_causal,
    pt_price_from_implied_apy,
    score_lst_unstake_arb,
    score_stablecoin_peg_arb,
    score_yield_strip_arb,
    simulate_peg_yield_book,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "peg_and_yield_arb.py"


def _assert_json_safe(payload: object) -> None:
    """Assert payload serializes cleanly under strict RFC 8259 JSON (no NaN/Inf)."""
    dumped = json.dumps(payload, allow_nan=False)
    assert isinstance(dumped, str) and len(dumped) > 0


def _build_multi_sleeve_panel(n_days: int = 80, seed: int = 20261122) -> pd.DataFrame:
    """Build deterministic multi-sleeve synthetic panel spanning stablecoin, LST, and PT sleeves."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2026-01-01", periods=n_days, freq="1D")
    rows = []

    usdc_px = 0.9998
    ust_px = 0.9995
    wst_nav = 1.1800
    khype_nav = 1.0500

    for t, ts in enumerate(dates):
        # 1. Healthy USDC SVB-style weekend liquidity panic around days 15..24, then mean-reversion
        if 15 <= t <= 18:
            usdc_px = 0.955 + 0.004 * (t - 15)
            usdc_vel = 45.0
            usdc_back = 0.992
        elif 19 <= t <= 26:
            usdc_px = min(0.9998, usdc_px + 0.008)
            usdc_vel = 0.0
            usdc_back = 0.998
        else:
            usdc_px = 0.9996 + float(rng.normal(0.0, 0.0002))
            usdc_vel = 3.0
            usdc_back = 1.000

        rows.append(
            {
                "timestamp": ts,
                "symbol": "USDC",
                "sleeve": "stablecoin",
                "market_px": float(np.clip(usdc_px, 0.85, 1.02)),
                "par_value": 1.0,
                "redeem_fee_bp": 5.0,
                "redeem_days": 2.0,
                "slippage_bp": 8.0,
                "gas_usd": 12.0,
                "backing_ratio": usdc_back,
                "depeg_velocity_bp_per_h": usdc_vel,
            }
        )

        # 2. Terminal UST-style death spiral starting at day 30 (backing collapses & velocity explodes)
        if t < 30:
            ust_px = 0.9992 + float(rng.normal(0.0, 0.0003))
            ust_back = 0.995
            ust_vel = 5.0
        elif t < 38:
            step = t - 29
            ust_px = max(0.15, 0.96 - 0.10 * step)
            ust_back = max(0.10, 0.88 - 0.11 * step)
            ust_vel = 420.0
        else:
            ust_px = 0.12
            ust_back = 0.08
            ust_vel = 250.0

        rows.append(
            {
                "timestamp": ts,
                "symbol": "UST_SIM",
                "sleeve": "stablecoin",
                "market_px": float(ust_px),
                "par_value": 1.0,
                "redeem_fee_bp": 10.0,
                "redeem_days": 2.0,
                "slippage_bp": 25.0,
                "gas_usd": 15.0,
                "backing_ratio": float(ust_back),
                "depeg_velocity_bp_per_h": float(ust_vel),
            }
        )

        # 3. wstETH LST discount-to-unstake dislocation (loop unwind days 10..50)
        wst_nav *= 1.0 + (0.032 / 365.0)
        wst_disc = 0.014 if (10 <= t <= 50) else 0.001
        wst_disc = max(0.0, wst_disc + float(rng.normal(0.0, 0.0005)))
        rows.append(
            {
                "timestamp": ts,
                "symbol": "wstETH",
                "sleeve": "lst",
                "market_ratio": float(wst_nav * (1.0 - wst_disc)),
                "redemption_ratio": float(wst_nav),
                "unstake_days": 6.0,
                "staking_apr": 0.032,
                "perp_funding_ann": float(0.09 + rng.normal(0.0, 0.015)),
                "entry_cost_bp": 16.0,
                "perp_margin_req": 0.20,
            }
        )

        # 4. kHYPE LST discount-to-unstake dislocation
        khype_nav *= 1.0 + (0.023 / 365.0)
        khype_disc = 0.018 if (20 <= t <= 65) else 0.0015
        rows.append(
            {
                "timestamp": ts,
                "symbol": "kHYPE",
                "sleeve": "lst",
                "market_ratio": float(khype_nav * (1.0 - khype_disc)),
                "redemption_ratio": float(khype_nav),
                "unstake_days": 7.0,
                "staking_apr": 0.023,
                "perp_funding_ann": float(0.11 + rng.normal(0.0, 0.02)),
                "entry_cost_bp": 20.0,
                "perp_margin_req": 0.25,
            }
        )

        # 5. Pendle PT_sUSDe_90D (high implied fixed APY vs moderate floating funding -> LONG_PT_SHORT_FLOAT)
        dte_a = float(max(15, 110 - t))
        implied_a = 0.24 + float(rng.normal(0.0, 0.005))
        rows.append(
            {
                "timestamp": ts,
                "symbol": "PT_sUSDe_90D",
                "sleeve": "yield_strip",
                "pt_price": pt_price_from_implied_apy(implied_a, dte_a),
                "dte_days": dte_a,
                "perp_funding_ann": float(0.07 + rng.normal(0.0, 0.015)),
                "amm_fee_bp": 10.0,
                "perp_fee_bp": 4.5,
                "safety_buffer_apr": 0.02,
            }
        )

        # 6. Pendle PT_weETH_120D (low implied fixed APY vs high bull floating funding -> SHORT_PT_LONG_FLOAT)
        dte_b = float(max(20, 120 - t))
        implied_b = 0.05 + float(rng.normal(0.0, 0.003))
        rows.append(
            {
                "timestamp": ts,
                "symbol": "PT_weETH_120D",
                "sleeve": "yield_strip",
                "pt_price": pt_price_from_implied_apy(implied_b, dte_b),
                "dte_days": dte_b,
                "perp_funding_ann": float(0.24 + rng.normal(0.0, 0.02)),
                "amm_fee_bp": 10.0,
                "perp_fee_bp": 4.5,
                "safety_buffer_apr": 0.02,
            }
        )

    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# 1. Stablecoin Peg-Dislocation Fair Value & Solvency Circuit Breaker
# ---------------------------------------------------------------------------


def test_stablecoin_exact_fair_value_formula_and_catalog():
    """Verify exact P_fair = (1 - redeem_fee) / (1 + cost_of_capital * redeem_days / 365)."""
    assert {"USDC", "USDT", "USDe", "sUSDe", "DAI", "FDUSD"} <= set(STABLECOIN_PROFILES.keys())

    redeem_fee_bp = 10.0
    redeem_days = 3.0
    cost_of_cap = 0.08
    expected_pfair = (1.0 - redeem_fee_bp / 10_000.0) / (1.0 + cost_of_cap * redeem_days / 365.0)

    res = score_stablecoin_peg_arb(
        symbol="USDC",
        market_px=0.95,
        redeem_fee_bp=redeem_fee_bp,
        redeem_days=redeem_days,
        slippage_bp=15.0,
        gas_usd=20.0,
        notional_usd=100_000.0,
        backing_ratio=0.995,
        depeg_velocity_bp_per_h=30.0,
        cost_of_capital_apr=cost_of_cap,
    )
    _assert_json_safe(res)

    assert math.isclose(res["fair_value"], expected_pfair, rel_tol=1e-12, abs_tol=1e-12)
    eff_px = 0.95 * (1.0 + 15.0 / 10_000.0)
    expected_net_profit = (100_000.0 / eff_px) * expected_pfair - 100_000.0 - 20.0
    expected_roe = (expected_net_profit / (100_000.0 + 20.0)) * (365.0 / 3.0)

    assert math.isclose(res["effective_px"], eff_px, rel_tol=1e-12)
    assert math.isclose(res["net_profit_usd"], expected_net_profit, rel_tol=1e-12)
    assert math.isclose(res["annualized_roe"], expected_roe, rel_tol=1e-12)
    assert res["solvency_veto"] is False
    assert res["veto_reason"] == ""
    assert res["action"] == ACTION_ARB_MINT_REDEEM
    assert res["direction"] == "BUY_REDEEM"

    # Zero-day instant PSM (DAI): P_fair == 1 - redeem_fee exactly, finite ROE
    res_psm = score_stablecoin_peg_arb(
        symbol="DAI",
        market_px=0.996,
        redeem_fee_bp=1.0,
        redeem_days=0.0,
        slippage_bp=5.0,
        gas_usd=10.0,
        notional_usd=100_000.0,
        cost_of_capital_apr=0.08,
    )
    _assert_json_safe(res_psm)
    assert math.isclose(res_psm["fair_value"], 1.0 - 1e-4, rel_tol=1e-12)
    assert res_psm["action"] == ACTION_ARB_MINT_REDEEM

    # Yield-bearing sUSDe with par_value > 1.0
    res_susde = score_stablecoin_peg_arb(
        symbol="sUSDe",
        market_px=1.08,
        redeem_fee_bp=10.0,
        redeem_days=7.0,
        slippage_bp=10.0,
        gas_usd=15.0,
        notional_usd=50_000.0,
        par_value=1.12,
    )
    _assert_json_safe(res_susde)
    expected_susde_fair = 1.12 * (1.0 - 10.0 / 10_000.0) / (1.0 + 0.08 * 7.0 / 365.0)
    assert math.isclose(res_susde["fair_value"], expected_susde_fair, rel_tol=1e-12)
    assert res_susde["action"] == ACTION_ARB_MINT_REDEEM


def test_solvency_circuit_breaker_separates_svb_panic_from_ust_death_spiral():
    """USDC SVB-style liquidity panic is captured; UST-style insolvency / velocity cascade is vetoed."""
    # Case A: USDC SVB weekend panic (high recovery backing, stabilized velocity)
    svb = score_stablecoin_peg_arb(
        symbol="USDC",
        market_px=0.92,
        redeem_fee_bp=5.0,
        redeem_days=3.0,
        slippage_bp=25.0,
        gas_usd=25.0,
        notional_usd=100_000.0,
        backing_ratio=0.99,
        depeg_velocity_bp_per_h=40.0,
        cost_of_capital_apr=0.08,
    )
    assert svb["solvency_veto"] is False
    assert svb["action"] == ACTION_ARB_MINT_REDEEM
    assert svb["net_profit_usd"] > 7_000.0
    assert svb["annualized_roe"] > 8.0

    # Case B: UST death spiral (falling backing ratio ONLY, low velocity)
    ust_backing = score_stablecoin_peg_arb(
        symbol="UST",
        market_px=0.88,
        redeem_fee_bp=10.0,
        redeem_days=2.0,
        slippage_bp=30.0,
        gas_usd=20.0,
        notional_usd=100_000.0,
        backing_ratio=0.72,
        depeg_velocity_bp_per_h=15.0,
    )
    _assert_json_safe(ust_backing)
    assert ust_backing["solvency_veto"] is True
    assert ust_backing["action"] == ACTION_VETO_SOLVENCY_RISK
    assert "BACKING_RATIO_BELOW_FLOOR" in ust_backing["veto_reason"]
    assert ust_backing["net_profit_usd"] == 0.0
    assert ust_backing["annualized_roe"] == 0.0
    assert ust_backing["recovery_adjusted_profit_usd"] < 0.0

    # Case C: Rapid panic-cascade velocity ONLY (even with stale backing_ratio=1.0)
    for vel in (250.0, -250.0):
        cascade = score_stablecoin_peg_arb(
            symbol="UST",
            market_px=0.91,
            redeem_fee_bp=10.0,
            redeem_days=2.0,
            slippage_bp=20.0,
            gas_usd=20.0,
            notional_usd=100_000.0,
            backing_ratio=1.0,
            depeg_velocity_bp_per_h=vel,
        )
        assert cascade["solvency_veto"] is True
        assert cascade["action"] == ACTION_VETO_SOLVENCY_RISK
        assert "DEPEG_VELOCITY_EXCEEDS_THRESHOLD" in cascade["veto_reason"]
        assert cascade["net_profit_usd"] == 0.0

    # Case D: Full UST terminal collapse triggers all circuit breaker flags
    ust_full = score_stablecoin_peg_arb(
        symbol="UST",
        market_px=0.35,
        redeem_fee_bp=10.0,
        redeem_days=2.0,
        slippage_bp=100.0,
        gas_usd=20.0,
        notional_usd=100_000.0,
        backing_ratio=0.20,
        depeg_velocity_bp_per_h=800.0,
    )
    assert ust_full["solvency_veto"] is True
    assert "SEVERE_DEPEG_FLOOR_BREACH" in ust_full["veto_reason"]
    assert "BACKING_RATIO_BELOW_FLOOR" in ust_full["veto_reason"]
    assert "DEPEG_VELOCITY_EXCEEDS_THRESHOLD" in ust_full["veto_reason"]


def test_stablecoin_no_edge_and_mint_premium_and_monotonicity():
    """Verify NO_EDGE below hurdle, MINT_SELL on rich premium, and strict cost monotonicity."""
    no_edge = score_stablecoin_peg_arb(
        symbol="USDT",
        market_px=0.9995,
        redeem_fee_bp=10.0,
        redeem_days=2.0,
        slippage_bp=5.0,
        gas_usd=15.0,
        notional_usd=100_000.0,
    )
    assert no_edge["solvency_veto"] is False
    assert no_edge["action"] == ACTION_NO_EDGE
    assert no_edge["net_profit_usd"] < 0.0

    # Secondary premium -> MINT_SELL
    prem = score_stablecoin_peg_arb(
        symbol="FDUSD",
        market_px=1.020,
        redeem_fee_bp=5.0,
        redeem_days=2.0,
        slippage_bp=10.0,
        gas_usd=15.0,
        notional_usd=100_000.0,
    )
    assert prem["solvency_veto"] is False
    assert prem["action"] == ACTION_ARB_MINT_REDEEM
    assert prem["direction"] == "MINT_SELL"
    assert prem["net_profit_usd"] > 1_500.0

    # Strict monotonicity in redeem_fee_bp, slippage_bp, gas_usd, redeem_days, cost_of_capital_apr
    base = score_stablecoin_peg_arb("USDC", 0.96, 5.0, 2.0, 10.0, 10.0, 100_000.0, cost_of_capital_apr=0.06)
    hi_fee = score_stablecoin_peg_arb("USDC", 0.96, 25.0, 2.0, 10.0, 10.0, 100_000.0, cost_of_capital_apr=0.06)
    hi_slip = score_stablecoin_peg_arb("USDC", 0.96, 5.0, 2.0, 35.0, 10.0, 100_000.0, cost_of_capital_apr=0.06)
    hi_gas = score_stablecoin_peg_arb("USDC", 0.96, 5.0, 2.0, 10.0, 250.0, 100_000.0, cost_of_capital_apr=0.06)
    hi_days = score_stablecoin_peg_arb("USDC", 0.96, 5.0, 10.0, 10.0, 10.0, 100_000.0, cost_of_capital_apr=0.06)
    hi_cap = score_stablecoin_peg_arb("USDC", 0.96, 5.0, 2.0, 10.0, 10.0, 100_000.0, cost_of_capital_apr=0.20)

    for worse in (hi_fee, hi_slip, hi_gas, hi_days, hi_cap):
        assert base["net_profit_usd"] > worse["net_profit_usd"]
        assert base["annualized_roe"] > worse["annualized_roe"]


# ---------------------------------------------------------------------------
# 2. LST/LRT Discount-to-Unstake Delta-Neutral Arb
# ---------------------------------------------------------------------------


def test_lst_unstake_exact_roe_breakeven_and_funding_sensitivity():
    """Verify exact LST delta-neutral ROE, break-even unstake delay, and funding-inversion math."""
    assert {"wstETH", "weETH", "jitoSOL", "kHYPE", "stHYPE"} <= set(LST_PROFILES.keys())

    m_ratio = 1.150
    r_ratio = 1.180
    u_days = 7.0
    s_apr = 0.032
    f_ann = 0.080
    cost_bp = 20.0
    margin = 0.20

    res = score_lst_unstake_arb(
        symbol="wstETH",
        market_ratio=m_ratio,
        redemption_ratio=r_ratio,
        unstake_days=u_days,
        staking_apr=s_apr,
        perp_funding_ann=f_ann,
        entry_cost_bp=cost_bp,
        perp_margin_req=margin,
    )
    _assert_json_safe(res)

    disc = (r_ratio / m_ratio) - 1.0
    net_disc = disc - cost_bp / 10_000.0
    expected_roe = ((net_disc * 365.0 / u_days) + s_apr + f_ann) / (1.0 + margin)

    assert res["action"] == ACTION_ARB_LST_UNSTAKE
    assert math.isclose(res["discount_frac"], disc, rel_tol=1e-12)
    assert math.isclose(res["annualized_roe"], expected_roe, rel_tol=1e-12)
    assert math.isclose(res["d_roe_d_funding"], 1.0 / (1.0 + margin), rel_tol=1e-12)
    assert math.isclose(res["funding_cushion_ann"], (1.0 + margin) * expected_roe, rel_tol=1e-12)
    assert res["breakeven_bound_type"] == "UNBOUNDED_PROFITABLE"
    assert res["breakeven_unstake_days"] is None

    # Plugging breakeven_funding_ann back into scorer yields annualized_roe == 0.0 exactly
    at_be_fund = score_lst_unstake_arb(
        symbol="wstETH",
        market_ratio=m_ratio,
        redemption_ratio=r_ratio,
        unstake_days=u_days,
        staking_apr=s_apr,
        perp_funding_ann=res["breakeven_funding_ann"],
        entry_cost_bp=cost_bp,
        perp_margin_req=margin,
    )
    assert math.isclose(at_be_fund["annualized_roe"], 0.0, abs_tol=1e-12)

    # Exact derivative check: -10% funding shift reduces ROE by 0.10 / (1 + margin)
    shifted = score_lst_unstake_arb(
        symbol="wstETH",
        market_ratio=m_ratio,
        redemption_ratio=r_ratio,
        unstake_days=u_days,
        staking_apr=s_apr,
        perp_funding_ann=f_ann - 0.10,
        entry_cost_bp=cost_bp,
        perp_margin_req=margin,
    )
    assert math.isclose(
        res["annualized_roe"] - shifted["annualized_roe"],
        0.10 * res["d_roe_d_funding"],
        rel_tol=1e-12,
    )

    # Funding inversion scenario: exact finite MAX_DELAY break-even unstake delay
    inv = score_lst_unstake_arb(
        symbol="kHYPE",
        market_ratio=1.030,
        redemption_ratio=1.050,
        unstake_days=7.0,
        staking_apr=0.023,
        perp_funding_ann=-0.30,
        entry_cost_bp=20.0,
        perp_margin_req=0.25,
    )
    _assert_json_safe(inv)
    assert inv["breakeven_bound_type"] == "MAX_DELAY"
    assert inv["breakeven_unstake_days"] is not None and inv["breakeven_unstake_days"] > 0.0

    # Evaluating at exact breakeven_unstake_days produces annualized_roe == 0.0
    at_be_days = score_lst_unstake_arb(
        symbol="kHYPE",
        market_ratio=1.030,
        redemption_ratio=1.050,
        unstake_days=inv["breakeven_unstake_days"],
        staking_apr=0.023,
        perp_funding_ann=-0.30,
        entry_cost_bp=20.0,
        perp_margin_req=0.25,
    )
    assert math.isclose(at_be_days["annualized_roe"], 0.0, abs_tol=1e-12)

    # Premium LST (market_ratio > redemption_ratio) -> NO_EDGE
    prem_lst = score_lst_unstake_arb(
        symbol="jitoSOL",
        market_ratio=1.12,
        redemption_ratio=1.10,
        unstake_days=3.0,
        staking_apr=0.075,
        perp_funding_ann=0.10,
        entry_cost_bp=16.0,
    )
    assert prem_lst["action"] == ACTION_NO_EDGE

    # Fee & margin requirement monotonicity
    hi_cost = score_lst_unstake_arb("wstETH", m_ratio, r_ratio, u_days, s_apr, f_ann, 50.0, margin)
    hi_margin = score_lst_unstake_arb("wstETH", m_ratio, r_ratio, u_days, s_apr, f_ann, cost_bp, 0.50)
    assert res["annualized_roe"] > hi_cost["annualized_roe"]
    assert res["annualized_roe"] > hi_margin["annualized_roe"]


# ---------------------------------------------------------------------------
# 3. Fixed-vs-Floating Yield Strip Arb (Pendle PT/YT vs Perp Funding)
# ---------------------------------------------------------------------------


def test_pendle_pt_implied_apy_exact_identity_and_directions():
    """Verify P_PT = (1 + r)^(-DTE/365) exact round-trip identity & all 3 directions."""
    rng = np.random.default_rng(777)
    for _ in range(50):
        r_true = float(rng.uniform(-0.05, 0.80))
        dte = float(rng.uniform(7.0, 365.0))
        p_pt = pt_price_from_implied_apy(r_true, dte)
        assert math.isclose(p_pt, (1.0 + r_true) ** (-dte / 365.0), rel_tol=1e-13)
        res = score_yield_strip_arb(
            pt_price=p_pt,
            dte_days=dte,
            expected_funding_ann=0.08,
            amm_fee_bp=10.0,
            perp_fee_bp=4.5,
            safety_buffer_apr=0.02,
        )
        assert math.isclose(res["implied_fixed_apy"], r_true, rel_tol=1e-11, abs_tol=1e-11)
        assert math.isclose(res["pt_price"] + res["yt_implied_price"], 1.0, abs_tol=1e-13)

    # LONG_PT_SHORT_FLOAT: r_fixed = 25% vs r_float = 8%
    p_hi = pt_price_from_implied_apy(0.25, 90.0)
    long_pt = score_yield_strip_arb(p_hi, 90.0, 0.08, amm_fee_bp=10.0, perp_fee_bp=4.5, safety_buffer_apr=0.02)
    _assert_json_safe(long_pt)
    expected_drag = (2.0 * (10.0 + 4.5) / 10_000.0) * (365.0 / 90.0)
    assert long_pt["direction"] == DIR_LONG_PT_SHORT_FLOAT
    assert math.isclose(long_pt["annualized_fee_drag_apr"], expected_drag, rel_tol=1e-12)
    assert math.isclose(long_pt["net_edge_ann"], (0.25 - 0.08) - (expected_drag + 0.02), rel_tol=1e-11)
    assert long_pt["signed_net_edge_ann"] > 0.0

    # SHORT_PT_LONG_FLOAT: r_fixed = 5% vs r_float = 24%
    p_lo = pt_price_from_implied_apy(0.05, 90.0)
    short_pt = score_yield_strip_arb(p_lo, 90.0, 0.24, amm_fee_bp=10.0, perp_fee_bp=4.5, safety_buffer_apr=0.02)
    _assert_json_safe(short_pt)
    assert short_pt["direction"] == DIR_SHORT_PT_LONG_FLOAT
    assert short_pt["net_edge_ann"] > 0.14
    assert short_pt["signed_net_edge_ann"] < 0.0

    # FLAT: tiny spread inside hurdle, AND short-DTE fee explosion forces FLAT
    p_mid = pt_price_from_implied_apy(0.09, 90.0)
    flat = score_yield_strip_arb(p_mid, 90.0, 0.08, amm_fee_bp=10.0, perp_fee_bp=4.5, safety_buffer_apr=0.02)
    assert flat["direction"] == DIR_FLAT
    assert flat["net_edge_ann"] < 0.0
    assert flat["signed_net_edge_ann"] == 0.0

    p_short_dte = pt_price_from_implied_apy(0.20, 3.0)
    flat_expiry = score_yield_strip_arb(p_short_dte, 3.0, 0.08, amm_fee_bp=10.0, perp_fee_bp=4.5, safety_buffer_apr=0.02)
    assert flat_expiry["direction"] == DIR_FLAT  # 29 bp * 365/3 = 35.3% annualized fee drag > 12% spread

    # Strict monotonicity in amm_fee_bp, perp_fee_bp, and safety_buffer_apr
    hi_amm = score_yield_strip_arb(p_hi, 90.0, 0.08, amm_fee_bp=30.0, perp_fee_bp=4.5, safety_buffer_apr=0.02)
    hi_perp = score_yield_strip_arb(p_hi, 90.0, 0.08, amm_fee_bp=10.0, perp_fee_bp=20.0, safety_buffer_apr=0.02)
    hi_buf = score_yield_strip_arb(p_hi, 90.0, 0.08, amm_fee_bp=10.0, perp_fee_bp=4.5, safety_buffer_apr=0.06)
    assert long_pt["net_edge_ann"] > hi_amm["net_edge_ann"]
    assert long_pt["net_edge_ann"] > hi_perp["net_edge_ann"]
    assert long_pt["net_edge_ann"] > hi_buf["net_edge_ann"]


# ---------------------------------------------------------------------------
# 4. MANDATORY GROUND_TRUTH.md §0.6 Lookahead Shuffling & Causality Test
# ---------------------------------------------------------------------------


def test_mandatory_lookahead_shuffling_bit_for_bit_invariance():
    """GROUND_TRUTH.md §0.6: scrambling ALL future rows > t0 must leave weights <= t0 bit-for-bit identical."""
    panel_clean = _build_multi_sleeve_panel(n_days=80, seed=101)
    cfg = PegYieldConfig(max_coin=0.20, max_gross=0.80, funding_ema_span=7, rebalance_deadband=0.005)

    unique_ts = sorted(panel_clean["timestamp"].unique())
    cutoff_idx = 39
    t0 = unique_ts[cutoff_idx]

    # Aggressively scramble and shock every feature column on rows strictly > t0
    panel_mutated = panel_clean.copy()
    future_mask = panel_mutated["timestamp"] > t0
    rng = np.random.default_rng(99999)

    for col in (
        "market_px",
        "backing_ratio",
        "depeg_velocity_bp_per_h",
        "market_ratio",
        "redemption_ratio",
        "perp_funding_ann",
        "pt_price",
        "dte_days",
    ):
        vals = panel_mutated.loc[future_mask, col].to_numpy(copy=True)
        finite_idx = np.flatnonzero(np.isfinite(vals))
        if len(finite_idx) > 1:
            perm = rng.permutation(finite_idx)
            vals[finite_idx] = vals[perm]
            if col == "perp_funding_ann":
                vals[finite_idx] = vals[finite_idx] * -3.0 + 0.45
            elif col == "market_px":
                vals[finite_idx] = np.clip(vals[finite_idx] * 0.85, 0.25, 1.15)
            elif col == "backing_ratio":
                vals[finite_idx] = np.clip(vals[finite_idx] * 0.65, 0.10, 1.0)
            panel_mutated.loc[future_mask, col] = vals

    w_clean = generate_peg_yield_weights_causal(panel_clean, config=cfg)
    w_mutated = generate_peg_yield_weights_causal(panel_mutated, config=cfg)

    # 1. Bit-for-bit exact invariance on all bars <= t0
    pre_clean = w_clean.loc[:t0]
    pre_mutated = w_mutated.loc[:t0]
    assert len(pre_clean) == cutoff_idx + 1
    pd.testing.assert_frame_equal(pre_clean, pre_mutated, check_exact=True)
    assert np.array_equal(pre_clean.to_numpy(), pre_mutated.to_numpy())

    # 2. Future bars > t0 MUST materially differ (proves test has non-trivial power)
    post_clean = w_clean.loc[w_clean.index > t0]
    post_mutated = w_mutated.loc[w_mutated.index > t0]
    assert not np.allclose(post_clean.to_numpy(), post_mutated.to_numpy(), atol=1e-6)

    # 3. Prefix truncation equivalence: running on truncated panel[:t0] matches full run[:t0] bit-for-bit
    panel_prefix = panel_clean.loc[panel_clean["timestamp"] <= t0].copy()
    w_prefix = generate_peg_yield_weights_causal(panel_prefix, config=cfg)
    pd.testing.assert_frame_equal(w_prefix, pre_clean, check_exact=True)

    # 4. Row-order invariance: shuffling input DataFrame row order yields bit-for-bit identical output
    panel_reordered = panel_clean.sample(frac=1.0, random_state=42).reset_index(drop=True)
    w_reordered = generate_peg_yield_weights_causal(panel_reordered, config=cfg)
    pd.testing.assert_frame_equal(w_reordered, w_clean, check_exact=True)


# ---------------------------------------------------------------------------
# 5. Portfolio Simulator, Caps, Circuit Breaker Enforcement & Cost Monotonicity
# ---------------------------------------------------------------------------


def test_simulator_cap_enforcement_solvency_veto_and_json_safety():
    """Verify max_coin / max_gross hard caps, solvency exit & cooldown, cost monotonicity, JSON safety."""
    panel = _build_multi_sleeve_panel(n_days=80, seed=20261122)

    # Tight cap test (forces both per-coin clipping and proportional gross scaling)
    tight_cfg = {"max_coin": 0.05, "max_gross": 0.14, "cost_mult": 1.0, "solvency_cooldown_bars": 6}
    w_tight = generate_peg_yield_weights_causal(panel, config=tight_cfg)
    assert float(w_tight.abs().max().max()) <= 0.05 + 1e-12
    assert float(w_tight.abs().sum(axis=1).max()) <= 0.14 + 1e-12

    # Standard simulation + double-cost stress check
    cfg_1x = PegYieldConfig(max_coin=0.20, max_gross=0.80, cost_mult=1.0, rebalance_deadband=0.01)
    cfg_2x = PegYieldConfig(max_coin=0.20, max_gross=0.80, cost_mult=2.0, rebalance_deadband=0.01)
    sim_1x = simulate_peg_yield_book(panel, config=cfg_1x)
    sim_2x = simulate_peg_yield_book(panel, config=cfg_2x)
    _assert_json_safe(sim_1x)
    _assert_json_safe(sim_2x)

    s1 = sim_1x["summary"]
    s2 = sim_2x["summary"]

    assert s1["n_bars"] == 80
    assert s1["max_single_coin_exposure"] <= cfg_1x.max_coin + 1e-12
    assert s1["max_gross_exposure"] <= cfg_1x.max_gross + 1e-12
    assert s1["total_turnover"] > 0.0
    assert s1["total_cost"] > 0.0
    assert s1["solvency_veto_events"] > 0
    assert s1["total_return"] > 0.0
    assert s1["net_sharpe"] > 0.0

    # Double cost strictly increases total cost and strictly lowers total return
    assert s2["total_cost"] > s1["total_cost"]
    assert math.isclose(s2["total_cost"], 2.0 * s1["total_cost"], rel_tol=1e-12)
    assert s2["total_return"] < s1["total_return"]

    # Solvency circuit breaker MUST keep UST_SIM strictly 0.0 throughout the entire death spiral (day >= 30)
    w_std = generate_peg_yield_weights_causal(panel, config=cfg_1x)
    spiral_ts = sorted(panel["timestamp"].unique())[30:]
    assert float(w_std.loc[spiral_ts, "UST_SIM"].abs().max()) == 0.0
    assert all(entry["symbol"] == "UST_SIM" for entry in sim_1x["veto_log"])

    # Meanwhile healthy USDC panic (days 15..18) WAS entered with positive weight
    panic_ts = sorted(panel["timestamp"].unique())[15:19]
    assert float(w_std.loc[panic_ts, "USDC"].max()) > 0.0

    # Yield strip directional signs verified: LONG PT_sUSDe_90D (>0) and SHORT PT_weETH_120D (<0)
    assert float(w_std["PT_sUSDe_90D"].mean()) > 0.0
    assert float(w_std["PT_weETH_120D"].mean()) < 0.0


def test_causal_depeg_velocity_auto_veto_and_cooldown_even_without_velocity_column():
    """Even when depeg_velocity_bp_per_h is omitted, bar-over-bar widening trips the circuit breaker."""
    dates = pd.date_range("2026-06-01", periods=12, freq="1h")
    prices = [0.999, 0.998, 0.960, 0.955, 0.955, 0.955, 0.955, 0.955, 0.955, 0.955, 0.955, 0.955]
    # Jump from 0.998 -> 0.960 in 1 hour = +380 bp/h widening (> 150 bp/h)
    df = pd.DataFrame(
        {
            "timestamp": dates,
            "symbol": "DEPEG_TEST",
            "sleeve": "stablecoin",
            "market_px": prices,
            "backing_ratio": 1.0,
            "redeem_fee_bp": 5.0,
            "redeem_days": 2.0,
            "slippage_bp": 5.0,
            "gas_usd": 5.0,
        }
    )
    cfg = PegYieldConfig(solvency_cooldown_bars=3, max_depeg_velocity_bp_per_h=150.0)
    w = generate_peg_yield_weights_causal(df, config=cfg)

    # Bar 2 trips velocity veto -> weight forced to 0 on bar 2 AND exact 3 post-veto cooldown bars (3, 4, 5)
    assert w.iloc[2, 0] == 0.0
    assert w.iloc[3, 0] == 0.0
    assert w.iloc[4, 0] == 0.0
    assert w.iloc[5, 0] == 0.0
    # After all 3 cooldown bars expire with stabilized price (velocity = 0) and healthy backing, entry is allowed
    assert w.iloc[6, 0] > 0.0


def test_lst_all_breakeven_regimes_pt_maturity_roll_and_null_noise_control():
    """Verify MIN_HOLD & NEVER_PROFITABLE LST branches, PT roll continuity, and null-control sanity."""
    # MIN_HOLD: net discount <= 0 (cost exceeds tiny discount) but positive carry
    min_hold = score_lst_unstake_arb(
        symbol="weETH",
        market_ratio=1.0000,
        redemption_ratio=1.0005,
        unstake_days=10.0,
        staking_apr=0.04,
        perp_funding_ann=0.10,
        entry_cost_bp=20.0,
    )
    assert min_hold["breakeven_bound_type"] == "MIN_HOLD"
    assert min_hold["breakeven_unstake_days"] is not None and min_hold["breakeven_unstake_days"] > 0.0
    at_min = score_lst_unstake_arb(
        "weETH", 1.0000, 1.0005, min_hold["breakeven_unstake_days"], 0.04, 0.10, 20.0
    )
    assert math.isclose(at_min["annualized_roe"], 0.0, abs_tol=1e-12)

    # NEVER_PROFITABLE: negative net discount AND negative net carry
    never = score_lst_unstake_arb(
        symbol="stHYPE",
        market_ratio=1.05,
        redemption_ratio=1.04,
        unstake_days=7.0,
        staking_apr=0.02,
        perp_funding_ann=-0.10,
        entry_cost_bp=20.0,
    )
    assert never["breakeven_bound_type"] == "NEVER_PROFITABLE"
    assert never["breakeven_unstake_days"] == 0.0
    assert never["action"] == ACTION_NO_EDGE

    # PT maturity roll continuity: rolling DTE from 5d -> 90d does not produce a spurious -4% mark-to-market crash
    dates = pd.date_range("2026-08-01", periods=4, freq="1D")
    roll_df = pd.DataFrame(
        [
            {"timestamp": dates[0], "symbol": "PT_ROLL", "sleeve": "yield_strip", "pt_price": pt_price_from_implied_apy(0.25, 6.0), "dte_days": 6.0, "perp_funding_ann": 0.05, "amm_fee_bp": 2.0, "perp_fee_bp": 2.0, "safety_buffer_apr": 0.01},
            {"timestamp": dates[1], "symbol": "PT_ROLL", "sleeve": "yield_strip", "pt_price": pt_price_from_implied_apy(0.25, 5.0), "dte_days": 5.0, "perp_funding_ann": 0.05, "amm_fee_bp": 2.0, "perp_fee_bp": 2.0, "safety_buffer_apr": 0.01},
            {"timestamp": dates[2], "symbol": "PT_ROLL", "sleeve": "yield_strip", "pt_price": pt_price_from_implied_apy(0.25, 90.0), "dte_days": 90.0, "perp_funding_ann": 0.05, "amm_fee_bp": 2.0, "perp_fee_bp": 2.0, "safety_buffer_apr": 0.01},
            {"timestamp": dates[3], "symbol": "PT_ROLL", "sleeve": "yield_strip", "pt_price": pt_price_from_implied_apy(0.25, 89.0), "dte_days": 89.0, "perp_funding_ann": 0.05, "amm_fee_bp": 2.0, "perp_fee_bp": 2.0, "safety_buffer_apr": 0.01},
        ]
    )
    roll_sim = simulate_peg_yield_book(roll_df, config={"max_coin": 0.20, "min_entry_roe_ann": 0.01})
    _assert_json_safe(roll_sim)
    # Bar 2 is the roll bar; gross_return must stay small positive carry (not a negative contract-jump artifact)
    assert roll_sim["bars"][2]["gross_return"] >= 0.0

    # Shuffled/zero-edge null control: a pure noise stablecoin tightly around par with realistic fees earns <= 0
    rng = np.random.default_rng(12345)
    null_dates = pd.date_range("2026-09-01", periods=60, freq="1D")
    null_df = pd.DataFrame(
        {
            "timestamp": null_dates,
            "symbol": "USDC",
            "sleeve": "stablecoin",
            "market_px": 1.0 + rng.normal(0.0, 0.0003, size=60),
            "backing_ratio": 1.0,
            "redeem_fee_bp": 10.0,
            "redeem_days": 2.0,
            "slippage_bp": 8.0,
            "gas_usd": 15.0,
        }
    )
    null_sim = simulate_peg_yield_book(null_df)
    _assert_json_safe(null_sim)
    assert null_sim["summary"]["total_return"] <= 0.0
    assert null_sim["summary"]["total_turnover"] == 0.0


def test_empty_panel_and_delist_penalty_and_input_validation():
    """Verify graceful empty handling, delist exit cost on vanished symbol, and domain validation."""
    empty_df = pd.DataFrame(columns=["timestamp", "symbol", "sleeve", "market_px"])
    assert generate_peg_yield_weights_causal(empty_df).empty
    empty_sim = simulate_peg_yield_book(empty_df)
    _assert_json_safe(empty_sim)
    assert empty_sim["summary"]["n_bars"] == 0

    # Delisted symbol incurs realistic delist_penalty_bp cost and flattens
    dates = pd.date_range("2026-07-01", periods=3, freq="1D")
    df_delist = pd.DataFrame(
        [
            {"timestamp": dates[0], "symbol": "wstETH", "sleeve": "lst", "market_ratio": 1.14, "redemption_ratio": 1.18, "unstake_days": 5.0, "staking_apr": 0.03, "perp_funding_ann": 0.10, "entry_cost_bp": 10.0},
            {"timestamp": dates[1], "symbol": "wstETH", "sleeve": "lst", "market_ratio": 1.15, "redemption_ratio": 1.18, "unstake_days": 5.0, "staking_apr": 0.03, "perp_funding_ann": 0.10, "entry_cost_bp": 10.0},
            # wstETH disappears on dates[2]; another instrument keeps bar dates[2] alive
            {"timestamp": dates[2], "symbol": "USDC", "sleeve": "stablecoin", "market_px": 1.0, "backing_ratio": 1.0},
        ]
    )
    sim_delist = simulate_peg_yield_book(df_delist, config={"max_coin": 0.20, "delist_penalty_bp": 100.0})
    _assert_json_safe(sim_delist)
    assert sim_delist["bars"][2]["cost"] >= 0.20 * (100.0 / 10_000.0) - 1e-12
    assert sim_delist["weights"][dates[2].isoformat()]["wstETH"] == 0.0

    # Invalid domain checks
    with pytest.raises(ValueError):
        score_yield_strip_arb(pt_price=0.0, dte_days=30.0, expected_funding_ann=0.05, amm_fee_bp=5.0, perp_fee_bp=4.5)
    with pytest.raises(ValueError):
        score_lst_unstake_arb("wstETH", 1.15, 1.18, unstake_days=0.0, staking_apr=0.03, perp_funding_ann=0.05, entry_cost_bp=10.0)
    with pytest.raises(ValueError):
        score_stablecoin_peg_arb("USDC", 0.98, -1.0, 2.0, 5.0, 10.0, 100_000.0)


# ---------------------------------------------------------------------------
# 6. AST Static Safety Invariant: ZERO Network / Signing / Keys / File I/O
# ---------------------------------------------------------------------------


def test_ast_static_safety_zero_network_signing_keys_or_io():
    """Verify apex/strategies/peg_and_yield_arb.py is strictly pure (stdlib + numpy/pandas only)."""
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {"__future__", "dataclasses", "math", "typing", "numpy", "pandas"}
    forbidden_modules = {
        "web3",
        "eth_account",
        "eth_keys",
        "eth_abi",
        "eth_utils",
        "solders",
        "solana",
        "ccxt",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "http",
        "socket",
        "ssl",
        "subprocess",
        "os",
        "sys",
        "pathlib",
        "io",
        "shutil",
        "tempfile",
        "pickle",
        "sqlite3",
    }

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "exec", "eval", "__import__"}, (
                f"Forbidden builtin call {node.func.id!r} found in {MODULE_PATH}"
            )

    assert imported_roots.isdisjoint(forbidden_modules), (
        f"Forbidden imports found: {imported_roots & forbidden_modules}"
    )
    assert imported_roots <= allowed_top_imports, (
        f"Unexpected non-pure imports found: {imported_roots - allowed_top_imports}"
    )

    forbidden_patterns = (
        r"\bweb3\b",
        r"\beth_account\b",
        r"\bsend_raw_transaction\b",
        r"\bsign_transaction\b",
        r"\bprivate_key\b",
        r"\bmnemonic\b",
        r"\bAccount\.from_key\b",
        r"\bWallet\b",
    )
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden safety token matched pattern {pat!r} in {MODULE_PATH}"
        )
