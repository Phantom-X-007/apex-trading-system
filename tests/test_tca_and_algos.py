"""Offline unit, property, and causal-invariance tests for apex.execution.tca_and_algos."""
from __future__ import annotations

import ast
from decimal import Decimal
import json
from pathlib import Path
from typing import List, Sequence, Tuple

import pytest

from apex.execution.tca_and_algos import (
    DEFAULT_MARKOUT_HORIZONS_S,
    BookFrame,
    ExecutionResult,
    FillEvent,
    almgren_chriss_schedule,
    compare_execution_algos,
    simulate_adaptive_maker,
    simulate_cross_venue_sor_twap,
    simulate_iceberg,
    simulate_pov,
    simulate_twap,
    simulate_vwap,
    tca_report,
    walk_l2_book,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _is_step_multiple(value: float, step: float, tol: Decimal = Decimal("1e-9")) -> bool:
    ratio = Decimal(str(value)) / Decimal(str(step))
    return abs(ratio - ratio.to_integral_value()) <= tol


def _make_frame(
    ts_ms: int,
    mid: float,
    *,
    half_spread: float = 0.02,
    depth_per_level: float = 5.0,
    n_levels: int = 4,
    level_step: float = 0.02,
    trade_volume_base: float = 40.0,
    venue: str = "hyperliquid",
    maker_fee_bp: float = 1.5,
    taker_fee_bp: float = 4.5,
    tick_size: float = 0.01,
    lot_size: float = 0.01,
    min_notional_usd: float = 10.0,
) -> BookFrame:
    bids = tuple(
        (round(mid - half_spread - k * level_step, 6), depth_per_level)
        for k in range(n_levels)
    )
    asks = tuple(
        (round(mid + half_spread + k * level_step, 6), depth_per_level)
        for k in range(n_levels)
    )
    return BookFrame(
        timestamp_ms=ts_ms,
        bids=bids,
        asks=asks,
        trade_volume_base=trade_volume_base,
        venue=venue,
        maker_fee_bp=maker_fee_bp,
        taker_fee_bp=taker_fee_bp,
        tick_size=tick_size,
        lot_size=lot_size,
        min_notional_usd=min_notional_usd,
    )


def _make_tape(
    mids: Sequence[float],
    *,
    start_ms: int = 1_700_000_000_000,
    step_ms: int = 1_000,
    volumes: Sequence[float] | None = None,
    trade_volume_base: float = 40.0,
    **kwargs,
) -> List[BookFrame]:
    vols = list(volumes) if volumes is not None else [trade_volume_base] * len(mids)
    return [
        _make_frame(start_ms + i * step_ms, m, trade_volume_base=vols[i], **kwargs)
        for i, m in enumerate(mids)
    ]


def _assert_json_roundtrip(payload) -> None:
    encoded = json.dumps(payload, allow_nan=False, sort_keys=True)
    decoded = json.loads(encoded)
    assert decoded == payload


# ---------------------------------------------------------------------------
# 1. Almgren-Chriss (2000) Optimal Execution Tests
# ---------------------------------------------------------------------------

def test_almgren_chriss_risk_neutral_equals_twap() -> None:
    res = almgren_chriss_schedule(
        total_qty=100.0,
        n_slices=10,
        dt_s=60.0,
        sigma_per_sqrt_s=0.0003,
        eta_temp=2e-3,
        gamma_perm=1e-5,
        risk_aversion=0.0,
        mid_price=50_000.0,
    )
    assert res["kappa_per_s"] == 0.0
    assert res["half_life_s"] is None
    assert len(res["slice_quantities"]) == 10
    assert len(res["remaining_inventory"]) == 11
    assert res["remaining_inventory"][0] == pytest.approx(100.0)
    assert res["remaining_inventory"][-1] == 0.0
    for q in res["slice_quantities"]:
        assert q == pytest.approx(10.0, rel=1e-12)
    assert sum(res["slice_quantities"]) == pytest.approx(100.0, rel=1e-12)
    _assert_json_roundtrip(res)


def test_almgren_chriss_higher_risk_aversion_frontloads_lowers_var_raises_cost() -> None:
    lambdas = [0.0, 1e-8, 1e-7, 1e-6, 1e-5, 1e-4]
    results = [
        almgren_chriss_schedule(
            total_qty=50.0,
            n_slices=12,
            dt_s=30.0,
            sigma_per_sqrt_s=0.0004,
            eta_temp=1.5e-3,
            gamma_perm=2e-5,
            risk_aversion=lam,
            mid_price=3_000.0,
        )
        for lam in lambdas
    ]

    for prev, curr in zip(results, results[1:]):
        # Strictly more front-loaded
        assert curr["slice_quantities"][0] > prev["slice_quantities"][0]
        assert curr["slice_quantities"][-1] < prev["slice_quantities"][-1]
        assert curr["kappa_per_s"] > prev["kappa_per_s"]
        # Strictly lower variance, strictly higher expected temporary & total impact
        assert curr["cost_variance_usd2"] < prev["cost_variance_usd2"]
        assert curr["cost_std_bp"] < prev["cost_std_bp"]
        assert curr["expected_temporary_cost_usd"] > prev["expected_temporary_cost_usd"]
        assert curr["expected_total_cost_usd"] > prev["expected_total_cost_usd"]
        assert curr["expected_total_cost_bp"] > prev["expected_total_cost_bp"]
        # Permanent impact term 0.5 * gamma_usd * X^2 is schedule-invariant
        assert curr["expected_permanent_cost_usd"] == pytest.approx(
            prev["expected_permanent_cost_usd"], rel=1e-12
        )

    # Efficient frontier ordering & monotonicity
    frontier = results[3]["efficient_frontier"]
    assert len(frontier) >= 8
    for a, b in zip(frontier, frontier[1:]):
        assert b["risk_aversion"] > a["risk_aversion"]
        assert b["front_load_fraction"] > a["front_load_fraction"]
        assert b["cost_variance_usd2"] < a["cost_variance_usd2"]
        assert b["expected_cost_usd"] > a["expected_cost_usd"]


def test_almgren_chriss_euler_lagrange_exact_optimality() -> None:
    """Any small perturbation of interior inventory strictly increases U(x) = E[C] + lam * V[C]."""
    qty = 25.0
    n = 8
    dt = 15.0
    sigma = 0.0005
    eta = 1e-3
    gamma = 1e-5
    lam = 2e-6
    s0 = 2_500.0

    res = almgren_chriss_schedule(qty, n, dt, sigma, eta, gamma, lam, s0)
    x_opt = list(res["remaining_inventory"])
    sigma_usd = s0 * sigma
    eta_tilde_usd = s0 * (eta - 0.5 * gamma * dt)
    gamma_usd = s0 * gamma

    def objective(x: Sequence[float]) -> float:
        slices = [x[k - 1] - x[k] for k in range(1, len(x))]
        exp_c = 0.5 * gamma_usd * (qty ** 2) + (eta_tilde_usd / dt) * sum(s ** 2 for s in slices)
        var_c = (sigma_usd ** 2) * dt * sum(v ** 2 for v in x[1:-1])
        return exp_c + lam * var_c

    u_opt = objective(x_opt)
    assert u_opt == pytest.approx(res["objective_usd"], rel=1e-12)
    for j in range(1, n):
        for delta in (-1e-3, 1e-3):
            x_pert = list(x_opt)
            x_pert[j] += delta
            assert objective(x_pert) > u_opt


def test_almgren_chriss_extreme_lambda_and_edge_cases() -> None:
    # Extreme risk aversion remains finite (no sinh overflow) and collapses to slice 0
    extreme = almgren_chriss_schedule(
        total_qty=10.0,
        n_slices=20,
        dt_s=60.0,
        sigma_per_sqrt_s=0.001,
        eta_temp=1e-3,
        gamma_perm=1e-6,
        risk_aversion=1e12,
        mid_price=10_000.0,
    )
    assert extreme["slice_quantities"][0] == pytest.approx(10.0, rel=1e-9)
    assert extreme["cost_variance_usd2"] < 1e-6
    _assert_json_roundtrip(extreme)

    # Single slice N=1 has zero variance and exact cost (eta_usd / dt) * X^2
    single = almgren_chriss_schedule(
        total_qty=4.0,
        n_slices=1,
        dt_s=10.0,
        sigma_per_sqrt_s=0.001,
        eta_temp=2e-3,
        gamma_perm=1e-4,
        risk_aversion=1e-5,
        mid_price=100.0,
    )
    assert single["cost_variance_usd2"] == 0.0
    assert single["expected_total_cost_usd"] == pytest.approx((100.0 * 2e-3 / 10.0) * 16.0, rel=1e-12)

    # Convexity violation (eta - 0.5 * gamma * dt <= 0) raises ValueError
    with pytest.raises(ValueError, match="convexity"):
        almgren_chriss_schedule(
            total_qty=10.0,
            n_slices=5,
            dt_s=100.0,
            sigma_per_sqrt_s=0.0002,
            eta_temp=1e-4,
            gamma_perm=5e-6,  # 0.5 * 5e-6 * 100 = 2.5e-4 > 1e-4
            risk_aversion=1e-6,
            mid_price=100.0,
        )


# ---------------------------------------------------------------------------
# 2. L2 Walk, Precision, Min-Notional, Empty/Thin/Crossed Books, Non-Mid Fills
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("side", ["buy", "sell"])
def test_all_algos_never_fill_at_mid_and_respect_tick_lot_min_notional(side: str) -> None:
    mids = [100.00, 100.02, 99.98, 100.00, 99.96, 100.04, 100.00, 99.99]
    tape = _make_tape(
        mids,
        half_spread=0.03,
        depth_per_level=2.0,
        level_step=0.02,
        trade_volume_base=30.0,
        tick_size=0.01,
        lot_size=0.05,
        min_notional_usd=10.0,
        maker_fee_bp=-0.5,
        taker_fee_bp=4.5,
    )
    venue2 = _make_tape(
        mids,
        half_spread=0.02,
        depth_per_level=2.0,
        level_step=0.02,
        trade_volume_base=30.0,
        venue="binance",
        tick_size=0.01,
        lot_size=0.05,
        min_notional_usd=10.0,
        taker_fee_bp=5.0,
    )

    runs: List[ExecutionResult] = [
        simulate_twap(tape, side, 6.0),
        simulate_vwap(tape, side, 6.0, volume_profile=[1, 2, 1, 2, 1, 2, 1, 2]),
        simulate_vwap(tape, side, 6.0),  # online strictly causal mode
        simulate_pov(tape, side, 6.0, participation_rate=0.10, prior_interval_volume=20.0),
        simulate_adaptive_maker(tape, side, 6.0, peg_offset_ticks=0, queue_fill_prob=0.55, fallback_ioc_last_slice=True),
        simulate_iceberg(tape, side, 6.0, display_qty=1.5),
        simulate_iceberg(tape, side, 6.0, display_qty=1.5, passive=True, fallback_ioc_last_slice=True),
        simulate_cross_venue_sor_twap({"hyperliquid": tape, "binance": venue2}, side, 6.0),
    ]

    for res in runs:
        assert res.filled_qty > 0.0, f"{res.algo} produced zero fills"
        assert res.filled_qty + res.unfilled_qty == pytest.approx(res.target_qty, abs=1e-12)
        for fill in res.fills:
            frame = tape[fill.frame_index] if fill.venue == "hyperliquid" else venue2[fill.frame_index]
            assert _is_step_multiple(fill.qty, frame.lot_size)
            for lvl_px, lvl_qty in fill.level_fills:
                assert _is_step_multiple(lvl_px, frame.tick_size)
                assert _is_step_multiple(lvl_qty, frame.lot_size)

            if fill.liquidity == "taker":
                assert fill.notional_usd + 1e-12 >= frame.min_notional_usd
                assert frame.mid_price is not None
                if side == "buy":
                    assert fill.price >= frame.best_ask - 1e-12
                    assert fill.price > frame.mid_price
                else:
                    assert fill.price <= frame.best_bid + 1e-12
                    assert fill.price < frame.mid_price
            else:
                # Passive order placed on prev frame must strictly rest at or behind near touch (never mid/cross).
                prev_frame = tape[fill.frame_index - 1]
                assert prev_frame.mid_price is not None
                assert _is_step_multiple(fill.price, prev_frame.tick_size)
                if side == "buy":
                    assert fill.price <= prev_frame.best_bid + 1e-12
                    assert fill.price < prev_frame.mid_price
                    assert fill.price < prev_frame.best_ask
                else:
                    assert fill.price >= prev_frame.best_ask - 1e-12
                    assert fill.price > prev_frame.mid_price
                    assert fill.price > prev_frame.best_bid
        _assert_json_roundtrip(res.to_dict())


def test_l2_walk_conservative_tick_rounding_and_min_notional_rejection() -> None:
    # Off-grid ask 100.011 rounds UP to 100.02; off-grid bid 99.989 rounds DOWN to 99.98.
    frame = BookFrame(
        timestamp_ms=1_000,
        bids=((99.989, 1.0),),
        asks=((100.011, 1.0),),
        tick_size=0.01,
        lot_size=0.01,
        min_notional_usd=10.0,
    )
    buy_fill, buy_rej = walk_l2_book(frame, "buy", 0.5)
    assert buy_rej is None and buy_fill is not None
    assert buy_fill.price == pytest.approx(100.02)

    sell_fill, sell_rej = walk_l2_book(frame, "sell", 0.5)
    assert sell_rej is None and sell_fill is not None
    assert sell_fill.price == pytest.approx(99.98)

    # Order notional 0.05 * 100.02 = $5.001 < $10.0 min notional -> rejected!
    dust_fill, dust_rej = walk_l2_book(frame, "buy", 0.05)
    assert dust_fill is None
    assert dust_rej is not None and dust_rej.reason == "min_notional_rejected"

    # Slippage limit blocks fill when ask exceeds max_slippage_bp
    lim_fill, lim_rej = walk_l2_book(frame, "buy", 0.5, max_slippage_bp=0.5)
    assert lim_fill is None
    assert lim_rej is not None and lim_rej.reason == "no_liquidity_within_limit"


def test_empty_thin_and_crossed_books_handled_gracefully() -> None:
    empty_tape = [
        BookFrame(timestamp_ms=1_000 * (i + 1), bids=(), asks=(), trade_volume_base=10.0)
        for i in range(4)
    ]
    for fn_call in (
        lambda: simulate_twap(empty_tape, "buy", 5.0),
        lambda: simulate_vwap(empty_tape, "sell", 5.0),
        lambda: simulate_pov(empty_tape, "buy", 5.0, participation_rate=0.2, prior_interval_volume=10.0),
        lambda: simulate_adaptive_maker(empty_tape, "buy", 5.0, fallback_ioc_last_slice=True),
        lambda: simulate_iceberg(empty_tape, "buy", 5.0, display_qty=1.0),
        lambda: simulate_cross_venue_sor_twap({"hyperliquid": empty_tape}, "buy", 5.0),
    ):
        res = fn_call()
        assert res.filled_qty == 0.0
        assert res.unfilled_qty == pytest.approx(5.0)
        assert res.fill_rate == 0.0
        assert len(res.rejections) > 0
        assert all(r.reason == "empty_book_rejected" for r in res.rejections)

    # Crossed book strictly rejected
    crossed = [
        BookFrame(timestamp_ms=1_000, bids=((100.05, 5.0),), asks=((100.00, 5.0),), trade_volume_base=10.0),
        BookFrame(timestamp_ms=2_000, bids=((100.05, 5.0),), asks=((100.00, 5.0),), trade_volume_base=10.0),
    ]
    res_x = simulate_twap(crossed, "buy", 2.0)
    assert res_x.filled_qty == 0.0
    assert all(r.reason == "crossed_book_rejected" for r in res_x.rejections)

    # Thin book produces exact partial fills and accurate unfilled_qty
    thin_tape = _make_tape([100.0, 100.0, 100.0], depth_per_level=0.3, n_levels=1)
    res_thin = simulate_twap(thin_tape, "buy", 5.0)
    assert res_thin.filled_qty == pytest.approx(0.9)
    assert res_thin.unfilled_qty == pytest.approx(4.1)
    assert res_thin.fill_rate == pytest.approx(0.9 / 5.0)


# ---------------------------------------------------------------------------
# 3. Algorithm-Specific Mechanics (POV, Maker, Iceberg, Cross-Venue SOR)
# ---------------------------------------------------------------------------

def test_pov_strictly_caps_each_slice_by_prior_interval_volume() -> None:
    vols = [10.0, 50.0, 0.0, 20.0, 100.0]
    tape = _make_tape([100.0] * 5, volumes=vols, depth_per_level=50.0, lot_size=0.01)

    res = simulate_pov(tape, "buy", 10.0, participation_rate=0.10, prior_interval_volume=0.0)
    # Slice 0 sees prior=0 -> skipped; Slice 1 sees vol[0]=10 -> 1.0; Slice 2 sees vol[1]=50 -> 5.0;
    # Slice 3 sees vol[2]=0 -> skipped; Slice 4 sees vol[3]=20 -> 2.0. Total = 8.0, unfilled = 2.0.
    assert [(f.frame_index, f.qty) for f in res.fills] == [(1, 1.0), (2, 5.0), (4, 2.0)]
    assert res.filled_qty == pytest.approx(8.0)
    assert res.unfilled_qty == pytest.approx(2.0)


def test_adaptive_maker_rebate_touch_tradethrough_and_runaway_fallback() -> None:
    # Touch & trade-through tape: price dips through bid (toxic fill) + maker rebate (-1.0 bp)
    dip_tape = _make_tape(
        [100.00, 100.00, 99.90, 99.90],
        half_spread=0.02,
        trade_volume_base=4.0,
        maker_fee_bp=-1.0,
        taker_fee_bp=4.5,
        lot_size=0.01,
    )
    res_dip = simulate_adaptive_maker(
        dip_tape, "buy", 5.0, peg_offset_ticks=0, queue_fill_prob=0.50, fallback_ioc_last_slice=False
    )
    # Interval 0->1: touch at 99.98, fills min(5.0, 0.5 * 4.0) = 2.0 at 99.98.
    # Interval 1->2: book drops to 99.88/99.92 (crossed_through 99.98!), fills remaining 3.0 at 99.98.
    assert res_dip.fill_rate == pytest.approx(1.0)
    assert res_dip.maker_share == pytest.approx(1.0)
    assert res_dip.total_fees_usd < 0.0  # maker rebate received
    assert res_dip.fills[0].qty == pytest.approx(2.0)
    assert res_dip.fills[1].qty == pytest.approx(3.0)
    # Second fill experienced adverse selection (bought at 99.98 while curr_mid dropped to 99.90)
    assert res_dip.fills[1].adverse_selection_bp > 0.0

    # Runaway rising tape: passive buy never fills; fallback_ioc_last_slice controls final sweep
    rally_tape = _make_tape(
        [100.00, 100.20, 100.40, 100.60],
        half_spread=0.02,
        trade_volume_base=20.0,
        maker_fee_bp=-1.0,
        taker_fee_bp=4.5,
    )
    res_no_ioc = simulate_adaptive_maker(rally_tape, "buy", 3.0, fallback_ioc_last_slice=False)
    assert res_no_ioc.filled_qty == 0.0
    assert res_no_ioc.unfilled_qty == pytest.approx(3.0)

    res_ioc = simulate_adaptive_maker(rally_tape, "buy", 3.0, fallback_ioc_last_slice=True)
    assert res_ioc.filled_qty == pytest.approx(3.0)
    assert res_ioc.maker_share == 0.0
    assert res_ioc.fills[0].order_type == "fallback_ioc"
    assert res_ioc.fills[0].frame_index == 3


def test_iceberg_caps_single_frame_footprint() -> None:
    tape = _make_tape([100.0] * 6, depth_per_level=20.0, lot_size=0.01)
    res = simulate_iceberg(tape, "buy", 5.5, display_qty=2.0)
    assert [f.qty for f in res.fills] == [2.0, 2.0, 1.5]
    assert all(f.qty <= 2.0 for f in res.fills)
    assert res.filled_qty == pytest.approx(5.5)


def test_cross_venue_sor_twap_routes_by_fee_adjusted_depth_and_consolidates_dust() -> None:
    # Buy fee inversion:
    #   Venue A ask = 100.00, taker_fee = 12 bp -> eff_px = 100.12 (depth 5.0)
    #   Venue B ask = 100.02, taker_fee =  1 bp -> eff_px = 100.030002 (depth 3.0)
    # SOR must take all 3.0 from Venue B first, then spill 2.0 onto Venue A!
    v_a = [
        BookFrame(
            timestamp_ms=1_000,
            bids=((99.98, 5.0),),
            asks=((100.00, 5.0),),
            venue="venue_a",
            taker_fee_bp=12.0,
            tick_size=0.01,
            lot_size=0.01,
            min_notional_usd=10.0,
        )
    ]
    v_b = [
        BookFrame(
            timestamp_ms=1_000,
            bids=((99.96, 3.0),),
            asks=((100.02, 3.0),),
            venue="venue_b",
            taker_fee_bp=1.0,
            tick_size=0.01,
            lot_size=0.01,
            min_notional_usd=10.0,
        )
    ]
    sor_buy = simulate_cross_venue_sor_twap({"venue_a": v_a, "venue_b": v_b}, "buy", 5.0)
    by_venue = {f.venue: f.qty for f in sor_buy.fills}
    assert by_venue == {"venue_b": 3.0, "venue_a": 2.0}

    # Verify SOR strictly beats single-venue TWAP on total all-in cost (notional + fees)
    single_a = simulate_twap(v_a, "buy", 5.0)
    sor_all_in = sor_buy.filled_notional_usd + sor_buy.total_fees_usd
    single_all_in = single_a.filled_notional_usd + single_a.total_fees_usd
    assert sor_all_in < single_all_in

    # Sell fee inversion:
    #   Venue A bid = 100.00, taker_fee = 12 bp -> net = 99.88
    #   Venue B bid =  99.98, taker_fee =  1 bp -> net = 99.970002 -> Venue B wins!
    v_a_s = [
        BookFrame(
            timestamp_ms=1_000,
            bids=((100.00, 5.0),),
            asks=((100.04, 5.0),),
            venue="venue_a",
            taker_fee_bp=12.0,
            tick_size=0.01,
            lot_size=0.01,
            min_notional_usd=10.0,
        )
    ]
    v_b_s = [
        BookFrame(
            timestamp_ms=1_000,
            bids=((99.98, 2.0),),
            asks=((100.04, 5.0),),
            venue="venue_b",
            taker_fee_bp=1.0,
            tick_size=0.01,
            lot_size=0.01,
            min_notional_usd=10.0,
        )
    ]
    sor_sell = simulate_cross_venue_sor_twap({"venue_a": v_a_s, "venue_b": v_b_s}, "sell", 4.0)
    assert {f.venue: f.qty for f in sor_sell.fills} == {"venue_b": 2.0, "venue_a": 2.0}

    # Min-notional dust consolidation:
    # Slice target = 3.05 at ~100 -> Venue B has 3.00 ($300), leaving 0.05 ($5 < $10 min_notional)
    # on Venue A. Feasibility pass consolidates full 3.05 onto Venue A (which has depth 5.0) OR
    # keeps full feasible execution without dropping the order if Venue A fails min_notional!
    sor_dust = simulate_cross_venue_sor_twap({"venue_a": v_a, "venue_b": v_b}, "buy", 3.05)
    assert sor_dust.filled_qty == pytest.approx(3.0)  # Venue A ($5) pruned -> Venue B fills 3.0 cleanly
    assert all(f.notional_usd >= 10.0 for f in sor_dust.fills)

    # Single-venue SOR matches TWAP identically
    tape5 = _make_tape([100.0, 100.1, 99.9, 100.2, 100.0])
    twap_ref = simulate_twap(tape5, "buy", 4.0)
    sor_one = simulate_cross_venue_sor_twap({"hyperliquid": tape5}, "buy", 4.0)
    assert [(f.timestamp_ms, f.qty, f.price, f.fee_usd) for f in sor_one.fills] == [
        (f.timestamp_ms, f.qty, f.price, f.fee_usd) for f in twap_ref.fills
    ]


# ---------------------------------------------------------------------------
# 4. Causal Invariance (Lookahead Shuffling Test — GROUND_TRUTH.md §6.5)
# ---------------------------------------------------------------------------

def test_causal_invariance_future_scrambling_changes_nothing_at_or_before_t() -> None:
    n = 16
    t_cut = 7
    base_mids = [100.0 + 0.05 * ((i % 5) - 2) for i in range(n)]
    base_vols = [15.0 + 5.0 * (i % 4) for i in range(n)]
    orig_tape = _make_tape(base_mids, volumes=base_vols, depth_per_level=3.0)

    # Radically scramble ALL frames strictly after t_cut (prices 3x, volumes 50x, thin/empty books)
    scrambled_tape = list(orig_tape[: t_cut + 1])
    for i in range(t_cut + 1, n):
        if i % 3 == 0:
            scrambled_tape.append(
                BookFrame(timestamp_ms=orig_tape[i].timestamp_ms, bids=(), asks=(), trade_volume_base=9_999.0)
            )
        else:
            scrambled_tape.append(
                _make_frame(
                    orig_tape[i].timestamp_ms,
                    mid=350.0 + i * 7.0,
                    half_spread=0.50,
                    depth_per_level=0.2,
                    trade_volume_base=2_500.0 * (n - i),
                )
            )

    profile = [1.0 + (i % 3) for i in range(n)]

    def prefix_signature(res: ExecutionResult, cut: int) -> Tuple[list, list]:
        fills_sig = [f.to_dict() for f in res.fills if f.frame_index <= cut]
        rejs_sig = [r.to_dict() for r in res.rejections if r.frame_index <= cut]
        return fills_sig, rejs_sig

    # 1. VWAP (explicit historical profile)
    assert prefix_signature(simulate_vwap(orig_tape, "buy", 12.0, volume_profile=profile), t_cut) == (
        prefix_signature(simulate_vwap(scrambled_tape, "buy", 12.0, volume_profile=profile), t_cut)
    )
    # 2. VWAP (online strictly causal mode, volume_profile=None)
    assert prefix_signature(simulate_vwap(orig_tape, "buy", 12.0), t_cut) == (
        prefix_signature(simulate_vwap(scrambled_tape, "buy", 12.0), t_cut)
    )
    # 3. POV (strictly prior-interval volume)
    assert prefix_signature(simulate_pov(orig_tape, "sell", 12.0, participation_rate=0.15, prior_interval_volume=20.0), t_cut) == (
        prefix_signature(simulate_pov(scrambled_tape, "sell", 12.0, participation_rate=0.15, prior_interval_volume=20.0), t_cut)
    )
    # 4. TWAP, Adaptive Maker, Iceberg, Cross-Venue SOR-TWAP
    assert prefix_signature(simulate_twap(orig_tape, "buy", 12.0), t_cut) == (
        prefix_signature(simulate_twap(scrambled_tape, "buy", 12.0), t_cut)
    )
    assert prefix_signature(simulate_adaptive_maker(orig_tape, "buy", 12.0, fallback_ioc_last_slice=True), t_cut) == (
        prefix_signature(simulate_adaptive_maker(scrambled_tape, "buy", 12.0, fallback_ioc_last_slice=True), t_cut)
    )
    assert prefix_signature(simulate_iceberg(orig_tape, "sell", 12.0, display_qty=1.5), t_cut) == (
        prefix_signature(simulate_iceberg(scrambled_tape, "sell", 12.0, display_qty=1.5), t_cut)
    )
    assert prefix_signature(simulate_cross_venue_sor_twap({"hyperliquid": orig_tape}, "buy", 12.0), t_cut) == (
        prefix_signature(simulate_cross_venue_sor_twap({"hyperliquid": scrambled_tape}, "buy", 12.0), t_cut)
    )

    # Extra strict bar-open causality check: even scrambling frames[t_cut].trade_volume_base
    # MUST NOT change POV or online VWAP fills at or before t_cut!
    cut_vol_mutated = list(orig_tape)
    f_cut = orig_tape[t_cut]
    cut_vol_mutated[t_cut] = BookFrame(
        timestamp_ms=f_cut.timestamp_ms,
        bids=f_cut.bids,
        asks=f_cut.asks,
        trade_volume_base=999_999.0,
        venue=f_cut.venue,
        maker_fee_bp=f_cut.maker_fee_bp,
        taker_fee_bp=f_cut.taker_fee_bp,
        tick_size=f_cut.tick_size,
        lot_size=f_cut.lot_size,
        min_notional_usd=f_cut.min_notional_usd,
    )
    assert prefix_signature(simulate_pov(orig_tape, "buy", 12.0, participation_rate=0.15, prior_interval_volume=20.0), t_cut) == (
        prefix_signature(simulate_pov(cut_vol_mutated, "buy", 12.0, participation_rate=0.15, prior_interval_volume=20.0), t_cut)
    )
    assert prefix_signature(simulate_vwap(orig_tape, "buy", 12.0), t_cut) == (
        prefix_signature(simulate_vwap(cut_vol_mutated, "buy", 12.0), t_cut)
    )


# ---------------------------------------------------------------------------
# 5. TCA Implementation Shortfall Identity & Markout Sign Correctness
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("side", ["buy", "sell"])
def test_tca_implementation_shortfall_identity_exact(side: str) -> None:
    sign = 1.0 if side == "buy" else -1.0
    decision_mid = 100.0
    arrival_mid = 100.0 + sign * 0.10   # 10 bp adverse delay before arrival
    end_mid = 100.0 + sign * 0.50       # 40 bp further adverse drift by horizon end

    # Mix of one taker fill (pays spread & fee) and one maker fill (captures spread & earns rebate)
    fills = [
        FillEvent(
            timestamp_ms=1_000,
            venue="hyperliquid",
            side=side,
            qty=4.0,
            price=100.0 + sign * 0.25,
            notional_usd=4.0 * (100.0 + sign * 0.25),
            fee_bp=4.5,
            fee_usd=4.0 * (100.0 + sign * 0.25) * 4.5 / 1e4,
            liquidity="taker",
            frame_index=0,
            slice_index=0,
            frame_mid=100.0 + sign * 0.20,
            touch_price=100.0 + sign * 0.22,
            levels_consumed=2,
            order_type="twap_ioc",
        ),
        FillEvent(
            timestamp_ms=2_000,
            venue="hyperliquid",
            side=side,
            qty=2.0,
            price=100.0 + sign * 0.18,
            notional_usd=2.0 * (100.0 + sign * 0.18),
            fee_bp=-1.0,
            fee_usd=2.0 * (100.0 + sign * 0.18) * (-1.0) / 1e4,
            liquidity="maker",
            frame_index=1,
            slice_index=1,
            frame_mid=100.0 + sign * 0.20,
            touch_price=100.0 + sign * 0.18,
            levels_consumed=0,
            order_type="post_only_peg",
        ),
    ]

    # Target = 10.0 -> 6.0 filled (fill_rate = 0.60, maker_share = 2/6), 4.0 unfilled -> opportunity cost > 0!
    rep = tca_report(
        fills=fills,
        arrival_mid=arrival_mid,
        decision_mid=decision_mid,
        future_mids_by_horizon_s={1: 100.2, 5: 100.3, 30: 100.4, 300: 100.5, 1800: 100.6},
        side=side,
        target_qty=10.0,
        end_mid=end_mid,
    )

    assert rep["fill_rate"] == pytest.approx(0.6)
    assert rep["maker_share"] == pytest.approx(2.0 / 6.0)
    assert rep["decision_to_arrival_delay_bp"] == pytest.approx(10.0, abs=1e-9)
    assert rep["opportunity_cost_unfilled_bp"] == pytest.approx(16.0, abs=1e-9)

    # Exact sub-identity: spread + impact == arrival_slippage
    assert rep["spread_cost_bp"] + rep["impact_cost_bp"] == pytest.approx(
        rep["arrival_slippage_bp"], abs=1e-9
    )

    # Exact Perold (1988) IS identity: all 5 components sum to total_implementation_shortfall_bp
    component_sum = (
        rep["decision_to_arrival_delay_bp"]
        + rep["spread_cost_bp"]
        + rep["impact_cost_bp"]
        + rep["fee_rebate_bp"]
        + rep["opportunity_cost_unfilled_bp"]
    )
    assert component_sum == pytest.approx(rep["total_implementation_shortfall_bp"], abs=1e-9)
    assert rep["is_identity_residual_bp"] < 1e-9
    _assert_json_roundtrip(rep)

    # Zero-fill edge case still satisfies exact IS identity with None markouts
    rep_zero = tca_report(
        fills=[],
        arrival_mid=arrival_mid,
        decision_mid=decision_mid,
        future_mids_by_horizon_s={1: 100.2, 5: 100.3},
        side=side,
        target_qty=10.0,
        end_mid=end_mid,
    )
    assert rep_zero["fill_rate"] == 0.0
    assert rep_zero["avg_fill_price"] is None
    assert rep_zero["total_implementation_shortfall_bp"] == pytest.approx(
        rep_zero["decision_to_arrival_delay_bp"] + rep_zero["opportunity_cost_unfilled_bp"],
        abs=1e-9,
    )
    assert rep_zero["markout_curve_bp"] == {"1s": None, "5s": None}
    _assert_json_roundtrip(rep_zero)


def test_markout_curve_sign_correctness_buy_and_sell_toxic_vs_benign() -> None:
    horizons = DEFAULT_MARKOUT_HORIZONS_S  # (1, 5, 30, 300, 1800)

    buy_fill = [
        FillEvent(
            timestamp_ms=10_000,
            venue="hyperliquid",
            side="buy",
            qty=2.0,
            price=100.0,
            notional_usd=200.0,
            fee_bp=1.5,
            fee_usd=0.03,
            liquidity="maker",
            frame_index=0,
            slice_index=0,
            frame_mid=100.02,
            touch_price=100.0,
            levels_consumed=0,
            order_type="post_only_peg",
        )
    ]
    sell_fill = [
        FillEvent(
            timestamp_ms=10_000,
            venue="hyperliquid",
            side="sell",
            qty=2.0,
            price=100.0,
            notional_usd=200.0,
            fee_bp=1.5,
            fee_usd=0.03,
            liquidity="maker",
            frame_index=0,
            slice_index=0,
            frame_mid=99.98,
            touch_price=100.0,
            levels_consumed=0,
            order_type="post_only_peg",
        )
    ]

    falling_mids = {1: 99.95, 5: 99.90, 30: 99.80, 300: 99.50, 1800: 99.00}
    rising_mids = {1: 100.05, 5: 100.10, 30: 100.20, 300: 100.50, 1800: 101.00}

    # Buy toxic (mid drops after buying at 100): negative markouts = adverse selection
    buy_toxic = tca_report(buy_fill, 100.0, 100.0, falling_mids, "buy", 2.0)["markout_curve_bp"]
    assert buy_toxic["1s"] == pytest.approx(-5.0)
    assert buy_toxic["5s"] == pytest.approx(-10.0)
    assert buy_toxic["30s"] == pytest.approx(-20.0)
    assert buy_toxic["300s"] == pytest.approx(-50.0)
    assert buy_toxic["1800s"] == pytest.approx(-100.0)

    # Buy benign (mid rises after buying at 100): positive markouts
    buy_benign = tca_report(buy_fill, 100.0, 100.0, rising_mids, "buy", 2.0)["markout_curve_bp"]
    assert [buy_benign[f"{h}s"] for h in horizons] == pytest.approx([5.0, 10.0, 20.0, 50.0, 100.0])

    # Sell toxic (mid rallies after selling at 100): negative markouts = adverse selection
    sell_toxic = tca_report(sell_fill, 100.0, 100.0, rising_mids, "sell", 2.0)["markout_curve_bp"]
    assert [sell_toxic[f"{h}s"] for h in horizons] == pytest.approx([-5.0, -10.0, -20.0, -50.0, -100.0])

    # Sell benign (mid drops after selling at 100): positive markouts
    sell_benign = tca_report(sell_fill, 100.0, 100.0, falling_mids, "sell", 2.0)["markout_curve_bp"]
    assert [sell_benign[f"{h}s"] for h in horizons] == pytest.approx([5.0, 10.0, 20.0, 50.0, 100.0])


# ---------------------------------------------------------------------------
# 6. End-to-End Multi-Algo Comparison & Zero-I/O Static Guard
# ---------------------------------------------------------------------------

def test_compare_execution_algos_ranked_table_and_json_safe() -> None:
    start_ms = 1_700_000_000_000
    exec_mids = [100.00, 100.01, 99.99, 100.02, 100.00, 100.03, 100.01, 100.04]
    tape = _make_tape(
        exec_mids,
        start_ms=start_ms,
        step_ms=5_000,
        trade_volume_base=30.0,
        half_spread=0.02,
        depth_per_level=3.0,
        maker_fee_bp=-0.5,
        taker_fee_bp=4.5,
    )
    # Second venue with tighter spread & lower taker fee so SOR-TWAP outperforms single-venue TWAP
    venue_b = _make_tape(
        exec_mids,
        start_ms=start_ms,
        step_ms=5_000,
        trade_volume_base=30.0,
        venue="bybit",
        half_spread=0.01,
        depth_per_level=3.0,
        taker_fee_bp=1.5,
    )
    # Post-trade tape extending +1800s for full markout curve evaluation
    last_ts = tape[-1].timestamp_ms
    post_trade = [
        _make_frame(last_ts + h * 1_000, mid=100.10 + 0.01 * idx)
        for idx, h in enumerate((1, 5, 30, 300, 1800))
    ]

    comparison = compare_execution_algos(
        tape,
        "buy",
        8.0,
        decision_mid=99.98,
        post_trade_frames=post_trade,
        extra_venue_frames={"bybit": venue_b},
        prior_interval_volume=25.0,
    )

    table = comparison["ranked_table"]
    assert len(table) == 6
    assert {row["algo"] for row in table} == {
        "twap",
        "vwap",
        "pov",
        "adaptive_maker",
        "iceberg",
        "cross_venue_sor_twap",
    }
    assert [row["rank"] for row in table] == [1, 2, 3, 4, 5, 6]
    assert comparison["best_algo"] == table[0]["algo"]

    # Ranked ascending by total_implementation_shortfall_bp
    is_vals = [row["total_implementation_shortfall_bp"] for row in table]
    assert is_vals == sorted(is_vals)

    # Cross-venue SOR-TWAP beats single-venue TWAP on this tape
    by_algo = {row["algo"]: row for row in table}
    assert (
        by_algo["cross_venue_sor_twap"]["total_implementation_shortfall_bp"]
        < by_algo["twap"]["total_implementation_shortfall_bp"]
    )

    # Every algorithm report satisfies the exact IS identity and carries all 5 markout horizons
    for algo_name, rep in comparison["reports_by_algo"].items():
        assert rep["is_identity_residual_bp"] < 1e-9, f"IS identity residual too high for {algo_name}"
        assert list(rep["markout_curve_bp"].keys()) == ["1s", "5s", "30s", "300s", "1800s"]

    _assert_json_roundtrip(comparison)


def test_module_has_zero_network_or_disk_io_imports() -> None:
    module_path = Path(__file__).resolve().parents[1] / "apex" / "execution" / "tca_and_algos.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    forbidden = {
        "os",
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
    }
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported.isdisjoint(forbidden), f"Forbidden I/O imports found: {imported & forbidden}"


