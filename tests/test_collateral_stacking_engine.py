"""Comprehensive pytest suite for Wave 31-F (Pure Lane A):
Institutional Collateral Stacking, Unified Funding Settlement-Clock (H5+H6+H7)
& Return-on-Scarce-Margin-Capital (RoMC) Multiplier Engine.
"""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

import apex.collateral_stacking_engine as eng
from apex.collateral_stacking_engine import (
    APEX_ELEVEN_BOT_IDS,
    APEX_TEN_DESK_IDS,
    CANONICAL_COLLATERAL_INSTRUMENTS,
    CONTROL_CENTER_VERSION,
    DEFAULT_REFERENCE_NOW_MS,
    DRIFT_PROGRAM_ID,
    EXECUTION_MODE,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SCHEMA,
    CapitalUnitProfile,
    CollateralInstrumentSpec,
    CollateralStackingError,
    CollateralStackingOptimizer,
    DriftBlockedError,
    FundingClockInput,
    FundingSettlementClockOptimizer,
    JumpRateModel,
    ScarceMarginCapitalAllocator,
    ViewerSafetyError,
    assert_viewer_safe_snapshot,
    build_collateral_stacking_snapshot,
    canonical_json,
    default_apex_capital_units,
    default_collateral_universe,
    default_funding_clock_observations,
    is_drift_blocked,
    verify_snapshot_sha256,
)

HOUR_MS = 3_600_000
MIN_MS = 60_000


