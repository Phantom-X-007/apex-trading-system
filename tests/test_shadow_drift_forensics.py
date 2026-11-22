"""Offline unit, property, ARL, causal-invariance, and AST purity tests for shadow_drift_forensics."""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import List

import numpy as np
import pytest

from apex.execution.shadow_drift_forensics import (
    ACCOUNTING_BREAK_TOL_USD,
    DRIFT_BUCKET_NAMES,
    EXPLAINED_BUCKET_NAMES,
    STATUS_GREEN,
    STATUS_RED,
    STATUS_YELLOW,
    CusumState,
    DriftBreakdown,
    SleeveHealthVerdict,
    TradeComparisonRecord,
    aggregate_drift_forensics,
    calibrate_cusum_thresholds,
    cusum_step,
    decompose_trade_drift,
    diagnose_execution_drift,
    estimate_cusum_arl,
    evaluate_sleeve_health,
    run_cusum_drift_detector_causal,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _assert_json_safe_roundtrip(payload) -> None:
    encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
    decoded = json.loads(encoded)
    assert decoded == payload


def _base_record(**overrides) -> TradeComparisonRecord:
    defaults = dict(
        trade_id="t-001",
        sleeve="hl_carry",
        venue="hyperliquid",
        symbol="BTC-PERP",
        side="buy",
        decision_ts_ms=1_700_000_000_000,
        arrival_ts_ms=1_700_000_000_500,
        decision_price=100.0,
        arrival_price=100.0,
        markout_price=101.0,
        paper_qty=10.0,
        submitted_qty=10.0,
        live_filled_qty=10.0,
        live_fill_price=100.0,
        modeled_slippage_bp=0.0,
        modeled_fee_bp=4.5,
        live_fee_bp=4.5,
        modeled_funding_usd=0.0,
        actual_funding_usd=0.0,
    )
    defaults.update(overrides)
    return TradeComparisonRecord(**defaults)


# ---------------------------------------------------------------------------
# 1. Exact 7-Bucket Zero-Residual Algebraic Identity Tests
# ---------------------------------------------------------------------------

def test_zero_residual_identity_randomized_250_trades() -> None:
    """Prove exact sum(6 buckets) == live_pnl - expected_pnl within 1e-9 across random regimes."""
    rng = np.random.default_rng(20261122)
    records: List[TradeComparisonRecord] = []
    sleeves = ("hl_carry", "xs_momentum", "maker_ofi")
    venues = ("hyperliquid", "binance", "bybit")
    sides = ("buy", "sell", "long", "short")

    for i in range(250):
        side = str(sides[i % len(sides)])
        p_dec = float(rng.uniform(0.5, 50_000.0))
        # Random timing lag between -80 bp and +80 bp
        p_arr = float(p_dec * (1.0 + rng.uniform(-0.008, 0.008)))
        # Random markout between -300 bp and +300 bp
        p_mk = float(p_dec * (1.0 + rng.uniform(-0.03, 0.03)))

        # Scale quantities so notional stays realistic ($20 to $50,000)
        target_notional = float(rng.uniform(20.0, 50_000.0))
        q_paper = float(target_notional / p_dec)

        # Include lot/cap/min-notional rounding down, exact match, and rare round-up
        size_mode = i % 5
        if size_mode == 0:
            q_sub = 0.0  # min-notional rejection
        elif size_mode == 1:
            q_sub = q_paper
        elif size_mode == 2:
            q_sub = float(q_paper * rng.uniform(0.5, 0.999))
        elif size_mode == 3:
            q_sub = float(q_paper * rng.uniform(1.001, 1.05))
        else:
            q_sub = float(round(q_paper, 3))

        # Include full fills, partial fills, and zero fills (maker queue misses)
        fill_mode = i % 4
        if fill_mode == 0 or q_sub == 0.0:
            q_fill = 0.0
            p_live = None
        elif fill_mode == 1:
            q_fill = q_sub
            p_live = float(p_arr * (1.0 + rng.uniform(-0.004, 0.004)))
        else:
            q_fill = float(q_sub * rng.uniform(0.05, 0.95))
            p_live = float(p_arr * (1.0 + rng.uniform(-0.004, 0.004)))

        mod_slip_bp = float(rng.uniform(-1.0, 12.0))
        mod_fee_bp = float(rng.choice([-0.5, 1.5, 4.5, 9.0]))
        live_fee_bp = float(rng.choice([-1.0, 0.0, 1.5, 4.5, 5.5, 9.0]))
        use_explicit_fee_usd = (i % 7 == 0) and (q_fill > 0.0)
        explicit_fee = (
            float(q_fill * (p_live or p_arr) * live_fee_bp / 10_000.0 + rng.uniform(-0.25, 0.25))
            if use_explicit_fee_usd
            else None
        )

        mod_fund = float(rng.uniform(-50.0, 50.0))
        act_fund = float(mod_fund + rng.uniform(-120.0, 40.0))

        dec_ts = 1_700_000_000_000 + i * 60_000
        arr_ts = dec_ts + int(rng.integers(0, 15_000))

        rec = TradeComparisonRecord(
            trade_id=f"rand-{i:04d}",
            sleeve=sleeves[i % len(sleeves)],
            venue=venues[(i // 3) % len(venues)],
            symbol="ETH-PERP" if i % 2 == 0 else "BTC-PERP",
            side=side,
            decision_ts_ms=dec_ts,
            arrival_ts_ms=arr_ts,
            decision_price=p_dec,
            arrival_price=p_arr,
            markout_price=p_mk,
            paper_qty=q_paper,
            submitted_qty=q_sub,
            live_filled_qty=q_fill,
            live_fill_price=p_live,
            modeled_slippage_bp=mod_slip_bp,
            modeled_fee_bp=mod_fee_bp,
            live_fee_bp=None if use_explicit_fee_usd else live_fee_bp,
            live_fee_usd=explicit_fee,
            modeled_funding_usd=mod_fund,
            actual_funding_usd=act_fund,
            liquidity_intent="maker" if i % 3 == 0 else "taker",
            live_liquidity=("maker" if i % 4 == 1 else "taker") if q_fill > 0 else None,
            reject_reason="maker_queue_miss" if (q_sub > q_fill and i % 3 == 0) else None,
        )
        records.append(rec)

        bd = decompose_trade_drift(rec)
        sum_6 = sum(getattr(bd, b) for b in EXPLAINED_BUCKET_NAMES)
        diff_pnl = bd.live_pnl_usd - bd.expected_pnl_usd
        assert abs(sum_6 - diff_pnl) < 1e-9, (
            f"Trade {rec.trade_id}: sum_6={sum_6} != diff_pnl={diff_pnl}"
        )
        assert abs(bd.unexplained_residual_usd) < ACCOUNTING_BREAK_TOL_USD
        assert bd.accounting_break is False
        assert bd.advisory_only is True

        # Check basis-point additivity too
        sum_6_bp = (
            bd.signal_timing_drift_bp
            + bd.spread_and_impact_drift_bp
            + bd.fill_rate_opportunity_drift_bp
            + bd.fee_tier_drift_bp
            + bd.funding_accrual_drift_bp
            + bd.sizing_and_rounding_drift_bp
        )
        assert abs((sum_6_bp + bd.unexplained_residual_bp) - bd.total_drift_bp) < 1e-8

    # Verify exact zero-residual identity across portfolio, every sleeve, and every venue
    agg = aggregate_drift_forensics(records)
    assert agg["zero_residual_verified"] is True
    assert agg["accounting_break_count"] == 0
    assert agg["identity_max_abs_residual_usd"] < ACCOUNTING_BREAK_TOL_USD

    for group_dict in [agg["portfolio"], *agg["by_sleeve"].values(), *agg["by_venue"].values()]:
        sum_6_grp = sum(group_dict[b] for b in EXPLAINED_BUCKET_NAMES)
        diff_grp = group_dict["live_pnl_usd"] - group_dict["expected_pnl_usd"]
        assert abs(sum_6_grp - diff_grp) < 1e-8
        assert abs(group_dict["unexplained_residual_usd"]) < ACCOUNTING_BREAK_TOL_USD
        assert group_dict["identity_verified"] is True

    _assert_json_safe_roundtrip(agg)


def test_individual_bucket_isolation_and_signs() -> None:
    """Verify exact sign and magnitude when each of the 7 buckets is isolated one at a time."""
    # 1. Pure signal timing drift (buy: arrival moved +0.50 against us on 10 units -> -$5.00)
    bd_time_buy = decompose_trade_drift(
        _base_record(
            decision_price=100.0,
            arrival_price=100.50,
            live_fill_price=100.50,
            modeled_fee_bp=0.0,
            live_fee_bp=0.0,
        )
    )
    assert bd_time_buy.signal_timing_drift_usd == pytest.approx(-5.0, abs=1e-12)
    assert bd_time_buy.spread_and_impact_drift_usd == pytest.approx(0.0, abs=1e-12)
    assert bd_time_buy.total_drift_usd == pytest.approx(-5.0, abs=1e-12)

    # Short timing drift: price dropped -0.50 against our sell -> -$5.00
    bd_time_sell = decompose_trade_drift(
        _base_record(
            side="sell",
            decision_price=100.0,
            arrival_price=99.50,
            live_fill_price=99.50,
            markout_price=99.0,
            modeled_fee_bp=0.0,
            live_fee_bp=0.0,
        )
    )
    assert bd_time_sell.signal_timing_drift_usd == pytest.approx(-5.0, abs=1e-12)
    assert bd_time_sell.total_drift_usd == pytest.approx(-5.0, abs=1e-12)

    # 2. Pure spread & impact drift beyond modeled slippage:
    # Paper models 2 bp ($0.02/unit -> P_p = 100.02), live fills at 100.07 ($0.05 worse -> -$0.50)
    bd_slip = decompose_trade_drift(
        _base_record(
            decision_price=100.0,
            arrival_price=100.0,
            live_fill_price=100.07,
            modeled_slippage_bp=2.0,
            modeled_fee_bp=0.0,
            live_fee_bp=0.0,
        )
    )
    assert bd_slip.spread_and_impact_drift_usd == pytest.approx(-0.50, abs=1e-12)
    assert bd_slip.total_drift_usd == pytest.approx(-0.50, abs=1e-12)

    # 3. Pure fill-rate opportunity drift (markout minus avoided fee):
    # Buy 10 @ 100, markout 102 (+2/unit), modeled fee 5 bp ($0.05/unit). Live gets 0 fills.
    # Paper PnL = 10*(2 - 0.05) = +19.50; Live PnL = 0 -> drift = -19.50!
    bd_opp = decompose_trade_drift(
        _base_record(
            decision_price=100.0,
            arrival_price=100.0,
            markout_price=102.0,
            paper_qty=10.0,
            submitted_qty=10.0,
            live_filled_qty=0.0,
            live_fill_price=None,
            modeled_fee_bp=5.0,
            live_fee_bp=5.0,
        )
    )
    assert bd_opp.fill_rate_opportunity_drift_usd == pytest.approx(-19.50, abs=1e-12)
    assert bd_opp.total_drift_usd == pytest.approx(-19.50, abs=1e-12)
    assert bd_opp.fill_rate == 0.0

    # Flat markout (100 -> 100) with 0 fill: avoided fee yields +0.50 positive drift!
    bd_opp_flat = decompose_trade_drift(
        _base_record(
            decision_price=100.0,
            arrival_price=100.0,
            markout_price=100.0,
            paper_qty=10.0,
            submitted_qty=10.0,
            live_filled_qty=0.0,
            live_fill_price=None,
            modeled_fee_bp=5.0,
        )
    )
    assert bd_opp_flat.fill_rate_opportunity_drift_usd == pytest.approx(+0.50, abs=1e-12)

    # 4. Pure fee-tier drift: modeled maker 1.5 bp vs live taker fallback 4.5 bp on $1,000 -> -$0.30
    bd_fee = decompose_trade_drift(
        _base_record(modeled_fee_bp=1.5, live_fee_bp=4.5)
    )
    assert bd_fee.fee_tier_drift_usd == pytest.approx(-0.30, abs=1e-12)
    assert bd_fee.total_drift_usd == pytest.approx(-0.30, abs=1e-12)

    # 5. Pure funding accrual drift (GROUND_TRUTH.md §1.1 testnet -$479 vs mainnet +$4 -> -$483)
    bd_fund = decompose_trade_drift(
        _base_record(modeled_funding_usd=4.0, actual_funding_usd=-479.0)
    )
    assert bd_fund.funding_accrual_drift_usd == pytest.approx(-483.0, abs=1e-12)
    assert bd_fund.total_drift_usd == pytest.approx(-483.0, abs=1e-12)

    # 6. Pure sizing & rounding drift: paper wanted 10, lot rounding clipped to 8 (markout +$1, fee 0 -> -$2)
    bd_size = decompose_trade_drift(
        _base_record(
            paper_qty=10.0,
            submitted_qty=8.0,
            live_filled_qty=8.0,
            markout_price=101.0,
            modeled_fee_bp=0.0,
            live_fee_bp=0.0,
        )
    )
    assert bd_size.sizing_and_rounding_drift_usd == pytest.approx(-2.0, abs=1e-12)
    assert bd_size.total_drift_usd == pytest.approx(-2.0, abs=1e-12)

    # 7. Accounting break detection: reported exchange PnL misses -$12.50 vs calculated live PnL
    clean = decompose_trade_drift(_base_record())
    broken = decompose_trade_drift(
        _base_record(reported_live_pnl_usd=clean.live_pnl_usd - 12.50)
    )
    assert broken.accounting_break is True
    assert broken.unexplained_residual_usd == pytest.approx(-12.50, abs=1e-12)
    assert broken.dominant_bucket == "unexplained_residual_usd"

    diag = diagnose_execution_drift([_base_record(reported_live_pnl_usd=clean.live_pnl_usd - 12.50)])
    assert diag["accounting_breaks"]["count"] == 1
    assert diag["accounting_breaks"]["zero_residual_verified"] is False
    assert any(a["code"] == "ACCOUNTING_BREAK" for a in diag["alerts"])
    _assert_json_safe_roundtrip(diag)


# ---------------------------------------------------------------------------
# 2. Online CUSUM & Two-Sided Page-Hinkley Circuit-Breaker Tests
# ---------------------------------------------------------------------------

def test_cusum_stays_green_under_zero_mean_noise_low_fp_rate() -> None:
    """Under zero-mean normal noise, CUSUM maintains GREEN with low false-positive rate."""
    rng = np.random.default_rng(42)
    n_trials = 30
    n_trades = 200
    green_runs = 0
    halt_runs = 0

    for _ in range(n_trials):
        noise = rng.normal(loc=0.0, scale=2.0, size=n_trades)
        res = run_cusum_drift_detector_causal(
            noise,
            target_mean_bp=0.0,
            allowance_k_bp=1.5,
            warn_h_bp=12.0,
            halt_h_bp=25.0,
            sigma_bp=2.0,
        )
        if res["final_status"] == STATUS_GREEN:
            green_runs += 1
        if res["final_status"] == STATUS_RED:
            halt_runs += 1
        assert res["calibrated_arl0_warn"] > 500.0
        assert res["calibrated_arl0_halt"] > 10_000.0

    # High ARL0 guarantees near-zero false warnings and zero false halts
    assert green_runs >= 29
    assert halt_runs == 0


def test_cusum_detects_minus_4bp_adverse_selection_leak_rapidly() -> None:
    """Injecting a -4 bp/trade leak triggers GREEN -> YELLOW_THROTTLE_50PCT -> RED_HALT_SLEEVE."""
    rng = np.random.default_rng(7)
    clean_regime = rng.normal(loc=0.0, scale=1.5, size=50)
    leak_regime = rng.normal(loc=-4.0, scale=1.5, size=30)
    recovery_regime = np.zeros(10)
    series = np.concatenate([clean_regime, leak_regime, recovery_regime])

    res = run_cusum_drift_detector_causal(
        series,
        target_mean_bp=0.0,
        allowance_k_bp=1.5,
        warn_h_bp=12.0,
        halt_h_bp=25.0,
        sticky_halt=True,
    )
    # Clean regime stays GREEN before injection at index 50
    assert all(st["status"] == STATUS_GREEN for st in res["steps"][:50])
    assert all(st["throttle_multiplier"] == 1.0 for st in res["steps"][:50])

    # Escalates rapidly after index 50
    first_warn = res["first_warn_index"]
    first_halt = res["first_halt_index"]
    assert first_warn is not None and 50 <= first_warn <= 60
    assert first_halt is not None and first_warn <= first_halt <= 68
    assert res["steps"][first_warn]["status"] in (STATUS_YELLOW, STATUS_RED)
    assert res["steps"][first_halt]["status"] == STATUS_RED
    assert res["steps"][first_halt]["throttle_multiplier"] == 0.0

    # Sticky halt holds RED (0.0x) even after subsequent zero-drift observations
    assert res["final_status"] == STATUS_RED
    assert res["recommended_throttle_multiplier"] == 0.0
    assert all(st["status"] == STATUS_RED for st in res["steps"][first_halt:])

    # Verify non-sticky recovery mode when explicitly requested
    res_non_sticky = run_cusum_drift_detector_causal(
        series,
        target_mean_bp=0.0,
        allowance_k_bp=1.5,
        warn_h_bp=12.0,
        halt_h_bp=25.0,
        sticky_halt=False,
    )
    assert res_non_sticky["first_halt_index"] == first_halt
    # After 10 zero-drift steps, S_t drops by 15 bp -> recovers below halt_h or warn_h
    assert res_non_sticky["final_cusum_down_bp"] < res_non_sticky["peak_cusum_down_bp"]

    # Step-by-step online cusum_step matches batch run_cusum_drift_detector_causal
    state: CusumState | None = None
    for idx, val in enumerate(series):
        state = cusum_step(
            state,
            float(val),
            target_mean_bp=0.0,
            allowance_k_bp=1.5,
            warn_h_bp=12.0,
            halt_h_bp=25.0,
            sticky_halt=True,
        )
        assert state.to_dict() == res["steps"][idx]

    _assert_json_safe_roundtrip(res)


def test_cusum_favorable_drift_never_halts_and_page_hinkley_detects_regime_drop() -> None:
    """Favorable positive drift never halts sleeve; Page-Hinkley catches shift from +2 bp to -3 bp."""
    # Pure favorable execution (+5 bp/trade)
    fav = [5.0] * 40
    res_fav = run_cusum_drift_detector_causal(fav)
    assert res_fav["final_status"] == STATUS_GREEN
    assert res_fav["recommended_throttle_multiplier"] == 1.0
    assert res_fav["peak_cusum_down_bp"] == 0.0
    assert res_fav["final_cusum_up_bp"] == pytest.approx(40 * (5.0 - 1.5), abs=1e-9)

    # Structural drop from +2 bp baseline to -3 bp triggers both downward CUSUM and Page-Hinkley
    shift_series = [2.0] * 40 + [-3.0] * 25
    res_shift = run_cusum_drift_detector_causal(shift_series)
    assert res_shift["peak_page_hinkley_down_bp"] > 25.0
    assert res_shift["final_status"] == STATUS_RED


def test_arl_estimation_and_calibration_consistency() -> None:
    """Markov-chain and Siegmund ARLs agree closely and calibration hits target ARL0s."""
    arl0_markov = estimate_cusum_arl(12.0, 1.5, sigma_bp=3.0, shift_bp=0.0, method="markov")
    arl0_sieg = estimate_cusum_arl(12.0, 1.5, sigma_bp=3.0, shift_bp=0.0, method="siegmund")
    assert 200.0 < arl0_markov < 600.0
    assert abs(arl0_markov - arl0_sieg) / arl0_markov < 0.15

    arl1_markov = estimate_cusum_arl(25.0, 1.5, sigma_bp=3.0, shift_bp=4.0, method="markov")
    arl1_sieg = estimate_cusum_arl(25.0, 1.5, sigma_bp=3.0, shift_bp=4.0, method="siegmund")
    assert 8.0 < arl1_markov < 15.0
    assert abs(arl1_markov - arl1_sieg) / arl1_markov < 0.10

    # Calibration solver
    cal = calibrate_cusum_thresholds(
        sigma_bp=3.0,
        target_arl0_warn=250.0,
        target_arl0_halt=2000.0,
        target_shift_bp=3.0,
        method="siegmund",
    )
    assert cal["allowance_k_bp"] == pytest.approx(1.5)
    assert cal["warn_h_bp"] < cal["halt_h_bp"]
    assert cal["achieved_arl0_warn"] == pytest.approx(250.0, rel=1e-3)
    assert cal["achieved_arl0_halt"] == pytest.approx(2000.0, rel=1e-3)
    assert cal["expected_arl1_halt_at_shift"] < 35.0

    # Extreme tiny sigma never overflows to inf
    huge_arl = estimate_cusum_arl(25.0, 1.5, sigma_bp=0.01, shift_bp=0.0, method="markov")
    assert np.isfinite(huge_arl) and huge_arl <= 1e12
    _assert_json_safe_roundtrip(cal)


# ---------------------------------------------------------------------------
# 3. Mandatory GROUND_TRUTH.md §0.6 / §6.5 Causal Lookahead Shuffling Invariance
# ---------------------------------------------------------------------------

def test_cusum_bit_for_bit_causal_lookahead_shuffling_invariance() -> None:
    """Modifying, truncating, or scrambling future observations leaves prefix bit-for-bit identical."""
    rng = np.random.default_rng(1337)
    base_series = rng.normal(loc=-0.8, scale=2.5, size=100).tolist()
    base_res = run_cusum_drift_detector_causal(
        base_series,
        target_mean_bp=0.0,
        allowance_k_bp=1.5,
        warn_h_bp=12.0,
        halt_h_bp=25.0,
        sticky_halt=True,
    )

    for cutoff in (0, 1, 10, 35, 60, 88):
        # 1. Exact truncation at cutoff
        trunc_res = run_cusum_drift_detector_causal(
            base_series[: cutoff + 1],
            target_mean_bp=0.0,
            allowance_k_bp=1.5,
            warn_h_bp=12.0,
            halt_h_bp=25.0,
            sticky_halt=True,
        )
        assert trunc_res["steps"] == base_res["steps"][: cutoff + 1]

        # 2. Violently scrambled and shocked future (> cutoff)
        future = list(base_series[cutoff + 1 :])
        rng.shuffle(future)
        scrambled_future = [(-v * 50.0 - 250.0 if j % 2 == 0 else v * 40.0 + 300.0) for j, v in enumerate(future)]
        perturbed_series = base_series[: cutoff + 1] + scrambled_future

        pert_res = run_cusum_drift_detector_causal(
            perturbed_series,
            target_mean_bp=0.0,
            allowance_k_bp=1.5,
            warn_h_bp=12.0,
            halt_h_bp=25.0,
            sticky_halt=True,
        )
        # Bit-for-bit equality across every single step <= cutoff
        assert pert_res["steps"][: cutoff + 1] == base_res["steps"][: cutoff + 1]


# ---------------------------------------------------------------------------
# 4. Executive Diagnostics, Root-Cause Attribution & Venue Ranking Tests
# ---------------------------------------------------------------------------

def test_diagnose_execution_drift_maker_queue_miss_attribution_and_ranking() -> None:
    """Verify exact root-cause attribution (~68% maker queue misses on hyperliquid) & venue ranking."""
    records: List[TradeComparisonRecord] = []
    t0 = 1_700_000_000_000

    # 20 trades on hyperliquid (sleeve: maker_ofi):
    # Each trade: paper buys 10 @ 100 (fee 0 bp, slip 0 bp), markout = 100.50 (+50 bp).
    # - Maker queue miss leaves 6.8 units unfilled -> fill_rate_opportunity_drift = -6.8 * 0.50 = -$3.40/trade (-$68 total)
    # - Spread/impact slips $0.3125 on the 3.2 filled units -> -$1.00/trade (-$20 total)
    # - Fee tier hits -$0.60/trade (-$12 total)
    # Total drag per trade = -$5.00 on $1,000 notional = -50 bp/trade -> total -$100, 68.0% maker queue misses!
    for i in range(20):
        records.append(
            TradeComparisonRecord(
                trade_id=f"hl-maker-{i:02d}",
                sleeve="maker_ofi",
                venue="hyperliquid",
                symbol="HYPE-PERP",
                side="buy",
                decision_ts_ms=t0 + i * 60_000,
                arrival_ts_ms=t0 + i * 60_000 + 250,
                decision_price=100.0,
                arrival_price=100.0,
                markout_price=100.50,
                paper_qty=10.0,
                submitted_qty=10.0,
                live_filled_qty=3.2,
                live_fill_price=100.3125,
                modeled_slippage_bp=0.0,
                modeled_fee_bp=0.0,
                live_fee_usd=0.60,
                liquidity_intent="maker",
                live_liquidity="maker",
                reject_reason="maker_queue_miss",
            )
        )

    # 10 clean trades on binance (sleeve: hl_carry) with 0 drift
    for i in range(10):
        records.append(
            TradeComparisonRecord(
                trade_id=f"bn-carry-{i:02d}",
                sleeve="hl_carry",
                venue="binance",
                symbol="BTC-PERP",
                side="sell",
                decision_ts_ms=t0 + i * 60_000,
                arrival_ts_ms=t0 + i * 60_000 + 100,
                decision_price=50_000.0,
                arrival_price=50_000.0,
                markout_price=49_900.0,
                paper_qty=0.1,
                submitted_qty=0.1,
                live_filled_qty=0.1,
                live_fill_price=50_000.0,
                modeled_slippage_bp=0.0,
                modeled_fee_bp=2.0,
                live_fee_bp=2.0,
                liquidity_intent="maker",
                live_liquidity="maker",
            )
        )

    # Shuffle input order to verify deterministic causal sorting inside diagnose_execution_drift
    shuffled = list(reversed(records))
    diag_orig = diagnose_execution_drift(records)
    diag_shuf = diagnose_execution_drift(shuffled)
    assert diag_orig == diag_shuf

    assert diag_orig["advisory_only"] is True
    assert diag_orig["accounting_breaks"]["zero_residual_verified"] is True
    assert diag_orig["accounting_breaks"]["count"] == 0

    # Top root cause must identify Maker queue misses on hyperliquid at exactly 68.0%
    top = diag_orig["root_cause_attribution"][0]
    assert top["venue"] == "hyperliquid"
    assert top["bucket"] == "fill_rate_opportunity_drift_usd"
    assert top["drag_share_pct"] == pytest.approx(68.0, abs=1e-6)
    assert "Maker queue misses on hyperliquid explain 68.0% of total live-vs-paper drag" in top["plain_english"]
    assert "Maker queue misses on hyperliquid explain 68.0% of total live-vs-paper drag" in diag_orig["executive_summary"]

    # Venue ranking: hyperliquid worst drag (drag_rank=1), binance clean (quality_rank=1)
    assert diag_orig["venue_ranking"][0]["venue"] == "hyperliquid"
    assert diag_orig["venue_ranking"][0]["drag_rank"] == 1
    assert diag_orig["venue_ranking"][1]["venue"] == "binance"
    assert diag_orig["venue_ranking"][1]["quality_rank"] == 1

    # Sleeve verdicts: maker_ofi halted (RED 0.0x), hl_carry healthy (GREEN 1.0x)
    assert diag_orig["sleeve_verdicts"]["maker_ofi"]["status"] == STATUS_RED
    assert diag_orig["sleeve_verdicts"]["maker_ofi"]["recommended_throttle_multiplier"] == 0.0
    assert diag_orig["sleeve_verdicts"]["hl_carry"]["status"] == STATUS_GREEN
    assert diag_orig["sleeve_verdicts"]["hl_carry"]["recommended_throttle_multiplier"] == 1.0

    verdict_obj = evaluate_sleeve_health("maker_ofi", records)
    assert isinstance(verdict_obj, SleeveHealthVerdict)
    assert verdict_obj.status == STATUS_RED
    assert verdict_obj.advisory_only is True
    _assert_json_safe_roundtrip(verdict_obj.to_dict())
    _assert_json_safe_roundtrip(diag_orig)


# ---------------------------------------------------------------------------
# 5. Edge Cases, Input Validation, JSON Safety & AST Purity Audit
# ---------------------------------------------------------------------------

def test_empty_inputs_and_validation_guards() -> None:
    empty_cusum = run_cusum_drift_detector_causal([])
    assert empty_cusum["final_status"] == STATUS_GREEN
    assert empty_cusum["recommended_throttle_multiplier"] == 1.0
    assert empty_cusum["steps"] == []
    _assert_json_safe_roundtrip(empty_cusum)

    empty_agg = aggregate_drift_forensics([])
    assert empty_agg["n_trades"] == 0
    assert empty_agg["zero_residual_verified"] is True
    _assert_json_safe_roundtrip(empty_agg)

    empty_diag = diagnose_execution_drift([])
    assert empty_diag["n_trades"] == 0
    assert empty_diag["portfolio_status"] == STATUS_GREEN
    assert empty_diag["advisory_only"] is True
    _assert_json_safe_roundtrip(empty_diag)

    # Causality guard: arrival before decision rejected
    with pytest.raises(ValueError, match="Causality violated"):
        _base_record(decision_ts_ms=2_000, arrival_ts_ms=1_999)

    # Advisory-only lock cannot be bypassed
    with pytest.raises(ValueError, match="advisory_only"):
        _base_record(advisory_only=False)

    # Non-zero live fill requires live_fill_price
    with pytest.raises(ValueError, match="live_fill_price"):
        _base_record(live_filled_qty=1.0, live_fill_price=None)

    # NaN/Inf rejected everywhere
    with pytest.raises(ValueError, match="finite"):
        run_cusum_drift_detector_causal([0.0, float("nan"), -1.0])
    with pytest.raises(ValueError, match="finite"):
        run_cusum_drift_detector_causal([0.0, float("inf")])

    # Invalid CUSUM thresholds
    with pytest.raises(ValueError, match="halt_h_bp"):
        run_cusum_drift_detector_causal([0.0], warn_h_bp=15.0, halt_h_bp=15.0)
    with pytest.raises(ValueError, match="allowance_k_bp"):
        run_cusum_drift_detector_causal([0.0], allowance_k_bp=0.0)

    # Zero paper_qty stray/rounded-up fill & explicit paper_exec_price preserve exact identity
    stray = _base_record(
        trade_id="stray-01",
        paper_qty=0.0,
        submitted_qty=1.0,
        live_filled_qty=1.0,
        decision_price=100.0,
        arrival_price=100.2,
        live_fill_price=100.3,
        markout_price=101.0,
        paper_exec_price=100.05,
        modeled_fee_bp=1.5,
        live_fee_bp=4.5,
    )
    bd_stray = decompose_trade_drift(stray)
    sum_6 = sum(getattr(bd_stray, b) for b in EXPLAINED_BUCKET_NAMES)
    assert abs(sum_6 - (bd_stray.live_pnl_usd - bd_stray.expected_pnl_usd)) < 1e-9
    assert abs(bd_stray.unexplained_residual_usd) < ACCOUNTING_BREAK_TOL_USD
    assert bd_stray.accounting_break is False
    _assert_json_safe_roundtrip(bd_stray.to_dict())


def test_ast_zero_network_signing_io_purity_audit() -> None:
    """Verify shadow_drift_forensics.py uses only pure stdlib + numpy with zero I/O or signing."""
    module_path = (
        Path(__file__).resolve().parent.parent / "apex" / "execution" / "shadow_drift_forensics.py"
    )
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))

    allowed_roots = {"__future__", "dataclasses", "decimal", "math", "typing", "numpy"}
    forbidden_roots = {
        "os",
        "sys",
        "pathlib",
        "io",
        "socket",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "ccxt",
        "subprocess",
        "shutil",
        "ssl",
        "web3",
        "eth_account",
        "eth_keys",
        "sqlite3",
        "tempfile",
        "pickle",
        "ctypes",
        "time",
        "datetime",
        "random",
        "asyncio",
        "threading",
        "multiprocessing",
        "apex",
    }

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    assert imported_roots <= allowed_roots, f"Unexpected imports: {imported_roots - allowed_roots}"
    assert imported_roots.isdisjoint(forbidden_roots), (
        f"Forbidden imports found: {imported_roots & forbidden_roots}"
    )

    forbidden_calls = {"open", "eval", "exec", "__import__", "compile", "input"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in forbidden_calls, f"Forbidden call found: {node.func.id}"
