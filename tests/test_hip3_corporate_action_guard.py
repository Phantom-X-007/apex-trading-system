"""Comprehensive institutional test suite for APEX Wave 16A Systemic Engine #3:
HIP-3 Point-in-Time Corporate-Action, Split, Dividend & Symbol-Migration Guard.
"""
from __future__ import annotations

from decimal import Decimal
import json
import math
import re
import pytest

from apex.strategies.hip3_corporate_action_guard import (
    ADVISORY_ONLY,
    DAY_MS,
    EXECUTION_MODE,
    HOUR_MS,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SCHEMA_VERSION,
    VALID_ACTION_TYPES,
    CausalSeriesResult,
    CorporateActionEvent,
    CorporateActionGuardConfig,
    GuardDecision,
    Hip3Bar,
    adjust_hip3_series_causal,
    apply_guard_to_target_weight,
    assert_paper_shadow_only,
    build_canonical_hip3_benchmark_scenarios,
    build_corporate_action_guard_summary,
    canonicalize_hip3_ticker,
    dumps_strict_json,
    evaluate_hip3_corporate_action_guard,
    live_order_capable,
    run_lookahead_shuffling_proof,
    simulate_hip3_guarded_vs_unguarded_strategy,
)

BASE_TS_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z


def _bar(
    ticker: str,
    day_idx: int,
    close: float,
    *,
    open_px: float | None = None,
    high: float | None = None,
    low: float | None = None,
    duration_ms: int = DAY_MS,
    arrival_lag_ms: int = 500,
    arrival_ts_ms: int | None = None,
    sector_return: float | None = 0.002,
    btc_return: float | None = 0.003,
    trading_halted: bool = False,
) -> Hip3Bar:
    open_ts = BASE_TS_MS + day_idx * duration_ms
    close_ts = open_ts + duration_ms
    o = close if open_px is None else open_px
    h = max(o, close) * 1.005 if high is None else high
    l_ = min(o, close) * 0.995 if low is None else low
    arr = close_ts + arrival_lag_ms if arrival_ts_ms is None else arrival_ts_ms
    return Hip3Bar(
        ticker=ticker,
        open_ts_ms=open_ts,
        bar_duration_ms=duration_ms,
        open=o,
        high=h,
        low=l_,
        close=close,
        volume=50_000.0,
        arrival_ts_ms=arr,
        sector_return=sector_return,
        btc_return=btc_return,
        trading_halted=trading_halted,
    )


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Purity & live=True PermissionError
# ---------------------------------------------------------------------------


def test_constitutional_paper_shadow_constants_and_live_permission_error() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert ADVISORY_ONLY is True
    assert VALID_ACTION_TYPES == frozenset(
        {
            "SPLIT",
            "REVERSE_SPLIT",
            "CASH_DIVIDEND",
            "SPECIAL_DIVIDEND",
            "SYMBOL_MIGRATION",
            "CONTRACT_REDENOMINATION",
            "DELISTING",
        }
    )

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(execution_mode="LIVE_MAINNET")

    with pytest.raises(PermissionError):
        CorporateActionGuardConfig(execution_mode="LIVE_MAINNET")

    b0 = _bar("xyz:NVDA", 0, 1200.0)
    b1 = _bar("xyz:NVDA", 1, 1210.0)

    with pytest.raises(PermissionError):
        evaluate_hip3_corporate_action_guard(
            "xyz:NVDA", b1, b0, [], b1.effective_arrival_ts_ms, live=True
        )

    with pytest.raises(PermissionError):
        adjust_hip3_series_causal([b0, b1], [], live=True)

    with pytest.raises(PermissionError):
        run_lookahead_shuffling_proof(live=True)

    with pytest.raises(PermissionError):
        build_corporate_action_guard_summary(live=True)

    with pytest.raises(PermissionError):
        simulate_hip3_guarded_vs_unguarded_strategy([b0, b1], [], live=True)

    dec = evaluate_hip3_corporate_action_guard("xyz:NVDA", b1, b0, [], b1.effective_arrival_ts_ms)
    with pytest.raises(PermissionError):
        apply_guard_to_target_weight(0.0, 0.05, dec, live=True)


# ---------------------------------------------------------------------------
# 2. 10:1 Stock Split: 0.0% Adjusted Return, Blackout Blocks Openings, Allows Reductions
# ---------------------------------------------------------------------------


def test_ten_to_one_nvda_stock_split_adjustment_and_blackout_permissions() -> None:
    # Bar 9 closes at Day 10 00:00 ($1200 pre-split); Bar 10 opens Day 10 00:00 ($120 post-split)
    bars = [
        _bar("xyz:NVDA", i, 1200.0) for i in range(10)
    ] + [
        _bar("xyz:NVDA", 10, 120.0),   # Exact 10:1 split day: raw -90%, adj 0.0%
        _bar("xyz:NVDA", 11, 121.2),   # Post-split +1.0% organic return
        _bar("xyz:NVDA", 12, 123.624), # Post-split +2.0% organic return
    ]
    split_ev = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("10"),
        ratio_den=Decimal("1"),
        dividend_usd=Decimal("0"),
        announced_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 10 * DAY_MS,
        new_ticker=None,
    )

    res = adjust_hip3_series_causal(bars, [split_ev])
    assert isinstance(res, CausalSeriesResult)
    assert res.final_adj_factor == Decimal("10")

    # Pre-blackout bar (Day 7, closes Day 8): OK, unadjusted factor == 1
    assert res.bars[7].status == "OK"
    assert res.bars[7].adj_factor == Decimal("1")
    assert res.bars[7].opening_allowed is True
    assert res.bars[7].reduction_allowed is True

    # Pre-split blackout bar (Day 9, closes Day 10 00:00 = effective_ts): still unadjusted (factor=1),
    # blackout blocks openings while allowing reductions.
    pre_split = res.bars[9]
    assert pre_split.adj_factor == Decimal("1")
    assert pre_split.adj_close == Decimal("1200")
    assert pre_split.status == "CORP_ACTION_BLACKOUT"
    assert pre_split.blackout_active is True
    assert pre_split.opening_allowed is False
    assert pre_split.reduction_allowed is True
    assert pre_split.weight_cap == 0.0

    # Split effective bar (Day 10, opens Day 10 00:00, closes Day 11 00:00):
    # Raw return == -90.0%, adjusted return == 0.0% EXACTLY!
    split_bar = res.bars[10]
    assert split_bar.raw_return == pytest.approx(-0.90, abs=1e-12)
    assert split_bar.adj_return == 0.0
    assert split_bar.adj_factor == Decimal("10")
    assert split_bar.adj_close == Decimal("1200")
    assert split_bar.status == "CORP_ACTION_BLACKOUT"
    assert split_bar.blackout_active is True
    assert split_bar.unexplained_jump_detected is False
    assert split_bar.opening_allowed is False
    assert split_bar.reduction_allowed is True
    assert split_bar.weight_cap == 0.0

    # Verify OMS weight helper enforces opening block & permits risk reductions
    w_open, r_open = apply_guard_to_target_weight(0.0, 0.05, split_bar)
    assert w_open == 0.0
    assert r_open == "OPENING_BLOCKED"

    w_inc, r_inc = apply_guard_to_target_weight(0.03, 0.05, split_bar)
    assert w_inc == pytest.approx(0.03)
    assert r_inc == "INCREASE_BLOCKED_HOLD_CURRENT"

    w_flip, r_flip = apply_guard_to_target_weight(0.03, -0.02, split_bar)
    assert w_flip == 0.0
    assert r_flip == "FLIP_CLAMPED_TO_FLAT"

    w_red, r_red = apply_guard_to_target_weight(0.05, 0.02, split_bar)
    assert w_red == pytest.approx(0.02)
    assert r_red == "REDUCTION_ALLOWED"

    w_flat, r_flat = apply_guard_to_target_weight(0.05, 0.0, split_bar)
    assert w_flat == 0.0
    assert r_flat == "REDUCTION_ALLOWED"

    # Post-blackout bar (Day 11, closes Day 12): blackout cleared, +1.0% return preserved!
    post_bar = res.bars[11]
    assert post_bar.status == "OK"
    assert post_bar.blackout_active is False
    assert post_bar.opening_allowed is True
    assert post_bar.reduction_allowed is True
    assert post_bar.adj_factor == Decimal("10")
    assert post_bar.adj_return == pytest.approx(0.01, abs=1e-10)
    assert res.bars[12].adj_return == pytest.approx(0.02, abs=1e-10)

    # Also test stateless single-bar evaluate_hip3_corporate_action_guard across split boundary
    single = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA",
        bars[10],
        bars[9],
        [split_ev],
        bars[10].effective_arrival_ts_ms,
    )
    assert single.raw_return == pytest.approx(-0.90, abs=1e-12)
    assert single.adj_return == 0.0
    assert single.adj_factor == Decimal("10")
    assert single.status == "CORP_ACTION_BLACKOUT"
    assert single.opening_allowed is False
    assert single.reduction_allowed is True


