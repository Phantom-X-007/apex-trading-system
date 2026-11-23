"""Offline deterministic test suite for apex/fund/portfolio_margin_recycler.py.

Verifies every APEX Institutional Benchmark mandate for Wave 13 Engine #1:
1. Constitutional safety posture (`PAPER_SHADOW_ONLY`, `live_order_capable=False`)
   and fail-closed `PermissionError` whenever `live=True` is passed anywhere.
2. AST static purity audit: pure Python stdlib only, zero network/disk/wall-clock/signing.
3. Layer 1 yield-bearing collateral pool: exact Decimal (`ROUND_HALF_UP`) accounting,
   cent-level conservation, Tier 2 hard caps, negative net hedge carry, depeg emergency
   rotation (`sUSDe` < 0.985 -> 0% weight + `DEPEG_GUARD_TRIGGERED`), and NaN/Inf/stale/negative
   fail-closed guards.
4. Layer 2 portfolio-margin netting: delta-neutral offset, hard fail-closed floor >= 0.15
   (no infinite leverage), >= 30% maintenance margin buffer, <= 35% per-venue cap.
5. Layer 3 dynamic regime-vol Kelly ratchet: clean expansion [48%, 52%], immediate stress
   clamp [10%, 12%] & <= 1.5x gross on Hawkes/VPIN/cascade/DD triggers, hard -20% circuit
   breaker -> 5% vol + `RISK_HALT`, continuous geometric CAGR & Half-Kelly survival math,
   open-labelled causal timestamp freshness (`UNKNOWN_TIMESTAMP_HALT`).
6. Bit-for-bit lookahead shuffling invariance on BOTH `compute_dynamic_vol_target_causal`
   and `simulate_recycled_portfolio`.
7. Exact Decimal equity conservation across 730-day multi-profile simulations, 7-crisis
   liquidation survival (`min_margin_buffer > 0`), 1.0x-3.0x cost stress monotonicity,
   $100k-$250M Almgren-Chriss capacity decay monotonicity, Purged Walk-Forward OOS,
   Bailey-Lopez de Prado DSR (`N=320`, `FIRM_SR_SD=0.91`), and strict RFC-8259 JSON.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import json
import math
from pathlib import Path
import random
from typing import Any

import pytest

from apex.fund import portfolio_margin_recycler as pmr
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _assert_strict_rfc8259_json(obj: Any) -> None:
    encoded = json.dumps(obj, allow_nan=False, sort_keys=True)
    decoded = json.loads(encoded)
    assert decoded is not None

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                assert isinstance(k, str)
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, float):
            assert math.isfinite(node), f"Non-finite float found: {node!r}"
        else:
            assert isinstance(node, (str, int, bool, type(None))), (
                f"Non-JSON primitive leaked: {type(node).__name__}"
            )

    _walk(decoded)


# ---------------------------------------------------------------------------
# 1. Constitutional Safety & Fail-Closed `live=True` Guard
# ---------------------------------------------------------------------------
def test_constitutional_safety_constants_and_live_permission_error():
    assert pmr.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert pmr.LIVE_ORDER_CAPABLE is False
    assert pmr.CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert pmr.ADVISORY_ONLY is True
    assert pmr.FEE_SCHEDULE_VERIFIED is False
    assert pmr.FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert pmr.FIRM_SR_SD == pytest.approx(0.91, abs=1e-12)

    bars = pmr.generate_synthetic_market_panel(n_days=60, seed=101)
    legs = [
        pmr.MarginLegSpec("l1", "hyperliquid", 50_000.0, True, "SPOT_PERP_CARRY"),
        pmr.MarginLegSpec("l2", "binance", 50_000.0, True, "CROSS_VENUE_FUNDING_ARB"),
        pmr.MarginLegSpec("l3", "okx", 50_000.0, True, "LST_BASIS_HEDGE"),
    ]

    with pytest.raises(PermissionError):
        pmr.evaluate_collateral_pool(200_000.0, live=True)
    with pytest.raises(PermissionError):
        pmr.compute_portfolio_margin_offset(180_000.0, legs, live=True)
    with pytest.raises(PermissionError):
        pmr.compute_dynamic_vol_target_causal(0.12, 0.15, 0.20, -0.01, "CALM_CARRY", live=True)
    with pytest.raises(PermissionError):
        pmr.simulate_recycled_portfolio(bars, live=True)
    with pytest.raises(PermissionError):
        pmr.run_cost_stress_ladder(bars, live=True)
    with pytest.raises(PermissionError):
        pmr.run_aum_capacity_ladder([0.001, 0.002, -0.001, 0.003], annual_turnover=20.0, live=True)
    with pytest.raises(PermissionError):
        pmr.run_purged_walk_forward_oos(bars, min_train_bars=20, n_splits=2, purge_bars=2, embargo_bars=2, live=True)
    with pytest.raises(PermissionError):
        pmr.run_seven_crisis_stress(200_000.0, live=True)
    with pytest.raises(PermissionError):
        pmr.run_lookahead_shuffling_proof(bars, live=True)
    with pytest.raises(PermissionError):
        pmr.build_recycler_summary(200_000.0, n_days=180, live=True)

    # Non-bool live argument fails closed with ValueError
    with pytest.raises(ValueError):
        pmr.evaluate_collateral_pool(200_000.0, live="yes")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Static AST Purity Audit (Stdlib-Only, Zero Network/IO/Clock/Signing)
# ---------------------------------------------------------------------------
def test_module_static_purity_ast_audit():
    mod_path = Path(pmr.__file__).resolve()
    src = mod_path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(mod_path))

    allowed_imports = {
        "__future__",
        "dataclasses",
        "decimal",
        "hashlib",
        "itertools",
        "json",
        "math",
        "random",
        "statistics",
        "typing",
    }
    forbidden_calls = {"open", "eval", "exec", "compile", "__import__"}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in allowed_imports, f"Disallowed import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and getattr(node, "module", None) != "apex.trials":
            assert node.module is not None
            top = node.module.split(".")[0]
            assert top in allowed_imports, f"Disallowed from-import: {node.module}"
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call: {node.func.id}"


# ---------------------------------------------------------------------------
# 3. Layer 1 — Yield-Bearing Collateral Pool, Decimal Conservation & Depeg Stop
# ---------------------------------------------------------------------------
def test_layer1_collateral_pool_decimal_accounting_and_conservation():
    for equity in (Decimal("200000.00"), Decimal("200000.01"), Decimal("123456.78"), Decimal("250000000.00")):
        rep = pmr.evaluate_collateral_pool(equity)
        _assert_strict_rfc8259_json(rep.to_dict())

        assert rep.execution_mode == "PAPER_SHADOW_ONLY"
        assert rep.live_order_capable is False
        assert rep.depeg_guard_triggered is False
        assert rep.fail_closed_halt is False
        assert rep.realized_depeg_loss_usd == Decimal("0.00")
        assert rep.net_pool_equity_usd == equity

        # Exact cent-level conservation across asset notionals
        notional_sum = sum((a.notional_usd for a in rep.assets), Decimal("0.00"))
        assert notional_sum == rep.net_pool_equity_usd

        # Exact sum of effective margins and daily yields
        margin_sum = sum((a.effective_margin_usd for a in rep.assets), Decimal("0.00"))
        assert margin_sum == rep.effective_margin_usd
        yield_sum = sum((a.daily_accrued_yield_usd for a in rep.assets), Decimal("0.000000"))
        assert yield_sum == rep.daily_accrued_yield_usd

        # Tier shares & weighted haircut sanity
        assert rep.tier1_weight == pytest.approx(0.65, abs=1e-4)
        assert rep.tier2_weight == pytest.approx(0.35, abs=1e-4)
        # 0.25*0 + 0.40*0.02 + 0.20*0.10 + 0.15*0.12 = 0.046
        assert rep.weighted_haircut == pytest.approx(0.046, abs=1e-4)
        # 0.40*0.045 + 0.20*0.110 + 0.15*(0.034-0.012) = 0.018 + 0.022 + 0.0033 = 0.0433
        assert rep.weighted_net_apy == pytest.approx(0.0433, abs=1e-4)
        assert rep.effective_margin_usd < rep.net_pool_equity_usd
        assert rep.daily_accrued_yield_usd > Decimal("0")


def test_layer1_susde_depeg_emergency_rotation_fail_closed():
    # sUSDe drops to 0.97 (< strict 0.985 depeg stop) -> rotated immediately to 0%
    rep = pmr.evaluate_collateral_pool(
        200_000.0,
        peg_overrides={pmr.ASSET_SUSDE_DELTA_NEUTRAL: 0.97},
    )
    _assert_strict_rfc8259_json(rep.to_dict())

    assert rep.depeg_guard_triggered is True
    assert "DEPEG_GUARD_TRIGGERED" in rep.alerts
    assert len(rep.depeg_events) == 1
    assert rep.depeg_events[0]["asset_id"] == pmr.ASSET_SUSDE_DELTA_NEUTRAL

    by_id = {a.asset_id: a for a in rep.assets}
    susde = by_id[pmr.ASSET_SUSDE_DELTA_NEUTRAL]
    usdc = by_id[pmr.ASSET_USDC_CASH]

    assert susde.effective_weight == 0.0
    assert susde.notional_usd == Decimal("0.00")
    assert susde.effective_margin_usd == Decimal("0.00")
    assert susde.rotated_out is True
    assert susde.rotation_reason == "DEPEG_GUARD_TRIGGERED"

    # Proceeds safely rotated into USDC_CASH after honest depeg + exit slippage loss
    assert usdc.effective_weight > 0.40
    assert rep.realized_depeg_loss_usd > Decimal("1200.00")  # > 3% depeg on $40k + slippage
    assert rep.net_pool_equity_usd + rep.realized_depeg_loss_usd == rep.input_pool_equity_usd
    assert sum((a.notional_usd for a in rep.assets), Decimal("0.00")) == rep.net_pool_equity_usd


def test_layer1_caps_negative_carry_nan_inf_stale_fail_closed():
    # Tier 2 hard caps: sUSDe > 25% and wstETH > 20% fail closed
    with pytest.raises(ValueError):
        pmr.evaluate_collateral_pool(
            200_000.0,
            allocations=(
                pmr.CollateralAllocation(pmr.ASSET_USDC_CASH, 0.70),
                pmr.CollateralAllocation(pmr.ASSET_SUSDE_DELTA_NEUTRAL, 0.30),
            ),
        )
    with pytest.raises(ValueError):
        pmr.evaluate_collateral_pool(
            200_000.0,
            allocations=(
                pmr.CollateralAllocation(pmr.ASSET_USDC_CASH, 0.75),
                pmr.CollateralAllocation(pmr.ASSET_WSTETH_HEDGED, 0.25),
            ),
        )
    with pytest.raises(ValueError):
        pmr.CollateralAllocation(pmr.ASSET_SUSDE_DELTA_NEUTRAL, 0.20, depeg_stop=0.95)
    with pytest.raises(ValueError):
        pmr.CollateralAllocation(pmr.ASSET_SUSDE_DELTA_NEUTRAL, 0.20, max_weight_cap=0.30)

    # NaN / Inf / negative inputs fail closed
    for bad in (float("nan"), float("inf"), float("-inf"), -1.0, 0.0):
        with pytest.raises(ValueError):
            pmr.evaluate_collateral_pool(bad)
        with pytest.raises(ValueError):
            pmr.evaluate_collateral_pool(200_000.0, peg_overrides={pmr.ASSET_SUSDE_DELTA_NEUTRAL: bad})

    # Honest negative carry on wstETH when perp hedge funding exceeds staking yield
    neg_rep = pmr.evaluate_collateral_pool(
        200_000.0,
        hedge_funding_overrides={pmr.ASSET_WSTETH_HEDGED: 0.080},
    )
    wst = {a.asset_id: a for a in neg_rep.assets}[pmr.ASSET_WSTETH_HEDGED]
    assert wst.net_apy == pytest.approx(0.034 - 0.080, abs=1e-9)
    assert wst.daily_accrued_yield_usd < Decimal("0")

    # Stale timestamp triggers fail-closed halt with 0 effective margin
    stale_allocs = (
        pmr.CollateralAllocation(pmr.ASSET_USDC_CASH, 0.25, price_ts_ms=1_000_000),
        pmr.CollateralAllocation(pmr.ASSET_TBILL_TOKENIZED, 0.40, price_ts_ms=1_000_000),
        pmr.CollateralAllocation(pmr.ASSET_SUSDE_DELTA_NEUTRAL, 0.20, price_ts_ms=1_000_000),
        pmr.CollateralAllocation(pmr.ASSET_WSTETH_HEDGED, 0.15, price_ts_ms=1_000_000),
    )
    stale_rep = pmr.evaluate_collateral_pool(
        200_000.0,
        allocations=stale_allocs,
        decision_ts_ms=1_000_000 + pmr.DEFAULT_MAX_STALENESS_MS + 10_000,
    )
    assert stale_rep.fail_closed_halt is True
    assert "UNKNOWN_TIMESTAMP" in stale_rep.alerts
    assert stale_rep.effective_margin_usd == Decimal("0.00")


# ---------------------------------------------------------------------------
# 4. Layer 2 — Portfolio-Margin Netting, Hard Floor, 30% Buffer & 35% Venue Cap
# ---------------------------------------------------------------------------
def test_layer2_portfolio_margin_offset_and_fail_closed_limits():
    # Healthy 4-venue diversified portfolio with verified same-venue opposing delta-neutral pairs
    # (65% matched DN + 35% directional) and explicit per-venue local collateral.
    legs = [
        pmr.MarginLegSpec("hl_dn_l", "hyperliquid", 68_250.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=1, account="hl_u"),
        pmr.MarginLegSpec("hl_dn_s", "hyperliquid", 68_250.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=-1, account="hl_u"),
        pmr.MarginLegSpec("hl_dir", "hyperliquid", 73_500.0, False, "DIRECTIONAL", underlying="BTC", side=1, account="hl_u"),
        pmr.MarginLegSpec("bn_dn_l", "binance", 56_875.0, True, "LST_BASIS_HEDGE", underlying="ETH", side=1, account="bn_u"),
        pmr.MarginLegSpec("bn_dn_s", "binance", 56_875.0, True, "LST_BASIS_HEDGE", underlying="ETH", side=-1, account="bn_u"),
        pmr.MarginLegSpec("bn_dir", "binance", 61_250.0, False, "DIRECTIONAL", underlying="ETH", side=1, account="bn_u"),
        pmr.MarginLegSpec("okx_dn_l", "okx", 56_875.0, True, "LST_BASIS_HEDGE", underlying="ETH", side=1, account="okx_u"),
        pmr.MarginLegSpec("okx_dn_s", "okx", 56_875.0, True, "LST_BASIS_HEDGE", underlying="ETH", side=-1, account="okx_u"),
        pmr.MarginLegSpec("okx_dir", "okx", 61_250.0, False, "DIRECTIONAL", underlying="ETH", side=1, account="okx_u"),
        pmr.MarginLegSpec("by_dn_l", "bybit", 45_500.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=1, account="by_u"),
        pmr.MarginLegSpec("by_dn_s", "bybit", 45_500.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=-1, account="by_u"),
        pmr.MarginLegSpec("by_dir", "bybit", 49_000.0, False, "DIRECTIONAL", underlying="BTC", side=1, account="by_u"),
    ]
    venue_coll = {
        "hyperliquid": Decimal("57240.00"),
        "binance": Decimal("47700.00"),
        "okx": Decimal("47700.00"),
        "bybit": Decimal("38160.00"),
    }
    rep = pmr.compute_portfolio_margin_offset(190_800.0, legs, venue_collateral_usd=venue_coll)
    _assert_strict_rfc8259_json(rep.to_dict())

    assert rep.compliant is True
    assert rep.freed_margin_usd > Decimal("50000.00")
    assert rep.net_initial_margin_usd < rep.gross_initial_margin_usd
    assert 1.5 < rep.capital_efficiency_multiplier <= (1.0 / 0.15)
    assert rep.margin_buffer_ratio >= 0.30
    assert rep.min_venue_margin_buffer >= 0.30
    assert rep.max_venue_share <= 0.35 + 1e-6

    # Hard fail-closed floor >= 0.15 (never allows infinite leverage!)
    with pytest.raises(ValueError):
        pmr.compute_portfolio_margin_offset(190_800.0, legs, default_net_margin_factor=0.14)
    with pytest.raises(ValueError):
        pmr.compute_portfolio_margin_offset(190_800.0, legs, default_net_margin_factor=0.0)
    with pytest.raises(ValueError):
        pmr.MarginLegSpec("bad", "hyperliquid", 10_000.0, True, "SPOT_PERP_CARRY", net_margin_factor=0.10)
    with pytest.raises(ValueError):
        pmr.MarginLegSpec("bad_dir", "hyperliquid", 10_000.0, False, "DIRECTIONAL", net_margin_factor=0.50)

    # Cannot silently relax 30% buffer or 35% venue cap
    with pytest.raises(ValueError):
        pmr.compute_portfolio_margin_offset(190_800.0, legs, min_maint_margin_buffer=0.20)
    with pytest.raises(ValueError):
        pmr.compute_portfolio_margin_offset(190_800.0, legs, max_single_venue_share=0.50)

    # Over-levered book breaches 30% maintenance buffer and auto-scales fail-closed
    huge_legs = [
        pmr.MarginLegSpec("hl", "hyperliquid", 1_200_000.0, False, "DIRECTIONAL"),
        pmr.MarginLegSpec("bn", "binance", 1_000_000.0, False, "DIRECTIONAL"),
        pmr.MarginLegSpec("okx", "okx", 1_000_000.0, False, "DIRECTIONAL"),
        pmr.MarginLegSpec("by", "bybit", 800_000.0, False, "DIRECTIONAL"),
    ]
    scaled = pmr.compute_portfolio_margin_offset(
        190_800.0, huge_legs, venue_collateral_usd=venue_coll, auto_scale_to_limits=True
    )
    assert "MARGIN_BUFFER_BREACH" in scaled.alerts
    assert scaled.applied_scale_factor < 1.0
    assert scaled.margin_buffer_ratio >= 0.30 - 1e-6
    assert scaled.net_initial_margin_usd <= scaled.effective_margin_usd + Decimal("0.01")

    unscaled = pmr.compute_portfolio_margin_offset(
        190_800.0, huge_legs, venue_collateral_usd=venue_coll, auto_scale_to_limits=False
    )
    assert unscaled.compliant is False
    assert "MARGIN_BUFFER_BREACH" in unscaled.alerts

    # Venue concentration breach: 4 venues with one at 60% trims cleanly to <= 35%
    skewed_legs = [
        pmr.MarginLegSpec("hl", "hyperliquid", 300_000.0, True, "SPOT_PERP_CARRY"),
        pmr.MarginLegSpec("bn", "binance", 80_000.0, True, "CROSS_VENUE_FUNDING_ARB"),
        pmr.MarginLegSpec("okx", "okx", 70_000.0, True, "LST_BASIS_HEDGE"),
        pmr.MarginLegSpec("by", "bybit", 50_000.0, True, "SPOT_PERP_CARRY"),
    ]
    vrep = pmr.compute_portfolio_margin_offset(
        190_800.0, skewed_legs, venue_collateral_usd=venue_coll, auto_scale_to_limits=True
    )
    assert "VENUE_CONCENTRATION_CAP_BREACH" in vrep.alerts
    assert vrep.max_venue_share <= 0.35 + 1e-6

    # Only 2 venues cannot mathematically hold 100% at <= 35% each -> fails closed to 0 exposure
    two_venue_legs = [
        pmr.MarginLegSpec("hl", "hyperliquid", 100_000.0, True, "SPOT_PERP_CARRY"),
        pmr.MarginLegSpec("bn", "binance", 100_000.0, True, "CROSS_VENUE_FUNDING_ARB"),
    ]
    two_venue_coll = {"hyperliquid": Decimal("95400.00"), "binance": Decimal("95400.00")}
    two_rep = pmr.compute_portfolio_margin_offset(
        190_800.0, two_venue_legs, venue_collateral_usd=two_venue_coll, auto_scale_to_limits=True
    )
    assert two_rep.compliant is False
    assert "INSUFFICIENT_VENUE_DIVERSIFICATION" in two_rep.alerts
    assert two_rep.approved_gross_notional_usd == Decimal("0.00")


# ---------------------------------------------------------------------------
# 5. Layer 3 — Dynamic Regime-Vol Kelly Ratchet & Causal Timestamp Guards
# ---------------------------------------------------------------------------
def test_layer3_dynamic_vol_ratchet_clean_stress_halt_and_math():
    # Exact continuous geometric CAGR & Half-Kelly survival math
    sr = 2.0
    sig_full = sr          # Full Kelly = 2.0
    sig_half = 0.5 * sr    # Half Kelly = 1.0
    assert pmr.compute_continuous_geometric_cagr(sr, 0.50, 0.0) == pytest.approx(
        math.exp(sr * 0.50 - 0.5 * 0.50 * 0.50) - 1.0, rel=1e-12
    )
    assert pmr.compute_kelly_drawdown_probability(sr, sig_full, 0.50) == pytest.approx(0.50, abs=1e-12)
    assert pmr.compute_kelly_drawdown_probability(sr, sig_half, 0.50) == pytest.approx(0.125, abs=1e-12)

    # Clean CALM_CARRY & TRENDING_BREAKOUT -> scales smoothly into [0.48, 0.52]
    clean_calm = pmr.compute_dynamic_vol_target_causal(
        realized_vol_ann=0.12,
        hawkes_contagion_score=0.10,
        vpin_toxicity=0.18,
        current_drawdown_pct=-0.01,
        regime_label="CALM_CARRY",
        profile="DYNAMIC_RATCHET",
    )
    assert clean_calm.ratchet_state == "CLEAN_KELLY_EXPANSION"
    assert 0.48 <= clean_calm.target_vol_ann <= 0.52
    assert clean_calm.risk_halt is False

    clean_trend = pmr.compute_dynamic_vol_target_causal(
        realized_vol_ann=0.12,
        hawkes_contagion_score=0.05,
        vpin_toxicity=0.10,
        current_drawdown_pct=0.0,
        regime_label="TRENDING_BREAKOUT",
        profile="DYNAMIC_RATCHET",
    )
    assert clean_trend.ratchet_state == "CLEAN_KELLY_EXPANSION"
    assert 0.48 <= clean_trend.target_vol_ann <= 0.52
    assert clean_trend.target_vol_ann >= clean_calm.target_vol_ann

    # Each individual stress trigger MUST clamp immediately to [0.10, 0.12] vol and <= 1.5x gross
    stress_cases = [
        dict(hawkes_contagion_score=0.65, vpin_toxicity=0.20, current_drawdown_pct=-0.01, regime_label="CALM_CARRY"),
        dict(hawkes_contagion_score=0.20, vpin_toxicity=0.70, current_drawdown_pct=-0.01, regime_label="CALM_CARRY"),
        dict(hawkes_contagion_score=0.15, vpin_toxicity=0.25, current_drawdown_pct=-0.01, regime_label="VOL_SHOCK_CASCADE"),
        dict(hawkes_contagion_score=0.15, vpin_toxicity=0.25, current_drawdown_pct=-0.13, regime_label="CALM_CARRY"),
    ]
    for kwargs in stress_cases:
        dec = pmr.compute_dynamic_vol_target_causal(realized_vol_ann=0.08, profile="DYNAMIC_RATCHET", **kwargs)
        assert dec.ratchet_state == "STRESS_DEFENSIVE_CLAMP"
        assert 0.10 <= dec.target_vol_ann <= 0.12
        assert dec.max_gross_leverage <= 1.50
        assert dec.leverage_scalar <= 1.50
        assert dec.risk_halt is False

    # Hard drawdown circuit breaker at -20% -> 5% defensive vol + RISK_HALT
    halted = pmr.compute_dynamic_vol_target_causal(
        realized_vol_ann=0.15,
        hawkes_contagion_score=0.20,
        vpin_toxicity=0.25,
        current_drawdown_pct=-0.20,
        regime_label="CALM_CARRY",
        profile="DYNAMIC_RATCHET",
    )
    assert halted.target_vol_ann == pytest.approx(0.05, abs=1e-12)
    assert halted.risk_halt is True
    assert "RISK_HALT" in halted.alerts

    # Static profiles hit their nominal targets
    for prof, expected_vol in (
        ("LP_10V", 0.10),
        ("BALANCED_20V", 0.20),
        ("PROP_35V", 0.35),
        ("MAX_PROP_50V", 0.50),
    ):
        d = pmr.compute_dynamic_vol_target_causal(0.12, 0.15, 0.20, -0.02, "CALM_CARRY", profile=prof)
        assert d.target_vol_ann == pytest.approx(expected_vol, abs=1e-12)

    # Open-labelled bar causal timestamp guards: unarrived future bar, stale bar, non-monotonic ts -> UNKNOWN_TIMESTAMP_HALT
    bar_open = 1_735_689_600_000
    unarrived = pmr.compute_dynamic_vol_target_causal(
        0.12, 0.10, 0.15, 0.0, "CALM_CARRY",
        bar_ts_ms=bar_open,
        bar_duration_ms=pmr.MS_PER_DAY,
        decision_ts_ms=bar_open + pmr.MS_PER_DAY - 1,  # bar not yet closed!
    )
    assert unarrived.risk_halt is True
    assert unarrived.target_vol_ann == 0.0
    assert "UNKNOWN_TIMESTAMP" in unarrived.alerts

    stale = pmr.compute_dynamic_vol_target_causal(
        0.12, 0.10, 0.15, 0.0, "CALM_CARRY",
        bar_ts_ms=bar_open,
        bar_duration_ms=pmr.MS_PER_DAY,
        decision_ts_ms=bar_open + pmr.MS_PER_DAY + pmr.DEFAULT_MAX_STALENESS_MS + 1,
    )
    assert stale.risk_halt is True
    assert stale.target_vol_ann == 0.0
    assert "STALE_BAR_DATA" in stale.alerts

    non_mono = pmr.compute_dynamic_vol_target_causal(
        0.12, 0.10, 0.15, 0.0, "CALM_CARRY",
        bar_ts_ms=bar_open,
        prev_bar_ts_ms=bar_open,
    )
    assert non_mono.risk_halt is True
    assert "NON_MONOTONIC_TIMESTAMP" in non_mono.alerts

    # Invalid scalar inputs fail closed
    with pytest.raises(ValueError):
        pmr.compute_dynamic_vol_target_causal(float("nan"), 0.1, 0.1, 0.0, "CALM_CARRY")
    with pytest.raises(ValueError):
        pmr.compute_dynamic_vol_target_causal(-0.10, 0.1, 0.1, 0.0, "CALM_CARRY")
    with pytest.raises(ValueError):
        pmr.compute_dynamic_vol_target_causal(0.10, 1.5, 0.1, 0.0, "CALM_CARRY")
    with pytest.raises(ValueError):
        pmr.compute_dynamic_vol_target_causal(0.10, 0.1, -0.1, 0.0, "CALM_CARRY")
    with pytest.raises(ValueError):
        pmr.compute_dynamic_vol_target_causal(0.10, 0.1, 0.1, 0.05, "CALM_CARRY")  # positive DD forbidden
    with pytest.raises(ValueError):
        pmr.compute_dynamic_vol_target_causal(0.10, 0.1, 0.1, 0.0, "UNKNOWN_REGIME")
    with pytest.raises(ValueError):
        pmr.compute_dynamic_vol_target_causal(0.10, 0.1, 0.1, 0.0, "CALM_CARRY", profile="UNKNOWN_PROFILE")


# ---------------------------------------------------------------------------
# 6. Bit-for-Bit Lookahead Shuffling Invariance (Controller + Full Simulator)
# ---------------------------------------------------------------------------
def test_lookahead_shuffling_bit_for_bit_invariance():
    bars = pmr.generate_synthetic_market_panel(n_days=240, seed=20261122)
    cutoff = 120

    # A. Direct bar-by-bar prefix invariance on compute_dynamic_vol_target_causal
    rng = random.Random(999)
    mut_bars = list(bars[: cutoff + 1])
    for orig in bars[cutoff + 1 :]:
        mut_bars.append(
            pmr.CausalMarketBar(
                bar_ts_ms=orig.bar_ts_ms,
                bar_duration_ms=orig.bar_duration_ms,
                arrival_ts_ms=orig.arrival_ts_ms,
                base_alpha_return=rng.gauss(0.0, 0.05),
                base_alpha_turnover=rng.uniform(0.01, 0.40),
                realized_vol_ann=rng.uniform(0.05, 0.90),
                hawkes_contagion_score=rng.uniform(0.0, 1.0),
                vpin_toxicity=rng.uniform(0.0, 1.0),
                regime_label=rng.choice(pmr.SUPPORTED_REGIMES),
            )
        )

    def _run_controller_seq(seq: list[pmr.CausalMarketBar]) -> list[tuple[float, float, str, bool]]:
        out = []
        eq = 1.0
        peak = 1.0
        prev_ts = None
        for b in seq:
            eq = max(1e-6, eq * (1.0 + b.base_alpha_return))
            peak = max(peak, eq)
            dd = min(0.0, (eq - peak) / peak)
            d = pmr.compute_dynamic_vol_target_causal(
                b.realized_vol_ann,
                b.hawkes_contagion_score,
                b.vpin_toxicity,
                dd,
                b.regime_label,
                profile="DYNAMIC_RATCHET",
                bar_ts_ms=b.bar_ts_ms,
                bar_duration_ms=b.bar_duration_ms,
                arrival_ts_ms=b.arrival_ts_ms,
                decision_ts_ms=b.arrival_ts_ms,
                prev_bar_ts_ms=prev_ts,
            )
            out.append((d.target_vol_ann, d.leverage_scalar, d.ratchet_state, d.risk_halt))
            prev_ts = b.bar_ts_ms
        return out

    ctrl_base = _run_controller_seq(bars)
    ctrl_mut = _run_controller_seq(mut_bars)
    assert ctrl_base[: cutoff + 1] == ctrl_mut[: cutoff + 1]
    assert ctrl_base[cutoff + 1 :] != ctrl_mut[cutoff + 1 :]

    # B. Full recycled-portfolio simulator bit-for-bit prefix invariance across ALL 5 profiles
    for prof in pmr.SUPPORTED_PROFILES:
        proof = pmr.run_lookahead_shuffling_proof(bars, profile=prof, cutoff_idx=cutoff, seed=777)
        assert proof["passed"] is True, f"Lookahead failure on profile {prof}: {proof}"
        assert proof["equity_mismatches"] == 0
        assert proof["return_mismatches"] == 0
        assert proof["target_vol_mismatches"] == 0
        assert proof["leverage_mismatches"] == 0
        assert proof["buffer_mismatches"] == 0


# ---------------------------------------------------------------------------
# 7. Full Simulation, Decimal Conservation, 7 Crises, Cost/AUM Monotonicity & JSON
# ---------------------------------------------------------------------------
def test_multi_profile_decimal_conservation_and_monotonic_stresses():
    bars = pmr.generate_synthetic_market_panel(n_days=730, seed=20261122)

    # Exact Decimal equity conservation across ALL 5 profiles
    sims = {}
    for prof in pmr.SUPPORTED_PROFILES:
        sim = pmr.simulate_recycled_portfolio(bars, profile=prof)
        sims[prof] = sim
        _assert_strict_rfc8259_json(sim)
        assert sim["equity_conservation_error_usd_exact"] == "0.00"
        start_d = Decimal(sim["starting_capital_usd_exact"])
        end_d = Decimal(sim["ending_equity_usd_exact"])
        sum_pnl = sum((Decimal(x) for x in sim["daily_pnl_usd_exact"]), Decimal("0.00"))
        assert start_d + sum_pnl == end_d
        assert sim["min_margin_buffer"] >= 0.30 - 1e-6
        # Statistical skepticism: honest Sharpe, never inflated >= 3.0
        assert 0.5 < sim["net_metrics"]["sharpe"] < 3.0

    # DYNAMIC_RATCHET must outperform static MAX_PROP_50V in drawdown protection & Calmar
    ratchet_nm = sims["DYNAMIC_RATCHET"]["net_metrics"]
    max50_nm = sims["MAX_PROP_50V"]["net_metrics"]
    assert ratchet_nm["max_drawdown"] < max50_nm["max_drawdown"]
    assert ratchet_nm["calmar"] > max50_nm["calmar"]
    assert sims["DYNAMIC_RATCHET"]["depeg_guard_days"] >= 2

    # 1.0x / 1.5x / 2.0x / 3.0x cost stress monotonicity
    cost_rep = pmr.run_cost_stress_ladder(bars, profile="DYNAMIC_RATCHET")
    _assert_strict_rfc8259_json(cost_rep)
    assert cost_rep["monotone_decay_verified"] is True
    tiers = cost_rep["tiers"]
    assert [t["cost_multiplier"] for t in tiers] == [1.0, 1.5, 2.0, 3.0]
    for i in range(len(tiers) - 1):
        assert tiers[i + 1]["cagr"] <= tiers[i]["cagr"]
        assert tiers[i + 1]["ending_equity_usd"] <= tiers[i]["ending_equity_usd"]
        assert tiers[i + 1]["net_sharpe"] <= tiers[i]["net_sharpe"]
    assert tiers[2]["passes_positive_return"] is True  # survives 2.0x cost

    # $100k -> $250M Almgren-Chriss capacity decay monotonicity
    cap_rep = pmr.run_aum_capacity_ladder(
        sims["DYNAMIC_RATCHET"]["net_returns"],
        annual_turnover=sims["DYNAMIC_RATCHET"]["annualized_turnover"],
    )
    _assert_strict_rfc8259_json(cap_rep)
    assert cap_rep["monotone_decay_verified"] is True
    cap_tiers = cap_rep["tiers"]
    assert cap_tiers[0]["aum_usd"] == 100_000.0
    assert cap_tiers[-1]["aum_usd"] == 250_000_000.0
    for i in range(len(cap_tiers) - 1):
        assert cap_tiers[i + 1]["impact_bp"] > cap_tiers[i]["impact_bp"]
        assert cap_tiers[i + 1]["net_sharpe"] < cap_tiers[i]["net_sharpe"]
    assert cap_rep["breakeven_aum_usd"] > 1_000_000.0


def test_seven_historical_crises_survival_and_summary_payload():
    expected_codes = {"2020-03", "2021-05", "2022-05", "2022-11", "2023-03", "2024-08", "2025-10"}
    crisis_ratchet = pmr.run_seven_crisis_stress(200_000.0, profile="DYNAMIC_RATCHET")
    crisis_max50 = pmr.run_seven_crisis_stress(200_000.0, profile="MAX_PROP_50V")
    _assert_strict_rfc8259_json(crisis_ratchet)

    assert crisis_ratchet["scenario_count"] == 7
    assert {s["crisis_code"] for s in crisis_ratchet["scenarios"]} == expected_codes
    assert crisis_ratchet["all_crises_survived"] is True
    assert crisis_ratchet["survived_count"] == 7
    assert crisis_ratchet["min_margin_buffer"] > 0.30
    assert all(not s["liquidated"] for s in crisis_ratchet["scenarios"])

    # DYNAMIC_RATCHET drastically lowers worst crisis DD and widens buffer vs unthrottled MAX_PROP_50V
    assert crisis_ratchet["worst_crisis_drawdown"] < crisis_max50["worst_crisis_drawdown"]
    assert crisis_ratchet["min_margin_buffer"] > crisis_max50["min_margin_buffer"]

    # Full build_recycler_summary determinism & strict RFC-8259 JSON verification
    s1 = pmr.build_recycler_summary(200_000.0)
    s2 = pmr.build_recycler_summary(200_000.0)
    _assert_strict_rfc8259_json(s1)
    assert s1["payload_sha256"] == s2["payload_sha256"]
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["firm_registry_trials"] == REGISTRY_TRIALS
    assert set(s1["layer3_vol_profiles"].keys()) == set(pmr.SUPPORTED_PROFILES)
    assert s1["lookahead_shuffling_proof"]["passed"] is True
    assert s1["seven_crisis_stress"]["all_crises_survived"] is True
    assert s1["seven_crisis_stress"]["min_margin_buffer"] > 0.0
    assert s1["purged_walk_forward_oos"]["purge_bars"] >= 5
    assert s1["purged_walk_forward_oos"]["embargo_bars"] >= 5
    assert s1["purged_walk_forward_oos"]["total_oos_bars"] > 200
    assert 0.0 <= s1["cscv_pbo"]["pbo"] <= 1.0


def test_usdc_depeg_wsteth_depeg_and_simulator_stale_timestamp_halt():
    # SVB-style USDC stress (0.88): marks effective margin down honestly, never defaults to 1.0
    usdc_stress = pmr.evaluate_collateral_pool(
        200_000.0,
        peg_overrides={pmr.ASSET_USDC_CASH: 0.88},
    )
    assert usdc_stress.depeg_guard_triggered is True
    assert "USDC_DEPEG_STRESS" in usdc_stress.alerts
    usdc_state = {a.asset_id: a for a in usdc_stress.assets}[pmr.ASSET_USDC_CASH]
    assert usdc_state.effective_margin_usd == Decimal("44000.00")  # 50000 * 0.88

    # wstETH depeg (< 0.970) emergency-rotates to 0% into USDC_CASH
    wst_depeg = pmr.evaluate_collateral_pool(
        200_000.0,
        peg_overrides={pmr.ASSET_WSTETH_HEDGED: 0.95},
    )
    assert wst_depeg.depeg_guard_triggered is True
    wst_state = {a.asset_id: a for a in wst_depeg.assets}[pmr.ASSET_WSTETH_HEDGED]
    assert wst_state.effective_weight == 0.0
    assert wst_state.rotated_out is True
    assert sum((a.notional_usd for a in wst_depeg.assets), Decimal("0.00")) == wst_depeg.net_pool_equity_usd

    # Simulator fails closed to 0 leverage on stale / non-monotonic timestamps
    bars = pmr.generate_synthetic_market_panel(n_days=40, seed=42)
    stale_decisions = [b.arrival_ts_ms for b in bars]
    stale_decisions[20] = bars[20].bar_ts_ms + bars[20].bar_duration_ms + pmr.DEFAULT_MAX_STALENESS_MS + 60_000
    sim = pmr.simulate_recycled_portfolio(bars, profile="DYNAMIC_RATCHET", decision_ts_series=stale_decisions)
    assert sim["timestamp_halt_days"] >= 1
    assert sim["stale"] is True
    assert sim["stale_series"][20] is True
    assert sim["target_vol_series"][20] == 0.0
    assert sim["leverage_series"][20] == 0.0
    assert sim["ratchet_state_series"][20] == "UNKNOWN_TIMESTAMP_HALT"
    assert sim["daily_pnl_usd_exact"][20] == "0.00"
    assert sim["equity_curve_usd"][20] == sim["equity_curve_usd"][19]


# ---------------------------------------------------------------------------
# 8. Audit Finding #2 & Finding #3 Standalone Regression Tests
# ---------------------------------------------------------------------------
def test_finding2_unbacked_cross_venue_margin_relief_and_venue_local_collateral():
    """Finding #2: Three $100k CROSS_VENUE_FUNDING_ARB legs against $50k collateral
    MUST NOT get unbacked portfolio-margin relief ($60k IM -> $13.2k); IM/MM must be
    enforced venue-locally with 1.0x un-offset margin unless opposing exposures are
    verified within the same eligible unified margin venue/account."""
    cross_venue_legs = [
        pmr.MarginLegSpec(
            "cv_hl", "hyperliquid", 100_000.0, True, "CROSS_VENUE_FUNDING_ARB",
            base_initial_margin_rate=0.20, base_maint_margin_rate=0.10,
            underlying="BTC", side=1, account="hl_main",
        ),
        pmr.MarginLegSpec(
            "cv_bn", "binance", 100_000.0, True, "CROSS_VENUE_FUNDING_ARB",
            base_initial_margin_rate=0.20, base_maint_margin_rate=0.10,
            underlying="BTC", side=-1, account="bn_main",
        ),
        pmr.MarginLegSpec(
            "cv_okx", "okx", 100_000.0, True, "CROSS_VENUE_FUNDING_ARB",
            base_initial_margin_rate=0.20, base_maint_margin_rate=0.10,
            underlying="BTC", side=1, account="okx_main",
        ),
    ]

    three_venue_50k = {
        "hyperliquid": Decimal("16666.67"),
        "binance": Decimal("16666.67"),
        "okx": Decimal("16666.66"),
    }

    # 1. Without auto-scaling: full $60,000 IM (NOT $13,200!), $0 freed margin, non-compliant!
    unscaled = pmr.compute_portfolio_margin_offset(
        50_000.0, cross_venue_legs, venue_collateral_usd=three_venue_50k, auto_scale_to_limits=False
    )
    assert unscaled.compliant is False
    assert unscaled.gross_initial_margin_usd == Decimal("60000.00")
    assert unscaled.net_initial_margin_usd == Decimal("60000.00")
    assert unscaled.freed_margin_usd == Decimal("0.00")
    assert unscaled.verified_matched_notional_usd == Decimal("0.00")
    assert unscaled.effective_net_margin_factor == pytest.approx(1.0, abs=1e-9)
    assert unscaled.capital_efficiency_multiplier == pytest.approx(1.0, abs=1e-9)
    assert "CROSS_VENUE_MARGIN_NETTING_DENIED" in unscaled.alerts
    assert "VENUE_LOCAL_MARGIN_BREACH" in unscaled.alerts

    # 2. With auto-scaling: still ZERO unbacked margin relief, scaled down strictly to venue-local collateral!
    scaled = pmr.compute_portfolio_margin_offset(
        50_000.0, cross_venue_legs, venue_collateral_usd=three_venue_50k, auto_scale_to_limits=True
    )
    assert scaled.freed_margin_usd == Decimal("0.00")
    assert scaled.verified_matched_notional_usd == Decimal("0.00")
    assert scaled.effective_net_margin_factor == pytest.approx(1.0, abs=1e-9)
    assert scaled.capital_efficiency_multiplier == pytest.approx(1.0, abs=1e-9)
    assert scaled.applied_scale_factor < 1.0
    assert scaled.approved_gross_notional_usd <= Decimal("250000.00")
    assert scaled.net_initial_margin_usd <= Decimal("50000.00")
    for vn, v_im in scaled.venue_net_initial_margin_usd.items():
        assert v_im <= scaled.venue_collateral_usd[vn] + 0.01

    # 3. Spoofing SPOT_PERP_CARRY across separate venues or mismatched underlyings gets ZERO relief
    cross_spoof = [
        pmr.MarginLegSpec("s1", "hyperliquid", 100_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=1),
        pmr.MarginLegSpec("s2", "binance", 100_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=-1),
        pmr.MarginLegSpec("s3", "okx", 50_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=1),
        pmr.MarginLegSpec("s4", "okx", 50_000.0, True, "SPOT_PERP_CARRY", underlying="ETH", side=-1),
    ]
    spoof_coll = {
        "hyperliquid": Decimal("70000.00"),
        "binance": Decimal("70000.00"),
        "okx": Decimal("60000.00"),
    }
    spoof_rep = pmr.compute_portfolio_margin_offset(
        200_000.0, cross_spoof, venue_collateral_usd=spoof_coll, auto_scale_to_limits=False
    )
    assert spoof_rep.freed_margin_usd == Decimal("0.00")
    assert spoof_rep.verified_matched_notional_usd == Decimal("0.00")
    assert spoof_rep.net_initial_margin_usd == spoof_rep.gross_initial_margin_usd

    # 4. Venue-local collateral insufficiency: plenty of pooled collateral ($100k),
    #    but Hyperliquid only holds $5k local collateral for a $50k leg ($10k IM) -> NO cross-venue pooling!
    local_legs = [
        pmr.MarginLegSpec("hl1", "hyperliquid", 50_000.0, False, "DIRECTIONAL", underlying="BTC", side=1),
        pmr.MarginLegSpec("bn1", "binance", 50_000.0, False, "DIRECTIONAL", underlying="BTC", side=1),
        pmr.MarginLegSpec("ok1", "okx", 50_000.0, False, "DIRECTIONAL", underlying="BTC", side=1),
    ]
    skewed_coll = {
        "hyperliquid": Decimal("5000.00"),
        "binance": Decimal("47500.00"),
        "okx": Decimal("47500.00"),
    }
    local_unscaled = pmr.compute_portfolio_margin_offset(
        100_000.0, local_legs, venue_collateral_usd=skewed_coll, auto_scale_to_limits=False
    )
    assert local_unscaled.compliant is False
    assert "VENUE_LOCAL_MARGIN_BREACH" in local_unscaled.alerts
    assert local_unscaled.venue_net_initial_margin_usd["hyperliquid"] == pytest.approx(10_000.0)

    local_scaled = pmr.compute_portfolio_margin_offset(
        100_000.0, local_legs, venue_collateral_usd=skewed_coll, auto_scale_to_limits=True
    )
    assert local_scaled.venue_net_initial_margin_usd["hyperliquid"] <= 5_000.01
    assert local_scaled.venue_exposures_usd["hyperliquid"] <= 25_000.01
    assert local_scaled.max_venue_share <= 0.35 + 1e-6

    # 5. Partially matched same-venue pair (+100k / -40k BTC): ONLY $80k (2*$40k) gets offset; $60k is 1.0x!
    partial_legs = [
        pmr.MarginLegSpec("hl_l", "hyperliquid", 100_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=1, account="u1"),
        pmr.MarginLegSpec("hl_s", "hyperliquid", 40_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=-1, account="u1"),
        pmr.MarginLegSpec("bn_l", "binance", 70_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=1, account="u2"),
        pmr.MarginLegSpec("bn_s", "binance", 70_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=-1, account="u2"),
        pmr.MarginLegSpec("ok_l", "okx", 70_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=1, account="u3"),
        pmr.MarginLegSpec("ok_s", "okx", 70_000.0, True, "SPOT_PERP_CARRY", underlying="BTC", side=-1, account="u3"),
    ]
    part_coll = {
        "hyperliquid": Decimal("60000.00"),
        "binance": Decimal("60000.00"),
        "okx": Decimal("60000.00"),
    }
    part_rep = pmr.compute_portfolio_margin_offset(
        180_000.0, partial_legs, venue_collateral_usd=part_coll, default_net_margin_factor=0.22, auto_scale_to_limits=False
    )
    assert part_rep.verified_matched_notional_usd == Decimal("360000.00")  # 80k + 140k + 140k
    assert part_rep.unmatched_dn_claim_notional_usd == Decimal("60000.00")
    # HL IM = 80k * 0.20 * 0.22 + 60k * 0.20 = 3,520 + 12,000 = $15,520 exact!
    assert part_rep.venue_net_initial_margin_usd["hyperliquid"] == pytest.approx(15_520.0, abs=1e-6)


def test_finding3_unarrived_bar_books_zero_return_and_bit_identical_equity():
    """Finding #3: Moving arrival_ts_ms 1ms past decision_ts_ms MUST halt BEFORE
    any mark-to-market, accrual, or PnL booking. Mutating that unarrived bar's
    alpha from -20% to +20% MUST leave ending equity and entire equity curve
    bit-for-bit identical."""
    base_bars = pmr.generate_synthetic_market_panel(n_days=40, seed=77)
    idx = 20
    orig = base_bars[idx]

    # Build two panels identical everywhere except bar 20 (which is unarrived by 1ms):
    # Panel A has -20% alpha + severe depeg; Panel B has +20% alpha + calm pegs.
    def _replace_bar(alpha_ret: float, susde_peg: float, vol_ann: float) -> list[pmr.CausalMarketBar]:
        out = list(base_bars)
        out[idx] = pmr.CausalMarketBar(
            bar_ts_ms=orig.bar_ts_ms,
            bar_duration_ms=orig.bar_duration_ms,
            arrival_ts_ms=orig.arrival_ts_ms,
            base_alpha_return=alpha_ret,
            base_alpha_turnover=0.25,
            realized_vol_ann=vol_ann,
            hawkes_contagion_score=0.90 if alpha_ret < 0 else 0.05,
            vpin_toxicity=0.90 if alpha_ret < 0 else 0.05,
            regime_label=pmr.REGIME_VOL_SHOCK_CASCADE if alpha_ret < 0 else pmr.REGIME_CALM_CARRY,
            susde_peg=susde_peg,
            wsteth_peg=0.94 if alpha_ret < 0 else 1.00,
            tbill_peg=1.00,
            usdc_peg=0.90 if alpha_ret < 0 else 1.00,
            susde_apy=0.01 if alpha_ret < 0 else 0.25,
            tbill_apy=orig.tbill_apy,
            wsteth_staking_apy=orig.wsteth_staking_apy,
            wsteth_hedge_funding_apy=orig.wsteth_hedge_funding_apy,
            borrow_spread_apy=orig.borrow_spread_apy,
        )
        return out

    bars_neg20 = _replace_bar(-0.20, 0.94, 0.85)
    bars_pos20 = _replace_bar(+0.20, 1.00, 0.08)

    # Set decision_ts_ms on bar 20 to 1ms BEFORE arrival_ts_ms (unarrived by 1ms!)
    decisions = [b.arrival_ts_ms for b in base_bars]
    decisions[idx] = orig.arrival_ts_ms - 1

    sim_neg = pmr.simulate_recycled_portfolio(bars_neg20, profile="DYNAMIC_RATCHET", decision_ts_series=decisions)
    sim_pos = pmr.simulate_recycled_portfolio(bars_pos20, profile="DYNAMIC_RATCHET", decision_ts_series=decisions)

    # Both MUST emit UNKNOWN_TIMESTAMP_HALT & stale=True and book EXACT $0.00 on bar 20
    for sim in (sim_neg, sim_pos):
        assert sim["stale"] is True
        assert sim["stale_series"][idx] is True
        assert sim["timestamp_halt_days"] >= 1
        assert sim["ratchet_state_series"][idx] == "UNKNOWN_TIMESTAMP_HALT"
        assert sim["daily_pnl_usd_exact"][idx] == "0.00"
        assert sim["net_returns"][idx] == 0.0
        assert sim["gross_returns"][idx] == 0.0
        assert sim["leverage_series"][idx] == 0.0
        assert sim["equity_curve_usd"][idx] == sim["equity_curve_usd"][idx - 1]
        assert sim["equity_conservation_error_usd_exact"] == "0.00"

    # Bit-for-bit invariance across the ENTIRE run despite -20% vs +20% unarrived bar!
    assert sim_neg["ending_equity_usd_exact"] == sim_pos["ending_equity_usd_exact"]
    assert sim_neg["ending_equity_usd"] == sim_pos["ending_equity_usd"]
    assert sim_neg["equity_curve_usd"] == sim_pos["equity_curve_usd"]
    assert sim_neg["daily_pnl_usd_exact"] == sim_pos["daily_pnl_usd_exact"]
    assert sim_neg["net_returns"] == sim_pos["net_returns"]
    assert sim_neg["leverage_series"] == sim_pos["leverage_series"]
    assert sim_neg["ratchet_state_series"] == sim_pos["ratchet_state_series"]

    # Same bit-for-bit proof for stale bar (> 48h old)
    stale_decisions = [b.arrival_ts_ms for b in base_bars]
    stale_decisions[idx] = orig.bar_ts_ms + orig.bar_duration_ms + pmr.DEFAULT_MAX_STALENESS_MS + 1
    sim_s_neg = pmr.simulate_recycled_portfolio(bars_neg20, profile="DYNAMIC_RATCHET", decision_ts_series=stale_decisions)
    sim_s_pos = pmr.simulate_recycled_portfolio(bars_pos20, profile="DYNAMIC_RATCHET", decision_ts_series=stale_decisions)
    assert sim_s_neg["ending_equity_usd_exact"] == sim_s_pos["ending_equity_usd_exact"]
    assert sim_s_neg["equity_curve_usd"] == sim_s_pos["equity_curve_usd"]
    assert sim_s_neg["daily_pnl_usd_exact"][idx] == "0.00"


# ---------------------------------------------------------------------------
# 9. Audit A Clearance Regression Test — Finding H2
# ---------------------------------------------------------------------------
def test_audit_h2_omitted_venue_balances_fail_closed_and_duplicate_venue_keys_rejected():
    """Finding H2 (HIGH):
    (a) With $10,000 aggregate collateral and three $1,000 venue legs, omitting
        venue_collateral_usd MUST NOT fabricate ~$3,333 per venue; it MUST fail
        closed with $0.00 approved allocation (matching the all-at-Hyperliquid
        real balance case) and place any equal-split preview strictly inside
        `hypothetical_equal_allocation_scenario` with `approved=False`.
    (b) Duplicate canonical venue keys (`"Hyperliquid"` & `"hyperliquid"`) MUST
        be rejected fail-closed with `ValueError`."""
    three_legs = [
        pmr.MarginLegSpec("hl_1k", "hyperliquid", 1_000.0, False, "DIRECTIONAL", underlying="BTC", side=1),
        pmr.MarginLegSpec("bn_1k", "binance", 1_000.0, False, "DIRECTIONAL", underlying="BTC", side=1),
        pmr.MarginLegSpec("ok_1k", "okx", 1_000.0, False, "DIRECTIONAL", underlying="BTC", side=1),
    ]

    # (a) Omitted venue_collateral_usd -> $0.00 approved (both auto_scale True & False)
    omitted_scaled = pmr.compute_portfolio_margin_offset(
        10_000.0, three_legs, auto_scale_to_limits=True
    )
    _assert_strict_rfc8259_json(omitted_scaled.to_dict())
    assert omitted_scaled.compliant is False
    assert omitted_scaled.approved_gross_notional_usd == Decimal("0.00")
    assert omitted_scaled.applied_scale_factor == 0.0
    assert "MISSING_VENUE_COLLATERAL_BALANCES" in omitted_scaled.alerts
    assert "UNFUNDED_VENUE_EXPOSURE" in omitted_scaled.alerts
    assert all(v == 0.0 for v in omitted_scaled.venue_collateral_usd.values())
    assert all(v == 0.0 for v in omitted_scaled.venue_exposures_usd.values())
    assert omitted_scaled.hypothetical_equal_allocation_scenario is not None
    assert omitted_scaled.hypothetical_equal_allocation_scenario["approved"] is False
    assert omitted_scaled.hypothetical_equal_allocation_scenario["executable"] is False
    assert omitted_scaled.hypothetical_equal_allocation_scenario["is_hypothetical"] is True

    omitted_unscaled = pmr.compute_portfolio_margin_offset(
        10_000.0, three_legs, auto_scale_to_limits=False
    )
    assert omitted_unscaled.compliant is False
    assert omitted_unscaled.approved_gross_notional_usd == Decimal("0.00")
    assert omitted_unscaled.applied_scale_factor == 0.0
    assert "MISSING_VENUE_COLLATERAL_BALANCES" in omitted_unscaled.alerts
    assert all(v == 0.0 for v in omitted_unscaled.venue_collateral_usd.values())

    # Matches real-world case where all $10,000 sits on Hyperliquid -> $0.00 approved
    all_hl = pmr.compute_portfolio_margin_offset(
        10_000.0,
        three_legs,
        venue_collateral_usd={"hyperliquid": Decimal("10000.00")},
        auto_scale_to_limits=True,
    )
    assert all_hl.compliant is False
    assert all_hl.approved_gross_notional_usd == Decimal("0.00")
    assert "UNFUNDED_VENUE_EXPOSURE" in all_hl.alerts
    assert "INSUFFICIENT_VENUE_DIVERSIFICATION" in all_hl.alerts

    # Explicit per-venue balances (even mixed-case distinct keys) cleanly approve $3,000.00
    explicit_ok = pmr.compute_portfolio_margin_offset(
        10_000.0,
        three_legs,
        venue_collateral_usd={
            "Hyperliquid": Decimal("3333.34"),
            "Binance": Decimal("3333.33"),
            "OKX": Decimal("3333.33"),
        },
        auto_scale_to_limits=True,
    )
    assert explicit_ok.compliant is True
    assert explicit_ok.approved_gross_notional_usd == Decimal("3000.00")
    assert explicit_ok.hypothetical_equal_allocation_scenario is None

    # (b) Duplicate canonical venue keys MUST be rejected fail-closed with ValueError
    with pytest.raises(ValueError, match="Duplicate canonical venue key"):
        pmr.compute_portfolio_margin_offset(
            10_000.0,
            three_legs,
            venue_collateral_usd={"Hyperliquid": 5_000.0, "hyperliquid": 5_000.0},
        )
    with pytest.raises(ValueError, match="Duplicate canonical venue key"):
        pmr.compute_portfolio_margin_offset(
            10_000.0,
            three_legs,
            venue_collateral_usd={" Hyperliquid ": 3_000.0, "HYPERLIQUID": 3_000.0, "binance": 2_000.0},
        )
    with pytest.raises(ValueError, match="Duplicate canonical venue key"):
        pmr.RecyclerSimConfig(
            venue_weights={"Hyperliquid": 0.30, "hyperliquid": 0.25, "okx": 0.25, "bybit": 0.20}
        )

