"""Offline deterministic verification suite for apex/strategies/defi_liquidation_keeper.py.

Covers:
  1. Protocol profiles completeness (`aave_v3_arb`, `morpho_blue_base`, `compound_v3_eth`,
     `kamino_sol`, `hyperlend_hyperevm`) & Morpho LIF formula.
  2. Exact multi-asset Health Factor, distance-to-liquidation %, boundary HF == 1.0, zero-debt.
  3. Close-factor 50% vs 100% step at HF < 0.95, dust wipeout, collateral cap, and nonlinear
     CPMM partial-repay optimization verified against analytical closed-form optimum.
  4. Two-layer bad-debt refusal (underwater collateral rejected with 0 loss; slippage /
     stale-oracle negative recovery rejected with 0 loss) and GAS_UNPROFITABLE filtering.
  5. Zero-capital flashloan fee comparison: 0 bp (Balancer V3 / Morpho / UniV4) vs 5 bp Aave V3.
  6. Strictly causal OEV trigger detection (deviation threshold boundary, imminent vs already
     liquidatable, heartbeat window).
  7. Crash-tape cascade replay: private bundle (zero revert burn) vs public mempool revert burn
     and competitive win-rate sensitivity dominance.
  8. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 lookahead shuffling test: scrambling all oracle and
     reference frames strictly after step `t` leaves all decisions/plans/PnL at steps `<= t`
     bit-for-bit identical.
  9. Strict JSON-safety (`allow_nan=False`) and AST static security invariant (zero signing,
     wallet, private-key, web3, or network/I/O imports or identifiers).
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import re

import numpy as np
import pytest

from apex.strategies.defi_liquidation_keeper import (
    BorrowerPosition,
    CascadeSimConfig,
    LiquidationPlan,
    PROTOCOL_PROFILES,
    STATUS_BAD_DEBT_REFUSED,
    STATUS_GAS_UNPROFITABLE,
    STATUS_HEALTHY_SKIP,
    STATUS_PROFITABLE_ATOMIC,
    compute_health_factor,
    make_cpmm_slippage_fn,
    make_linear_slippage_fn,
    morpho_lif_bonus_bp,
    optimal_competitive_tip_share,
    predict_oev_trigger,
    simulate_liquidation_cascade_tape,
    size_and_price_liquidation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "defi_liquidation_keeper.py"


def _make_eth_usdc_pos(
    pos_id: str = "pos_1",
    *,
    eth_qty: float = 10.0,
    usdc_debt: float = 20_000.0,
    eth_lt: float = 0.85,
    protocol: str = "aave_v3_arb",
) -> BorrowerPosition:
    return BorrowerPosition(
        position_id=pos_id,
        protocol=protocol,
        collaterals={"ETH": eth_qty},
        debts={"USDC": usdc_debt},
        liquidation_thresholds={"ETH": eth_lt},
    )


# ---------------------------------------------------------------------------
# 1. Protocol profiles & Morpho LIF sanity
# ---------------------------------------------------------------------------


def test_protocol_profiles_required_entries_and_bounds():
    expected_keys = {
        "aave_v3_arb",
        "morpho_blue_base",
        "compound_v3_eth",
        "kamino_sol",
        "hyperlend_hyperevm",
    }
    assert expected_keys <= set(PROTOCOL_PROFILES.keys())

    for key in expected_keys:
        prof = PROTOCOL_PROFILES[key]
        assert prof.name == key
        assert 400.0 <= prof.liquidation_bonus_bp <= 1000.0
        assert 0.0 < prof.close_factor_std <= prof.close_factor_deep <= 1.0
        assert prof.deep_hf_threshold == pytest.approx(0.95)
        assert prof.flashloan_fee_bp >= 0.0
        assert prof.avg_gas_usd >= 0.0
        assert isinstance(prof.private_bundle_supported, bool)
        # Strict JSON safety on profile export
        json.dumps(prof.to_dict(), allow_nan=False)

    assert PROTOCOL_PROFILES["aave_v3_arb"].flashloan_fee_bp == 5.0
    assert PROTOCOL_PROFILES["morpho_blue_base"].flashloan_fee_bp == 0.0
    assert PROTOCOL_PROFILES["kamino_sol"].flashloan_fee_bp == 0.0
    assert PROTOCOL_PROFILES["compound_v3_eth"].private_bundle_supported is True
    assert PROTOCOL_PROFILES["kamino_sol"].private_bundle_supported is True

    # Morpho Blue 86% LLTV -> LIF = 1 / (0.3 * 0.86 + 0.7) = 1 / 0.958 -> ~438.41 bp
    lif_bp = morpho_lif_bonus_bp(0.86)
    assert lif_bp == pytest.approx((1.0 / 0.958 - 1.0) * 10_000.0, rel=1e-12)


# ---------------------------------------------------------------------------
# 2. Exact Health Factor math (single-asset, multi-asset, boundaries)
# ---------------------------------------------------------------------------


def test_health_factor_exact_multi_asset_and_boundaries():
    pos = BorrowerPosition(
        position_id="multi_1",
        protocol="aave_v3_arb",
        collaterals={"ETH": 5.0, "WBTC": 0.25},
        debts={"USDC": 18_000.0, "USDT": 7_000.0},
        liquidation_thresholds={"ETH": 0.825, "WBTC": 0.78},
    )
    prices = {"ETH": 3_000.0, "WBTC": 80_000.0, "USDC": 1.0, "USDT": 1.0}
    # Collateral: 5*3000 + 0.25*80000 = 15000 + 20000 = 35000
    # Weighted:   15000*0.825 + 20000*0.78 = 12375 + 15600 = 27975
    # Debt:       18000 + 7000 = 25000
    # HF:         27975 / 25000 = 1.119
    m = compute_health_factor(pos, prices)
    assert m.collateral_usd == pytest.approx(35_000.0, rel=1e-12)
    assert m.weighted_collateral_usd == pytest.approx(27_975.0, rel=1e-12)
    assert m.debt_usd == pytest.approx(25_000.0, rel=1e-12)
    assert m.health_factor == pytest.approx(1.119, rel=1e-12)
    assert m.distance_to_liquidation_pct == pytest.approx((1.0 - 1.0 / 1.119) * 100.0, rel=1e-12)
    assert m.is_liquidatable is False
    assert m.is_underwater is False

    # Exact HF == 1.0 boundary -> still healthy (NOT liquidatable)
    pos_eq = _make_eth_usdc_pos(eth_qty=10.0, usdc_debt=25_500.0, eth_lt=0.85)
    m_eq = compute_health_factor(pos_eq, {"ETH": 3_000.0, "USDC": 1.0})
    assert m_eq.health_factor == pytest.approx(1.0, rel=1e-12)
    assert m_eq.distance_to_liquidation_pct == pytest.approx(0.0, abs=1e-12)
    assert m_eq.is_liquidatable is False

    # Just below 1.0 -> liquidatable, negative distance to liquidation
    m_below = compute_health_factor(pos_eq, {"ETH": 2_999.0, "USDC": 1.0})
    assert m_below.health_factor < 1.0
    assert m_below.distance_to_liquidation_pct < 0.0
    assert m_below.is_liquidatable is True

    # Zero debt -> infinite HF, non-liquidatable, JSON-safe dict export
    pos_zero_debt = _make_eth_usdc_pos(eth_qty=2.0, usdc_debt=0.0)
    m_zero = compute_health_factor(pos_zero_debt, {"ETH": 3_000.0, "USDC": 1.0})
    assert math.isinf(m_zero.health_factor)
    assert m_zero.is_liquidatable is False
    assert m_zero.distance_to_liquidation_pct == 100.0
    d_zero = m_zero.to_dict()
    assert d_zero["health_factor"] is None
    json.dumps(d_zero, allow_nan=False)


# ---------------------------------------------------------------------------
# 3. Close-factor 50% vs 100% step, dust wipeout, collateral cap & CPMM sizing
# ---------------------------------------------------------------------------


def test_close_factor_50_vs_100_step_and_dust_rule():
    flat_slip = lambda _usd: 0.002  # 20 bp flat slippage

    # Band 1: 0.95 <= HF < 1.0 -> 50% close factor on aave_v3_arb
    # Col = 10 ETH @ $2,280 = $22,800; LT = 0.85 -> weighted = $19,380; Debt = $20,000 -> HF = 0.969
    pos_std = _make_eth_usdc_pos("std_cf", eth_qty=10.0, usdc_debt=20_000.0, eth_lt=0.85)
    plan_std = size_and_price_liquidation(
        pos_std,
        {"ETH": 2_280.0, "USDC": 1.0},
        flat_slip,
        "aave_v3_arb",
        flashloan_fee_bp=0.0,
        gas_usd=1.5,
        tip_share=0.75,
    )
    assert isinstance(plan_std, LiquidationPlan)
    assert plan_std.status == STATUS_PROFITABLE_ATOMIC
    assert plan_std.executable is True
    assert plan_std.health_factor == pytest.approx(0.969, rel=1e-12)
    assert plan_std.close_factor_applied == pytest.approx(0.50)
    assert plan_std.optimal_repay_usd == pytest.approx(10_000.0, rel=1e-12)
    assert plan_std.seized_collateral_usd == pytest.approx(10_500.0, rel=1e-12)
    assert plan_std.seized_collateral_units == pytest.approx(10_500.0 / 2_280.0, rel=1e-12)
    # Gross = 10500 * (1 - 0.002) - 10000 = 10479 - 10000 = 479.0
    assert plan_std.gross_profit_usd == pytest.approx(479.0, rel=1e-12)
    # Pre-tip = 477.5; tip = 0.75 * 477.5 = 358.125; net = 119.375
    assert plan_std.builder_tip_usd == pytest.approx(358.125, rel=1e-12)
    assert plan_std.net_profit_usd == pytest.approx(119.375, rel=1e-12)

    # Exact HF == 0.95 boundary stays in standard 50% band (0.95 <= HF < 1.0)
    # Weighted = 20_000 * 0.95 = 19_000 -> col = 19_000 / 0.85 = 22352.941176...
    px_at_095 = (20_000.0 * 0.95 / 0.85) / 10.0
    plan_at_095 = size_and_price_liquidation(
        pos_std, {"ETH": px_at_095, "USDC": 1.0}, flat_slip, "aave_v3_arb", flashloan_fee_bp=0.0, gas_usd=1.5, tip_share=0.75
    )
    assert plan_at_095.close_factor_applied == pytest.approx(0.50)
    assert plan_at_095.optimal_repay_usd == pytest.approx(10_000.0, rel=1e-12)

    # Band 2: HF < 0.95 -> 100% full close factor
    # Col = 10 ETH @ $2,200 = $22,000; weighted = $18,700; Debt = $20,000 -> HF = 0.935 < 0.95
    plan_deep = size_and_price_liquidation(
        pos_std,
        {"ETH": 2_200.0, "USDC": 1.0},
        flat_slip,
        "aave_v3_arb",
        flashloan_fee_bp=0.0,
        gas_usd=1.5,
        tip_share=0.75,
    )
    assert plan_deep.status == STATUS_PROFITABLE_ATOMIC
    assert plan_deep.health_factor == pytest.approx(0.935, rel=1e-12)
    assert plan_deep.close_factor_applied == pytest.approx(1.00)
    assert plan_deep.optimal_repay_usd == pytest.approx(20_000.0, rel=1e-12)
    assert plan_deep.seized_collateral_usd == pytest.approx(21_000.0, rel=1e-12)

    # Band 3: Collateral cap binds when solvent (100% < col/debt < 105%)
    # Col = 10 ETH @ $2,060 = $20,600; Debt = $20,000 -> HF = 0.8755 < 0.95 -> CF = 100%,
    # but collateral cap = 20_600 / 1.05 = 19_619.0476 < 20_000
    plan_capped = size_and_price_liquidation(
        pos_std,
        {"ETH": 2_060.0, "USDC": 1.0},
        flat_slip,
        "aave_v3_arb",
        flashloan_fee_bp=0.0,
        gas_usd=1.5,
        tip_share=0.75,
    )
    assert plan_capped.status == STATUS_PROFITABLE_ATOMIC
    assert plan_capped.optimal_repay_usd == pytest.approx(20_600.0 / 1.05, rel=1e-12)
    assert plan_capped.seized_collateral_usd == pytest.approx(20_600.0, rel=1e-12)

    # Band 4: Small-dust position (debt <= dust_debt_usd = $50) gets 100% CF even when 0.95 <= HF < 1.0
    pos_dust = _make_eth_usdc_pos("dust", eth_qty=0.0228, usdc_debt=45.6 / 1.14, eth_lt=0.85)
    # Col = 0.0228 * 2000 = $45.60; Debt = $40.00 -> HF = 45.6 * 0.85 / 40 = 0.969 (in [0.95, 1.0))
    plan_dust = size_and_price_liquidation(
        pos_dust,
        {"ETH": 2_000.0, "USDC": 1.0},
        flat_slip,
        "aave_v3_arb",
        flashloan_fee_bp=0.0,
        gas_usd=0.25,
        tip_share=0.20,
    )
    assert plan_dust.health_factor == pytest.approx(0.969, rel=1e-12)
    assert plan_dust.close_factor_applied == pytest.approx(1.00)
    assert plan_dust.optimal_repay_usd == pytest.approx(40.0, rel=1e-12)
    assert plan_dust.status == STATUS_PROFITABLE_ATOMIC


def test_nonlinear_cpmm_optimal_partial_repay_matches_closed_form():
    """On a whale liquidation into a finite-depth CPMM, optimizer finds analytical R* < R_max."""
    # Whale: $11.5M collateral, $10M debt -> HF = 0.9775 -> CF = 50% -> R_max = $5,000,000
    whale = _make_eth_usdc_pos("whale", eth_qty=5_000.0, usdc_debt=10_000_000.0, eth_lt=0.85)
    prices = {"ETH": 2_300.0, "USDC": 1.0}
    depth = 2_000_000.0
    dex_fee_bp = 5.0
    cpmm_slip = make_cpmm_slippage_fn(depth, dex_fee_bp=dex_fee_bp)

    plan = size_and_price_liquidation(
        whale,
        prices,
        cpmm_slip,
        "aave_v3_arb",
        flashloan_fee_bp=0.0,
        gas_usd=1.0,
        tip_share=0.50,
    )
    assert plan.status == STATUS_PROFITABLE_ATOMIC

    # Exact closed-form CPMM optimum: R* = X / (gamma * (1 + b)) * (sqrt(gamma*(1+b)/(1+phi)) - 1)
    gamma = 1.0 - dex_fee_bp / 10_000.0
    b = 0.05
    r_closed = (depth / (gamma * (1.0 + b))) * (math.sqrt(gamma * (1.0 + b)) - 1.0)
    assert r_closed < 100_000.0  # far below R_max = $5,000,000!
    assert plan.optimal_repay_usd == pytest.approx(r_closed, rel=1e-5)

    # Confirm blind full R_max would have suffered catastrophic slippage loss
    seized_full = 5_000_000.0 * (1.0 + b)
    gross_full = seized_full * (1.0 - cpmm_slip(seized_full)) - 5_000_000.0
    assert gross_full < -3_000_000.0
    assert plan.gross_profit_usd > 1_000.0


# ---------------------------------------------------------------------------
# 4. Bad-debt refusal (0 loss) & GAS_UNPROFITABLE / HEALTHY_SKIP gates
# ---------------------------------------------------------------------------


def test_bad_debt_refusal_underwater_and_excess_slippage_zero_loss():
    flat_slip = lambda _usd: 0.002

    # Case A: Underwater collateral (collateral $16,000 < debt $20,000 -> protocol bad debt)
    pos_uw = _make_eth_usdc_pos("bad_debt_1", eth_qty=10.0, usdc_debt=20_000.0, eth_lt=0.85)
    plan_uw = size_and_price_liquidation(
        pos_uw,
        {"ETH": 1_600.0, "USDC": 1.0},
        flat_slip,
        "aave_v3_arb",
        flashloan_fee_bp=0.0,
        gas_usd=1.5,
        tip_share=0.75,
    )
    assert plan_uw.status == STATUS_BAD_DEBT_REFUSED
    assert plan_uw.executable is False
    assert plan_uw.optimal_repay_usd == 0.0
    assert plan_uw.seized_collateral_usd == 0.0
    assert plan_uw.net_profit_usd == 0.0
    assert plan_uw.bad_debt_shortfall_usd == pytest.approx(4_000.0, rel=1e-12)

    # Case B: Marginally solvent at oracle ($22,000 col vs $20,000 debt),
    # BUT illiquid long-tail collateral has 8% DEX slippage > 5% bonus -> negative gross recovery
    illiquid_slip = lambda _usd: 0.08
    plan_slip = size_and_price_liquidation(
        pos_uw,
        {"ETH": 2_200.0, "USDC": 1.0},
        illiquid_slip,
        "aave_v3_arb",
        flashloan_fee_bp=0.0,
        gas_usd=1.5,
        tip_share=0.75,
    )
    assert plan_slip.status == STATUS_BAD_DEBT_REFUSED
    assert plan_slip.executable is False
    assert plan_slip.optimal_repay_usd == 0.0
    assert plan_slip.net_profit_usd == 0.0
    assert plan_slip.bad_debt_shortfall_usd > 0.0

    # Case C: Stale oracle ($2,280) vs crashed real DEX market ($2,050) -> seized units worth less than debt
    plan_stale = size_and_price_liquidation(
        pos_uw,
        {"ETH": 2_280.0, "USDC": 1.0},
        flat_slip,
        "aave_v3_arb",
        flashloan_fee_bp=0.0,
        gas_usd=1.5,
        tip_share=0.75,
        market_prices={"ETH": 2_050.0, "USDC": 1.0},
    )
    assert plan_stale.status == STATUS_BAD_DEBT_REFUSED
    assert plan_stale.executable is False
    assert plan_stale.net_profit_usd == 0.0

    # Case D: GAS_UNPROFITABLE (positive pre-gas spread, but gas > gross profit)
    pos_tiny = _make_eth_usdc_pos("tiny_1", eth_qty=0.11, usdc_debt=200.0, eth_lt=0.85)
    # Col = 0.11 * 2000 = $220; Debt = $200; HF = 0.935 < 0.95 -> CF = 100%, repay = $200
    # Gross = 210 * (1 - 0.002) - 200 = $9.58 > 0, but L1 gas = $18.00 -> GAS_UNPROFITABLE
    plan_gas = size_and_price_liquidation(
        pos_tiny,
        {"ETH": 2_000.0, "USDC": 1.0},
        flat_slip,
        "compound_v3_eth",
        flashloan_fee_bp=0.0,
        gas_usd=18.0,
        tip_share=0.85,
    )
    assert plan_gas.status == STATUS_GAS_UNPROFITABLE
    assert plan_gas.executable is False
    assert plan_gas.gross_profit_usd > 0.0
    assert plan_gas.projected_net_profit_usd < 0.0
    assert plan_gas.net_profit_usd == 0.0

    # Case E: HEALTHY_SKIP (HF >= 1.0)
    plan_ok = size_and_price_liquidation(
        pos_uw, {"ETH": 3_000.0, "USDC": 1.0}, flat_slip, "aave_v3_arb"
    )
    assert plan_ok.status == STATUS_HEALTHY_SKIP
    assert plan_ok.executable is False
    assert plan_ok.optimal_repay_usd == 0.0
    assert plan_ok.net_profit_usd == 0.0


# ---------------------------------------------------------------------------
# 5. 0 bp (Balancer/Morpho/UniV4) vs 5 bp Aave V3 flashloan fee comparison
# ---------------------------------------------------------------------------


def test_zero_bp_vs_aave_5bp_flashloan_fee_and_competitive_tip_advantage():
    pos = _make_eth_usdc_pos("fl_cmp", eth_qty=50.0, usdc_debt=100_000.0, eth_lt=0.85)
    # Col = 50 * 2280 = $114,000; weighted = $96,900; Debt = $100,000 -> HF = 0.969 -> CF = 50% -> R = $50,000
    prices = {"ETH": 2_280.0, "USDC": 1.0}
    flat_slip = lambda _usd: 0.004  # 40 bp swap slippage

    plan_zero = size_and_price_liquidation(
        pos, prices, flat_slip, "aave_v3_arb", flashloan_fee_bp=0.0, gas_usd=1.0, tip_share=0.50
    )
    plan_aave = size_and_price_liquidation(
        pos, prices, flat_slip, "aave_v3_arb", flashloan_fee_bp=5.0, gas_usd=1.0, tip_share=0.50
    )
    assert plan_zero.status == STATUS_PROFITABLE_ATOMIC
    assert plan_aave.status == STATUS_PROFITABLE_ATOMIC
    assert plan_zero.flashloan_fee_usd == 0.0
    # 5 bp on $50,000 repay = $25.00 flashloan fee
    assert plan_aave.flashloan_fee_usd == pytest.approx(25.0, rel=1e-12)
    assert (plan_zero.gross_profit_usd - plan_aave.gross_profit_usd) == pytest.approx(25.0, rel=1e-12)
    # With 50% tip share, net profit advantage is 0.50 * $25 = $12.50
    assert (plan_zero.net_profit_usd - plan_aave.net_profit_usd) == pytest.approx(12.5, rel=1e-12)

    # First-price auction: 0 bp searcher outbids 5 bp rival and retains strictly positive rent
    s_own = plan_zero.gross_profit_usd - plan_zero.gas_usd
    s_rival = plan_aave.gross_profit_usd - plan_aave.gas_usd
    tau_star = optimal_competitive_tip_share(s_own, s_rival, min_outbid_usd=0.05)
    assert 0.0 < tau_star < 1.0
    rent = (1.0 - tau_star) * s_own
    assert rent == pytest.approx(24.95, rel=1e-9)

    # Edge threshold where 0 bp clears positive gross while 5 bp Aave turns negative
    # Bonus 500 bp -> 1.05 * (1 - s) must lie in (1.0000, 1.0005)
    # Choose s = 0.0474 -> 1.05 * 0.9526 = 1.00023 > 1.0000, but < 1.0005!
    tight_slip = lambda _usd: 0.0474
    p0_edge = size_and_price_liquidation(
        pos, prices, tight_slip, "aave_v3_arb", flashloan_fee_bp=0.0, gas_usd=1.0, tip_share=0.0
    )
    p5_edge = size_and_price_liquidation(
        pos, prices, tight_slip, "aave_v3_arb", flashloan_fee_bp=5.0, gas_usd=1.0, tip_share=0.0
    )
    assert p0_edge.status == STATUS_PROFITABLE_ATOMIC
    assert p0_edge.net_profit_usd > 0.0
    assert p5_edge.status == STATUS_BAD_DEBT_REFUSED
    assert p5_edge.net_profit_usd == 0.0


# ---------------------------------------------------------------------------
# 6. Strictly causal OEV trigger detection
# ---------------------------------------------------------------------------


def test_oev_trigger_causal_detection_and_deviation_boundary():
    # Position: 10 ETH collateral (LT 0.85), $20,000 USDC debt
    # Liquidation price: P_liq = 20_000 / (10 * 0.85) = 2,352.941176...
    pos = _make_eth_usdc_pos("oev_1", eth_qty=10.0, usdc_debt=20_000.0, eth_lt=0.85)

    # Case 1: Oracle = $2,360 (HF = 1.003 > 1.0), Ref = $2,351 (HF = 0.999175 < 1.0)
    # Deviation = |2351 - 2360| / 2360 = 38.14 bp < 50 bp threshold -> NOT triggered yet!
    sig_below_thresh = predict_oev_trigger(
        pos,
        oracle_prices={"ETH": 2_360.0, "USDC": 1.0},
        reference_prices={"ETH": 2_351.0, "USDC": 1.0},
        deviation_threshold_bp=50.0,
        oracle_age_s=600.0,
        heartbeat_s=3600.0,
    )
    assert sig_below_thresh.oracle_health_factor > 1.0
    assert sig_below_thresh.reference_health_factor < 1.0
    assert sig_below_thresh.max_deviation_bp < 50.0
    assert sig_below_thresh.is_triggered is False
    assert sig_below_thresh.oev_imminent is False
    assert sig_below_thresh.estimated_window_s == pytest.approx(3000.0, rel=1e-12)

    # Case 2: Oracle = $2,360 (HF = 1.003 >= 1.0), Ref = $2,345 (HF = 0.9966 < 1.0)
    # Deviation = |2345 - 2360| / 2360 = 63.56 bp >= 50 bp -> OEV TRIGGERED & IMMINENT!
    sig_imminent = predict_oev_trigger(
        pos,
        oracle_prices={"ETH": 2_360.0, "USDC": 1.0},
        reference_prices={"ETH": 2_345.0, "USDC": 1.0},
        deviation_threshold_bp=50.0,
        oracle_age_s=600.0,
        heartbeat_s=3600.0,
        expected_oracle_lag_s=2.0,
    )
    assert sig_imminent.is_triggered is True
    assert sig_imminent.oev_imminent is True
    assert sig_imminent.already_liquidatable_on_oracle is False
    assert sig_imminent.trigger_asset == "ETH"
    assert sig_imminent.max_deviation_bp == pytest.approx(15.0 / 2_360.0 * 10_000.0, rel=1e-12)
    assert sig_imminent.estimated_window_s is not None
    assert 0.0 < sig_imminent.estimated_window_s <= 2.0

    # Case 3: Both Oracle and Ref healthy -> NOT triggered, window is None
    sig_healthy = predict_oev_trigger(
        pos,
        oracle_prices={"ETH": 2_600.0, "USDC": 1.0},
        reference_prices={"ETH": 2_500.0, "USDC": 1.0},
        deviation_threshold_bp=50.0,
    )
    assert sig_healthy.max_deviation_bp > 300.0
    assert sig_healthy.reference_health_factor > 1.0
    assert sig_healthy.is_triggered is False
    assert sig_healthy.oev_imminent is False
    assert sig_healthy.estimated_window_s is None

    # Case 4: Oracle already updated below liquidation price -> already_liquidatable_on_oracle=True, window=0
    sig_now = predict_oev_trigger(
        pos,
        oracle_prices={"ETH": 2_300.0, "USDC": 1.0},
        reference_prices={"ETH": 2_280.0, "USDC": 1.0},
        deviation_threshold_bp=50.0,
    )
    assert sig_now.already_liquidatable_on_oracle is True
    assert sig_now.oev_imminent is False
    assert sig_now.is_triggered is True
    assert sig_now.estimated_window_s == 0.0


# ---------------------------------------------------------------------------
# 7. Crash-tape cascade replay: private bundle vs public mempool revert burn
# ---------------------------------------------------------------------------


def _build_crash_tape():
    """Construct a realistic multi-borrower crash tape with oracle lag & OEV windows."""
    positions = [
        _make_eth_usdc_pos("borrower_high_lev", eth_qty=20.0, usdc_debt=40_000.0, eth_lt=0.85, protocol="compound_v3_eth"),
        _make_eth_usdc_pos("borrower_mid_lev", eth_qty=30.0, usdc_debt=55_000.0, eth_lt=0.85, protocol="compound_v3_eth"),
        _make_eth_usdc_pos("borrower_gap_baddebt", eth_qty=5.0, usdc_debt=11_500.0, eth_lt=0.85, protocol="compound_v3_eth"),
    ]
    # Reference price crashes smoothly; oracle updates in lagged discrete deviation steps
    ref_eth = [
        2_500.0, 2_440.0, 2_390.0, 2_330.0, 2_280.0,
        2_220.0, 2_160.0, 2_100.0, 2_050.0, 1_950.0,
        1_880.0, 1_820.0,
    ]
    ora_eth = [
        2_500.0, 2_500.0, 2_440.0, 2_440.0, 2_330.0,
        2_280.0, 2_220.0, 2_160.0, 2_100.0, 2_050.0,
        1_950.0, 1_820.0,
    ]
    base_ts = 1_760_000_000_000
    oracle_tape = [
        {"timestamp_ms": base_ts + i * 12_000, "prices": {"ETH": p, "USDC": 1.0}}
        for i, p in enumerate(ora_eth)
    ]
    ref_tape = [
        {"timestamp_ms": base_ts + i * 12_000, "prices": {"ETH": p, "USDC": 1.0}}
        for i, p in enumerate(ref_eth)
    ]
    return positions, oracle_tape, ref_tape


def test_cascade_tape_private_bundle_vs_public_mempool_and_win_rate_sensitivity():
    positions, oracle_tape, ref_tape = _build_crash_tape()
    cfg = CascadeSimConfig(
        flashloan_fee_bp=0.0,
        gas_usd=20.0,
        revert_gas_usd=12.0,
        tip_share=0.85,
        deviation_threshold_bp=50.0,
        dex_slippage_fn=make_linear_slippage_fn(base_fee_bp=5.0, impact_bp_per_100k=15.0),
        public_win_rate=0.25,
        private_win_rate=0.25,  # Matched win rate to isolate pure revert-gas-burn savings!
        win_rate_grid=(0.10, 0.25, 0.50, 0.75, 1.00),
        use_market_prices_for_swap=False,  # clean oracle-aligned swap for deterministic count
    )

    res = simulate_liquidation_cascade_tape(
        positions, oracle_tape, ref_tape, protocol="compound_v3_eth", config=cfg
    )
    summary = res["summary"]

    assert summary["n_steps"] == len(oracle_tape)
    assert summary["total_profitable_atomic"] >= 2
    assert summary["total_oev_imminent"] >= 1
    # Private bundle guarantees EXACT zero revert burn
    assert summary["private_bundle_revert_loss_usd"] == 0.0
    assert summary["public_mempool_revert_loss_usd"] > 0.0
    assert summary["revert_loss_avoided_usd"] == pytest.approx(
        summary["public_mempool_revert_loss_usd"], rel=1e-12
    )
    # At identical win rate w=0.25, private bundle strictly dominates public mempool by exact revert burn
    assert summary["private_bundle_net_pnl_usd"] > summary["public_mempool_net_pnl_usd"]
    assert summary["private_vs_public_advantage_usd"] == pytest.approx(
        summary["public_mempool_revert_loss_usd"], rel=1e-12
    )
    assert summary["private_breakeven_win_rate"] == 0.0
    assert summary["public_breakeven_win_rate"] > 0.0

    # Win-rate sensitivity: private bundle strictly beats public mempool for every w < 1,
    # and converges to exact equality at w == 1.0 (zero lost races)
    sens = res["win_rate_sensitivity"]
    assert len(sens) == 5
    for row in sens:
        if row["win_rate"] < 1.0:
            assert row["public_mempool_revert_loss_usd"] > 0.0
            assert row["private_bundle_revert_loss_usd"] == 0.0
            assert row["private_bundle_net_pnl_usd"] > row["public_mempool_net_pnl_usd"]
        else:
            assert row["public_mempool_revert_loss_usd"] == pytest.approx(0.0, abs=1e-12)
            assert row["private_bundle_net_pnl_usd"] == pytest.approx(
                row["public_mempool_net_pnl_usd"], rel=1e-12
            )

    # Strict JSON safety check on entire simulation output
    serialized = json.dumps(res, allow_nan=False)
    assert len(serialized) > 100


def test_cascade_tape_severe_flash_crash_refuses_bad_debt_with_zero_loss():
    """When collateral gaps straight underwater, keeper refuses with 0 loss and 0 revert burn."""
    pos = _make_eth_usdc_pos("gap_victim", eth_qty=10.0, usdc_debt=20_000.0, eth_lt=0.85)
    # ETH gaps straight from $2,600 (healthy) to $1,500 ($15k col < $20k debt -> bad debt!)
    oracle_tape = [
        {"timestamp_ms": 1_000, "prices": {"ETH": 2_600.0, "USDC": 1.0}},
        {"timestamp_ms": 2_000, "prices": {"ETH": 1_500.0, "USDC": 1.0}},
    ]
    ref_tape = [
        {"timestamp_ms": 1_000, "prices": {"ETH": 2_600.0, "USDC": 1.0}},
        {"timestamp_ms": 2_000, "prices": {"ETH": 1_450.0, "USDC": 1.0}},
    ]
    res = simulate_liquidation_cascade_tape([pos], oracle_tape, ref_tape, "aave_v3_arb")
    assert res["summary"]["total_profitable_atomic"] == 0
    assert res["summary"]["total_bad_debt_refused"] == 1
    assert res["summary"]["public_mempool_net_pnl_usd"] == 0.0
    assert res["summary"]["private_bundle_net_pnl_usd"] == 0.0
    assert res["summary"]["public_mempool_revert_loss_usd"] == 0.0


# ---------------------------------------------------------------------------
# 8. MANDATORY GROUND_TRUTH.md §0.6 / §6.5 Lookahead Shuffling Test
# ---------------------------------------------------------------------------


def test_mandatory_lookahead_shuffling_causality_invariance():
    """GROUND_TRUTH.md §0.6 / §6.5: Scrambling all oracle & ref frames > t changes NOTHING <= t."""
    positions = [
        _make_eth_usdc_pos("p_alpha", eth_qty=12.0, usdc_debt=24_000.0, eth_lt=0.85, protocol="aave_v3_arb"),
        _make_eth_usdc_pos("p_beta", eth_qty=18.0, usdc_debt=32_000.0, eth_lt=0.82, protocol="aave_v3_arb"),
        _make_eth_usdc_pos("p_gamma", eth_qty=25.0, usdc_debt=40_000.0, eth_lt=0.80, protocol="aave_v3_arb"),
    ]

    n_steps = 24
    cutoff = 11
    base_ts = 1_765_000_000_000
    rng = np.random.default_rng(20261122)

    # Generate a realistic stochastic crash path for ref and lagged oracle
    ref_prices_seq = []
    ora_prices_seq = []
    px_ref = 2_500.0
    px_ora = 2_500.0
    for i in range(n_steps):
        shock = float(rng.normal(-0.015, 0.012))
        px_ref = max(900.0, px_ref * (1.0 + shock))
        # Oracle updates whenever |ref - ora| / ora >= 0.6%
        if abs(px_ref - px_ora) / px_ora >= 0.006:
            px_ora = px_ref
        ref_prices_seq.append(px_ref)
        ora_prices_seq.append(px_ora)

    oracle_clean = [
        {"timestamp_ms": base_ts + t * 5_000, "prices": {"ETH": ora_prices_seq[t], "USDC": 1.0}}
        for t in range(n_steps)
    ]
    ref_clean = [
        {"timestamp_ms": base_ts + t * 5_000, "prices": {"ETH": ref_prices_seq[t], "USDC": 1.0}}
        for t in range(n_steps)
    ]

    # Scramble & violently perturb EVERY frame strictly after cutoff (t > cutoff)
    rng_scramble = np.random.default_rng(999999)
    future_ora_vals = list(ora_prices_seq[cutoff + 1 :])
    future_ref_vals = list(ref_prices_seq[cutoff + 1 :])
    rng_scramble.shuffle(future_ora_vals)
    rng_scramble.shuffle(future_ref_vals)
    # Apply extreme price perturbations after cutoff to ensure strong test power
    future_ora_vals = [max(500.0, v * (0.45 if idx % 2 == 0 else 1.85)) for idx, v in enumerate(future_ora_vals)]
    future_ref_vals = [max(500.0, v * (0.40 if idx % 2 == 0 else 1.90)) for idx, v in enumerate(future_ref_vals)]

    oracle_scrambled = list(oracle_clean[: cutoff + 1]) + [
        {"timestamp_ms": base_ts + t * 5_000, "prices": {"ETH": future_ora_vals[t - cutoff - 1], "USDC": 1.0}}
        for t in range(cutoff + 1, n_steps)
    ]
    ref_scrambled = list(ref_clean[: cutoff + 1]) + [
        {"timestamp_ms": base_ts + t * 5_000, "prices": {"ETH": future_ref_vals[t - cutoff - 1], "USDC": 1.0}}
        for t in range(cutoff + 1, n_steps)
    ]

    cfg = CascadeSimConfig(
        flashloan_fee_bp=0.0,
        gas_usd=1.0,
        revert_gas_usd=0.5,
        tip_share=0.50,
        deviation_threshold_bp=50.0,
        dex_pool_depth_usd=3_000_000.0,
        dex_fee_bp=5.0,
        use_market_prices_for_swap=True,
    )

    out_clean = simulate_liquidation_cascade_tape(
        positions, oracle_clean, ref_clean, protocol="aave_v3_arb", config=cfg
    )
    out_scrambled = simulate_liquidation_cascade_tape(
        positions, oracle_scrambled, ref_scrambled, protocol="aave_v3_arb", config=cfg
    )

    # Bit-for-bit identical on every step <= cutoff (plans, OEV triggers, PnL, counts)
    clean_prefix_json = json.dumps(out_clean["steps"][: cutoff + 1], sort_keys=True, allow_nan=False)
    scrambled_prefix_json = json.dumps(out_scrambled["steps"][: cutoff + 1], sort_keys=True, allow_nan=False)
    assert clean_prefix_json == scrambled_prefix_json

    # Also verify exact repeatability across repeated calls and reversed position input order
    out_reversed = simulate_liquidation_cascade_tape(
        list(reversed(positions)), oracle_clean, ref_clean, protocol="aave_v3_arb", config=cfg
    )
    assert json.dumps(out_clean, sort_keys=True, allow_nan=False) == json.dumps(
        out_reversed, sort_keys=True, allow_nan=False
    )

    # Test power: future steps > cutoff MUST differ between clean and scrambled tapes
    assert out_clean["steps"][cutoff + 1 :] != out_scrambled["steps"][cutoff + 1 :]


def test_multi_step_solvency_restoration_and_second_wave_cascade():
    """Verify Aave V3 / HyperLend 50% liquidation restores HF >= 1.0, then deeper crash triggers 100% wipe."""
    # Start: 10 ETH (LT 0.85), $20,000 USDC debt on hyperlend_hyperevm (6.5% bonus)
    # Step 0: ETH = $2,280 -> HF = 22800 * 0.85 / 20000 = 0.969 in [0.95, 1.0)
    #   50% CF repays $10,000, seizes $10,650 (4.671053 ETH).
    #   Remaining: 5.328947 ETH ($12,150), $10,000 debt -> new HF = 12150 * 0.85 / 10000 = 1.03275 >= 1.0!
    # Step 1: ETH stays $2,280 -> HEALTHY_SKIP (solvency was restored by step 0 liquidation!)
    # Step 2: ETH crashes to $2,040 -> remaining col = $10,871.05, weighted = $9,240.39 -> HF = 0.9240 < 0.95
    #   100% deep CF triggers (col cap = $10,871.05 / 1.065 = $10,207.56 >= $10,000) and clears all $10,000 debt!
    # Step 3: ETH = $2,000 -> debt is 0.0 -> HEALTHY_SKIP with zero debt!
    pos = _make_eth_usdc_pos("cascade_1", eth_qty=10.0, usdc_debt=20_000.0, eth_lt=0.85, protocol="hyperlend_hyperevm")
    # Flat dict tape format + plain dict config support check
    flat_ora = [
        {"ETH": 2_280.0, "USDC": 1.0},
        {"ETH": 2_280.0, "USDC": 1.0},
        {"ETH": 2_040.0, "USDC": 1.0},
        {"ETH": 2_000.0, "USDC": 1.0},
    ]
    flat_ref = [dict(f) for f in flat_ora]
    cfg_dict = {
        "flashloan_fee_bp": 0.0,
        "gas_usd": 0.08,
        "tip_share": 0.15,
        "dex_pool_depth_usd": 10_000_000.0,
        "use_market_prices_for_swap": False,
    }
    res = simulate_liquidation_cascade_tape(
        [pos], flat_ora, flat_ref, protocol="hyperlend_hyperevm", config=cfg_dict
    )

    p0 = res["steps"][0]["plans"][0]
    p1 = res["steps"][1]["plans"][0]
    p2 = res["steps"][2]["plans"][0]
    p3 = res["steps"][3]["plans"][0]

    assert p0["status"] == STATUS_PROFITABLE_ATOMIC
    assert p0["close_factor_applied"] == pytest.approx(0.50)
    assert p0["optimal_repay_usd"] == pytest.approx(10_000.0, rel=1e-9)

    # Step 1 must be healthy because step 0 partial liquidation restored HF > 1.0
    assert p1["status"] == STATUS_HEALTHY_SKIP
    assert p1["health_factor"] > 1.0

    # Step 2 hits HF < 0.95 -> 100% close factor clears remaining $10k debt
    assert p2["status"] == STATUS_PROFITABLE_ATOMIC
    assert p2["close_factor_applied"] == pytest.approx(1.00)
    assert p2["optimal_repay_usd"] == pytest.approx(10_000.0, rel=1e-9)

    # Step 3 debt fully cleared -> zero debt, JSON-safe None HF
    assert p3["status"] == STATUS_HEALTHY_SKIP
    assert p3["total_debt_usd"] == pytest.approx(0.0, abs=1e-9)
    assert p3["health_factor"] is None
    json.dumps(res, allow_nan=False)


def test_all_five_protocols_and_input_validation_guards():
    # Morpho Blue Base and Compound V3 Eth allow 100% close factor immediately at HF = 0.969
    pos = _make_eth_usdc_pos("p_cf100", eth_qty=10.0, usdc_debt=20_000.0, eth_lt=0.85)
    prices = {"ETH": 2_280.0, "USDC": 1.0}
    flat_slip = lambda _usd: 0.002

    for full_cf_proto in ("morpho_blue_base", "compound_v3_eth"):
        plan = size_and_price_liquidation(
            pos, prices, flat_slip, full_cf_proto, flashloan_fee_bp=0.0, gas_usd=1.0, tip_share=0.50
        )
        assert plan.status == STATUS_PROFITABLE_ATOMIC
        assert plan.close_factor_applied == pytest.approx(1.00)
        assert plan.optimal_repay_usd == pytest.approx(20_000.0, rel=1e-12)

    for half_cf_proto in ("aave_v3_arb", "kamino_sol", "hyperlend_hyperevm"):
        plan = size_and_price_liquidation(
            pos, prices, flat_slip, half_cf_proto, flashloan_fee_bp=0.0, gas_usd=1.0, tip_share=0.50
        )
        assert plan.status == STATUS_PROFITABLE_ATOMIC
        assert plan.close_factor_applied == pytest.approx(0.50)
        assert plan.optimal_repay_usd == pytest.approx(10_000.0, rel=1e-12)

    # Empty tape returns clean JSON-safe zero summary
    empty_res = simulate_liquidation_cascade_tape([pos], [], [], "kamino_sol")
    assert empty_res["summary"]["n_steps"] == 0
    assert empty_res["summary"]["public_breakeven_win_rate"] == 0.0
    json.dumps(empty_res, allow_nan=False)

    # Validation guards reject malformed inputs
    with pytest.raises(ValueError):
        simulate_liquidation_cascade_tape(
            [pos],
            [{"timestamp_ms": 2_000, "prices": prices}, {"timestamp_ms": 1_000, "prices": prices}],
            [{"timestamp_ms": 2_000, "prices": prices}, {"timestamp_ms": 1_000, "prices": prices}],
            "aave_v3_arb",
        )
    with pytest.raises(ValueError):
        simulate_liquidation_cascade_tape([pos], [prices], [], "aave_v3_arb")
    with pytest.raises(KeyError):
        compute_health_factor(pos, {"USDC": 1.0})
    with pytest.raises(ValueError):
        compute_health_factor(pos, {"ETH": -100.0, "USDC": 1.0})


# ---------------------------------------------------------------------------
# 9. AST Static Security Check: ZERO signing / wallet / keys / network / I/O
# ---------------------------------------------------------------------------


def test_ast_static_security_zero_signing_wallet_keys_or_network_io():
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    allowed_top_imports = {"__future__", "dataclasses", "math", "typing", "numpy"}
    forbidden_modules = {
        "web3",
        "eth_account",
        "eth_keys",
        "eth_abi",
        "eth_utils",
        "solders",
        "solana",
        "anchorpy",
        "ccxt",
        "requests",
        "httpx",
        "aiohttp",
        "urllib",
        "websockets",
        "socket",
        "subprocess",
        "os",
        "pathlib",
        "shutil",
        "sqlite3",
        "pickle",
    }

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".")[0])

    assert imported_roots.isdisjoint(forbidden_modules), (
        f"Forbidden imports found: {imported_roots & forbidden_modules}"
    )
    assert imported_roots <= allowed_top_imports, (
        f"Unexpected non-pure imports found: {imported_roots - allowed_top_imports}"
    )

    # Ensure zero file-open or eval/exec calls in AST
    forbidden_calls = {"open", "eval", "exec", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls, f"Forbidden builtin call: {node.func.id}"

    # Ensure zero signing / wallet / key / RPC broadcast identifiers anywhere in source
    forbidden_patterns = (
        r"\bweb3\b",
        r"\beth_account\b",
        r"\bsend_raw_transaction\b",
        r"\bsign_transaction\b",
        r"\bprivate_key\b",
        r"\bsecret_key\b",
        r"\bmnemonic\b",
        r"\bseed_phrase\b",
        r"\bAccount\.from_key\b",
        r"\bKeypair\b",
        r"\bWallet\b",
        r"https?://",
        r"wss?://",
    )
    for pat in forbidden_patterns:
        assert re.search(pat, source, flags=re.IGNORECASE) is None, (
            f"Forbidden security token matched pattern {pat!r} in {MODULE_PATH}"
        )
