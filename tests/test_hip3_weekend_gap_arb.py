"""Comprehensive offline test suite for APEX Wave 14 Engine #2:
Hyperliquid HIP-3 (`xyz:`) 24/7 Equity/Commodity Perp Weekend-Gap,
Cash-Open Convergence & `MSTR`/`COIN`-vs-`BTC` Proxy-Parity Arbitrage.

Verifies:
  1. AST pure-stdlib, zero-network, zero-I/O, zero-wall-clock & PAPER_SHADOW_ONLY invariants.
  2. Fail-closed `PermissionError` on `live=True` across all configs, guards & runners.
  3. `fee_schedule_verified = False` honesty & weekend spread-widening realism (`5-20 bp`).
  4. Exact UTC session boundary classification & ticker normalization (`xyz:` prefix).
  5. Earnings blackout & macro-event blackout fail-closed (`0.0`) across all signals & simulator.
  6. NaN/Inf, non-monotonic/missing/stale/unarrived timestamps, crossed books, extreme spreads,
     emergency funding stops & per-ticker / gross leverage caps fail-closed behavior.
  7. Exact BTC-beta neutrality (`w_eq * beta_t + w_btc == 0`) on `MSTR`/`COIN` proxy-parity arb,
     including under binding leverage caps.
  8. Weekend overreaction contrarian fade & Monday cash-open convergence flatten mechanics.
  9. Mandatory bit-for-bit Lookahead Shuffling Proof on BOTH sub-signals AND combined simulator.
 10. `$200,000` benchmark, `1.0x-3.0x` cost stress monotonicity, `$100k -> $250M` capacity decay,
     Purged WF OOS, DSR (`N=320`, `FIRM_SR_SD=0.91`), CSCV PBO, 7-crisis stress, and strict
     RFC-8259 (`allow_nan=False`) JSON serialization.
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Dict, List

import pytest

import apex.strategies.hip3_weekend_gap_arb as hip3
from apex.strategies.hip3_weekend_gap_arb import (
    ADVISORY_ONLY,
    CANDIDATE_STATUS,
    CRYPTO_PROXY_TICKERS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_MULTIPLIERS,
    DEFAULT_INITIAL_CAPITAL_USD,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    HIP3_DEFAULT_TAKER_BP,
    HIP3_TICKERS,
    HL_PERP_TAKER_BP,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    SESSION_CASH_OPEN,
    SESSION_OVERNIGHT_CLOSED,
    SESSION_SUNDAY_REOPEN_CONVERGENCE,
    SESSION_WEEKEND_CLOSED,
    Hip3FeeSchedule,
    Hip3MarketBar,
    Hip3WeekendArbConfig,
    assert_paper_shadow_only,
    build_hip3_weekend_arb_summary,
    classify_hip3_session,
    compute_hip3_cscv_pbo,
    dumps_strict_json,
    evaluate_hip3_session_guard,
    live_order_capable,
    make_synthetic_hip3_market_data,
    normalize_hip3_ticker,
    run_hip3_capacity_decay,
    run_hip3_cost_stress,
    run_hip3_lookahead_shuffling_test,
    run_hip3_purged_walk_forward,
    run_hip3_seven_crisis_stress,
    score_crypto_proxy_parity_causal,
    score_weekend_overreaction_causal,
    simulate_hip3_weekend_arb,
)
from apex.trials import REGISTRY_TRIALS

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / "apex" / "strategies" / "hip3_weekend_gap_arb.py"

ALLOWED_STDLIB_MODULES = frozenset({
    "__future__",
    "dataclasses",
    "datetime",
    "decimal",
    "hashlib",
    "itertools",
    "json",
    "math",
    "random",
    "typing",
})


def _utc_ms(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp() * 1000)


# ---------------------------------------------------------------------------
# 1. Pure Stdlib AST Audit, Safety Constants & `live=True` PermissionError
# ---------------------------------------------------------------------------
def test_ast_pure_stdlib_zero_io_zero_network_zero_wallclock() -> None:
    src = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(MODULE_PATH))

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            imported_roots.add(node.module.split(".")[0])

    unexpected = imported_roots - ALLOWED_STDLIB_MODULES
    assert not unexpected, f"Unexpected non-whitelisted imports: {sorted(unexpected)}"

    forbidden_calls = {"open", "eval", "exec", "__import__", "compile"}
    forbidden_attrs = {"now", "utcnow", "system", "popen", "urlopen", "create_connection"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call {node.func.id}()"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs, f"Forbidden attr .{node.func.attr}()"

    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert ADVISORY_ONLY is True
    assert FEE_SCHEDULE_VERIFIED is False


def test_live_true_raises_permission_error_everywhere() -> None:
    data = make_synthetic_hip3_market_data(n_weeks=8, seed=101, tickers=("NVDA", "MSTR"))
    sample_bar = data["NVDA"][0]

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        Hip3WeekendArbConfig(live=True)
    with pytest.raises(PermissionError):
        Hip3WeekendArbConfig(live_order_capable=True)
    with pytest.raises(PermissionError):
        Hip3WeekendArbConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        evaluate_hip3_session_guard(sample_bar, 0.05, live=True)
    with pytest.raises(PermissionError):
        score_weekend_overreaction_causal(data["NVDA"], live=True)
    with pytest.raises(PermissionError):
        score_crypto_proxy_parity_causal(data["MSTR"], live=True)
    with pytest.raises(PermissionError):
        simulate_hip3_weekend_arb(data, live=True)
    with pytest.raises(PermissionError):
        run_hip3_cost_stress(data, live=True)
    with pytest.raises(PermissionError):
        run_hip3_capacity_decay(data, live=True)
    with pytest.raises(PermissionError):
        run_hip3_purged_walk_forward(data, live=True)
    with pytest.raises(PermissionError):
        compute_hip3_cscv_pbo(data, live=True)
    with pytest.raises(PermissionError):
        run_hip3_seven_crisis_stress(live=True)
    with pytest.raises(PermissionError):
        run_hip3_lookahead_shuffling_test(data, live=True)
    with pytest.raises(PermissionError):
        build_hip3_weekend_arb_summary(data, live=True)


# ---------------------------------------------------------------------------
# 2. Honest Fee Schedule (`fee_schedule_verified=False`) & Weekend Spread Realism
# ---------------------------------------------------------------------------
def test_fee_schedule_unverified_honesty_and_weekend_spread_widening() -> None:
    fs = Hip3FeeSchedule()
    assert fs.fee_schedule_verified is False
    assert fs.hip3_taker_bp == pytest.approx(6.0)
    assert HIP3_DEFAULT_TAKER_BP == pytest.approx(6.0)
    assert fs.btc_perp_taker_bp == pytest.approx(HL_PERP_TAKER_BP)

    # Every canonical HIP-3 ticker must widen spreads monotonically:
    # CASH_OPEN (5-7 bp) < OVERNIGHT_CLOSED < SUNDAY_REOPEN_CONVERGENCE < WEEKEND_CLOSED (13-20 bp)
    for ticker in HIP3_TICKERS:
        hs_cash = fs.session_half_spread_bp(SESSION_CASH_OPEN, ticker)
        hs_over = fs.session_half_spread_bp(SESSION_OVERNIGHT_CLOSED, ticker)
        hs_reopen = fs.session_half_spread_bp(SESSION_SUNDAY_REOPEN_CONVERGENCE, ticker)
        hs_wknd = fs.session_half_spread_bp(SESSION_WEEKEND_CLOSED, ticker)
        assert 5.0 <= hs_cash <= 7.0
        assert 8.0 <= hs_wknd <= 20.0
        assert hs_cash < hs_over < hs_reopen < hs_wknd

    # Verify guard reports widened spread & slippage multipliers on weekend vs cash open
    bar_cash = Hip3MarketBar(
        bar_open_ms=_utc_ms(2025, 1, 10, 14, 0),
        bar_duration_ms=3_600_000,
        arrival_ts_ms=_utc_ms(2025, 1, 10, 15, 0) + 200,
        ticker="xyz:NVDA",
        perp_mid=135.0,
        btc_mid=92_000.0,
    )
    bar_wknd = Hip3MarketBar(
        bar_open_ms=_utc_ms(2025, 1, 11, 14, 0),  # Saturday UTC
        bar_duration_ms=3_600_000,
        arrival_ts_ms=_utc_ms(2025, 1, 11, 15, 0) + 200,
        ticker="xyz:NVDA",
        perp_mid=135.0,
        btc_mid=92_000.0,
    )
    g_cash = evaluate_hip3_session_guard(bar_cash, 0.08)
    g_wknd = evaluate_hip3_session_guard(bar_wknd, 0.08)

    assert g_cash.fee_schedule_verified is False
    assert g_wknd.fee_schedule_verified is False
    assert g_cash.session_state == SESSION_CASH_OPEN
    assert g_wknd.session_state == SESSION_WEEKEND_CLOSED
    assert g_cash.spread_multiplier == pytest.approx(1.0)
    assert g_cash.slippage_multiplier == pytest.approx(1.0)
    assert g_wknd.spread_multiplier > g_cash.spread_multiplier
    assert g_wknd.slippage_multiplier > g_cash.slippage_multiplier
    assert g_wknd.effective_half_spread_bp > g_cash.effective_half_spread_bp * 2.0
    assert g_wknd.effective_slippage_bp > g_cash.effective_slippage_bp * 2.0


def test_session_classifier_exact_utc_boundaries_and_ticker_normalization() -> None:
    assert normalize_hip3_ticker("xyz:nvda") == "NVDA"
    assert normalize_hip3_ticker("MSTR") == "MSTR"

    # Equities: Friday 20:59 -> CASH_OPEN; Friday 21:00 -> WEEKEND_CLOSED
    assert classify_hip3_session(_utc_ms(2025, 1, 10, 20, 59), "NVDA") == SESSION_CASH_OPEN
    assert classify_hip3_session(_utc_ms(2025, 1, 10, 21, 0), "NVDA") == SESSION_WEEKEND_CLOSED
    # Saturday midday -> WEEKEND_CLOSED
    assert classify_hip3_session(_utc_ms(2025, 1, 11, 12, 0), "TSLA") == SESSION_WEEKEND_CLOSED
    # Sunday 21:59 -> WEEKEND_CLOSED; Sunday 22:00 -> SUNDAY_REOPEN_CONVERGENCE
    assert classify_hip3_session(_utc_ms(2025, 1, 12, 21, 59), "SPX") == SESSION_WEEKEND_CLOSED
    assert classify_hip3_session(_utc_ms(2025, 1, 12, 22, 0), "SPX") == SESSION_SUNDAY_REOPEN_CONVERGENCE
    # Monday 13:29 -> SUNDAY_REOPEN_CONVERGENCE; Monday 13:30 -> CASH_OPEN
    assert classify_hip3_session(_utc_ms(2025, 1, 13, 13, 29), "NVDA") == SESSION_SUNDAY_REOPEN_CONVERGENCE
    assert classify_hip3_session(_utc_ms(2025, 1, 13, 13, 30), "NVDA") == SESSION_CASH_OPEN
    # Tuesday 21:30 -> OVERNIGHT_CLOSED for equities
    assert classify_hip3_session(_utc_ms(2025, 1, 14, 21, 30), "COIN") == SESSION_OVERNIGHT_CLOSED

    # Commodities: Sunday 22:00 reopen convergence -> Monday 02:00 CASH_OPEN
    assert classify_hip3_session(_utc_ms(2025, 1, 12, 22, 30), "GOLD") == SESSION_SUNDAY_REOPEN_CONVERGENCE
    assert classify_hip3_session(_utc_ms(2025, 1, 13, 2, 0), "GOLD") == SESSION_CASH_OPEN
    assert classify_hip3_session(_utc_ms(2025, 1, 14, 21, 30), "OIL") == SESSION_OVERNIGHT_CLOSED


# ---------------------------------------------------------------------------
# 3. Earnings Blackout, NaN/Inf, Stale/Non-Monotonic TS & Guard Fail-Closed
# ---------------------------------------------------------------------------
def test_earnings_blackout_and_macro_blackout_fail_closed_zero() -> None:
    sat_open = _utc_ms(2025, 1, 11, 12, 0)
    sat_close = sat_open + 3_600_000
    bar_earn = Hip3MarketBar(
        bar_open_ms=sat_open,
        bar_duration_ms=3_600_000,
        arrival_ts_ms=sat_close + 250,
        ticker="MSTR",
        perp_mid=360.0,
        btc_mid=92_000.0,
        earnings_blackout=True,
    )
    dec_earn = evaluate_hip3_session_guard(
        bar_earn, raw_equity_weight=-0.12, raw_btc_hedge_weight=0.198, hedge_beta=1.65
    )
    assert dec_earn.approved is False
    assert dec_earn.reason == "EARNINGS_BLACKOUT"
    assert dec_earn.scale_factor == 0.0
    assert dec_earn.effective_equity_weight == 0.0
    assert dec_earn.effective_btc_hedge_weight == 0.0
    assert dec_earn.net_btc_beta_exposure == 0.0

    bar_macro = Hip3MarketBar(**{**bar_earn.__dict__, "earnings_blackout": False, "macro_event_blackout": True})
    dec_macro = evaluate_hip3_session_guard(bar_macro, raw_equity_weight=0.10)
    assert dec_macro.approved is False
    assert dec_macro.reason == "MACRO_EVENT_BLACKOUT"
    assert dec_macro.effective_equity_weight == 0.0

    # Verify simulator forces 0.0 weight on EVERY earnings_blackout bar
    data = make_synthetic_hip3_market_data(n_weeks=18, seed=77, tickers=("NVDA", "MSTR"))
    sim = simulate_hip3_weekend_arb(data)
    for sym in ("NVDA", "MSTR"):
        for t, bar in enumerate(data[sym]):
            if bar.earnings_blackout:
                assert sim["executed_weights_history"][t][sym] == 0.0


def test_nan_inf_timestamps_wide_spread_funding_and_caps_fail_closed() -> None:
    open_ms = _utc_ms(2025, 1, 11, 12, 0)
    close_ms = open_ms + 3_600_000
    good = Hip3MarketBar(
        bar_open_ms=open_ms,
        bar_duration_ms=3_600_000,
        arrival_ts_ms=close_ms + 200,
        ticker="NVDA",
        perp_mid=135.0,
        btc_mid=92_000.0,
    )

    # NaN / Inf price, depth, funding, or proposed weight -> fail-closed 0.0
    for bad_bar in (
        Hip3MarketBar(**{**good.__dict__, "perp_mid": float("nan")}),
        Hip3MarketBar(**{**good.__dict__, "perp_mid": float("inf")}),
        Hip3MarketBar(**{**good.__dict__, "perp_mid": -10.0}),
        Hip3MarketBar(**{**good.__dict__, "funding_rate_1h": float("nan")}),
        Hip3MarketBar(**{**good.__dict__, "available_depth_usd": float("inf")}),
        Hip3MarketBar(**{**good.__dict__, "perp_bid": 136.0, "perp_ask": 135.0}),  # crossed book
    ):
        g = evaluate_hip3_session_guard(bad_bar, 0.10)
        assert g.approved is False
        assert g.effective_equity_weight == 0.0

    g_nan_w = evaluate_hip3_session_guard(good, float("nan"))
    assert g_nan_w.approved is False and g_nan_w.effective_equity_weight == 0.0

    # Timestamp checks: zero/missing, non-monotonic, unarrived, stale
    bad_ts = Hip3MarketBar(**{**good.__dict__, "bar_open_ms": 0})
    assert evaluate_hip3_session_guard(bad_ts, 0.10).reason == "UNKNOWN_TIMESTAMP"
    assert evaluate_hip3_session_guard(good, 0.10, prev_bar_close_ms=close_ms).reason == "REJECT_NON_MONOTONIC_TS"
    assert evaluate_hip3_session_guard(good, 0.10, decision_ts_ms=good.arrival_ts_ms - 1).reason == "REJECT_UNARRIVED"
    assert evaluate_hip3_session_guard(good, 0.10, decision_ts_ms=close_ms + 600_000).reason == "REJECT_STALE"

    # Wide spread (> 35 bp half-spread): blocks new entry, allows risk reduction!
    wide_bar = Hip3MarketBar(**{**good.__dict__, "perp_bid": 134.0, "perp_ask": 136.0})  # ~74 bp half-spread
    g_wide_add = evaluate_hip3_session_guard(wide_bar, 0.10, current_held_weight=0.0)
    assert g_wide_add.approved is False and g_wide_add.reason == "SPREAD_TOO_WIDE"
    g_wide_red = evaluate_hip3_session_guard(wide_bar, 0.04, current_held_weight=0.10)
    assert g_wide_red.approved is True and g_wide_red.effective_equity_weight == pytest.approx(0.04)

    # Emergency funding stop (1%/h single print OR 0.1%/h x2 consecutive against long)
    emerg_bar = Hip3MarketBar(**{**good.__dict__, "funding_rate_1h": 0.012})
    g_emerg = evaluate_hip3_session_guard(emerg_bar, 0.10)
    assert g_emerg.approved is False and g_emerg.reason == "EMERGENCY_FUNDING_STOP"
    soft_bar = Hip3MarketBar(**{**good.__dict__, "funding_rate_1h": 0.0015})
    g_soft = evaluate_hip3_session_guard(soft_bar, 0.10, consecutive_high_funding=2)
    assert g_soft.approved is False and g_soft.reason == "EMERGENCY_FUNDING_STOP"

    # Strict gross leverage cap & per-ticker cap
    cfg_tight = Hip3WeekendArbConfig(max_ticker_weight=0.10, max_gross_leverage=0.50)
    g_cap = evaluate_hip3_session_guard(good, 0.25, current_gross_leverage=0.45, cfg=cfg_tight)
    assert g_cap.approved is True
    assert abs(g_cap.effective_equity_weight) <= 0.05 + 1e-12

    # Dirty NaN bar inside signal functions fails closed to 0.0 without leaking NaN
    series = make_synthetic_hip3_market_data(n_weeks=6, seed=11, tickers=("NVDA", "MSTR"))
    nvda_dirty = list(series["NVDA"])
    nvda_dirty[25] = Hip3MarketBar(**{**nvda_dirty[25].__dict__, "perp_mid": float("nan")})
    osigs = score_weekend_overreaction_causal(nvda_dirty)
    assert osigs[25].status == "REJECT_INVALID" and osigs[25].target_weight == 0.0

    mstr_dirty = list(series["MSTR"])
    mstr_dirty[25] = Hip3MarketBar(**{**mstr_dirty[25].__dict__, "btc_mid": float("inf")})
    psigs = score_crypto_proxy_parity_causal(mstr_dirty)
    assert psigs[25].status == "REJECT_INVALID"
    assert psigs[25].equity_target_weight == 0.0 and psigs[25].btc_hedge_target_weight == 0.0


# ---------------------------------------------------------------------------
# 4. Weekend Overreaction Fade & Exact BTC-Beta Neutrality on Proxy Parity
# ---------------------------------------------------------------------------
def test_weekend_overreaction_fade_cost_gate_and_monday_cash_open_flatten() -> None:
    # Construct controlled 4-hour sequence: 2 weeks of quiet baseline, then Friday close at $100,
    # Saturday +4.5% retail spike (must fade SHORT), Sunday reopen partial convergence,
    # Monday cash open full flatten!
    bar_ms = 4 * 3_600_000
    base_ms = _utc_ms(2025, 1, 6, 0, 0)  # Monday 00:00 UTC
    bars: List[Hip3MarketBar] = []
    px = 100.0
    btc = 90_000.0
    for t in range(100):
        open_ms = base_ms + t * bar_ms
        close_ms = open_ms + bar_ms
        sess = classify_hip3_session(close_ms, "NVDA")
        # Mild normal jitter for first 70 bars to establish causal dislocation scale
        if t < 72:
            cur_px = 100.0 * (1.0 + 0.004 * math.sin(t * 0.7))
        elif sess == SESSION_WEEKEND_CLOSED:
            # Big +4.5% weekend retail overshoot above $100 Friday cash close!
            cur_px = 104.5
        elif sess == SESSION_SUNDAY_REOPEN_CONVERGENCE:
            # Partial convergence on Sunday CME reopen
            cur_px = 102.2
        else:
            cur_px = 100.1
        bars.append(
            Hip3MarketBar(
                bar_open_ms=open_ms,
                bar_duration_ms=bar_ms,
                arrival_ts_ms=close_ms + 200,
                ticker="NVDA",
                perp_mid=cur_px,
                btc_mid=btc,
            )
        )

    sigs = score_weekend_overreaction_causal(bars)
    # Find the second weekend spike (t >= 72)
    wknd_idxs = [i for i in range(72, len(bars)) if sigs[i].session_state == SESSION_WEEKEND_CLOSED]
    assert wknd_idxs
    # Should enter SHORT fade (< 0) on the +4.5% weekend overshoot!
    assert any(sigs[i].target_weight < 0.0 and sigs[i].cost_gate_passed for i in wknd_idxs)

    # First CASH_OPEN bar after that weekend MUST flatten to exact 0.0!
    after_wknd_cash = [i for i in range(max(wknd_idxs) + 1, len(bars)) if sigs[i].session_state == SESSION_CASH_OPEN]
    assert after_wknd_cash
    assert sigs[after_wknd_cash[0]].target_weight == 0.0
    assert sigs[after_wknd_cash[0]].status == "CASH_OPEN_FLATTEN"


def test_crypto_proxy_parity_exact_btc_beta_neutrality_under_caps() -> None:
    data = make_synthetic_hip3_market_data(n_weeks=20, seed=42, tickers=("MSTR", "COIN"))
    cfg = Hip3WeekendArbConfig()

    for sym in CRYPTO_PROXY_TICKERS:
        sigs = score_crypto_proxy_parity_causal(data[sym], cfg)
        active = [s for s in sigs if abs(s.equity_target_weight) > 1e-9]
        assert len(active) >= 5, f"Expected active proxy-parity signals for {sym}"
        for s in sigs:
            # Exact BTC-beta neutrality at EVERY bar: w_eq * beta_t + w_btc_hedge == 0
            net_beta = s.equity_target_weight * s.beta_t + s.btc_hedge_target_weight
            assert abs(net_beta) < 1e-12, f"{sym} violated beta neutrality: {net_beta}"
            assert abs(s.net_btc_beta_exposure) < 1e-12
            if abs(s.equity_target_weight) > 1e-9:
                # Hedge leg must have opposite sign to equity leg
                assert s.equity_target_weight * s.btc_hedge_target_weight < 0.0

    # Verify guard preserves exact beta neutrality even when binding gross leverage cap scales pair down!
    bar = data["MSTR"][40]
    beta = 1.72
    raw_eq = -0.14
    raw_btc = -beta * raw_eq
    tight_cfg = Hip3WeekendArbConfig(max_gross_leverage=0.30, max_ticker_weight=0.14)
    dec = evaluate_hip3_session_guard(
        bar,
        raw_equity_weight=raw_eq,
        raw_btc_hedge_weight=raw_btc,
        hedge_beta=beta,
        current_gross_leverage=0.15,  # Only 0.15 remaining gross -> forces scaling!
        cfg=tight_cfg,
    )
    assert dec.approved is True
    assert dec.scale_factor < 1.0
    assert abs(dec.effective_equity_weight) + abs(dec.effective_btc_hedge_weight) <= 0.15 + 1e-9
    assert abs(dec.effective_equity_weight * beta + dec.effective_btc_hedge_weight) < 1e-12
    assert abs(dec.net_btc_beta_exposure) < 1e-12


# ---------------------------------------------------------------------------
# 5. Mandatory Bit-for-Bit Lookahead Shuffling Proof (Both Signals + Simulator)
# ---------------------------------------------------------------------------
def test_mandatory_bit_for_bit_lookahead_shuffling_both_signals_and_simulator() -> None:
    data = make_synthetic_hip3_market_data(n_weeks=16, seed=314159)
    n_bars = len(data["NVDA"])
    cutoff = n_bars // 2

    audit = run_hip3_lookahead_shuffling_test(data, cutoff_idx=cutoff, seed=9999)
    assert audit["passed"] is True
    assert audit["cutoff_idx"] == cutoff
    assert audit["checked_prefix_bars"] == cutoff + 1
    assert audit["overreaction_mismatches"] == 0
    assert audit["proxy_parity_mismatches"] == 0
    assert audit["simulator_mismatches"] == 0
    assert len(audit["prefix_sha256_16"]) == 16

    # Also test prefix truncation equivalence: running on [:cutoff+1] matches full series at <= cutoff
    trunc_data = {sym: bars[: cutoff + 1] for sym, bars in data.items()}
    sim_full = simulate_hip3_weekend_arb(data)
    sim_trunc = simulate_hip3_weekend_arb(trunc_data)
    assert sim_full["bar_net_returns"][: cutoff + 1] == sim_trunc["bar_net_returns"]
    assert sim_full["bar_gross_returns"][: cutoff + 1] == sim_trunc["bar_gross_returns"]
    assert sim_full["equity_curve"][: cutoff + 1] == sim_trunc["equity_curve"]
    assert sim_full["executed_weights_history"][: cutoff + 1] == sim_trunc["executed_weights_history"]


# ---------------------------------------------------------------------------
# 6. Full Benchmark ($200k), Cost Stress, Capacity Decay, WF OOS, DSR/PBO, Crises & JSON
# ---------------------------------------------------------------------------
def test_full_institutional_benchmark_cost_capacity_wf_dsr_pbo_crises_and_strict_json() -> None:
    data = make_synthetic_hip3_market_data(n_weeks=52, seed=20261122)
    summary = build_hip3_weekend_arb_summary(data, initial_capital_usd=DEFAULT_INITIAL_CAPITAL_USD)

    # Top-level safety & honesty invariants
    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["paper_shadow_only"] is True
    assert summary["live_order_capable"] is False
    assert summary["fee_schedule_verified"] is False
    assert summary["fee_schedule"]["fee_schedule_verified"] is False
    assert summary["lookahead_shuffling_audit"]["passed"] is True

    # $200,000 benchmark execution realism (no mid-fill illusion!)
    bm = summary["benchmark_200k"]
    assert bm["initial_capital_usd"] == pytest.approx(200_000.0)
    assert bm["total_trades"] >= 40
    assert bm["cost_breakdown"]["spread_cost_frac"] > 0.0
    assert bm["cost_breakdown"]["fee_cost_frac"] > 0.0
    assert bm["cost_breakdown"]["slippage_cost_frac"] > 0.0
    assert bm["cost_breakdown"]["impact_cost_frac"] > 0.0
    assert bm["net_metrics"]["cumulative_return"] < bm["gross_metrics"]["cumulative_return"]
    assert bm["max_gross_leverage_observed"] <= Hip3WeekendArbConfig().max_gross_leverage + 1e-6
    assert bm["max_abs_net_btc_beta_exposure"] < 1e-9

    # 1.0x / 1.5x / 2.0x / 3.0x cost stress monotonicity
    cs = summary["cost_stress"]
    assert cs["fee_schedule_verified"] is False
    assert [r["cost_multiplier"] for r in cs["results"]] == list(DEFAULT_COST_MULTIPLIERS)
    assert cs["monotonic_return_decay"] is True
    assert cs["monotonic_cost_increase"] is True
    cum_rets = [r["cumulative_return"] for r in cs["results"]]
    costs = [r["total_execution_cost_frac"] for r in cs["results"]]
    for i in range(len(cum_rets) - 1):
        assert cum_rets[i] > cum_rets[i + 1], f"Expected strict cost-stress decay: {cum_rets}"
        assert costs[i] < costs[i + 1], f"Expected strict cost increase: {costs}"

    # $100k -> $250M capacity decay honestly reflecting HIP-3 smaller liquidity ceiling
    cap = summary["capacity_decay"]
    assert [r["aum_usd"] for r in cap["tiers"]] == list(DEFAULT_AUM_TIERS_USD)
    assert cap["monotonic_sharpe_decay"] is True
    sr_100k = cap["tiers"][0]["net_sharpe"]
    sr_250m = cap["tiers"][-1]["net_sharpe"]
    assert sr_100k > sr_250m
    assert sr_250m < 0.0, f"HIP-3 $250M AUM must saturate liquidity ceiling (got SR={sr_250m})"
    assert 0.0 < cap["breakeven_aum_usd"] < 50_000_000.0
    assert cap["breakeven_aum_usd"] <= cap["zero_alpha_aum_usd"]

    # Purged Walk-Forward OOS
    wf = summary["purged_walk_forward_oos"]
    assert wf["n_splits"] == 4
    assert wf["purge_bars"] > 0
    assert wf["embargo_bars"] > 0
    assert wf["total_oos_days"] > 100
    assert math.isfinite(wf["oos_net_metrics"]["sharpe"])

    # DSR (N=320, FIRM_SR_SD=0.91) & CSCV PBO
    dp = summary["dsr_and_pbo"]
    assert dp["firm_registry_trials"] == FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert dp["firm_sr_sd"] == pytest.approx(FIRM_SR_SD)
    assert 0.0 <= dp["psr"] <= 1.0
    assert 0.0 <= dp["dsr"] <= 1.0
    assert 0.0 <= dp["cscv_pbo"]["pbo"] <= 1.0
    assert dp["cscv_pbo"]["n_cscv_splits"] == 70
    assert dp["cscv_pbo"]["candidate_count"] == 6

    # 7-Crisis Stress Replay covering all 7 canonical dates
    cr = summary["seven_crisis_stress"]
    assert cr["total_scenarios"] == 7
    expected_dates = {"2020-03", "2021-05", "2022-05", "2022-11", "2023-03", "2024-08", "2025-10"}
    assert {s["crisis_date"] for s in cr["scenarios"]} == expected_dates
    for sc in cr["scenarios"]:
        assert sc["guarded_drawdown"] <= sc["unguarded_drawdown"] + 1e-12
        assert sc["guarded_drawdown"] > 0.0

    # Strict RFC-8259 JSON (`allow_nan=False`) & deterministic SHA-256 hash
    encoded = dumps_strict_json(summary)
    assert "NaN" not in encoded and "Infinity" not in encoded
    decoded = json.loads(encoded)
    assert decoded["report_sha256"] == summary["report_sha256"]
    assert len(decoded["report_sha256"]) == 64

    # Re-running on identical inputs yields identical report SHA-256
    summary_repeat = build_hip3_weekend_arb_summary(data, initial_capital_usd=DEFAULT_INITIAL_CAPITAL_USD)
    assert summary_repeat["report_sha256"] == summary["report_sha256"]


# ---------------------------------------------------------------------------
# 7. Audit Regression Tests (Findings #12 & #13)
# ---------------------------------------------------------------------------
def test_finding12_shifted_ticker_aligned_by_timestamp_never_consumes_future_bar() -> None:
    """Finding #12: equal-length series shifted by 1 bar MUST join by timestamp, NEVER row index."""
    base_data = make_synthetic_hip3_market_data(n_weeks=10, seed=512, tickers=("NVDA", "TSLA"))
    n_len = len(base_data["NVDA"]) - 1

    # Equal-length series where TSLA is shifted forward by 1 bar:
    # NVDA covers [T_0 .. T_{n-1}], TSLA covers [T_1 .. T_n].
    nvda_series = list(base_data["NVDA"][:n_len])
    tsla_shifted_a = list(base_data["TSLA"][1 : n_len + 1])

    # Create twin where TSLA's first bar (at T_1, which is in the FUTURE of NVDA's T_0!)
    # is wildly mutated in price and funding.
    tsla_shifted_b = list(tsla_shifted_a)
    b_t1 = tsla_shifted_b[0]
    tsla_shifted_b[0] = Hip3MarketBar(
        **{
            **b_t1.__dict__,
            "perp_mid": b_t1.perp_mid * 3.0,
            "perp_bid": (b_t1.perp_bid or b_t1.perp_mid) * 3.0,
            "perp_ask": (b_t1.perp_ask or b_t1.perp_mid) * 3.0,
            "funding_rate_1h": 0.035,
        }
    )

    sim_a = simulate_hip3_weekend_arb({"NVDA": nvda_series, "TSLA": tsla_shifted_a})
    sim_b = simulate_hip3_weekend_arb({"NVDA": nvda_series, "TSLA": tsla_shifted_b})

    # Common sorted timeline must span union of timestamps [T_0 .. T_n] (length n_len + 1), NOT n_len!
    assert sim_a["n_bars"] == n_len + 1
    assert sim_a["bar_close_ms"][0] == nvda_series[0].bar_close_ms
    assert sim_a["bar_close_ms"][1] == tsla_shifted_a[0].bar_close_ms
    assert sim_a["bar_close_ms"][-1] == tsla_shifted_a[-1].bar_close_ms
    assert sim_a["bar_close_ms"] == sorted(sim_a["bar_close_ms"])

    # At T_0, TSLA's future bar at T_1 MUST NEVER be consumed!
    assert sim_a["executed_weights_history"][0]["TSLA"] == 0.0
    assert sim_a["bar_net_returns"][0] == sim_b["bar_net_returns"][0]
    assert sim_a["bar_gross_returns"][0] == sim_b["bar_gross_returns"][0]
    assert sim_a["equity_curve"][0] == sim_b["equity_curve"][0]
    assert sim_a["executed_weights_history"][0] == sim_b["executed_weights_history"][0]

    # Also prove unarrived bar (arrival_ts_ms > decision_ts_ms) is excluded fail-closed!
    sync_nvda = list(base_data["NVDA"][:n_len])
    sync_tsla_1 = list(base_data["TSLA"][:n_len])
    sync_tsla_2 = list(base_data["TSLA"][:n_len])
    k = 60  # Mid-series bar
    orig_k = sync_tsla_1[k]
    # Delay TSLA arrival strictly past NVDA's arrival clock (common decision_ts_ms)
    sync_tsla_1[k] = Hip3MarketBar(**{**orig_k.__dict__, "arrival_ts_ms": orig_k.bar_close_ms + 60_000})
    sync_tsla_2[k] = Hip3MarketBar(
        **{
            **orig_k.__dict__,
            "arrival_ts_ms": orig_k.bar_close_ms + 60_000,
            "perp_mid": orig_k.perp_mid * 2.5,
            "perp_bid": (orig_k.perp_bid or orig_k.perp_mid) * 2.5,
            "perp_ask": (orig_k.perp_ask or orig_k.perp_mid) * 2.5,
            "funding_rate_1h": 0.03,
        }
    )
    sim_u1 = simulate_hip3_weekend_arb({"NVDA": sync_nvda, "TSLA": sync_tsla_1})
    sim_u2 = simulate_hip3_weekend_arb({"NVDA": sync_nvda, "TSLA": sync_tsla_2})
    assert sim_u1["rejections"]["unarrivedBarExcluded"] >= 1
    assert sim_u1["bar_net_returns"][k] == sim_u2["bar_net_returns"][k]
    assert sim_u1["equity_curve"][k] == sim_u2["equity_curve"][k]
    assert sim_u1["executed_weights_history"][k] == sim_u2["executed_weights_history"][k]