def test_vwap_historical_profile_weights_and_thin_catchup() -> None:
    tape = _make_tape([100.0] * 4, depth_per_level=20.0, lot_size=0.01)
    res = simulate_vwap(tape, "buy", 10.0, volume_profile=[1.0, 2.0, 3.0, 4.0])
    assert [f.qty for f in res.fills] == pytest.approx([1.0, 2.0, 3.0, 4.0])

    # Thin slice 0 caps at 0.5 -> deficit rolls proportionally into remaining weights (2:3:4)
    thin0 = [
        _make_frame(1_000, 100.0, depth_per_level=0.5, n_levels=1, lot_size=0.01),
        _make_frame(2_000, 100.0, depth_per_level=20.0, n_levels=1, lot_size=0.01),
        _make_frame(3_000, 100.0, depth_per_level=20.0, n_levels=1, lot_size=0.01),
        _make_frame(4_000, 100.0, depth_per_level=20.0, n_levels=1, lot_size=0.01),
    ]
    res_thin = simulate_vwap(thin0, "buy", 10.0, volume_profile=[1.0, 2.0, 3.0, 4.0])
    assert res_thin.fills[0].qty == pytest.approx(0.5)
    assert res_thin.filled_qty == pytest.approx(10.0)


def test_adaptive_maker_peg_offset_ticks_and_validation_guards() -> None:
    # With peg_offset_ticks=2 on 0.01 tick, buy rests at best_bid - 0.02 = 99.96.
    # Flat tape at 100.00 (best_bid=99.98) does NOT fill passively; dip to 99.96 triggers fill!
    tape = _make_tape(
        [100.00, 100.00, 99.98],  # bids: 99.98, 99.98, 99.96
        half_spread=0.02,
        trade_volume_base=10.0,
        tick_size=0.01,
        lot_size=0.01,
        maker_fee_bp=-0.5,
    )
    res = simulate_adaptive_maker(
        tape, "buy", 3.0, peg_offset_ticks=2, queue_fill_prob=0.5, fallback_ioc_last_slice=False
    )
    assert len(res.fills) == 1
    assert res.fills[0].frame_index == 2
    assert res.fills[0].price == pytest.approx(99.96)

    # Validation guards: non-causal timestamps, invalid side, invalid POV, negative peg, bad profile
    unsorted = [_make_frame(2_000, 100.0), _make_frame(1_000, 100.0)]
    with pytest.raises(ValueError, match="causally ordered"):
        simulate_twap(unsorted, "buy", 1.0)
    with pytest.raises(ValueError, match="side"):
        simulate_twap(tape, "long", 1.0)
    with pytest.raises(ValueError, match="participation_rate"):
        simulate_pov(tape, "buy", 1.0, participation_rate=1.5)
    with pytest.raises(ValueError, match="peg_offset_ticks"):
        simulate_adaptive_maker(tape, "buy", 1.0, peg_offset_ticks=-1)
    with pytest.raises(ValueError, match="volume_profile length"):
        simulate_vwap(tape, "buy", 1.0, volume_profile=[0.5, 0.5])