# ===========================================================================
# 1. Lane A Purity & Boundary Invariants
# ===========================================================================
def test_module_boundary_flags_and_zero_live_imports() -> None:
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert eng.live_order_capable is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert SCHEMA == "apex.collateral_stacking_romc.v1"
    assert CONTROL_CENTER_VERSION == "21.12.0"

    src_path = Path(eng.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden_roots = {
        "apex.live",
        "ccxt",
        "web3",
        "eth_account",
        "hyperliquid",
        "solana",
        "solders",
        "requests",
        "urllib",
        "socket",
        "http",
        "subprocess",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not any(
                    alias.name == f or alias.name.startswith(f + ".") for f in forbidden_roots
                ), f"Forbidden import {alias.name!r}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not any(
                mod == f or mod.startswith(f + ".") for f in forbidden_roots
            ), f"Forbidden from-import {mod!r}"


# ===========================================================================
# 2. Exact Decimal Jump-Rate Borrow Kink Convexity & Yield Decomposition
# ===========================================================================
def test_jump_rate_exact_decimal_kink_convexity() -> None:
    model = JumpRateModel(
        base_rate=Decimal("0.01"),
        slope1=Decimal("0.04"),
        slope2=Decimal("0.80"),
        kink_utilization=Decimal("0.85"),
        convexity_gamma=Decimal("0.25"),
    )

    # Exact closed-form anchor points
    assert model.borrow_rate_at(Decimal("0")) == Decimal("0.01")
    assert model.borrow_rate_at(Decimal("0.425")) == Decimal("0.03")
    assert model.borrow_rate_at(Decimal("0.85")) == Decimal("0.05")
    # At u = 0.925 (excess = 0.5): 0.05 + 0.80*0.5 + 0.25*0.80*0.25 = 0.50
    assert model.borrow_rate_at(Decimal("0.925")) == Decimal("0.50")
    # At u = 1.00 (excess = 1.0): 0.05 + 0.80 + 0.20 = 1.05
    assert model.borrow_rate_at(Decimal("1.00")) == Decimal("1.05")

    # Strict midpoint convexity across the kink: r((u1+u2)/2) < (r(u1)+r(u2))/2
    u1, u2 = Decimal("0.75"), Decimal("0.95")
    u_mid = (u1 + u2) / Decimal("2")
    assert u_mid == Decimal("0.85")
    assert model.borrow_rate_at(u_mid) < (model.borrow_rate_at(u1) + model.borrow_rate_at(u2)) / Decimal("2")

    # Strict convexity above the kink (quadratic curvature gamma > 0)
    ua, ub = Decimal("0.86"), Decimal("0.98")
    um = (ua + ub) / Decimal("2")
    assert model.borrow_rate_at(um) < (model.borrow_rate_at(ua) + model.borrow_rate_at(ub)) / Decimal("2")

    # Marginal slope jumps sharply upward at kink and rises above kink
    slope_below = model.marginal_slope_at(Decimal("0.80"))
    slope_kink = model.marginal_slope_at(Decimal("0.85"))
    slope_above = model.marginal_slope_at(Decimal("0.92"))
    assert slope_below < slope_kink < slope_above
    assert model.kink_excess_surcharge(Decimal("0.85")) == Decimal("0")
    assert model.kink_excess_surcharge(Decimal("0.925")) == Decimal("0.45")


def test_collateral_exact_effective_net_yield_identity_and_kink_impact() -> None:
    opt = CollateralStackingOptimizer()
    universe = {s.instrument_id: s for s in default_collateral_universe(DEFAULT_REFERENCE_NOW_MS)}
    assert set(universe.keys()) == set(CANONICAL_COLLATERAL_INSTRUMENTS)
    assert len(universe) == 10

    aave = universe["USDC_AAVE_V3"]
    ev_calm = opt.evaluate_instrument(aave, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert ev_calm.eligible is True
    assert ev_calm.above_kink is False
    # Exact Decimal identity check (zero rounding discrepancy!)
    assert ev_calm.effective_net_yield == (
        ev_calm.base_yield
        - ev_calm.borrow_cost_at_utilization_kink
        - ev_calm.haircut_opportunity_cost
        - ev_calm.tail_depeg_reserve
    )

    # Push utilization above kink (0.90 -> 0.93): borrow cost spikes & net yield drops
    aave_above_kink = replace(aave, utilization=Decimal("0.93"))
    ev_kink = opt.evaluate_instrument(aave_above_kink, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert ev_kink.above_kink is True
    assert ev_kink.borrow_cost_at_utilization_kink > ev_calm.borrow_cost_at_utilization_kink
    assert ev_kink.effective_net_yield < ev_calm.effective_net_yield
    assert ev_kink.effective_net_yield == (
        ev_kink.base_yield
        - ev_kink.borrow_cost_at_utilization_kink
        - ev_kink.haircut_opportunity_cost
        - ev_kink.tail_depeg_reserve
    )

    # Push utilization to hard liquidity crunch (>= 0.95): rejected fail-closed!
    aave_crunch = replace(aave, utilization=Decimal("0.96"))
    ev_crunch = opt.evaluate_instrument(aave_crunch, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert ev_crunch.eligible is False
    assert "UTILIZATION_LIQUIDITY_CRUNCH" in ev_crunch.reject_reasons


def test_five_sigma_depeg_liquidation_buffer_and_redemption_queue_gates() -> None:
    opt = CollateralStackingOptimizer()
    base = {s.instrument_id: s for s in default_collateral_universe(DEFAULT_REFERENCE_NOW_MS)}

    # 1. Tighten LTV so 5-sigma depeg breaches liquidation buffer -> fail-closed rejection
    susde = base["SUSDE_STAKED"]  # depeg_sigma = 0.008 -> 5-sigma = 0.04 (4%)
    tight_susde = replace(susde, effective_ltv=Decimal("0.80"), liquidation_ltv=Decimal("0.82"))
    # drop_to_liq = 1 - 80/82 = 0.02439 < 0.04 + 0.01 -> MUST REJECT
    ev_tight = opt.evaluate_instrument(tight_susde, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert ev_tight.eligible is False
    assert "INSUFFICIENT_5SIGMA_DEPEG_BUFFER" in ev_tight.reject_reasons
    assert ev_tight.buffer_surplus_after_5sigma < Decimal("0")

    # 2. Extreme 5-sigma depeg shock (> 20% hard cap) rejected even with 0 LTV
    extreme_depeg = replace(susde, effective_ltv=Decimal("0"), depeg_sigma=Decimal("0.05"))
    ev_ext = opt.evaluate_instrument(extreme_depeg, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert ev_ext.eligible is False
    assert "EXCESSIVE_5SIGMA_DEPEG_RISK" in ev_ext.reject_reasons

    # 3. Redemption queue exceeds max allowed hours -> fail-closed rejection
    clogged_queue = replace(susde, redemption_queue_hours=Decimal("240"), max_redemption_queue_hours=Decimal("168"))
    ev_q = opt.evaluate_instrument(clogged_queue, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert ev_q.eligible is False
    assert "REDEMPTION_QUEUE_EXCEEDED" in ev_q.reject_reasons

    # 4. Unhedged volatile LST rejected to guarantee zero directional risk added
    unhedged_lst = replace(base["WSTETH"], is_delta_neutral=False)
    ev_uh = opt.evaluate_instrument(unhedged_lst, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert ev_uh.eligible is False
    assert "UNHEDGED_DIRECTIONAL_RISK" in ev_uh.reject_reasons

    # Optimize with failing instruments in universe: zero dollars allocated to rejected assets
    mixed = [
        base["TBILL_SGOV"],
        base["SPX_BOX_R1"],
        base["USDC_AAVE_V3"],
        tight_susde,
        replace(base["JITOSOL"], redemption_queue_hours=Decimal("120")),
        unhedged_lst,
    ]
    res = opt.optimize(Decimal("250000"), mixed, now_ms=DEFAULT_REFERENCE_NOW_MS)
    alloc_ids = {a.instrument_id for a in res.allocations}
    assert "SUSDE_STAKED" not in alloc_ids
    assert "WSTETH" not in alloc_ids
    assert "JITOSOL" not in alloc_ids
    assert res.directional_delta_added == Decimal("0")
    assert res.allocated_collateral_usd + res.unallocated_cash_reserve_usd == res.total_equity_usd
    assert res.instant_liquidity_frac >= Decimal("0.20")
    assert res.incremental_yield_boost_bps > Decimal("0")
    assert res.incremental_annualized_yield_usd > Decimal("0")


def test_collateral_optimizer_full_10_instruments_conservation_and_yield_boost() -> None:
    opt = CollateralStackingOptimizer()
    equity = Decimal("250000.00")
    res = opt.optimize(equity, now_ms=DEFAULT_REFERENCE_NOW_MS)

    assert len(res.evaluations) == 10
    assert {e.instrument_id for e in res.evaluations} == set(CANONICAL_COLLATERAL_INSTRUMENTS)
    assert res.allocated_collateral_usd <= equity
    assert res.allocated_collateral_usd + res.unallocated_cash_reserve_usd == equity
    assert res.instant_liquidity_frac >= Decimal("0.20")
    assert res.directional_delta_added == Decimal("0")
    assert res.drift_hard_blocked is True
    assert res.drift_blocked_count == 0
    assert res.incremental_yield_boost_bps > Decimal("400")
    assert res.incremental_annualized_yield_usd > Decimal("10000")
    assert verify_snapshot_sha256(res.to_dict()) is True


# ===========================================================================
# 3. Drift Hard-Blocking Across ALL Engines & Inputs
# ===========================================================================
@pytest.mark.parametrize(
    "bad_id",
    [
        "drift",
        "DRIFT",
        "drift_v2",
        "DRIFT_V2",
        "drift-v2",
        "DriftProtocol",
        "USDC_DRIFT",
        DRIFT_PROGRAM_ID,
        DRIFT_PROGRAM_ID.lower(),
        f"solana:{DRIFT_PROGRAM_ID}",
    ],
)
def test_drift_hard_blocklist_detector_and_collateral_rejection(bad_id: str) -> None:
    assert is_drift_blocked(bad_id) is True

    opt = CollateralStackingOptimizer()
    kamino = next(s for s in default_collateral_universe(DEFAULT_REFERENCE_NOW_MS) if s.instrument_id == "USDC_KAMINO")
    drift_spec = replace(kamino, instrument_id="USDC_SOL_ALT", venue="solana_pool", protocol="lend", program_id=bad_id)

    with pytest.raises(DriftBlockedError) as exc_info:
        opt.evaluate_instrument(drift_spec, now_ms=DEFAULT_REFERENCE_NOW_MS, raise_on_drift=True)
    assert exc_info.value.code == "DRIFT_PROTOCOL_HARD_BLOCKED"

    # Quarantine mode (raise_on_drift=False) guarantees 0 allocation and records drift_blocked_count
    res = opt.optimize(
        Decimal("100000"),
        [kamino, drift_spec],
        now_ms=DEFAULT_REFERENCE_NOW_MS,
        raise_on_drift=False,
    )
    assert res.drift_blocked_count == 1
    assert all(a.instrument_id != "USDC_SOL_ALT" for a in res.allocations)
    assert any(
        r["instrument_id"] == "USDC_SOL_ALT" and "DRIFT_PROTOCOL_HARD_BLOCKED" in r["reasons"]
        for r in res.rejected_instruments
    )


def test_drift_hard_blocked_in_funding_clock_romc_and_snapshot() -> None:
    clock = FundingSettlementClockOptimizer()
    with pytest.raises(DriftBlockedError):
        clock.evaluate_h6_schedule_mismatch(
            coin="SOL",
            leg_a_venue="drift_v2",
            leg_b_venue="hyperliquid",
            now_ms=DEFAULT_REFERENCE_NOW_MS,
            telemetry_ts_ms=DEFAULT_REFERENCE_NOW_MS,
            entry_ms=DEFAULT_REFERENCE_NOW_MS - 15 * MIN_MS,
            exit_ms=DEFAULT_REFERENCE_NOW_MS + 15 * MIN_MS,
            rate_a=Decimal("0.0020"),
            rate_b=Decimal("0.0002"),
        )

    with pytest.raises(DriftBlockedError):
        CapitalUnitProfile(
            unit_id="bot_drift_liq",
            display_name="Blocked Drift Bot",
            unit_type="STANDALONE_BOT",
            capital_model="ZERO_BALANCE_SHEET_FLASH",
            expected_annual_net_pnl_usd=Decimal("5000"),
            scarce_capital_denominator_usd=Decimal("200"),
            ann_volatility=Decimal("0.15"),
            stress_max_drawdown=Decimal("0.10"),
            evidence_confidence=Decimal("0.80"),
            max_risk_cap_frac=Decimal("0.01"),
            max_capacity_usd=Decimal("400"),
            venues=(DRIFT_PROGRAM_ID,),
        )

    with pytest.raises(DriftBlockedError):
        build_collateral_stacking_snapshot(
            total_equity_usd=Decimal("100000"),
            market_rates={"collateral_overrides": {"USDC_KAMINO": {"program_id": DRIFT_PROGRAM_ID}}},
        )


# ===========================================================================
# 4. H5 / H6 / H7 Settlement-Clock & Cap-Dislocation Math
# ===========================================================================
def test_funding_clock_annualization_and_half_open_settlement_counting() -> None:
    opt = FundingSettlementClockOptimizer()

    # Exact clock-normalized annualization equivalence: 1 bp/h == 4 bp/4h == 8 bp/8h
    apr_1h = opt.annualize_funding_rate(Decimal("0.0001"), 1)
    apr_4h = opt.annualize_funding_rate(Decimal("0.0004"), 4)
    apr_8h = opt.annualize_funding_rate(Decimal("0.0008"), 8)
    assert apr_1h == apr_4h == apr_8h == Decimal("0.876")

    # Half-open (entry_ms, exit_ms] settlement boundary rules (GROUND_TRUTH.md §2)
    t0 = DEFAULT_REFERENCE_NOW_MS  # 00:00:00 UTC exact 8h/4h/1h anchor
    # Entering at exact 00:00:00 and exiting at 00:30:00 pays ZERO settlements on 8h or 1h
    assert opt.count_settlements_in_window(t0, t0 + 30 * MIN_MS, 8) == 0
    assert opt.count_settlements_in_window(t0, t0 + 30 * MIN_MS, 1) == 0
    # Entering 15m before 08:00 and exiting 15m after 08:00 pays 1 settlement on 8h AND 1 on 1h
    s_08 = t0 + 8 * HOUR_MS
    assert opt.count_settlements_in_window(s_08 - 15 * MIN_MS, s_08 + 15 * MIN_MS, 8) == 1
    assert opt.count_settlements_in_window(s_08 - 15 * MIN_MS, s_08 + 15 * MIN_MS, 1) == 1
    # Entering at 07:45 and exiting at exact 08:00 pays 1 (right endpoint included!)
    assert opt.count_settlements_in_window(s_08 - 15 * MIN_MS, s_08, 8) == 1
    # Dynamic 4h grid over [00:00, 08:00] captures 2 settlements (04:00 and 08:00)
    assert opt.count_settlements_in_window(t0, s_08, 4) == 2

    # Dynamic interval shortening detection
    sw = opt.detect_interval_switch(8, 4, Decimal("0.0040"), Decimal("0.0075"))
    assert sw["interval_shortened"] is True
    assert sw["transition"] == "8h->4h"


def test_h5_h6_h7_exact_net_of_fee_carry_and_cap_dislocation_math() -> None:
    opt = FundingSettlementClockOptimizer()
    t0 = DEFAULT_REFERENCE_NOW_MS  # 00:00 UTC

    # --- H5: Pre-settlement vs Post-settlement vs Off-window ---
    # 07:30 UTC on 8h grid -> PRE_SETTLEMENT of 08:00 UTC
    pre_ms = t0 + 7 * HOUR_MS + 30 * MIN_MS
    h5_pre = opt.evaluate_h5_settlement_drift(
        coin="BTC",
        cex_venue="binance",
        now_ms=pre_ms,
        telemetry_ts_ms=pre_ms,
        cex_funding_rate=Decimal("0.0024"),   # +24 bp discrete 8h rate (3 bp/h equiv)
        hl_hourly_funding_rate=Decimal("0.0001"),
        cex_base_interval_h=8,
        cex_active_interval_h=8,
        slippage_side_bp=Decimal("0.5"),
    )
    assert h5_pre.window_phase == "PRE_SETTLEMENT"
    assert h5_pre.direction == -1  # Unwind against positive funding payers
    # Gross = (0.0024*0.5 + |0.0003 - 0.0001|)*10000 = 12 + 2 = 14 bp
    # HL funding drag = (-1)*(0.0001)*10000 = -1 bp -> adds +1 bp (short HL receives 1 bp!)
    # Maker RT = 3.0 bp, slip RT = 1.0 bp -> net_maker = 14 - (-1) - 3 - 1 = 11.0 bp
    # Taker RT = 9.0 bp, slip RT = 1.0 bp -> net_taker = 14 - (-1) - 9 - 1 = 5.0 bp
    assert h5_pre.expected_gross_drift_bp == Decimal("14")
    assert h5_pre.expected_net_maker_bp == Decimal("11")
    assert h5_pre.expected_net_taker_bp == Decimal("5")
    assert h5_pre.tradeable_maker is True
    assert h5_pre.tradeable_taker is True

    # 03:30 UTC on 8h grid -> OFF_WINDOW
    off_ms = t0 + 3 * HOUR_MS + 30 * MIN_MS
    h5_off = opt.evaluate_h5_settlement_drift(
        coin="BTC",
        cex_venue="binance",
        now_ms=off_ms,
        telemetry_ts_ms=off_ms,
        cex_funding_rate=Decimal("0.0024"),
        hl_hourly_funding_rate=Decimal("0.0001"),
    )
    assert h5_off.window_phase == "OFF_WINDOW"
    assert h5_off.direction == 0
    assert h5_off.tradeable_maker is False

    # --- H6: Schedule-Mismatch Carry Rotation ---
    s_08 = t0 + 8 * HOUR_MS
    h6_good = opt.evaluate_h6_schedule_mismatch(
        coin="ETH",
        leg_a_venue="bybit",
        leg_b_venue="hyperliquid",
        now_ms=s_08 - 20 * MIN_MS,
        telemetry_ts_ms=s_08 - 20 * MIN_MS,
        entry_ms=s_08 - 15 * MIN_MS,
        exit_ms=s_08 + 15 * MIN_MS,
        rate_a=Decimal("0.0032"),        # +32 bp discrete Bybit 4h rate
        rate_b=Decimal("0.0004"),        # +4 bp HL 1h rate
        leg_a_base_interval_h=8,
        leg_a_active_interval_h=4,       # Dynamic switch 8h -> 4h
        leg_b_interval_h=1,
        slippage_side_bp=Decimal("1.0"),
        basis_haircut_bp=Decimal("2.0"),
    )
    # Gross = |1*32 - 1*4| = 28 bp; Maker 4-leg = 2*(2.0+1.5) = 7 bp; Taker 4-leg = 2*(5.5+4.5) = 20 bp
    # Slip+basis = 4*1 + 2 = 6 bp -> Net Maker = 28 - 7 - 6 = +15 bp; Net Taker = 28 - 20 - 6 = +2 bp (< 3 bp bar)
    assert h6_good.interval_switch_detected is True
    assert h6_good.interval_switch_label == "8h->4h"
    assert h6_good.direction_leg_a == -1
    assert h6_good.direction_leg_b == 1
    assert h6_good.gross_carry_bp == Decimal("28")
    assert h6_good.maker_4leg_fee_bp == Decimal("7")
    assert h6_good.taker_4leg_fee_bp == Decimal("20")
    assert h6_good.net_maker_bp == Decimal("15")
    assert h6_good.net_taker_bp == Decimal("2")
    assert h6_good.clears_maker_round_trip is True
    assert h6_good.clears_taker_round_trip is False
    assert h6_good.action == "ROTATE_CARRY_MAKER_ONLY"

    # Thin spread must fail fee bar
    h6_thin = opt.evaluate_h6_schedule_mismatch(
        coin="BTC",
        leg_a_venue="binance",
        leg_b_venue="hyperliquid",
        now_ms=s_08 - 20 * MIN_MS,
        telemetry_ts_ms=s_08 - 20 * MIN_MS,
        entry_ms=s_08 - 15 * MIN_MS,
        exit_ms=s_08 + 15 * MIN_MS,
        rate_a=Decimal("0.0008"),
        rate_b=Decimal("0.0001"),
    )
    assert h6_thin.clears_maker_round_trip is False
    assert h6_thin.net_maker_bp < Decimal("0")

    # --- H7: Funding-Cap Dislocation Convergence ---
    # Case A: Cap pinned & premium still expanding -> MUST WAIT (do not catch accelerating squeeze!)
    h7_pinned = opt.evaluate_h7_cap_dislocation(
        coin="MOVE",
        venue="hyperliquid",
        now_ms=t0,
        telemetry_ts_ms=t0,
        funding_rate_hourly=Decimal("-0.0050"),
        prev_funding_rate_hourly=Decimal("-0.0050"),
        perp_spot_premium=Decimal("-0.0150"),
        prev_perp_spot_premium=Decimal("-0.0120"),
        venue_cap_hourly=Decimal("0.0050"),
        prior_cap_pinned=True,
    )
    assert h7_pinned.premium_exceeds_cap is True
    assert h7_pinned.premium_excess_over_cap_bp == Decimal("100")
    assert h7_pinned.regime == "CAP_PINNED_BUILDING"
    assert h7_pinned.perp_direction == 0
    assert h7_pinned.action == "WAIT_CAP_RELEASE_DO_NOT_FADE"

    # Case B: Cap releasing with residual dislocation -> delta-neutral basis snapback clears maker & taker!
    h7_release = opt.evaluate_h7_cap_dislocation(
        coin="MOVE",
        venue="hyperliquid",
        now_ms=t0,
        telemetry_ts_ms=t0,
        funding_rate_hourly=Decimal("-0.0040"),
        prev_funding_rate_hourly=Decimal("-0.0050"),
        perp_spot_premium=Decimal("-0.0100"),  # -100 bp (> 50 bp cap)
        prev_perp_spot_premium=Decimal("-0.0150"),
        venue_cap_hourly=Decimal("0.0050"),
        prior_cap_pinned=True,
        slippage_side_bp=Decimal("1.0"),
        spot_hedge_maker_bp=Decimal("4.0"),
        spot_hedge_taker_bp=Decimal("7.0"),
        spot_borrow_cost_bp=Decimal("5.0"),
        expected_hold_hours=Decimal("4"),
    )
    assert h7_release.regime == "CAP_RELEASE_CONVERGENCE"
    assert h7_release.delta_neutral_required is True
    assert h7_release.perp_direction == 1     # Long perp
    assert h7_release.spot_hedge_direction == -1  # Short spot hedge
    # Snapback gross = 0.60 * 100 = 60 bp; Decayed funding carry = 0.50 * 40 * 4 = 80 bp -> Gross = 140 bp
    # Maker RT = 2*(1.5+4.0) = 11 bp; Taker RT = 2*(4.5+7.0) = 23 bp; Slip+borrow = 4+5 = 9 bp
    assert h7_release.expected_basis_snapback_gross_bp == Decimal("60")
    assert h7_release.expected_funding_carry_bp == Decimal("80")
    assert h7_release.expected_net_maker_bp == Decimal("120")
    assert h7_release.expected_net_taker_bp == Decimal("108")
    assert h7_release.action == "ENTER_BASIS_CONVERGENCE_TAKER_OR_MAKER"

    # Unified cycle result snapshot hash verification & interval/cap telemetry
    cycle = opt.optimize_cycle(default_funding_clock_observations(t0), now_ms=t0)
    assert verify_snapshot_sha256(cycle.to_dict()) is True
    assert len(cycle.interval_switches_detected) >= 2
    assert len(cycle.cap_breaches_detected) >= 1
    assert len(cycle.actionable_opportunities) >= 1


# ===========================================================================
# 5. RoMC Allocator: 10 Desks + 11 Bots, Ranking Invariance & Conservation
# ===========================================================================
def test_romc_all_10_desks_and_11_bots_flash_vs_margin_ranking() -> None:
    allocator = ScarceMarginCapitalAllocator()
    res = allocator.allocate(Decimal("250000"))

    assert res.desk_count == 10
    assert res.bot_count == 11
    assert len(res.rankings) == 21
    ranked_ids = {r.unit_id for r in res.rankings}
    assert set(APEX_TEN_DESK_IDS).issubset(ranked_ids)
    assert set(APEX_ELEVEN_BOT_IDS).issubset(ranked_ids)

    # Zero-balance-sheet flash-loan bots rank strictly ahead of margin sleeves on RoMC
    flash_ranks = [r.rank for r in res.rankings if r.capital_model == "ZERO_BALANCE_SHEET_FLASH"]
    margin_ranks = [r.rank for r in res.rankings if r.capital_model == "MARGIN_SLEEVE"]
    assert max(flash_ranks) < min(margin_ranks)

    # Yet flash bots stay strictly bounded to their minimal gas-float capacity (< 5% of $250k equity)
    assert res.flash_bot_allocated_usd <= Decimal("5000")
    assert res.margin_sleeve_allocated_usd > Decimal("200000")
    assert verify_snapshot_sha256(res.to_dict()) is True


def test_romc_ranking_invariance_and_exact_capital_conservation() -> None:
    allocator = ScarceMarginCapitalAllocator()
    base_units = default_apex_capital_units()

    # 1. Equity-scale invariance + exact conservation across 5 orders of magnitude
    ref_order: list[str] | None = None
    for equity in (
        Decimal("5000"),
        Decimal("25000"),
        Decimal("100000"),
        Decimal("250000"),
        Decimal("2500000"),
    ):
        res = allocator.allocate(equity, base_units)
        order = [r.unit_id for r in res.rankings]
        if ref_order is None:
            ref_order = order
        else:
            assert order == ref_order, f"RoMC ranking changed when scaling equity to {equity}"

        # Exact capital conservation & non-negativity
        total_alloc = sum((r.allocated_margin_usd for r in res.rankings), Decimal("0"))
        assert total_alloc == res.total_allocated_margin_usd
        assert total_alloc <= equity
        assert total_alloc + res.unallocated_reserve_usd == equity
        assert res.unallocated_reserve_usd >= Decimal("0")
        for r in res.rankings:
            assert r.allocated_margin_usd >= Decimal("0")
            assert r.allocation_weight >= Decimal("0")
            assert r.allocated_margin_usd <= r.effective_cap_usd

    # 2. Input permutation invariance (exact same order, allocations, and sha256!)
    reversed_units = tuple(reversed(base_units))
    res_fwd = allocator.allocate(Decimal("250000"), base_units)
    res_rev = allocator.allocate(Decimal("250000"), reversed_units)
    assert [r.unit_id for r in res_fwd.rankings] == [r.unit_id for r in res_rev.rankings]
    assert res_fwd.snapshot_sha256 == res_rev.snapshot_sha256

    # 3. Uniform positive PnL scaling preserves strict ranking order
    scaled_units = tuple(
        replace(u, expected_annual_net_pnl_usd=u.expected_annual_net_pnl_usd * Decimal("2.5"))
        for u in base_units
    )
    res_scaled = allocator.allocate(Decimal("250000"), scaled_units)
    assert [r.unit_id for r in res_scaled.rankings] == ref_order


def test_romc_regime_throttles_and_halt_reduce_only() -> None:
    allocator = ScarceMarginCapitalAllocator()
    equity = Decimal("250000")

    calm = allocator.allocate(equity, regime="CALM_RISK_ON")
    stress = allocator.allocate(equity, regime="BOX_STRESS_100BP")
    crisis = allocator.allocate(equity, regime="CRISIS_DEFCON_1")
    halted = allocator.allocate(equity, regime="HALT_REDUCE_ONLY")

    # Margin sleeves step down strictly across stress regimes
    assert calm.margin_sleeve_allocated_usd > stress.margin_sleeve_allocated_usd > crisis.margin_sleeve_allocated_usd
    assert stress.margin_sleeve_allocated_usd <= equity * Decimal("0.50")
    assert crisis.margin_sleeve_allocated_usd <= equity * Decimal("0.25")
    # Zero-balance-sheet flash bots stay armed during stress/crisis
    assert stress.flash_bot_allocated_usd == calm.flash_bot_allocated_usd
    assert crisis.flash_bot_allocated_usd == calm.flash_bot_allocated_usd
    # HALT zeroes everything (risk reductions never blocked)
    assert halted.total_allocated_margin_usd == Decimal("0")
    assert halted.unallocated_reserve_usd == equity
    assert all(r.allocated_margin_usd == Decimal("0") for r in halted.rankings)


# ===========================================================================
# 6. Fail-Closed NaN / Inf / bool / float / Stale & Future Timestamps
# ===========================================================================
@pytest.mark.parametrize(
    "bad_num",
    [
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "NaN",
        "Inf",
        "-Infinity",
        float("nan"),
        float("inf"),
        0.05,     # Raw Python float forbidden
        True,
        False,
        None,
    ],
)
def test_fail_closed_nan_inf_bool_float_rejection(bad_num: object) -> None:
    with pytest.raises(CollateralStackingError):
        JumpRateModel(
            base_rate=bad_num,  # type: ignore[arg-type]
            slope1=Decimal("0.04"),
            slope2=Decimal("0.80"),
            kink_utilization=Decimal("0.85"),
        )

    with pytest.raises(CollateralStackingError):
        CollateralStackingOptimizer().optimize(bad_num, now_ms=DEFAULT_REFERENCE_NOW_MS)  # type: ignore[arg-type]

    with pytest.raises(CollateralStackingError):
        ScarceMarginCapitalAllocator().allocate(bad_num)  # type: ignore[arg-type]

    with pytest.raises(CollateralStackingError):
        FundingSettlementClockOptimizer.annualize_funding_rate(bad_num, 8)  # type: ignore[arg-type]


def test_fail_closed_stale_and_future_timestamps() -> None:
    opt = CollateralStackingOptimizer(max_quote_age_ms=HOUR_MS)
    kamino = next(s for s in default_collateral_universe(DEFAULT_REFERENCE_NOW_MS) if s.instrument_id == "USDC_KAMINO")

    # Stale timestamp (> 1h old) rejected fail-closed
    stale_kamino = replace(kamino, ts_ms=DEFAULT_REFERENCE_NOW_MS - HOUR_MS - 1)
    with pytest.raises(CollateralStackingError) as exc_stale:
        opt.evaluate_instrument(stale_kamino, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert exc_stale.value.code == "STALE_TELEMETRY"

    # Future timestamp (> now_ms) rejected fail-closed
    future_kamino = replace(kamino, ts_ms=DEFAULT_REFERENCE_NOW_MS + 1000)
    with pytest.raises(CollateralStackingError) as exc_future:
        opt.evaluate_instrument(future_kamino, now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert exc_future.value.code == "FUTURE_TIMESTAMP"

    # Stale timestamp in funding clock rejected fail-closed
    clock = FundingSettlementClockOptimizer(max_quote_age_ms=HOUR_MS)
    obs = replace(default_funding_clock_observations(DEFAULT_REFERENCE_NOW_MS)[0], ts_ms=DEFAULT_REFERENCE_NOW_MS - 2 * HOUR_MS)
    with pytest.raises(CollateralStackingError) as exc_clock:
        clock.optimize_cycle([obs], now_ms=DEFAULT_REFERENCE_NOW_MS)
    assert exc_clock.value.code == "STALE_TELEMETRY"

    # Bool timestamp rejected fail-closed
    with pytest.raises(CollateralStackingError):
        build_collateral_stacking_snapshot(total_equity_usd=Decimal("100000"), now_ms=True)  # type: ignore[arg-type]


# ===========================================================================
# 7. Canonical Viewer-Safe Zero-Secret Snapshot & Control Center v21.12.0
# ===========================================================================
def test_canonical_snapshot_determinism_viewer_safety_and_overrides() -> None:
    snap1 = build_collateral_stacking_snapshot()
    snap2 = build_collateral_stacking_snapshot()

    assert snap1 == snap2
    assert canonical_json(snap1) == canonical_json(snap2)
    assert verify_snapshot_sha256(snap1) is True
    assert snap1["control_center_version"] == "21.12.0"
    assert snap1["paper_shadow_only"] is True
    assert snap1["live_order_capable"] is False
    assert snap1["viewer_safe"] is True
    assert snap1["drift_hard_blocked"] is True
    assert DRIFT_PROGRAM_ID in snap1["blocked_protocols"]
    assert_viewer_safe_snapshot(snap1)

    # Strict JSON-safe serialization with zero NaN/Inf/float
    encoded = json.dumps(snap1, allow_nan=False)
    assert "NaN" not in encoded and "Infinity" not in encoded

    # Tamper detection on snapshot_sha256
    tampered = dict(snap1)
    tampered["total_equity_usd"] = "999999"
    assert verify_snapshot_sha256(tampered) is False

    # Caller market_rates overrides work cleanly
    snap_custom = build_collateral_stacking_snapshot(
        total_equity_usd=Decimal("500000"),
        market_rates={
            "TBILL_SGOV": Decimal("0.0525"),
            "collateral_overrides": {
                "USDC_AAVE_V3": {"base_yield": Decimal("0.0750"), "utilization": Decimal("0.82")},
            },
        },
    )
    assert snap_custom["total_equity_usd"] == "500000"
    assert verify_snapshot_sha256(snap_custom) is True


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"api_key": "abc123"},
        {"private_key": "dummy"},
        {"nested": {"customer_orders": []}},
        {"nested": {"cloid": "order-1"}},
        {"nested": {"ssn": "123-45-6789"}},
        {"nested": {"wallet": "0x" + "ab" * 20}},
        {"nested": {"note": "Bearer " + "A" * 24}},
        {"nested": {"note": "sk-proj-" + "a" * 28}},
    ],
)
def test_viewer_safe_snapshot_rejects_secrets_and_raw_addresses(bad_payload: dict) -> None:
    with pytest.raises(ViewerSafetyError):
        assert_viewer_safe_snapshot(bad_payload)

    with pytest.raises(ViewerSafetyError):
        build_collateral_stacking_snapshot(total_equity_usd=Decimal("100000"), market_rates=bad_payload)