def test_finding13_realized_post_fill_beta_and_residual_beta_gate() -> None:
    """Finding #13: cap/reject unmatched equity opening when BTC hedge is missing/capped,
    and report actual post-fill realized_net_btc_beta separately from desired_net_btc_beta."""
    data = make_synthetic_hip3_market_data(n_weeks=18, seed=42, tickers=("COIN", "MSTR"))
    cfg = Hip3WeekendArbConfig(enable_weekend_overreaction=False, enable_proxy_parity=True)
    mstr_sigs = score_crypto_proxy_parity_causal(data["MSTR"], cfg)

    # Locate the first bar where MSTR wants to open a parity position from flat
    open_idx = next(
        i for i in range(1, len(mstr_sigs))
        if abs(mstr_sigs[i - 1].equity_target_weight) < 1e-9 and abs(mstr_sigs[i].equity_target_weight) > 0.02
    )
    base_sim = simulate_hip3_weekend_arb({"MSTR": data["MSTR"][: open_idx + 2]}, cfg=cfg)
    base_mstr_w = base_sim["executed_weights_history"][open_idx]["MSTR"]
    assert abs(base_mstr_w) > 0.02

    # Case A: BTC book is missing/crossed on open_idx (COIN precedes MSTR alphabetically as BTC ref
    # with crossed BTC book -> btc_book_ok == False!). MSTR opening MUST be rejected by residual-beta gate!
    coin_bad_btc = list(data["COIN"][: open_idx + 2])
    mstr_slice = list(data["MSTR"][: open_idx + 2])
    cb = coin_bad_btc[open_idx]
    coin_bad_btc[open_idx] = Hip3MarketBar(
        **{**cb.__dict__, "btc_bid": cb.btc_mid * 1.02, "btc_ask": cb.btc_mid * 0.98}
    )
    sim_missing_btc = simulate_hip3_weekend_arb({"COIN": coin_bad_btc, "MSTR": mstr_slice}, cfg=cfg)
    assert sim_missing_btc["executed_weights_history"][open_idx]["MSTR"] == 0.0
    assert sim_missing_btc["executed_weights_history"][open_idx]["BTC_HEDGE"] == 0.0
    assert sim_missing_btc["rejections"]["residualBetaGateRejected"] >= 1
    assert abs(sim_missing_btc["realized_net_btc_beta_series"][open_idx]) < 1e-12

    # Case B: BTC hedge depth is severely capped on open_idx ($40k depth * 25% = $10k = 0.05 weight max)
    # -> MSTR opening MUST be proportionally capped so realized residual beta stays within gate!
    mstr_thin_btc = list(data["MSTR"][: open_idx + 2])
    mb = mstr_thin_btc[open_idx]
    mstr_thin_btc[open_idx] = Hip3MarketBar(**{**mb.__dict__, "btc_depth_usd": 40_000.0})
    sim_capped = simulate_hip3_weekend_arb({"MSTR": mstr_thin_btc}, cfg=cfg)
    capped_mstr_w = sim_capped["executed_weights_history"][open_idx]["MSTR"]
    capped_btc_w = sim_capped["executed_weights_history"][open_idx]["BTC_HEDGE"]
    assert 0.0 < abs(capped_mstr_w) < abs(base_mstr_w)
    assert abs(capped_btc_w) <= 0.0505
    assert sim_capped["rejections"]["residualBetaGateCapped"] >= 1
    assert abs(sim_capped["realized_net_btc_beta_series"][open_idx]) <= cfg.max_residual_btc_beta + 1e-9

    # Case C: Already-held MSTR + BTC_HEDGE from open_idx, then at open_idx + 1 earnings_blackout
    # forces MSTR risk-reducing close to 0.0 while BTC book goes crossed/unavailable ->
    # equity reduction is NOT blocked, BTC hedge stays open, and realized_net_btc_beta honestly
    # reports the actual post-fill unhedged BTC exposure (distinct from desired_net_btc_beta == 0.0)!
    coin_unwind = list(data["COIN"][: open_idx + 2])
    mstr_unwind = list(data["MSTR"][: open_idx + 2])
    # Force COIN flat on open_idx and open_idx+1 via blackout so only MSTR opens on open_idx
    coin_unwind[open_idx] = Hip3MarketBar(**{**coin_unwind[open_idx].__dict__, "earnings_blackout": True})
    c_next = coin_unwind[open_idx + 1]
    coin_unwind[open_idx + 1] = Hip3MarketBar(
        **{**c_next.__dict__, "earnings_blackout": True, "btc_bid": c_next.btc_mid * 1.02, "btc_ask": c_next.btc_mid * 0.98}
    )
    mstr_unwind[open_idx + 1] = Hip3MarketBar(
        **{**mstr_unwind[open_idx + 1].__dict__, "earnings_blackout": True}
    )
    sim_unwind = simulate_hip3_weekend_arb({"COIN": coin_unwind, "MSTR": mstr_unwind}, cfg=cfg)
    held_btc_after = sim_unwind["executed_weights_history"][open_idx + 1]["BTC_HEDGE"]
    assert sim_unwind["executed_weights_history"][open_idx + 1]["MSTR"] == 0.0
    assert abs(held_btc_after) > 0.02
    assert sim_unwind["desired_net_btc_beta_series"][open_idx + 1] == pytest.approx(0.0, abs=1e-12)
    assert sim_unwind["realized_net_btc_beta_series"][open_idx + 1] == pytest.approx(held_btc_after, abs=1e-5)
    assert sim_unwind["max_abs_realized_net_btc_beta"] == pytest.approx(
        sim_unwind["max_abs_net_btc_beta_exposure"], abs=1e-12
    )
    assert sim_unwind["max_abs_net_btc_beta_exposure"] >= abs(held_btc_after) - 1e-5