# ---------------------------------------------------------------------------
# 3. Cash & Special Dividend Ex-Date Adjustment + Exact Decimal Ratio Math
# ---------------------------------------------------------------------------


def test_cash_and_special_dividend_ex_date_adjustment_exact_decimal() -> None:
    # Stock at $100.00 -> $5.00 special dividend on Day 6 -> raw price drops to $95.00
    # Then $1.50 regular cash dividend on Day 12 (raw price $95 -> $93.50)
    bars = (
        [_bar("xyz:COIN", i, 100.0) for i in range(6)]
        + [_bar("xyz:COIN", i, 95.0) for i in range(6, 12)]
        + [_bar("xyz:COIN", 12, 93.5), _bar("xyz:COIN", 13, 95.37)]
    )
    ev_special = CorporateActionEvent(
        ticker="xyz:COIN",
        action_type="SPECIAL_DIVIDEND",
        dividend_usd=Decimal("5.00"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 6 * DAY_MS,
    )
    ev_cash = CorporateActionEvent(
        ticker="xyz:COIN",
        action_type="CASH_DIVIDEND",
        dividend_usd=Decimal("1.50"),
        announced_ts_ms=BASE_TS_MS + 7 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 12 * DAY_MS,
    )

    res = adjust_hip3_series_causal(bars, [ev_special, ev_cash])

    # Day 6 special dividend ex-date: exact $95 fair value, 0.0% adjusted return!
    d6 = res.bars[6]
    assert d6.raw_return == pytest.approx(-0.05, abs=1e-12)
    assert d6.adj_return == 0.0
    assert d6.ex_div_fair_value == Decimal("95")
    assert d6.adj_close == Decimal("100")
    assert d6.adj_factor_num == Decimal("20")
    assert d6.adj_factor_den == Decimal("19")
    assert d6.status == "CORP_ACTION_BLACKOUT"
    assert d6.opening_allowed is False
    assert d6.reduction_allowed is True

    # Day 12 regular cash dividend ex-date: exact 0.0% adjusted return!
    d12 = res.bars[12]
    assert d12.raw_return == pytest.approx(-1.5 / 95.0, abs=1e-9)
    assert d12.adj_return == 0.0
    assert d12.ex_div_fair_value == Decimal("93.5")
    assert d12.adj_close == Decimal("100")
    assert d12.status == "CORP_ACTION_BLACKOUT"

    # Day 13: +2.0% post-ex-div organic move (93.5 * 1.02 = 95.37)
    d13 = res.bars[13]
    assert d13.status == "OK"
    assert d13.adj_return == pytest.approx(0.02, abs=1e-10)
    assert d13.opening_allowed is True


def test_exact_decimal_split_reverse_split_roundtrip_zero_drift() -> None:
    # 1:3 reverse split followed by 3:1 forward split -> exact Decimal("1"), zero float drift!
    bars = [
        _bar("io:NVDA", 0, 30.0),
        _bar("io:NVDA", 1, 30.0),
        _bar("io:NVDA", 2, 90.0),   # 1:3 reverse split -> raw 3x
        _bar("io:NVDA", 3, 90.0),
        _bar("io:NVDA", 4, 30.0),   # 3:1 forward split -> raw 1/3
        _bar("io:NVDA", 5, 30.0),
    ]
    ev_rev = CorporateActionEvent(
        ticker="io:NVDA",
        action_type="REVERSE_SPLIT",
        ratio_num=Decimal("1"),
        ratio_den=Decimal("3"),
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
    )
    ev_fwd = CorporateActionEvent(
        ticker="io:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("3"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 4 * DAY_MS,
    )
    res = adjust_hip3_series_causal(bars, [ev_rev, ev_fwd])
    assert res.bars[2].adj_return == 0.0
    assert res.bars[2].adj_close == Decimal("30")
    assert res.bars[4].adj_return == 0.0
    assert res.bars[4].adj_close == Decimal("30")
    assert res.final_adj_factor == Decimal("1")
    assert res.bars[4].adj_factor_num == Decimal("1")
    assert res.bars[4].adj_factor_den == Decimal("1")


def test_dividend_exceeding_price_fails_closed_halt() -> None:
    b0 = _bar("xyz:GOLD", 0, 50.0)
    b1 = _bar("xyz:GOLD", 1, 10.0)
    ev = CorporateActionEvent(
        ticker="xyz:GOLD",
        action_type="SPECIAL_DIVIDEND",
        dividend_usd=Decimal("55.00"),  # Exceeds $50 cum close!
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 1 * DAY_MS,
    )
    dec = evaluate_hip3_corporate_action_guard("xyz:GOLD", b1, b0, [ev], b1.effective_arrival_ts_ms)
    assert dec.status == "CORP_ACTION_HALT"
    assert dec.opening_allowed is False
    assert dec.reduction_allowed is True
    assert dec.weight_cap == 0.0
    assert "INVALID_DIVIDEND_EXCEEDS_PRICE" in dec.reason_codes


# ---------------------------------------------------------------------------
# 4. Symbol Migration, Contract Redenomination, Delisting & Trading Halt
# ---------------------------------------------------------------------------


def test_symbol_migration_redenomination_delisting_and_halt_fail_closed() -> None:
    # A. SYMBOL_MIGRATION (xyz:MSTR -> xyz:STRAT)
    bars_mstr = [_bar("xyz:MSTR", i, 300.0) for i in range(6)]
    ev_mig = CorporateActionEvent(
        ticker="xyz:MSTR",
        action_type="SYMBOL_MIGRATION",
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 4 * DAY_MS,
        new_ticker="xyz:STRAT",
    )
    res_mstr = adjust_hip3_series_causal(bars_mstr, [ev_mig])
    assert res_mstr.bars[1].status == "OK"
    assert res_mstr.bars[2].status == "CORP_ACTION_BLACKOUT"  # Day 3 close enters 24h pre-blackout
    assert res_mstr.bars[4].status == "CORP_ACTION_HALT"
    assert res_mstr.bars[4].migrated_to_ticker == "xyz:STRAT"
    assert res_mstr.bars[4].opening_allowed is False
    assert res_mstr.bars[4].reduction_allowed is True
    assert res_mstr.bars[4].weight_cap == 0.0
    assert res_mstr.bars[5].status == "CORP_ACTION_HALT"

    # Destination ticker enters blackout around migration cutover
    bars_dest = [_bar("xyz:STRAT", i, 300.0) for i in range(6)]
    res_dest = adjust_hip3_series_causal(bars_dest, [ev_mig])
    assert res_dest.bars[4].status == "CORP_ACTION_BLACKOUT"
    assert res_dest.bars[4].opening_allowed is False
    assert res_dest.bars[4].reduction_allowed is True
    assert "INCOMING_SYMBOL_MIGRATION_BLACKOUT" in res_dest.bars[4].reason_codes

    # B. CONTRACT_REDENOMINATION (kPEPE 1000x scaling: 1 new = 1000 old -> raw price 1000x)
    bars_kpepe = [_bar("xyz:KPEPE", 0, 0.01), _bar("xyz:KPEPE", 1, 0.01), _bar("xyz:KPEPE", 2, 10.0)]
    ev_redenom = CorporateActionEvent(
        ticker="xyz:kPEPE",
        action_type="CONTRACT_REDENOMINATION",
        ratio_num=Decimal("1"),
        ratio_den=Decimal("1000"),
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
    )
    res_kpepe = adjust_hip3_series_causal(bars_kpepe, [ev_redenom])
    assert res_kpepe.bars[2].adj_factor == Decimal("0.001")
    assert res_kpepe.bars[2].adj_return == 0.0
    assert res_kpepe.bars[2].status == "CORP_ACTION_HALT"
    assert res_kpepe.bars[2].opening_allowed is False
    assert res_kpepe.bars[2].reduction_allowed is True
    assert "CONTRACT_REDENOMINATION_HALT" in res_kpepe.bars[2].reason_codes

    # C. DELISTING halts on announcement & effective date
    bars_oil = [_bar("para:OIL", i, 75.0) for i in range(5)]
    ev_delist = CorporateActionEvent(
        ticker="para:OIL",
        action_type="DELISTING",
        announced_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 4 * DAY_MS,
    )
    res_oil = adjust_hip3_series_causal(bars_oil, [ev_delist])
    assert res_oil.bars[0].status == "OK"  # Before announcement
    assert res_oil.bars[1].status == "CORP_ACTION_HALT"  # Bar 1 arrival is Day 2 + 500ms >= announce
    assert res_oil.bars[4].status == "CORP_ACTION_HALT"
    assert res_oil.bars[4].reduction_allowed is True

    # D. Bar-level trading halt triggers CORP_ACTION_HALT
    b_halt = _bar("xyz:SPX", 1, 5800.0, trading_halted=True)
    dec_halt = evaluate_hip3_corporate_action_guard(
        "xyz:SPX", b_halt, _bar("xyz:SPX", 0, 5800.0), [], b_halt.effective_arrival_ts_ms
    )
    assert dec_halt.status == "CORP_ACTION_HALT"
    assert dec_halt.opening_allowed is False
    assert dec_halt.reduction_allowed is True
    assert "TRADING_HALT" in dec_halt.reason_codes


def test_cross_dex_prefix_isolation_and_duplicate_or_conflicting_events() -> None:
    # Event on io:NVDA must NOT affect xyz:NVDA
    bars_xyz = [_bar("xyz:NVDA", 0, 1200.0), _bar("xyz:NVDA", 1, 1205.0)]
    ev_io = CorporateActionEvent(
        ticker="io:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("10"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 1 * DAY_MS,
    )
    res_iso = adjust_hip3_series_causal(bars_xyz, [ev_io])
    assert res_iso.final_adj_factor == Decimal("1")
    assert res_iso.bars[1].status == "OK"

    # Exact duplicate event in feed is deduplicated (factor stays 10, NOT 100!)
    ev_dup = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("10"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 1 * DAY_MS,
    )
    bars_split = [_bar("xyz:NVDA", 0, 1200.0), _bar("xyz:NVDA", 1, 120.0)]
    res_dup = adjust_hip3_series_causal(bars_split, [ev_dup, ev_dup])
    assert res_dup.final_adj_factor == Decimal("10")
    assert res_dup.bars[1].adj_return == 0.0

    # Conflicting events at same (action_type, effective_ts_ms) fail closed -> CORP_ACTION_HALT
    ev_conflict = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("5"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 1 * DAY_MS,
    )
    res_conf = adjust_hip3_series_causal(bars_split, [ev_dup, ev_conflict])
    assert res_conf.bars[1].status == "CORP_ACTION_HALT"
    assert res_conf.bars[1].opening_allowed is False
    assert res_conf.bars[1].reduction_allowed is True
    assert "CONFLICTING_CORPORATE_ACTION_EVENTS" in res_conf.bars[1].reason_codes


# ---------------------------------------------------------------------------
# 5. Unannounced 4:1 Reverse-Split -> UNEXPLAINED_JUMP_HALT + Benchmark Confirmation
# ---------------------------------------------------------------------------


def test_unannounced_4_for_1_reverse_split_triggers_unexplained_jump_halt() -> None:
    # Unannounced 1:4 reverse split: raw price jumps 4x ($25 -> $100, +300%), flat sector/BTC
    bars = [
        _bar("xyz:TSLA", 0, 25.0, sector_return=0.004, btc_return=0.005),
        _bar("xyz:TSLA", 1, 25.0, sector_return=0.002, btc_return=-0.003),
        _bar("xyz:TSLA", 2, 100.0, sector_return=0.003, btc_return=0.008),  # +300% jump!
        _bar("xyz:TSLA", 3, 98.0, sector_return=-0.002, btc_return=0.001),  # Sticky halt protects trailing windows!
    ]
    res = adjust_hip3_series_causal(bars, [])

    assert res.bars[1].status == "OK"
    assert res.bars[2].status == "UNEXPLAINED_JUMP_HALT"
    assert res.bars[2].unexplained_jump_detected is True
    assert res.bars[2].opening_allowed is False
    assert res.bars[2].reduction_allowed is True
    assert res.bars[2].weight_cap == 0.0
    assert "UNEXPLAINED_JUMP_NO_MATCHING_ACTION_OR_BENCHMARK" in res.bars[2].reason_codes

    # Sticky latch holds halt on subsequent bars so trailing breakout signals cannot fire
    assert res.bars[3].status == "UNEXPLAINED_JUMP_HALT"
    assert res.bars[3].opening_allowed is False
    assert res.bars[3].reduction_allowed is True
    assert "STICKY_UNEXPLAINED_JUMP_HALT" in res.bars[3].reason_codes

    # Unexplained -40% broken-oracle crash with no benchmark also triggers UNEXPLAINED_JUMP_HALT
    b_pre = _bar("xyz:OIL", 0, 100.0, sector_return=None, btc_return=None)
    b_crash = _bar("xyz:OIL", 1, 60.0, sector_return=None, btc_return=None)
    dec_crash = evaluate_hip3_corporate_action_guard(
        "xyz:OIL", b_crash, b_pre, [], b_crash.effective_arrival_ts_ms
    )
    assert dec_crash.status == "UNEXPLAINED_JUMP_HALT"
    assert dec_crash.opening_allowed is False
    assert dec_crash.reduction_allowed is True

    # Genuine macro/crypto crash confirmed by same-sign BTC/sector move does NOT false-halt
    b_macro = _bar("xyz:COIN", 1, 62.0, sector_return=-0.05, btc_return=-0.22)  # -38% with -22% BTC
    dec_macro = evaluate_hip3_corporate_action_guard(
        "xyz:COIN", b_macro, _bar("xyz:COIN", 0, 100.0), [], b_macro.effective_arrival_ts_ms
    )
    assert dec_macro.status == "OK"
    assert dec_macro.unexplained_jump_detected is False
    assert "BENCHMARK_EXPLAINED_EXTREME_MOVE" in dec_macro.reason_codes

    # Opposite-sign benchmark move NEVER excuses an unexplained jump
    b_opp = _bar("xyz:COIN", 1, 140.0, sector_return=-0.25, btc_return=-0.25)
    dec_opp = evaluate_hip3_corporate_action_guard(
        "xyz:COIN", b_opp, _bar("xyz:COIN", 0, 100.0), [], b_opp.effective_arrival_ts_ms
    )
    assert dec_opp.status == "UNEXPLAINED_JUMP_HALT"


# ---------------------------------------------------------------------------
# 6. Bit-for-Bit Lookahead Shuffling Proof (prefix_sha256 Invariance)
# ---------------------------------------------------------------------------


def test_lookahead_shuffling_proof_bit_for_bit_prefix_sha256_invariance() -> None:
    scenarios = build_canonical_hip3_benchmark_scenarios()
    nvda = scenarios["nvda_10_for_1_split"]

    # Proof A: cutoff BEFORE announcement (Day 3 < Day 5 announcement)
    # Adding, mutating, or deleting the future 10:1 split leaves prefix [0..3] bit-for-bit identical!
    proof_pre_announce = run_lookahead_shuffling_proof(
        nvda["bars"], nvda["events"], cutoff_idx=3, seed=101
    )
    assert proof_pre_announce["passed"] is True
    assert proof_pre_announce["mismatches"] == 0
    assert proof_pre_announce["prefix_sha256"] == proof_pre_announce["mutated_prefix_sha256"]
    assert len(proof_pre_announce["prefix_sha256"]) == 64
    assert proof_pre_announce["null_control_passed"] is True

    # Explicit test: completely removing the future split (announced on Day 5) vs keeping it
    # must produce BIT-FOR-BIT identical prefix [0..3]
    res_with_future = adjust_hip3_series_causal(nvda["bars"], nvda["events"])
    res_without_future = adjust_hip3_series_causal(nvda["bars"], [])
    assert res_with_future.prefix_hash(3) == res_without_future.prefix_hash(3)

    # Proof B: cutoff AFTER announcement (Day 5) and BEFORE effective date (Day 15)
    proof_mid = run_lookahead_shuffling_proof(
        nvda["bars"], nvda["events"], cutoff_idx=12, seed=202
    )
    assert proof_mid["passed"] is True
    assert proof_mid["mismatches"] == 0
    assert proof_mid["prefix_sha256"] == proof_mid["mutated_prefix_sha256"]

    # Proof C: decision_ts_ms outer cutoff excludes unarrived future bars and future announcements
    cut_ts = nvda["bars"][12].effective_arrival_ts_ms
    res_truncated_input = adjust_hip3_series_causal(
        nvda["bars"][:13], nvda["events"], decision_ts_ms=cut_ts
    )
    res_full_with_cutoff = adjust_hip3_series_causal(
        nvda["bars"], nvda["events"], decision_ts_ms=cut_ts
    )
    assert res_full_with_cutoff.dropped_future_bars == len(nvda["bars"]) - 13
    assert res_truncated_input.prefix_sha256 == res_full_with_cutoff.prefix_sha256


# ---------------------------------------------------------------------------
# 7. NaN / Inf / Negative Ratio / Zero Denominator / Clock Inversion Fail-Closed Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"ratio_num": Decimal("NaN"), "ratio_den": Decimal("1")},
        {"ratio_num": Decimal("Infinity"), "ratio_den": Decimal("1")},
        {"ratio_num": float("nan"), "ratio_den": 1},
        {"ratio_num": float("inf"), "ratio_den": 1},
        {"ratio_num": Decimal("-10"), "ratio_den": Decimal("1")},
        {"ratio_num": Decimal("10"), "ratio_den": Decimal("0")},
        {"ratio_num": Decimal("10"), "ratio_den": Decimal("-1")},
        {"ratio_num": True, "ratio_den": Decimal("1")},
        {"ratio_num": Decimal("1"), "ratio_den": Decimal("10")},  # Invalid for forward SPLIT
    ],
)
def test_corporate_action_event_rejects_bad_ratios(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        CorporateActionEvent(
            ticker="xyz:NVDA",
            action_type="SPLIT",
            announced_ts_ms=BASE_TS_MS,
            effective_ts_ms=BASE_TS_MS + DAY_MS,
            **kwargs,
        )


def test_corporate_action_event_rejects_clock_inversion_and_invalid_fields() -> None:
    # Clock inversion: effective_ts_ms < announced_ts_ms
    with pytest.raises(ValueError, match="clock inversion"):
        CorporateActionEvent(
            ticker="xyz:NVDA",
            action_type="SPLIT",
            ratio_num=Decimal("10"),
            ratio_den=Decimal("1"),
            announced_ts_ms=BASE_TS_MS + 5 * DAY_MS,
            effective_ts_ms=BASE_TS_MS + 4 * DAY_MS,
        )

    # Reverse split rejects ratio_num >= ratio_den
    with pytest.raises(ValueError):
        CorporateActionEvent(
            ticker="xyz:TSLA",
            action_type="REVERSE_SPLIT",
            ratio_num=Decimal("4"),
            ratio_den=Decimal("1"),
            announced_ts_ms=BASE_TS_MS,
            effective_ts_ms=BASE_TS_MS + DAY_MS,
        )

    # Dividend rejects NaN, Inf, zero, negative
    for bad_div in (Decimal("0"), Decimal("-5"), Decimal("NaN"), Decimal("Infinity"), True):
        with pytest.raises(ValueError):
            CorporateActionEvent(
                ticker="xyz:COIN",
                action_type="CASH_DIVIDEND",
                dividend_usd=bad_div,
                announced_ts_ms=BASE_TS_MS,
                effective_ts_ms=BASE_TS_MS + DAY_MS,
            )

    # Symbol migration requires distinct new_ticker
    with pytest.raises(ValueError):
        CorporateActionEvent(
            ticker="xyz:MSTR",
            action_type="SYMBOL_MIGRATION",
            announced_ts_ms=BASE_TS_MS,
            effective_ts_ms=BASE_TS_MS + DAY_MS,
            new_ticker=None,
        )
    with pytest.raises(ValueError):
        CorporateActionEvent(
            ticker="xyz:MSTR",
            action_type="SYMBOL_MIGRATION",
            announced_ts_ms=BASE_TS_MS,
            effective_ts_ms=BASE_TS_MS + DAY_MS,
            new_ticker="xyz:MSTR",
        )

    # Invalid action type & boolean timestamps
    with pytest.raises(ValueError):
        CorporateActionEvent(
            ticker="xyz:NVDA",
            action_type="UNKNOWN_ACTION",
            announced_ts_ms=BASE_TS_MS,
            effective_ts_ms=BASE_TS_MS + DAY_MS,
        )
    with pytest.raises(ValueError):
        CorporateActionEvent(
            ticker="xyz:NVDA",
            action_type="DELISTING",
            announced_ts_ms=True,  # type: ignore[arg-type]
            effective_ts_ms=BASE_TS_MS + DAY_MS,
        )


def test_guard_fail_closed_on_nan_inf_clock_inversion_stale_and_arrival_latency() -> None:
    b0 = _bar("xyz:NVDA", 0, 100.0)

    # 1. NaN close -> FAIL_CLOSED_DATA_ERROR
    b_nan = _bar("xyz:NVDA", 1, float("nan"), open_px=100.0, high=101.0, low=99.0)
    dec_nan = evaluate_hip3_corporate_action_guard("xyz:NVDA", b_nan, b0, [], b_nan.effective_arrival_ts_ms)
    assert dec_nan.status == "FAIL_CLOSED_DATA_ERROR"
    assert dec_nan.opening_allowed is False
    assert dec_nan.reduction_allowed is True
    assert dec_nan.weight_cap == 0.0

    # 2. Inf close -> FAIL_CLOSED_DATA_ERROR
    b_inf = _bar("xyz:NVDA", 1, float("inf"), open_px=100.0, high=101.0, low=99.0)
    dec_inf = evaluate_hip3_corporate_action_guard("xyz:NVDA", b_inf, b0, [], b_inf.effective_arrival_ts_ms)
    assert dec_inf.status == "FAIL_CLOSED_DATA_ERROR"
    assert dec_inf.opening_allowed is False
    assert dec_inf.reduction_allowed is True

    # 3. Arrival timestamp BEFORE bar close -> FAIL_CLOSED_CLOCK_INVERSION
    b_arr_inv = _bar("xyz:NVDA", 1, 101.0, arrival_ts_ms=BASE_TS_MS + 1 * DAY_MS + 1000)  # < close (Day 2)
    dec_arr_inv = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b_arr_inv, b0, [], BASE_TS_MS + 2 * DAY_MS + 1000
    )
    assert dec_arr_inv.status == "FAIL_CLOSED_CLOCK_INVERSION"
    assert "ARRIVAL_BEFORE_BAR_CLOSE" in dec_arr_inv.reason_codes
    assert dec_arr_inv.opening_allowed is False
    assert dec_arr_inv.reduction_allowed is True

    # 4. Non-monotonic bars (bar.open_ts_ms <= prev_bar.open_ts_ms) -> FAIL_CLOSED_CLOCK_INVERSION
    b_backwards = _bar("xyz:NVDA", 0, 101.0)
    dec_mono = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b_backwards, b0, [], b_backwards.effective_arrival_ts_ms
    )
    assert dec_mono.status == "FAIL_CLOSED_CLOCK_INVERSION"
    assert "NON_MONOTONIC_BAR_TIMESTAMPS" in dec_mono.reason_codes
    assert dec_mono.opening_allowed is False
    assert dec_mono.reduction_allowed is True

    # 5. Arrival latency violation (decision_ts_ms < arrival_ts_ms) -> FAIL_CLOSED_ARRIVAL_LATENCY
    b1 = _bar("xyz:NVDA", 1, 101.0, arrival_lag_ms=10_000)
    dec_late = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b1, b0, [], b1.close_ts_ms + 1_000
    )
    assert dec_late.status == "FAIL_CLOSED_ARRIVAL_LATENCY"
    assert "BAR_NOT_YET_ARRIVED" in dec_late.reason_codes
    assert dec_late.opening_allowed is False
    assert dec_late.reduction_allowed is True

    # 6. Stale bar (> 48h per GROUND_TRUTH.md §2) -> FAIL_CLOSED_STALE_DATA
    dec_stale = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b1, b0, [], b1.close_ts_ms + 49 * HOUR_MS
    )
    assert dec_stale.status == "FAIL_CLOSED_STALE_DATA"
    assert "BAR_STALE_EXCEEDS_MAX_AGE" in dec_stale.reason_codes
    assert dec_stale.opening_allowed is False
    assert dec_stale.reduction_allowed is True

    # 7. Clock skew > 5s -> FAIL_CLOSED_CLOCK_SKEW
    dec_skew = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b1, b0, [], b1.effective_arrival_ts_ms, clock_skew_ms=6_000
    )
    assert dec_skew.status == "FAIL_CLOSED_CLOCK_SKEW"
    assert dec_skew.opening_allowed is False
    assert dec_skew.reduction_allowed is True

    # 8. Ticker mismatch -> FAIL_CLOSED_DATA_ERROR
    dec_tm = evaluate_hip3_corporate_action_guard(
        "xyz:TSLA", b1, b0, [], b1.effective_arrival_ts_ms
    )
    assert dec_tm.status == "FAIL_CLOSED_DATA_ERROR"
    assert "TICKER_MISMATCH" in dec_tm.reason_codes

    # 9. Non-finite weight in apply_guard_to_target_weight fails closed to flat
    ok_dec = evaluate_hip3_corporate_action_guard("xyz:NVDA", b1, b0, [], b1.effective_arrival_ts_ms)
    w_bad, r_bad = apply_guard_to_target_weight(0.02, float("nan"), ok_dec)
    assert w_bad == 0.0
    assert r_bad == "FAIL_CLOSED_NON_FINITE_WEIGHT_FLATTEN"