def test_tca_notional_weighted_per_fill_markout_and_missing_horizon() -> None:
    fills = [
        FillEvent(
            timestamp_ms=1_000,
            venue="hyperliquid",
            side="buy",
            qty=1.0,
            price=100.0,
            notional_usd=100.0,
            fee_bp=4.5,
            fee_usd=0.045,
            liquidity="taker",
            frame_index=0,
            slice_index=0,
            frame_mid=99.98,
            touch_price=100.0,
            levels_consumed=1,
            order_type="twap_ioc",
        ),
        FillEvent(
            timestamp_ms=2_000,
            venue="hyperliquid",
            side="buy",
            qty=3.0,
            price=200.0,
            notional_usd=600.0,
            fee_bp=4.5,
            fee_usd=0.27,
            liquidity="taker",
            frame_index=1,
            slice_index=1,
            frame_mid=199.98,
            touch_price=200.0,
            levels_consumed=1,
            order_type="twap_ioc",
        ),
    ]
    # Fill 1 (notional 100): markout = +100 bp (101 vs 100).
    # Fill 2 (notional 600): markout = -50 bp (199 vs 200).
    # Notional-weighted markout = (100 * 100 + 600 * (-50)) / 700 = -20000 / 700 bp.
    rep = tca_report(
        fills,
        arrival_mid=100.0,
        decision_mid=100.0,
        future_mids_by_horizon_s={
            1: [101.0, 199.0],
            5: {1_000: 101.0, 2_000: 199.0},
            1800: [None, None],
        },
        side="buy",
        target_qty=4.0,
        end_mid=200.0,
    )
    expected = (100.0 * 100.0 + 600.0 * (-50.0)) / 700.0
    assert rep["markout_curve_bp"]["1s"] == pytest.approx(expected, abs=1e-9)
    assert rep["markout_curve_bp"]["5s"] == pytest.approx(expected, abs=1e-9)
    assert rep["markout_curve_bp"]["1800s"] is None
    _assert_json_roundtrip(rep)