def test_audit_h6_zero_depth_blackout_retains_equity_and_btc_hedge_until_depth_resumes() -> None:
    """Audit A Finding H6: NEVER manufacture a fill when available_depth_usd <= 0.

    On the seed-42 MSTR parity fixture with an earnings blackout bar having
    `available_depth_usd=0.0`, verify MSTR is NOT erased to zero, pending reduce-only
    intent is recorded, BTC hedge tracks the confirmed residual MSTR position, and the
    pending close executes cleanly once positive executable depth resumes.
    """
    data = make_synthetic_hip3_market_data(n_weeks=18, seed=42, tickers=("MSTR",))
    cfg = Hip3WeekendArbConfig(enable_weekend_overreaction=False, enable_proxy_parity=True)
    mstr_sigs = score_crypto_proxy_parity_causal(data["MSTR"], cfg)

    open_idx = next(
        i for i in range(1, len(mstr_sigs))
        if abs(mstr_sigs[i - 1].equity_target_weight) < 1e-9 and abs(mstr_sigs[i].equity_target_weight) > 0.02
    )

    mstr_bars = list(data["MSTR"][: open_idx + 3])
    # Bar open_idx + 1: earnings blackout + zero executable depth -> MUST NOT manufacture paper fill!
    b_zero = mstr_bars[open_idx + 1]
    mstr_bars[open_idx + 1] = Hip3MarketBar(
        **{**b_zero.__dict__, "earnings_blackout": True, "available_depth_usd": 0.0}
    )
    # Bar open_idx + 2: positive executable depth resumes (still blackout or normal) -> pending close executes!
    b_resume = mstr_bars[open_idx + 2]
    assert b_resume.available_depth_usd > 0.0

    # Prefix through open_idx (position just opened)
    sim_open = simulate_hip3_weekend_arb({"MSTR": mstr_bars[: open_idx + 1]}, cfg=cfg)
    w_mstr_open = sim_open["executed_weights_history"][open_idx]["MSTR"]
    w_btc_open = sim_open["executed_weights_history"][open_idx]["BTC_HEDGE"]
    assert abs(w_mstr_open) > 0.02
    assert abs(w_btc_open) > 0.02
    assert w_mstr_open * w_btc_open < 0.0

    # Prefix through open_idx + 1 (zero-depth earnings blackout bar)
    sim_zero = simulate_hip3_weekend_arb({"MSTR": mstr_bars[: open_idx + 2]}, cfg=cfg)
    w_mstr_zero = sim_zero["executed_weights_history"][open_idx + 1]["MSTR"]
    w_btc_zero = sim_zero["executed_weights_history"][open_idx + 1]["BTC_HEDGE"]

    # 1. MSTR position MUST NOT be erased to 0.0 on a zero-depth bar!
    assert w_mstr_zero == pytest.approx(w_mstr_open, abs=1e-9)
    assert sim_zero["per_ticker_summary"]["MSTR"]["trades"] == sim_open["per_ticker_summary"]["MSTR"]["trades"]
    assert sim_zero["per_ticker_summary"]["MSTR"]["turnover"] == sim_open["per_ticker_summary"]["MSTR"]["turnover"]

    # 2. Pending reduce-only intent MUST be explicitly recorded!
    assert sim_zero["rejections"]["zeroDepthReductionPending"] >= 1
    assert sim_zero["pending_reduce_only_count"] >= 1
    assert sim_zero["pending_reduce_only_intents"].get("MSTR") == 0.0
    assert any(
        ev["ticker"] == "MSTR"
        and ev["bar_index"] == open_idx + 1
        and ev["target_weight"] == 0.0
        and ev["available_depth_usd"] == 0.0
        for ev in sim_zero["pending_reduce_only_events"]
    )

    # 3. BTC hedge MUST track confirmed residual MSTR exposure (NOT unwound to 0.0!)
    assert abs(w_btc_zero) > 0.02
    assert w_btc_zero * w_mstr_zero < 0.0
    assert abs(sim_zero["realized_net_btc_beta_series"][open_idx + 1]) < 1e-6

    # 4. Full slice through open_idx + 2 (executable depth resumes -> real fill closes MSTR & unwinds BTC!)
    sim_resume = simulate_hip3_weekend_arb({"MSTR": mstr_bars}, cfg=cfg)
    assert sim_resume["executed_weights_history"][open_idx + 1]["MSTR"] == pytest.approx(w_mstr_open, abs=1e-9)
    assert sim_resume["executed_weights_history"][open_idx + 2]["MSTR"] == 0.0
    assert sim_resume["executed_weights_history"][open_idx + 2]["BTC_HEDGE"] == 0.0
    assert sim_resume["pending_reduce_only_intents"] == {}
    assert abs(sim_resume["realized_net_btc_beta_series"][open_idx + 2]) < 1e-9
    # Strict RFC-8259 JSON check
    encoded = dumps_strict_json(sim_resume)
    assert "NaN" not in encoded and "Infinity" not in encoded