# ---------------------------------------------------------------------------
# 8. Deterministic Benchmark Summary & Strict RFC-8259 JSON Validation
# ---------------------------------------------------------------------------


def test_benchmark_summary_zero_false_trades_vs_catastrophic_blowup_and_strict_json() -> None:
    summary_a = build_corporate_action_guard_summary()
    summary_b = build_corporate_action_guard_summary()

    # Deterministic bit-for-bit replay
    assert summary_a["summary_sha256"] == summary_b["summary_sha256"]
    assert len(summary_a["summary_sha256"]) == 64
    assert summary_a["schema_version"] == SCHEMA_VERSION
    assert summary_a["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary_a["live_order_capable"] is False
    assert summary_a["is_live_data"] is False
    assert summary_a["cost_model"]["no_mid_fills"] is True
    assert summary_a["cost_model"]["fee_schedule_verified"] is False

    agg = summary_a["aggregate"]
    assert agg["scenarios_tested"] == 4
    assert agg["guarded_false_trades"] == 0
    assert agg["unguarded_false_trades"] >= 4
    assert agg["guarded_compounded_return"] == 0.0
    assert agg["unguarded_compounded_return"] <= -0.42  # Catastrophic unguarded blowup!
    assert agg["all_lookahead_proofs_passed"] is True
    assert agg["reduction_always_allowed"] is True

    # Verify each individual hazard scenario outcome
    sc = summary_a["scenarios"]
    assert sc["nvda_10_for_1_split"]["event_bar_raw_return"] == pytest.approx(-0.90, abs=1e-9)
    assert sc["nvda_10_for_1_split"]["event_bar_adj_return"] == 0.0
    assert sc["nvda_10_for_1_split"]["event_bar_adj_factor"] == "10"
    assert sc["nvda_10_for_1_split"]["guarded"]["trades"] == 0
    assert sc["nvda_10_for_1_split"]["unguarded"]["trades"] >= 1
    assert sc["nvda_10_for_1_split"]["reduction_check"]["reason"] == "REDUCTION_ALLOWED"
    assert sc["nvda_10_for_1_split"]["opening_check"]["reason"] == "OPENING_BLOCKED"

    assert sc["coin_5usd_special_dividend"]["event_bar_adj_return"] == 0.0
    assert sc["coin_5usd_special_dividend"]["guarded"]["trades"] == 0
    assert sc["coin_5usd_special_dividend"]["unguarded"]["trades"] >= 1

    assert sc["mstr_symbol_migration"]["event_bar_status"] == "CORP_ACTION_HALT"
    assert sc["mstr_symbol_migration"]["guarded"]["trades"] == 0
    assert sc["mstr_symbol_migration"]["unguarded"]["trades"] >= 1

    assert sc["tsla_unannounced_4_for_1_reverse_split"]["event_bar_status"] == "UNEXPLAINED_JUMP_HALT"
    assert sc["tsla_unannounced_4_for_1_reverse_split"]["guarded"]["trades"] == 0
    assert sc["tsla_unannounced_4_for_1_reverse_split"]["unguarded"]["trades"] >= 1

    # Strict RFC-8259 JSON serialization check (`allow_nan=False`, zero NaN/Inf/-0.0)
    raw_json = dumps_strict_json(summary_a)
    assert "NaN" not in raw_json
    assert "Infinity" not in raw_json
    assert re.search(r"-0\.0(?![0-9])", raw_json) is None
    assert dumps_strict_json({"z": -0.0, "d": Decimal("-0.0")}) == '{"d":"0","z":0.0}'
    parsed = json.loads(raw_json)
    assert parsed["summary_sha256"] == summary_a["summary_sha256"]

    # Confirm dumps_strict_json rejects NaN and Inf
    with pytest.raises(ValueError):
        dumps_strict_json({"bad": float("nan")})
    with pytest.raises(ValueError):
        dumps_strict_json({"bad": float("inf")})
    assert canonicalize_hip3_ticker("XYZ:nvda") == "xyz:NVDA"


# ---------------------------------------------------------------------------
# 9. Additional Institutional Edge Cases (Straddle Bar, Simultaneous Split+Div, Mid-Series NaN)
# ---------------------------------------------------------------------------


def test_straddle_bar_intraday_effective_time_adjusts_ohlc_cleanly() -> None:
    # Daily bar [Day 1 00:00, Day 2 00:00] straddles a 10:1 NVDA split effective at Day 1 13:30 UTC
    b0 = _bar("xyz:NVDA", 0, 1200.0)
    b1_straddle = _bar(
        "xyz:NVDA",
        1,
        120.0,
        open_px=1200.0,
        high=1205.0,  # pre-split intraday high
        low=119.0,    # post-split intraday low
    )
    ev = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("10"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 1 * DAY_MS + 13 * HOUR_MS + 1_800_000,  # Day 1 13:30 UTC
    )
    dec = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b1_straddle, b0, [ev], b1_straddle.effective_arrival_ts_ms
    )
    assert dec.straddle_bar is True
    assert dec.adj_open == Decimal("1200")
    assert dec.adj_high == Decimal("1205")
    assert dec.adj_low == Decimal("1190")
    assert dec.adj_close == Decimal("1200")
    assert dec.adj_return == 0.0
    assert dec.status == "CORP_ACTION_BLACKOUT"
    assert dec.opening_allowed is False
    assert dec.reduction_allowed is True


def test_simultaneous_split_and_dividend_same_effective_ts_exact_zero_return() -> None:
    # $100 pre-split stock undergoes 2:1 split AND $1.00 post-split cash dividend at exact same effective_ts:
    # post-split ex-div fair value = ($100 / 2) - $1 = $49.00 -> adjusted return == 0.0%
    b0 = _bar("xyz:NVDA", 0, 100.0)
    b1 = _bar("xyz:NVDA", 1, 49.0)
    ev_split = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("2"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 1 * DAY_MS,
    )
    ev_div = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="CASH_DIVIDEND",
        dividend_usd=Decimal("1.00"),
        announced_ts_ms=BASE_TS_MS,
        effective_ts_ms=BASE_TS_MS + 1 * DAY_MS,
    )
    dec = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b1, b0, [ev_div, ev_split], b1.effective_arrival_ts_ms
    )
    assert dec.ex_div_fair_value == Decimal("49")
    assert dec.adj_close == Decimal("100")
    assert dec.adj_return == 0.0
    assert dec.adj_factor_num == Decimal("100")
    assert dec.adj_factor_den == Decimal("49")
    assert dec.status == "CORP_ACTION_BLACKOUT"


def test_mid_series_corrupt_nan_bar_fails_closed_without_poisoning_subsequent_bars() -> None:
    bars = [
        _bar("xyz:GOLD", 0, 2600.0),
        _bar("xyz:GOLD", 1, float("nan"), open_px=2600.0, high=2610.0, low=2590.0),
        _bar("xyz:GOLD", 2, 2626.0),  # +1.0% vs bar 0
    ]
    res = adjust_hip3_series_causal(bars, [])
    assert res.fail_closed_bars == 1
    assert res.bars[1].status == "FAIL_CLOSED_DATA_ERROR"
    assert res.bars[1].opening_allowed is False
    assert res.bars[1].reduction_allowed is True
    assert res.bars[2].status == "OK"
    assert res.bars[2].adj_return == pytest.approx(0.01, abs=1e-10)
    # Serializes strictly with zero NaN leakage
    raw = dumps_strict_json(res.to_dict())
    assert "NaN" not in raw


# ---------------------------------------------------------------------------
# 10. Wave 16 Adversarial Audit Regression Probes (Findings #3 & #4)
# ---------------------------------------------------------------------------


def test_regression_finding3_future_revision_vendor_id_prefix_invariance_and_dual_vendor_dedup() -> None:
    """Finding #3 (HIGH):
      1. Prepending a future, unannounced revision with the SAME vendor event_id MUST NOT
         alter any earlier prefix (remains 2x / 0.0%, bit-for-bit identical prefix_sha256).
      2. Providing the same known 2-for-1 split under TWO different vendor IDs (and even
         equivalent 4:2 ratio or a late-arriving second vendor feed) MUST collapse to 2x / 0.0%,
         NEVER double-adjusting to 4x / +100%.
      3. Conflicting visible revisions (same vendor ID OR different vendor IDs) MUST fail closed
         with CORP_ACTION_HALT and CONFLICTING_CORPORATE_ACTION_HALT without multiplying ambiguous ratios.
    """
    bars = [
        _bar("xyz:NVDA", 0, 200.0),
        _bar("xyz:NVDA", 1, 200.0),
        _bar("xyz:NVDA", 2, 100.0),  # 2:1 split effective Day 2 00:00 -> raw -50%, adj 0.0%
        _bar("xyz:NVDA", 3, 100.0),
        _bar("xyz:NVDA", 4, 100.0),
        _bar("xyz:NVDA", 5, 100.0),
    ]
    known_split = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("2"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        event_id="vendor_split_shared_id",
    )
    future_revision_same_id = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("3"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 5 * DAY_MS,  # Unannounced during bars 0..3!
        effective_ts_ms=BASE_TS_MS + 6 * DAY_MS,
        event_id="vendor_split_shared_id",
    )
    # Also test arrival_ts_ms visibility: backdated announced_ts_ms but unarrived until Day 5
    future_unarrived_same_id = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("4"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        arrival_ts_ms=BASE_TS_MS + 5 * DAY_MS,  # Not arrived until Day 5!
        effective_ts_ms=BASE_TS_MS + 6 * DAY_MS,
        event_id="vendor_split_shared_id",
    )

    # Probe A: Prepending future unannounced/unarrived revision with same vendor ID leaves prefix [0..3] identical!
    res_base = adjust_hip3_series_causal(bars, [known_split])
    res_prepended = adjust_hip3_series_causal(bars, [future_revision_same_id, known_split])
    res_unarrived = adjust_hip3_series_causal(bars, [future_unarrived_same_id, known_split])

    assert res_base.bars[2].adj_factor == Decimal("2")
    assert res_base.bars[2].adj_return == 0.0
    assert res_prepended.bars[2].adj_factor == Decimal("2")
    assert res_prepended.bars[2].adj_return == 0.0
    assert res_prepended.prefix_hash(3) == res_base.prefix_hash(3)
    assert res_unarrived.prefix_hash(3) == res_base.prefix_hash(3)

    # Once the conflicting revision becomes visible on Day 5 (bar 4 closes Day 5 + 500ms >= Day 5),
    # guard MUST fail closed with CONFLICTING_CORPORATE_ACTION_HALT!
    assert res_prepended.bars[4].status == "CORP_ACTION_HALT"
    assert res_prepended.bars[4].opening_allowed is False
    assert res_prepended.bars[4].reduction_allowed is True
    assert "CONFLICTING_CORPORATE_ACTION_HALT" in res_prepended.bars[4].reason_codes
    assert res_unarrived.bars[4].status == "CORP_ACTION_HALT"
    assert "CONFLICTING_CORPORATE_ACTION_HALT" in res_unarrived.bars[4].reason_codes

    # Probe B: Same known 2:1 split reported under two different vendor IDs (and equivalent 4:2 ratio)
    # MUST collapse to 2x / 0.0% (NEVER 4x / +100%!) regardless of input order or late arrival.
    ev_vendor_a = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("2"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        event_id="bloomberg_ca_001",
    )
    ev_vendor_b = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("2"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        event_id="reuters_ca_999",
    )
    ev_vendor_c_equiv = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("4"),
        ratio_den=Decimal("2"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        arrival_ts_ms=BASE_TS_MS + 3 * DAY_MS,  # Arrives a day later from a 3rd vendor
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        event_id="aaa_late_vendor_c",
    )

    res_dual_1 = adjust_hip3_series_causal(bars, [ev_vendor_a, ev_vendor_b, ev_vendor_c_equiv])
    res_dual_2 = adjust_hip3_series_causal(bars, [ev_vendor_c_equiv, ev_vendor_b, ev_vendor_a])
    assert res_dual_1.bars[2].adj_factor == Decimal("2")
    assert res_dual_1.bars[2].adj_return == 0.0
    assert res_dual_1.final_adj_factor == Decimal("2")
    assert res_dual_1.bars[3].adj_factor == Decimal("2")
    assert res_dual_1.bars[3].adj_return == 0.0
    assert res_dual_1.prefix_sha256 == res_dual_2.prefix_sha256

    # Single-bar stateless evaluation with dual vendor IDs also collapses to 2x / 0.0%
    dec_single = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", bars[2], bars[1], [ev_vendor_a, ev_vendor_b], bars[2].effective_arrival_ts_ms
    )
    assert dec_single.adj_factor == Decimal("2")
    assert dec_single.adj_return == 0.0

    # Probe C: Conflicting visible revisions (same vendor ID OR distinct vendor IDs) halt fail-closed
    # without multiplying conflicting ratios into adj_factor.
    ev_conflict_same_id_1 = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("2"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        event_id="vendor_same",
    )
    ev_conflict_same_id_2 = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("3"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        event_id="vendor_same",
    )
    dec_conf_same = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA",
        bars[2],
        bars[1],
        [ev_conflict_same_id_1, ev_conflict_same_id_2],
        bars[2].effective_arrival_ts_ms,
    )
    assert dec_conf_same.status == "CORP_ACTION_HALT"
    assert dec_conf_same.opening_allowed is False
    assert dec_conf_same.reduction_allowed is True
    assert dec_conf_same.adj_factor == Decimal("1")
    assert "CONFLICTING_CORPORATE_ACTION_HALT" in dec_conf_same.reason_codes


def test_regression_finding4_unarrived_prev_bar_causality_and_monotonic_availability_clock() -> None:
    """Finding #4 (HIGH):
      1. Single-bar guard MUST reject an unarrived prev_bar (`prev_bar.arrival_ts_ms > decision_ts_ms`)
         BEFORE reading its OHLC prices — mutating an unarrived prev_bar's close from 100 to 50 (or NaN)
         MUST produce bit-for-bit identical fail-closed decisions (NEVER peeking or emitting +100% jump).
      2. Series replay MUST process bars strictly on a monotonic availability clock (`decision_ts_ms` and
         `arrival_ts_ms` non-decreasing), NEVER reading an earlier bar whose arrival is still in the future,
         and failing closed deterministically when a late out-of-order bar subsequently arrives.
    """
    # Part 1: Single-bar unarrived prev_bar causality probe
    b_prev_unarrived_100 = _bar("xyz:NVDA", 0, 100.0, arrival_ts_ms=BASE_TS_MS + 5 * DAY_MS)
    b_prev_unarrived_50 = _bar("xyz:NVDA", 0, 50.0, arrival_ts_ms=BASE_TS_MS + 5 * DAY_MS)
    b_prev_unarrived_nan = _bar(
        "xyz:NVDA", 0, float("nan"), open_px=50.0, high=51.0, low=49.0, arrival_ts_ms=BASE_TS_MS + 5 * DAY_MS
    )
    b_curr = _bar("xyz:NVDA", 1, 100.0, arrival_lag_ms=500)  # Arrives at Day 2 + 500ms (< Day 5!)

    d_100 = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b_curr, b_prev_unarrived_100, [], b_curr.effective_arrival_ts_ms
    )
    d_50 = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b_curr, b_prev_unarrived_50, [], b_curr.effective_arrival_ts_ms
    )
    d_nan = evaluate_hip3_corporate_action_guard(
        "xyz:NVDA", b_curr, b_prev_unarrived_nan, [], b_curr.effective_arrival_ts_ms
    )
    assert d_100.status == "FAIL_CLOSED_ARRIVAL_LATENCY"
    assert "PREV_BAR_NOT_YET_ARRIVED" in d_100.reason_codes
    assert d_100.opening_allowed is False
    assert d_100.reduction_allowed is True
    assert d_100.weight_cap == 0.0
    assert d_100.to_dict() == d_50.to_dict() == d_nan.to_dict()

    # Part 2: Series replay causality & monotonic availability-clock ordering probe
    # Bar 0 arrives Day 1 + 500ms (close=100)
    # Bar 1 is DELAYED: arrives Day 3 + 10h (AFTER Bar 2 arrives at Day 3 + 500ms!)
    # Bar 2 arrives Day 3 + 500ms (close=100)
    b0 = _bar("xyz:NVDA", 0, 100.0, arrival_lag_ms=500)
    b1_late_100 = _bar("xyz:NVDA", 1, 100.0, arrival_ts_ms=BASE_TS_MS + 3 * DAY_MS + 10 * HOUR_MS)
    b1_late_50 = _bar("xyz:NVDA", 1, 50.0, arrival_ts_ms=BASE_TS_MS + 3 * DAY_MS + 10 * HOUR_MS)
    b2 = _bar("xyz:NVDA", 2, 100.0, arrival_lag_ms=500)

    res_100 = adjust_hip3_series_causal([b0, b1_late_100, b2], [])
    res_50 = adjust_hip3_series_causal([b0, b1_late_50, b2], [])

    # Output decisions MUST be strictly non-decreasing in availability time (decision_ts_ms & arrival_ts_ms)
    for res in (res_100, res_50):
        dec_ts = [d.decision_ts_ms for d in res.bars]
        arr_ts = [d.arrival_ts_ms for d in res.bars]
        assert dec_ts == sorted(dec_ts)
        assert arr_ts == sorted(arr_ts)

    # At Day 3 + 500ms (index 1 = b2), b1_late has NOT arrived yet:
    # b2 MUST compare against already-arrived b0 -> OK (0.0%), NEVER UNEXPLAINED_JUMP_HALT (+100%)!
    assert res_100.bars[1].bar_open_ts_ms == b2.open_ts_ms
    assert res_100.bars[1].status == "OK"
    assert res_100.bars[1].adj_return == 0.0
    assert res_50.bars[1].bar_open_ts_ms == b2.open_ts_ms
    assert res_50.bars[1].status == "OK"
    assert res_50.bars[1].adj_return == 0.0
    # Prefix covering everything arrived by Day 3 + 500ms is bit-for-bit invariant to unarrived b1_late!
    assert res_100.prefix_hash(1) == res_50.prefix_hash(1)

    # When b1_late finally arrives at Day 3 + 10h (index 2), it fails closed deterministically
    # as an out-of-order late bar without poisoning state or allowing openings.
    assert res_50.bars[2].bar_open_ts_ms == b1_late_50.open_ts_ms
    assert res_50.bars[2].status == "FAIL_CLOSED_CLOCK_INVERSION"
    assert "NON_MONOTONIC_BAR_TIMESTAMPS" in res_50.bars[2].reason_codes
    assert "LATE_OUT_OF_ORDER_BAR" in res_50.bars[2].reason_codes
    assert res_50.bars[2].opening_allowed is False
    assert res_50.bars[2].reduction_allowed is True
    assert res_50.bars[2].weight_cap == 0.0

    # Explicit decision_ts_ms cutoff at b2's arrival drops unarrived b1_late and matches prefix_hash(1)
    res_cut = adjust_hip3_series_causal(
        [b0, b1_late_50, b2], [], decision_ts_ms=b2.effective_arrival_ts_ms
    )
    assert res_cut.dropped_future_bars == 1
    assert len(res_cut.bars) == 2
    assert res_cut.prefix_sha256 == res_100.prefix_hash(1)


def test_regression_b2_3_cross_group_conflicting_event_id_halts_and_blocks_split() -> None:
    """Audit B2 #3: A visible NVDA split and a visible migration INTO NVDA sharing the exact
    same event_id MUST be audited across the union of primary + incoming events BEFORE
    grouping, halting fail-closed (CONFLICTING_CORPORATE_ACTION_HALT), blocking openings,
    preserving reduction_allowed=True, and NEVER applying the 2x split adjustment.
    """
    b0 = _bar("xyz:NVDA", 0, 200.0)
    b1 = _bar("xyz:NVDA", 1, 200.0)
    b2 = _bar("xyz:NVDA", 2, 100.0)  # Split effective Day 2 00:00

    nvda_split = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="SPLIT",
        ratio_num=Decimal("2"),
        ratio_den=Decimal("1"),
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 2 * DAY_MS,
        event_id="shared_cross_group_event_id",
    )
    incoming_mig = CorporateActionEvent(
        ticker="xyz:OLDNVDA",
        action_type="SYMBOL_MIGRATION",
        announced_ts_ms=BASE_TS_MS + 1 * DAY_MS,
        effective_ts_ms=BASE_TS_MS + 10 * DAY_MS,  # Outside Day 2 blackout window!
        new_ticker="xyz:NVDA",
        event_id="shared_cross_group_event_id",
    )

    # Check BOTH event orderings in single-bar guard & causal series
    for ev_list in ([nvda_split, incoming_mig], [incoming_mig, nvda_split]):
        dec = evaluate_hip3_corporate_action_guard(
            "xyz:NVDA", b2, b1, ev_list, b2.effective_arrival_ts_ms
        )
        assert dec.status == "CORP_ACTION_HALT"
        assert dec.opening_allowed is False
        assert dec.reduction_allowed is True
        assert dec.weight_cap == 0.0
        assert dec.halted is True
        assert dec.adj_factor == Decimal("1")
        assert "CONFLICTING_CORPORATE_ACTION_HALT" in dec.reason_codes

        series = adjust_hip3_series_causal([b0, b1, b2], ev_list)
        assert series.bars[2].status == "CORP_ACTION_HALT"
        assert series.bars[2].opening_allowed is False
        assert series.bars[2].reduction_allowed is True
        assert series.bars[2].adj_factor == Decimal("1")
        assert series.final_adj_factor == Decimal("1")
        assert "CONFLICTING_CORPORATE_ACTION_HALT" in series.bars[2].reason_codes


def test_regression_b2_4_malformed_clock_row_does_not_advance_availability_clock() -> None:
    """Audit B2 #4: Prepending a bar with a malformed arrival timestamp alongside
    decision_ts_ms = valid_arrival + 12h MUST NOT advance the running availability clock
    to as_of_ts_ms; the valid historical bar MUST be evaluated strictly at its own
    valid arrival_ts_ms and remain OK (blind to announcements arriving 6h later).
    """
    valid_bar = _bar("xyz:NVDA", 0, 100.0, arrival_lag_ms=500)
    valid_arrival = valid_bar.effective_arrival_ts_ms
    as_of_ts_ms = valid_arrival + 12 * HOUR_MS

    # Announcement arrives 6h AFTER valid_bar (effective 12h after valid_bar -> inside 24h
    # pre-blackout window if leaked, completely invisible at valid_arrival!).
    future_announcement = CorporateActionEvent(
        ticker="xyz:NVDA",
        action_type="DELISTING",
        announced_ts_ms=valid_arrival + 6 * HOUR_MS,
        arrival_ts_ms=valid_arrival + 6 * HOUR_MS,
        effective_ts_ms=valid_arrival + 12 * HOUR_MS,
        event_id="future_delisting_6h_later",
    )

    malformed_variants = [
        # Negative arrival_ts_ms
        Hip3Bar(
            ticker="xyz:NVDA",
            open_ts_ms=BASE_TS_MS,
            bar_duration_ms=DAY_MS,
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.0,
            volume=1_000.0,
            arrival_ts_ms=-1,
        ),
        # Zero arrival_ts_ms
        Hip3Bar(
            ticker="xyz:NVDA",
            open_ts_ms=BASE_TS_MS,
            bar_duration_ms=DAY_MS,
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.0,
            volume=1_000.0,
            arrival_ts_ms=0,
        ),
        # Inverted arrival before bar close
        Hip3Bar(
            ticker="xyz:NVDA",
            open_ts_ms=BASE_TS_MS,
            bar_duration_ms=DAY_MS,
            open=100.0,
            high=101.0,
            low=99.0,
            close=100.0,
            volume=1_000.0,
            arrival_ts_ms=BASE_TS_MS + 1_000,
        ),
    ]

    clean_res = adjust_hip3_series_causal(
        [valid_bar], [future_announcement], decision_ts_ms=as_of_ts_ms
    )
    assert len(clean_res.bars) == 1
    assert clean_res.bars[0].status == "OK"
    assert clean_res.bars[0].decision_ts_ms == valid_arrival
    assert clean_res.bars[0].opening_allowed is True

    for bad_bar in malformed_variants:
        res = adjust_hip3_series_causal(
            [bad_bar, valid_bar], [future_announcement], decision_ts_ms=as_of_ts_ms
        )
        assert len(res.bars) == 2
        # Malformed row fails closed without advancing availability clock
        assert res.bars[0].status == "FAIL_CLOSED_CLOCK_INVERSION"
        assert res.bars[0].opening_allowed is False
        assert res.bars[0].reduction_allowed is True
        # Valid historical bar evaluates strictly at its own valid_arrival and stays OK!
        assert res.bars[1].status == "OK"
        assert res.bars[1].decision_ts_ms == valid_arrival
        assert res.bars[1].opening_allowed is True
        assert res.bars[1].blackout_active is False
        assert res.bars[1].halted is False
        assert res.bars[1].upcoming_announced_event_ids == ()
        assert res.bars[1].active_blackout_event_ids == ()
        assert res.bars[1].to_dict() == clean_res.bars[0].to_dict()
