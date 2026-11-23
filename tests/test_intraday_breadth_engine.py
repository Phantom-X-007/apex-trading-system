"""Comprehensive offline verification suite for APEX Wave 13 Engine #3:
Intraday High-Breadth Multi-Timeframe (5m/15m/1h) Alpha Engine.

Covers:
  1. Constitutional safety invariants (PAPER_SHADOW_ONLY, live_order_capable=False,
     PermissionError on live=True, pure stdlib AST verification).
  2. Mandatory bit-for-bit lookahead shuffling & truncation proofs across ALL 4
     sub-signals, the combined signal stream, AND the portfolio simulator at
     multiple prefix cutpoints `t`.
  3. Cost-gate & turnover deadband proofs (tiny edge < round-trip cost yields
     zero trades; tiny delta < min_rebalance_delta holds without churning).
  4. Hard Hawkes accelerating-contagion veto proof (`contagion_slope > 0` OR
     `hawkes_score >= 0.75` strictly returns `0.0` on overshoot rebound).
  5. Latency-staleness, unclosed-bar, unarrived-data, crossed-book, NaN/Inf,
     and non-monotonic timestamp (`UNKNOWN_TIMESTAMP_HALT`) fail-closed proofs.
  6. Multi-timeframe & settlement-window mechanics (15m/1h/4h breakout confluence,
     hourly vs 8h funding boundary normalization, >= 1 bar execution lag, no mid
     fills, tick/lot rounding, $10 minimum notional, depth-capped partial fills).
  7. Institutional benchmark proofs: 1.0x-3.0x cost stress monotonicity,
     $100k -> $250M Almgren-Chriss capacity decay, Purged Walk-Forward OOS with
     embargo gap, Bailey-Lopez de Prado DSR (N=320, FIRM_SR_SD=0.91), CSCV PBO,
     Grinold effective breadth BR, all 7 crypto crises, and strict RFC-8259
     `allow_nan=False` JSON validation.
"""
from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import random
import sys
from typing import List

import pytest

from apex.alpha import intraday_breadth_engine as ibe
from apex.alpha.intraday_breadth_engine import (
    CANDIDATE_STATUS,
    DEFAULT_AUM_TIERS_USD,
    DEFAULT_COST_STRESS_MULTS,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    LIVE_ORDER_CAPABLE,
    SEVEN_CRYPTO_CRISES,
    SUBSIGNAL_NAMES,
    IntradayBar,
    IntradayBreadthConfig,
    annualize_funding_rate,
    build_intraday_breadth_summary,
    combine_intraday_signals_causal,
    compute_almgren_chriss_capacity_curve,
    compute_cscv_pbo,
    compute_deflated_sharpe_stats,
    dumps_strict_json,
    enforce_paper_shadow_only,
    live_order_capable,
    make_synthetic_intraday_series,
    round_to_lot,
    round_to_tick,
    run_cost_stress_sweep,
    run_lookahead_shuffling_audit,
    run_purged_walk_forward_oos,
    run_seven_crisis_intraday_stress,
    score_funding_boundary_reversion_causal,
    score_intraday_breakout_causal,
    score_intraday_overshoot_causal,
    score_lead_lag_impulse_causal,
    simulate_intraday_breadth_engine,
)
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# Helpers for deterministic bar construction
# ---------------------------------------------------------------------------
def _make_bar(
    idx: int,
    px: float = 3_000.0,
    open_px: float | None = None,
    bar_duration_ms: int = 300_000,
    base_ts_ms: int = 1_761_955_200_000,
    spread_bp: float = 3.0,
    volume_usd: float = 1_200_000.0,
    bid_depth_usd: float = 200_000.0,
    ask_depth_usd: float = 200_000.0,
    ref_px: float | None = None,
    ref_latency_ms: int = 200,
    arrival_delay_ms: int = 150,
    funding_rate_1h: float = 0.0000125,
    funding_interval_h: int = 1,
    liquidation_usd: float = 10_000.0,
    signed_liq_imbalance: float = 0.0,
    hawkes_score: float = 0.10,
    contagion_slope: float = -0.01,
    decision_ts_ms: int | None = None,
) -> IntradayBar:
    o_px = px if open_px is None else open_px
    hi = max(o_px, px) * 1.0005
    lo = min(o_px, px) * 0.9995
    hs = (spread_bp * 1e-4) * 0.5
    ev_open = base_ts_ms + idx * bar_duration_ms
    ev_close = ev_open + bar_duration_ms
    return IntradayBar(
        bar_open_ts_ms=ev_open,
        bar_duration_ms=bar_duration_ms,
        arrival_ts_ms=ev_close + arrival_delay_ms,
        symbol="ETH",
        open_px=o_px,
        high_px=hi,
        low_px=lo,
        close_px=px,
        bid_px=px * (1.0 - hs),
        ask_px=px * (1.0 + hs),
        volume_usd=volume_usd,
        bid_depth_usd=bid_depth_usd,
        ask_depth_usd=ask_depth_usd,
        ref_venue_close_px=(px if ref_px is None else ref_px),
        ref_venue_event_ts_ms=ev_close - ref_latency_ms,
        ref_venue_arrival_ts_ms=ev_close,
        funding_rate_1h=funding_rate_1h,
        funding_interval_h=funding_interval_h,
        liquidation_usd=liquidation_usd,
        signed_liq_imbalance=signed_liq_imbalance,
        hawkes_score=hawkes_score,
        contagion_slope=contagion_slope,
        decision_ts_ms=decision_ts_ms,
    )


# ---------------------------------------------------------------------------
# 1. Constitutional Safety, Purity & Live Execution Refusal
# ---------------------------------------------------------------------------
def test_constitutional_safety_constants_and_live_permission_error() -> None:
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert FEE_SCHEDULE_VERIFIED is False
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert math.isclose(FIRM_SR_SD, 0.91)

    with pytest.raises(PermissionError):
        enforce_paper_shadow_only(live=True)

    with pytest.raises(PermissionError):
        IntradayBreadthConfig(live_order_capable=True)

    with pytest.raises(PermissionError):
        IntradayBreadthConfig(execution_mode="LIVE_MAINNET")

    bars = make_synthetic_intraday_series(n_bars=160, seed=11)
    with pytest.raises(PermissionError):
        simulate_intraday_breadth_engine(bars, live=True)

    with pytest.raises(PermissionError):
        build_intraday_breadth_summary(starting_capital_usd=200_000.0, bars=bars, live=True)


def test_pure_stdlib_only_no_network_or_file_io() -> None:
    src_path = Path(ibe.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    stdlib_names = set(getattr(sys, "stdlib_module_names", set())) | {"__future__"}
    forbidden_io = {
        "os", "pathlib", "urllib", "http", "socket", "requests", "httpx", "aiohttp",
        "subprocess", "shutil", "tempfile", "pickle", "marshal", "sqlite3",
        "ccxt", "web3", "eth_account", "hyperliquid", "numpy", "pandas",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"non-stdlib import: {alias.name}"
                assert top not in forbidden_io, f"forbidden I/O/network/dep import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            top = node.module.split(".")[0]
            assert top in stdlib_names, f"non-stdlib import-from: {node.module}"
            assert top not in forbidden_io, f"forbidden I/O/network/dep import-from: {node.module}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"open", "eval", "exec"}, f"forbidden builtin call: {node.func.id}"


# ---------------------------------------------------------------------------
# 2. Mandatory Bit-For-Bit Lookahead Shuffling Proof (All 4 Signals + Simulator)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("cutoff", [60, 140, 230, 310])
def test_bit_for_bit_lookahead_shuffling_all_subsignals_and_simulator(cutoff: int) -> None:
    bars = make_synthetic_intraday_series(n_bars=400, seed=20261122)
    cfg = IntradayBreadthConfig()

    audit = run_lookahead_shuffling_audit(bars, cfg=cfg, cutoffs=(cutoff,), seed=9911 + cutoff)
    assert audit["passed"] is True
    assert audit["cutoffs_checked"] == 1
    rep = audit["reports"][0]
    assert rep["cutoff_idx"] == cutoff
    assert rep["checked_prefix_bars"] == cutoff + 1
    for key, count in rep["mismatches"].items():
        assert count == 0, f"Lookahead leak detected in {key} at cutoff={cutoff}: {count} mismatches"


def test_lookahead_shuffling_multi_timeframe_15m_bars() -> None:
    bars_15m = make_synthetic_intraday_series(n_bars=240, bar_duration_ms=900_000, seed=77)
    audit = run_lookahead_shuffling_audit(bars_15m, cutoffs=(70, 150), seed=77)
    assert audit["passed"] is True
    for rep in audit["reports"]:
        assert all(v == 0 for v in rep["mismatches"].values())


# ---------------------------------------------------------------------------
# 3. Cost-Gate & Turnover Deadband Proofs
# ---------------------------------------------------------------------------
def test_cost_gate_blocks_tiny_edge_below_round_trip_cost() -> None:
    # Quiet low-vol tape where any micro-wiggle has expected edge << round-trip cost (11.4+ bp)
    rng = random.Random(101)
    px = 3_000.0
    bars: List[IntradayBar] = []
    for t in range(120):
        ret = rng.gauss(0.0, 0.00018)  # ~1.8 bp bar vol -> tiny edge
        o_px = px
        c_px = px * (1.0 + ret)
        bars.append(
            _make_bar(
                idx=t,
                px=c_px,
                open_px=o_px,
                spread_bp=6.0,         # 6 bp full spread (3 bp half-spread)
                ref_px=c_px * (1.0 + rng.gauss(0.0, 0.00005)),
                funding_rate_1h=0.00001,
            )
        )
        px = c_px

    cfg = IntradayBreadthConfig(taker_fee_bp=4.5, edge_to_cost_ratio=1.35)
    comb = combine_intraday_signals_causal(bars, cfg)
    sim = simulate_intraday_breadth_engine(bars, cfg)

    assert sim["total_trades"] == 0
    assert sim["total_turnover"] == 0.0
    assert all(abs(w) < 1e-12 for w in sim["executed_weights"])
    assert all(abs(s.target_weight) < 1e-12 for s in comb)


def test_turnover_deadband_holds_position_against_small_deltas() -> None:
    bars = make_synthetic_intraday_series(n_bars=320, seed=2026)
    cfg_no_band = IntradayBreadthConfig(min_rebalance_delta=0.0)
    cfg_banded = IntradayBreadthConfig(min_rebalance_delta=0.22)

    sim_no_band = simulate_intraday_breadth_engine(bars, cfg_no_band)
    sim_banded = simulate_intraday_breadth_engine(bars, cfg_banded)

    assert sim_banded["signals_summary"]["deadband_held_bars"] > 0
    assert sim_banded["total_trades"] <= sim_no_band["total_trades"]
    assert sim_banded["total_turnover"] <= sim_no_band["total_turnover"] + 1e-9


# ---------------------------------------------------------------------------
# 4. Hard Hawkes Accelerating-Contagion Veto Proof (Never Catch a Falling Knife)
# ---------------------------------------------------------------------------
def test_hawkes_accelerating_contagion_strictly_vetoes_overshoot_signal() -> None:
    # Build warmup + sharp forced-liquidation crash with accelerating Hawkes contagion,
    # followed by an exhaustion bar where contagion decelerates and book replenishes.
    bars: List[IntradayBar] = []
    px = 3_000.0
    for t in range(30):
        o_px = px
        c_px = px * (1.0 + (0.0004 if t % 2 == 0 else -0.0004))
        bars.append(_make_bar(idx=t, px=c_px, open_px=o_px, volume_usd=1_000_000.0))
        px = c_px

    # Bar 30: massive forced long liquidation crash, contagion_slope > 0 (accelerating -> VETO!)
    o30 = px
    c30 = px * 0.972
    bars.append(
        _make_bar(
            idx=30, px=c30, open_px=o30, spread_bp=8.0, volume_usd=4_500_000.0,
            bid_depth_usd=300_000.0, ask_depth_usd=150_000.0,
            liquidation_usd=1_400_000.0, signed_liq_imbalance=-0.95,
            hawkes_score=0.55, contagion_slope=0.08,  # slope > 0 -> MUST VETO!
        )
    )
    px = c30

    # Bar 31: hawkes_score >= 0.75 even with flat/negative slope -> MUST VETO!
    o31 = px
    c31 = px * 0.992
    bars.append(
        _make_bar(
            idx=31, px=c31, open_px=o31, spread_bp=7.0, volume_usd=2_500_000.0,
            bid_depth_usd=300_000.0, ask_depth_usd=150_000.0,
            liquidation_usd=800_000.0, signed_liq_imbalance=-0.90,
            hawkes_score=0.75, contagion_slope=-0.04,  # hawkes >= 0.75 -> MUST VETO!
        )
    )
    px = c31

    # Bar 32: exhaustion confirmed (hawkes < 0.75, slope < 0, bids replenished) -> LONG REBOUND FIRES!
    o32 = px
    c32 = px * 0.998
    bars.append(
        _make_bar(
            idx=32, px=c32, open_px=o32, spread_bp=6.0, volume_usd=1_600_000.0,
            bid_depth_usd=310_000.0, ask_depth_usd=150_000.0,
            liquidation_usd=220_000.0, signed_liq_imbalance=-0.85,
            hawkes_score=0.35, contagion_slope=-0.12,
        )
    )

    readings = score_intraday_overshoot_causal(bars)
    # Bar 30 vetoed by contagion_slope > 0
    assert readings[30].score == 0.0
    assert readings[30].expected_edge_bp == 0.0
    assert readings[30].veto_reason == "HAWKES_CONTAGION_VETO"
    # Bar 31 vetoed by hawkes_score >= 0.75
    assert readings[31].score == 0.0
    assert readings[31].expected_edge_bp == 0.0
    assert readings[31].veto_reason == "HAWKES_CONTAGION_VETO"
    # Bar 32 fires clean long rebound (> 0)
    assert readings[32].score > 0.0
    assert readings[32].expected_edge_bp > 15.0
    assert readings[32].veto_reason == "OK"


# ---------------------------------------------------------------------------
# 5. Latency Staleness, NaN/Inf, Unclosed Bar & Non-Monotonic Timestamp Fail-Closed
# ---------------------------------------------------------------------------
def test_lead_lag_latency_staleness_and_unarrived_fail_closed() -> None:
    bars: List[IntradayBar] = []
    px = 3_000.0
    for t in range(18):
        bars.append(_make_bar(idx=t, px=px, ref_px=px, ref_latency_ms=150))

    # Bar 18: fresh reference jump (+0.6%) with low latency (150ms) -> strong positive impulse
    bars.append(_make_bar(idx=18, px=px, ref_px=px * 1.006, ref_latency_ms=150))
    # Bar 19: huge reference jump (+0.8%) but STALE latency (6_500ms > 4_000ms) -> fail-closed 0.0!
    bars.append(_make_bar(idx=19, px=px, ref_px=px * 1.008, ref_latency_ms=6_500))
    # Bar 20: unarrived reference tick (ref_arrival > decision_ts) -> fail-closed 0.0!
    b20 = _make_bar(idx=20, px=px, ref_px=px * 1.009, ref_latency_ms=200, arrival_delay_ms=150)
    ev20_close = b20.bar_close_ts_ms
    bars.append(
        IntradayBar(
            **{
                **b20.__dict__,
                "ref_venue_event_ts_ms": ev20_close,
                "ref_venue_arrival_ts_ms": ev20_close + 500,
                "decision_ts_ms": ev20_close + 200,
            }
        )
    )

    readings = score_lead_lag_impulse_causal(bars)
    assert readings[18].score > 0.0
    assert readings[18].expected_edge_bp > 0.0
    assert readings[18].valid is True

    assert readings[19].score == 0.0
    assert readings[19].expected_edge_bp == 0.0
    assert readings[19].valid is False
    assert readings[19].veto_reason == "REJECT_LATENCY_STALE"

    assert readings[20].score == 0.0
    assert readings[20].expected_edge_bp == 0.0
    assert readings[20].valid is False
    assert readings[20].veto_reason == "REJECT_REF_UNARRIVED"


def test_nan_inf_crossed_book_unclosed_and_non_monotonic_timestamp_fail_closed() -> None:
    base = make_synthetic_intraday_series(n_bars=80, seed=55)

    # Inject corrupted bars: NaN close, +Inf volume, crossed book, unclosed bar, non-monotonic timestamp
    corrupted = list(base)
    b30 = corrupted[30]
    corrupted[30] = IntradayBar(**{**b30.__dict__, "close_px": float("nan")})
    b35 = corrupted[35]
    corrupted[35] = IntradayBar(**{**b35.__dict__, "volume_usd": float("inf")})
    b40 = corrupted[40]
    corrupted[40] = IntradayBar(**{**b40.__dict__, "bid_px": b40.ask_px + 1.0})
    b45 = corrupted[45]
    corrupted[45] = IntradayBar(**{**b45.__dict__, "arrival_ts_ms": b45.bar_open_ts_ms + 10_000})  # < bar_close_ts_ms
    b55 = corrupted[55]
    corrupted[55] = IntradayBar(**{**b55.__dict__, "bar_open_ts_ms": corrupted[54].bar_open_ts_ms})  # non-monotonic!

    for scorer in (
        score_intraday_breakout_causal,
        score_lead_lag_impulse_causal,
        score_funding_boundary_reversion_causal,
        score_intraday_overshoot_causal,
    ):
        res = scorer(corrupted)
        for bad_idx in (30, 35, 40, 45, 55):
            assert res[bad_idx].valid is False
            assert res[bad_idx].score == 0.0
            assert res[bad_idx].expected_edge_bp == 0.0
            assert math.isfinite(res[bad_idx].score)
        assert res[55].veto_reason == "UNKNOWN_TIMESTAMP_HALT"

    comb = combine_intraday_signals_causal(corrupted)
    assert comb[55].halted is True
    assert comb[55].status == "UNKNOWN_TIMESTAMP_HALT"
    assert comb[55].target_weight == 0.0
    # Sticky UNKNOWN_TIMESTAMP_HALT stays flat on all subsequent bars
    for idx in range(55, len(corrupted)):
        assert comb[idx].halted is True
        assert comb[idx].target_weight == 0.0

    sim = simulate_intraday_breadth_engine(corrupted)
    # All returns & equity remain finite and strict RFC-8259 JSON serializable
    encoded = dumps_strict_json(sim)
    assert "NaN" not in encoded and "Infinity" not in encoded
    # Finding H5(a): duplicate timestamp on bar 55 MUST produce zero execution (no phantom close
    # with missing execution price), and bar 56 (first valid monotonic bar) flattens cleanly to 0.0!
    assert sim["open_exec_deltas"][55] == 0.0
    assert sim["open_exec_prices"][55] is None
    assert sim["executed_weights"][55] == sim["executed_weights"][54]
    assert sim["executed_weights"][56] == 0.0
    assert all(w == 0.0 for w in sim["executed_weights"][56:])


# ---------------------------------------------------------------------------
# 6. Funding Boundary Window, Multi-Timeframe Breakout & Execution Realism
# ---------------------------------------------------------------------------
def test_funding_boundary_window_pre_and_post_settlement_and_8h_normalization() -> None:
    assert math.isclose(annualize_funding_rate(0.0001, 1), 0.0001 * 24.0 * 365.0)
    assert math.isclose(annualize_funding_rate(0.0008, 8), 0.0001 * 24.0 * 365.0)
    with pytest.raises(ValueError):
        annualize_funding_rate(0.0001, 3)

    # 2 hours of 5m bars starting at 00:00 UTC with extreme positive funding (+0.00012 / 1h ~ 105% ann)
    bars: List[IntradayBar] = []
    px = 3_000.0
    for t in range(24):
        ev_close_min = (((t + 1) * 5) % 60)
        # Pre-settlement selloff at HH:50-HH:55, then stabilization at HH:00
        if 50 <= ev_close_min <= 59:
            px *= 0.9985
        elif ev_close_min == 0:
            px *= 0.9990
        bars.append(_make_bar(idx=t, px=px, funding_rate_1h=0.00012, funding_interval_h=1))

    readings = score_funding_boundary_reversion_causal(bars)
    # Bar 5 closes at 00:30 UTC -> strictly outside settlement window -> 0.0
    assert readings[5].score == 0.0
    assert readings[5].veto_reason == "OUTSIDE_SETTLEMENT_WINDOW"
    # Bar 9 closes at 00:50 UTC -> pre-settlement -> short crowded longs (< 0)
    assert readings[9].score < 0.0
    assert readings[9].expected_edge_bp > 10.0
    # Bar 11 closes at 01:00 UTC (post-settlement snapback after pre-settlement dip) -> long (> 0)
    assert readings[11].score > 0.0
    assert readings[11].expected_edge_bp > 0.0


def test_execution_realism_rounding_min_order_and_no_mid_fills() -> None:
    assert round_to_tick(3000.001, 0.01, "buy") == 3000.01
    assert round_to_tick(3000.009, 0.01, "sell") == 3000.00
    assert round_to_lot(1.2349, 0.001) == 1.234

    bars = make_synthetic_intraday_series(n_bars=400, seed=20261122)
    sim = simulate_intraday_breadth_engine(bars, starting_capital_usd=200_000.0)
    assert sim["total_trades"] > 0
    # Spread, fee, and slippage MUST all be strictly positive whenever trades execute (no mid fills!)
    cb = sim["cost_breakdown"]
    assert cb["spread_cost"] > 0.0
    assert cb["fee_cost"] > 0.0
    assert cb["slippage_cost"] > 0.0
    assert math.isclose(cb["total_exec_cost"], cb["spread_cost"] + cb["fee_cost"] + cb["slippage_cost"], rel_tol=1e-6)

    # Verify $10 minimum notional rejection when capital is tiny ($5)
    sim_tiny = simulate_intraday_breadth_engine(bars, starting_capital_usd=5.0)
    assert sim_tiny["rejected_orders"] > 0
    assert sim_tiny["total_trades"] == 0


# ---------------------------------------------------------------------------
# 7. Institutional Benchmarks: 1.0x-3.0x Cost Stress, $100k-$250M Capacity,
#    Purged Walk-Forward OOS, DSR, CSCV PBO, 7 Crises & RFC-8259 Summary
# ---------------------------------------------------------------------------
def test_cost_stress_monotonicity_and_aum_capacity_decay() -> None:
    bars = make_synthetic_intraday_series(n_bars=720, seed=20261122)
    cfg = IntradayBreadthConfig()

    stress = run_cost_stress_sweep(bars, cfg=cfg, multipliers=DEFAULT_COST_STRESS_MULTS)
    assert stress["multipliers"] == [1.0, 1.5, 2.0, 3.0]
    assert stress["monotonic_cost_increase"] is True
    assert stress["monotonic_sharpe_decay"] is True
    rows = stress["rows"]
    assert rows[0]["total_exec_cost"] < rows[-1]["total_exec_cost"]
    assert rows[0]["final_equity_usd"] > rows[-1]["final_equity_usd"]

    sim = simulate_intraday_breadth_engine(bars, cfg=cfg)
    cap = compute_almgren_chriss_capacity_curve(sim, cfg=cfg, aum_tiers_usd=DEFAULT_AUM_TIERS_USD)
    assert cap["points"][0]["aum_usd"] == 100_000.0
    assert cap["points"][-1]["aum_usd"] == 250_000_000.0
    assert cap["monotonic_impact_increase"] is True
    assert cap["monotonic_sharpe_decay"] is True
    assert cap["points"][-1]["market_impact_bp"] > cap["points"][0]["market_impact_bp"]
    assert cap["points"][-1]["net_sharpe"] < cap["points"][0]["net_sharpe"]


def test_dsr_mathematical_properties_and_cscv_pbo_and_pwf_oos() -> None:
    # DSR monotonicity: more trials lowers DSR; higher drift raises DSR
    rng = random.Random(2026)
    rets = [0.0018 + rng.gauss(0.0, 0.008) for _ in range(365)]
    s_low_n = compute_deflated_sharpe_stats(rets, periods_per_year=365.0, trials=10, sr_sd=FIRM_SR_SD)
    s_firm_n = compute_deflated_sharpe_stats(rets, periods_per_year=365.0, trials=FIRM_REGISTRY_TRIALS, sr_sd=FIRM_SR_SD)
    assert 0.0 <= s_firm_n["dsr"] <= s_low_n["dsr"] <= 1.0
    assert s_firm_n["sr_star_annualized"] > s_low_n["sr_star_annualized"] > 0.0

    bars = make_synthetic_intraday_series(n_bars=480, seed=20261122)
    pwf = run_purged_walk_forward_oos(bars, n_splits=4, purge_bars=12, embargo_bars=12)
    assert pwf["n_splits"] >= 3
    assert pwf["purge_bars"] == 12
    assert pwf["embargo_bars"] == 12
    for fold in pwf["folds"]:
        # Verify explicit purge + embargo gap strictly separates train_end and test_start
        assert fold["test_range"][0] - fold["train_range"][1] == 24

    pbo = compute_cscv_pbo(
        {
            "cand_a": [0.0004 + rng.gauss(0.0, 0.002) for _ in range(160)],
            "cand_b": [0.0001 + rng.gauss(0.0, 0.002) for _ in range(160)],
            "cand_c": [-0.0002 + rng.gauss(0.0, 0.002) for _ in range(160)],
        },
        n_blocks=8,
        periods_per_year=365.0,
    )
    assert 0.0 <= pbo["pbo"] <= 1.0
    assert pbo["n_cscv_splits"] == 70


def test_seven_historical_crypto_crises_stress_and_hawkes_protection() -> None:
    stress = run_seven_crisis_intraday_stress(starting_capital_usd=200_000.0, survival_dd_limit=0.15)
    assert stress["crisis_count"] == 7
    periods = [s["period"] for s in stress["scenarios"]]
    assert periods == ["2020-03", "2021-05", "2022-05", "2022-11", "2023-03", "2024-08", "2025-10"]
    assert stress["all_crises_survived"] is True
    for sc in stress["scenarios"]:
        assert sc["hawkes_veto_bars"] >= 10, f"Hawkes veto did not fire on {sc['crisis_id']}"
        assert sc["engine_max_drawdown"] <= 0.15


def test_build_intraday_breadth_summary_full_contract_and_strict_rfc8259_json() -> None:
    summary = build_intraday_breadth_summary(starting_capital_usd=200_000.0)

    # Strict RFC-8259 JSON round-trip check (allow_nan=False)
    raw = json.dumps(summary, allow_nan=False, sort_keys=True)
    assert "NaN" not in raw and "Infinity" not in raw
    decoded = json.loads(raw)
    assert decoded["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert decoded["live_order_capable"] is False
    assert decoded["candidate_status"] == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert decoded["fee_schedule_verified"] is False
    assert decoded["firm_registry_trials"] == REGISTRY_TRIALS
    assert math.isclose(decoded["firm_sr_sd"], 0.91)
    assert decoded["starting_capital_usd"] == 200_000.0
    assert len(decoded["payload_sha256"]) == 64

    # All 4 orthogonal sub-signals active & low average pairwise correlation
    for name in SUBSIGNAL_NAMES:
        assert decoded["sub_signals"][name]["active_bars"] > 0
    assert decoded["sub_signal_orthogonality"]["avg_abs_pairwise_corr"] < 0.35

    # Breadth expansion diagnostic (> daily 1x/day cadence)
    bd = decoded["breadth_diagnostics"]
    assert bd["effective_breadth_annual"] > 365.0
    assert bd["breadth_multiplier_vs_daily"] > 1.0
    assert bd["signal_enb"] > 1.5

    # Benchmark sections complete & passing
    assert decoded["lookahead_audit"]["passed"] is True
    assert decoded["cost_stress_sweep"]["monotonic_cost_increase"] is True
    assert decoded["cost_stress_sweep"]["monotonic_sharpe_decay"] is True
    assert decoded["aum_capacity_scaling"]["monotonic_impact_increase"] is True
    assert decoded["aum_capacity_scaling"]["monotonic_sharpe_decay"] is True
    assert decoded["seven_crisis_stress"]["crisis_count"] == 7
    assert decoded["seven_crisis_stress"]["all_crises_survived"] is True
    assert decoded["purged_walk_forward_oos"]["n_splits"] >= 3
    assert 0.0 <= decoded["cscv_pbo"]["pbo"] <= 1.0
    assert 0.0 <= decoded["net_metrics"]["dsr"] <= 1.0


# ---------------------------------------------------------------------------
# 8. Standalone Audit Regression Tests (Finding #6)
# ---------------------------------------------------------------------------
def _make_timely_impulse_bars(n_warmup: int = 24, tail_bars: int = 5) -> List[IntradayBar]:
    """Build bars with arrival_delay_ms=0 (so bar k arrives AT bar k+1 open) and a strong
    lead-lag impulse on bar `n_warmup` that triggers a clear opening buy on bar `n_warmup + 1`."""
    bars: List[IntradayBar] = []
    px = 3_000.0
    for i in range(n_warmup):
        step = 1.0 + (0.0003 if i % 2 == 0 else -0.0003)
        c_px = px * step
        bars.append(
            _make_bar(
                idx=i,
                px=c_px,
                open_px=px,
                spread_bp=3.0,
                bid_depth_usd=300_000.0,
                ask_depth_usd=300_000.0,
                ref_px=c_px,
                ref_latency_ms=100,
                arrival_delay_ms=0,
            )
        )
        px = c_px
    # Signal bar at idx = n_warmup: strong +1.2% Binance lead impulse -> LONG target!
    bars.append(
        _make_bar(
            idx=n_warmup,
            px=px,
            open_px=px,
            spread_bp=3.0,
            bid_depth_usd=300_000.0,
            ask_depth_usd=300_000.0,
            ref_px=px * 1.012,
            ref_latency_ms=100,
            arrival_delay_ms=0,
        )
    )
    # Bar n_warmup + 1..tail_bars: follower catches up gently while ref stays anchored at new level
    ref_after = px * 1.012
    for j in range(1, tail_bars + 1):
        bars.append(
            _make_bar(
                idx=n_warmup + j,
                px=px * (1.0 + 0.002 * j),
                open_px=px * (1.0 + 0.002 * (j - 1)),
                spread_bp=3.0,
                bid_depth_usd=300_000.0,
                ask_depth_usd=300_000.0,
                ref_px=ref_after,
                ref_latency_ms=100,
                arrival_delay_ms=0,
            )
        )
    return bars


def test_regression_finding6_open_fill_invariant_to_current_bar_close_bbo_depth_and_validity() -> None:
    cfg = IntradayBreadthConfig(edge_to_cost_ratio=1.1, min_rebalance_delta=0.05)
    base_bars = _make_timely_impulse_bars(n_warmup=24, tail_bars=4)
    exec_idx = 25  # Bar `t` whose open executes signal from bar 24

    base_sim = simulate_intraday_breadth_engine(base_bars, cfg=cfg, starting_capital_usd=200_000.0)
    base_px = base_sim["open_exec_prices"][exec_idx]
    base_delta = base_sim["open_exec_deltas"][exec_idx]
    base_w = base_sim["executed_weights"][exec_idx]
    assert base_px is not None and base_px > 0.0
    assert base_delta > 0.0
    assert base_w > 0.0
    assert base_sim["open_exec_signal_indices"][exec_idx] == 24

    b_t = base_bars[exec_idx]
    mutations = [
        # (1) Huge close rally + blown-out closing spread (600 bp) + collapsed closing depth ($10)
        IntradayBar(
            **{
                **b_t.__dict__,
                "close_px": b_t.open_px * 1.12,
                "high_px": b_t.open_px * 1.15,
                "bid_px": b_t.open_px * 1.12 * 0.97,
                "ask_px": b_t.open_px * 1.12 * 1.03,
                "bid_depth_usd": 10.0,
                "ask_depth_usd": 10.0,
                "volume_usd": 0.0,
            }
        ),
        # (2) Huge close crash + zero closing depth
        IntradayBar(
            **{
                **b_t.__dict__,
                "close_px": b_t.open_px * 0.88,
                "low_px": b_t.open_px * 0.85,
                "bid_px": b_t.open_px * 0.88 * 0.98,
                "ask_px": b_t.open_px * 0.88 * 1.02,
                "bid_depth_usd": 0.0,
                "ask_depth_usd": 0.0,
            }
        ),
        # (3) Corrupt closing price (NaN) -> bar t close is invalid, yet bar t OPEN fill MUST NOT change!
        IntradayBar(**{**b_t.__dict__, "close_px": float("nan")}),
        # (4) Crossed closing book -> bar t close is invalid, yet bar t OPEN fill MUST NOT change!
        IntradayBar(**{**b_t.__dict__, "bid_px": b_t.ask_px + 5.0}),
    ]

    for m_idx, mut_bar in enumerate(mutations):
        mut_bars = list(base_bars)
        mut_bars[exec_idx] = mut_bar
        mut_sim = simulate_intraday_breadth_engine(mut_bars, cfg=cfg, starting_capital_usd=200_000.0)
        assert mut_sim["open_exec_prices"][exec_idx] == base_px, f"mutation {m_idx} altered opening fill price!"
        assert mut_sim["open_exec_deltas"][exec_idx] == base_delta, f"mutation {m_idx} altered opening filled qty!"
        assert mut_sim["executed_weights"][exec_idx] == base_w, f"mutation {m_idx} altered post-open weight!"


def test_regression_finding6_signal_arriving_after_bar_open_does_not_fill_at_that_open() -> None:
    cfg = IntradayBreadthConfig(edge_to_cost_ratio=1.1, min_rebalance_delta=0.05)
    timely_bars = _make_timely_impulse_bars(n_warmup=24, tail_bars=5)
    sig_idx = 24
    next_idx = 25

    # 1. Timely arrival: bars[24].arrival_ts_ms == bars[25].bar_open_ts_ms -> fills at bar 25 open
    sim_timely = simulate_intraday_breadth_engine(timely_bars, cfg=cfg, starting_capital_usd=200_000.0)
    assert sim_timely["open_exec_deltas"][next_idx] > 0.0
    assert sim_timely["open_exec_signal_indices"][next_idx] == sig_idx

    # 2. Late arrival (500 ms AFTER bar 25 open): MUST NOT fill at bar 25 open;
    #    defers cleanly to bar 26 open (first bar with open_ts >= sig_arrival_ts_ms)!
    #    Also delay bar 25's arrival by 500 ms so bar 24's deferred signal is the exact
    #    most-recent arrived signal at bar 26 open (not superseded by bar 25).
    late_1 = list(timely_bars)
    b24 = late_1[sig_idx]
    b25 = late_1[next_idx]
    late_1[sig_idx] = IntradayBar(**{**b24.__dict__, "arrival_ts_ms": late_1[next_idx].bar_open_ts_ms + 500})
    late_1[next_idx] = IntradayBar(**{**b25.__dict__, "arrival_ts_ms": late_1[next_idx + 1].bar_open_ts_ms + 500})
    sim_late_1 = simulate_intraday_breadth_engine(late_1, cfg=cfg, starting_capital_usd=200_000.0)
    assert sim_late_1["open_exec_deltas"][next_idx] == 0.0
    assert sim_late_1["executed_weights"][next_idx] == 0.0
    assert sim_late_1["open_exec_prices"][next_idx] is None
    assert sim_late_1["deferred_late_signals"] >= 1
    # Verify signal from bar 24 did not execute early and executes cleanly at bar 26 open
    assert sim_late_1["open_exec_deltas"][next_idx + 1] > 0.0
    assert sim_late_1["open_exec_signal_indices"][next_idx + 1] == sig_idx

    # 3. Very late arrival (arrives AFTER bar 26 open too, within staleness window using explicit decision_ts):
    #    Pass precomputed signals directly with signal_arrival_ts_ms after bar 26 open -> defers to bar 27!
    sigs_base = combine_intraday_signals_causal(timely_bars, cfg)
    sigs_very_late = list(sigs_base)
    s24 = sigs_very_late[sig_idx]
    sigs_very_late[sig_idx] = ibe.CombinedIntradaySignal(
        **{**s24.__dict__, "signal_arrival_ts_ms": timely_bars[next_idx + 1].bar_open_ts_ms + 1_000}
    )
    # Keep bars 25 & 26 flat so bar 24's signal isn't superseded before bar 27
    for k in (25, 26):
        sk = sigs_very_late[k]
        sigs_very_late[k] = ibe.CombinedIntradaySignal(
            **{**sk.__dict__, "signal_arrival_ts_ms": timely_bars[next_idx + 2].bar_open_ts_ms + 5_000}
        )
    sim_very_late = simulate_intraday_breadth_engine(
        timely_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=sigs_very_late
    )
    assert sim_very_late["open_exec_deltas"][25] == 0.0
    assert sim_very_late["open_exec_deltas"][26] == 0.0
    assert sim_very_late["open_exec_deltas"][27] > 0.0
    assert sim_very_late["open_exec_signal_indices"][27] == sig_idx


# ---------------------------------------------------------------------------
# 9. Standalone Audit A Clearance Regression Tests (Findings H4 & H5)
# ---------------------------------------------------------------------------
def test_regression_finding_h4_cached_timely_signals_cannot_trade_before_delayed_source_bar_arrives() -> None:
    """Audit A Finding H4: Passing cached signals computed on a timely feed into a simulation
    where bar 24 is delayed by +500 ms past bar 25's open MUST produce zero opening fill at
    bar 25 (matching recomputed signals) and defer until the actual source bar has arrived."""
    cfg = IntradayBreadthConfig(edge_to_cost_ratio=1.1, min_rebalance_delta=0.05)
    timely_bars = _make_timely_impulse_bars(n_warmup=24, tail_bars=5)
    cached_timely_signals = combine_intraday_signals_causal(timely_bars, cfg)

    # Confirm timely feed fills a non-zero long weight (~+0.239076) at bar 25 open
    sim_timely = simulate_intraday_breadth_engine(
        timely_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=cached_timely_signals
    )
    assert sim_timely["open_exec_deltas"][25] > 0.20
    assert sim_timely["executed_weights"][25] > 0.20
    assert sim_timely["open_exec_signal_indices"][25] == 24

    # Delay actual source bar 24 by +500 ms past bar 25 open (and delay bar 25 by +500 ms so
    # bar 24's deferred signal is the active signal at bar 26 open)
    delayed_bars = list(timely_bars)
    b24 = delayed_bars[24]
    b25 = delayed_bars[25]
    delayed_bars[24] = IntradayBar(**{**b24.__dict__, "arrival_ts_ms": b25.bar_open_ts_ms + 500})
    delayed_bars[25] = IntradayBar(**{**b25.__dict__, "arrival_ts_ms": delayed_bars[26].bar_open_ts_ms + 500})

    # Recomputed vs cached timely signals MUST BOTH give strictly ZERO fill at bar 25 open!
    sim_recomputed = simulate_intraday_breadth_engine(delayed_bars, cfg=cfg, starting_capital_usd=200_000.0)
    sim_cached_delayed = simulate_intraday_breadth_engine(
        delayed_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=cached_timely_signals
    )
    for sim_res in (sim_recomputed, sim_cached_delayed):
        assert sim_res["open_exec_deltas"][25] == 0.0
        assert sim_res["executed_weights"][25] == 0.0
        assert sim_res["open_exec_prices"][25] is None
        assert sim_res["deferred_late_signals"] >= 1
        assert sim_res["open_exec_deltas"][26] > 0.0
        assert sim_res["open_exec_signal_indices"][26] == 24

    # Misaligned cached signal identity / timestamps / symbol MUST fail closed with ValueError
    bad_idx_sigs = list(cached_timely_signals)
    bad_idx_sigs[24] = ibe.CombinedIntradaySignal(**{**cached_timely_signals[24].__dict__, "bar_index": 23})
    with pytest.raises(ValueError, match="alignment mismatch"):
        simulate_intraday_breadth_engine(timely_bars, cfg=cfg, precomputed_signals=bad_idx_sigs)

    bad_ts_sigs = list(cached_timely_signals)
    bad_ts_sigs[24] = ibe.CombinedIntradaySignal(
        **{**cached_timely_signals[24].__dict__, "bar_open_ts_ms": timely_bars[23].bar_open_ts_ms}
    )
    with pytest.raises(ValueError, match="bar-timestamp mismatch"):
        simulate_intraday_breadth_engine(timely_bars, cfg=cfg, precomputed_signals=bad_ts_sigs)

    bad_sym_sigs = list(cached_timely_signals)
    bad_sym_sigs[24] = ibe.CombinedIntradaySignal(**{**cached_timely_signals[24].__dict__, "symbol": "SOL"})
    with pytest.raises(ValueError, match="symbol mismatch"):
        simulate_intraday_breadth_engine(timely_bars, cfg=cfg, precomputed_signals=bad_sym_sigs)


def test_regression_finding_h5_full_close_respects_zero_and_partial_opening_depth_and_carries_forward() -> None:
    """Audit A Finding H5: Full closes & reductions MUST respect real executable opening depth
    and lot constraints! Setting opening bid depth to $0 on a long close MUST fill 0 on that bar
    and carry the open position forward with pending reduce-only intent until liquidity arrives."""
    cfg = IntradayBreadthConfig(
        edge_to_cost_ratio=1.1,
        min_rebalance_delta=0.05,
        max_depth_participation=0.25,
    )
    base_bars = _make_timely_impulse_bars(n_warmup=24, tail_bars=5)
    sigs = list(combine_intraday_signals_causal(base_bars, cfg))

    # Verify bar 24 opens a long position (~+0.239076) at bar 25 open
    # Force bar 25..28 signals to target_weight=0.0 (full close requested starting at bar 26 open!)
    for idx in (25, 26, 27, 28):
        sigs[idx] = ibe.CombinedIntradaySignal(
            **{
                **sigs[idx].__dict__,
                "target_weight": 0.0,
                "proposed_weight": 0.0,
                "status": "TIME_EXIT_FLAT",
            }
        )

    # Bar 26: opening bid depth explicitly set to $0.0 (zero executable liquidity to sell!)
    # Bar 27: partial opening bid depth ($40,000 -> 25% participation cap = $10,000 max fill!)
    # Bar 28: ample opening bid depth ($400,000 -> remaining position closes cleanly to 0.0!)
    test_bars = list(base_bars)
    test_bars[26] = IntradayBar(**{**test_bars[26].__dict__, "open_bid_depth_usd": 0.0})
    test_bars[27] = IntradayBar(**{**test_bars[27].__dict__, "open_bid_depth_usd": 40_000.0})
    test_bars[28] = IntradayBar(**{**test_bars[28].__dict__, "open_bid_depth_usd": 400_000.0})

    sim = simulate_intraday_breadth_engine(
        test_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=sigs
    )
    entry_w = sim["executed_weights"][25]
    assert entry_w > 0.20

    # Bar 26 ($0 bid depth): strictly ZERO fill, full long position carried forward!
    assert sim["open_exec_deltas"][26] == 0.0
    assert sim["open_exec_prices"][26] is None
    assert sim["executed_weights"][26] == pytest.approx(entry_w, abs=1e-6)
    assert sim["rejected_orders"] >= 1

    # Bar 27 ($40k bid depth -> $10k participation cap): partial reduction only, remainder carried!
    assert sim["open_exec_deltas"][27] < 0.0
    assert abs(sim["open_exec_deltas"][27]) < entry_w * 0.50
    assert sim["executed_weights"][27] > 0.10
    assert sim["partial_fills"] >= 1

    # Bar 28 ($400k bid depth): pending reduce-only intent finishes closing cleanly to 0.0!
    assert sim["open_exec_deltas"][28] < 0.0
    assert sim["executed_weights"][28] == 0.0
    assert sim["pending_reduce_only"] is False


# ---------------------------------------------------------------------------
# 10. Standalone Audit A2 Clearance Regression Tests (Findings H4 & H5)
# ---------------------------------------------------------------------------
def test_audit_a2_h4_cached_timely_signals_suppressed_when_source_bar_invalid() -> None:
    """Audit A2 Finding H4: When cached/precomputed signals are passed into simulation,
    full source-bar validation (`high_px`, `low_px`, `open_px`, `close_px`, `volume_usd`,
    `low <= high`, etc.) MUST run FIRST — rejecting bar 24 with `high_px = NaN` (or
    inverted `low > high` / non-finite volume) MUST suppress the cached target completely
    (zero fill at bar 25) while keeping the arrival gate intact."""
    cfg = IntradayBreadthConfig(edge_to_cost_ratio=1.1, min_rebalance_delta=0.05)
    timely_bars = _make_timely_impulse_bars(n_warmup=24, tail_bars=5)
    cached_timely_signals = combine_intraday_signals_causal(timely_bars, cfg)

    # Confirm baseline timely feed fills long at bar 25
    sim_ok = simulate_intraday_breadth_engine(
        timely_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=cached_timely_signals
    )
    assert sim_ok["open_exec_deltas"][25] > 0.20
    assert sim_ok["executed_weights"][25] > 0.20

    # Corrupt actual source bar 24 in multiple ways while passing the cached timely signals
    b24 = timely_bars[24]
    corrupt_overrides = [
        {"high_px": float("nan")},
        {"low_px": b24.high_px + 10.0},
        {"volume_usd": float("nan")},
        {"bid_px": b24.ask_px + 5.0},
    ]
    for overrides in corrupt_overrides:
        bad_bars = list(timely_bars)
        bad_bars[24] = IntradayBar(**{**b24.__dict__, **overrides})

        sim_cached = simulate_intraday_breadth_engine(
            bad_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=cached_timely_signals
        )
        sim_recomp = simulate_intraday_breadth_engine(
            bad_bars, cfg=cfg, starting_capital_usd=200_000.0
        )
        for res in (sim_cached, sim_recomp):
            assert res["open_exec_deltas"][25] == 0.0
            assert res["executed_weights"][25] == 0.0
            assert res["open_exec_prices"][25] is None
            dumps_strict_json(res)

    # Arrival gate stays intact alongside source-bar validation: delayed valid bar 24 defers to bar 26
    delayed_bars = list(timely_bars)
    delayed_bars[24] = IntradayBar(**{**b24.__dict__, "arrival_ts_ms": timely_bars[25].bar_open_ts_ms + 500})
    delayed_bars[25] = IntradayBar(
        **{**timely_bars[25].__dict__, "arrival_ts_ms": timely_bars[26].bar_open_ts_ms + 500}
    )
    sim_del = simulate_intraday_breadth_engine(
        delayed_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=cached_timely_signals
    )
    assert sim_del["open_exec_deltas"][25] == 0.0
    assert sim_del["open_exec_deltas"][26] > 0.20


def test_audit_a2_h5_duplicate_ts_sub_min_notional_and_non_overridable_pending_close() -> None:
    """Audit A2 Finding H5 — all 3 sub-cases:
      (a) Duplicate/invalid timestamp while holding a position -> ZERO execution on that bar
          (position preserved, no phantom close with missing execution price), then closes
          cleanly through the standard execution path on the next valid bar;
      (b) $20 bid depth at 25% participation = $5 < $10 min notional -> ZERO partial fill
          (rejected as sub-min-notional, position carried forward);
      (c) Zero-depth close CANNOT be overwritten/superseded by a subsequent opening long OR
          short signal until the pending close actually executes."""
    cfg = IntradayBreadthConfig(
        edge_to_cost_ratio=1.1,
        min_rebalance_delta=0.05,
        max_depth_participation=0.25,
        min_order_usd=10.0,
    )
    base_bars = _make_timely_impulse_bars(n_warmup=24, tail_bars=5)
    base_sigs = list(combine_intraday_signals_causal(base_bars, cfg))

    # --- Sub-case (a): Duplicate timestamp on bar 26 while holding open long from bar 25 ---
    dup_bars = list(base_bars)
    dup_bars[26] = IntradayBar(**{**dup_bars[26].__dict__, "bar_open_ts_ms": dup_bars[25].bar_open_ts_ms})
    sim_dup = simulate_intraday_breadth_engine(dup_bars, cfg=cfg, starting_capital_usd=200_000.0)
    entry_w_dup = sim_dup["executed_weights"][25]
    assert entry_w_dup > 0.20
    # Bar 26 duplicate timestamp: ZERO execution, position preserved, NO missing-price close!
    assert sim_dup["open_exec_deltas"][26] == 0.0
    assert sim_dup["open_exec_prices"][26] is None
    assert sim_dup["executed_weights"][26] == pytest.approx(entry_w_dup, abs=1e-6)
    assert sim_dup["rejected_orders"] >= 1
    # Bar 27 valid monotonic timestamp + ample depth: pending sticky halt flatten executes at real quote!
    assert sim_dup["open_exec_deltas"][27] == pytest.approx(-entry_w_dup, abs=1e-6)
    assert sim_dup["open_exec_prices"][27] is not None and sim_dup["open_exec_prices"][27] > 0.0
    assert sim_dup["executed_weights"][27] == 0.0
    assert sim_dup["pending_reduce_only"] is False

    # --- Sub-case (b): $20 bid depth * 25% participation = $5 < $10 min notional -> ZERO partial fill ---
    sigs_close = list(base_sigs)
    for idx in (25, 26, 27, 28):
        sigs_close[idx] = ibe.CombinedIntradaySignal(
            **{**sigs_close[idx].__dict__, "target_weight": 0.0, "proposed_weight": 0.0, "status": "TIME_EXIT_FLAT"}
        )
    sub_min_bars = list(base_bars)
    sub_min_bars[26] = IntradayBar(**{**sub_min_bars[26].__dict__, "open_bid_depth_usd": 20.0})
    sub_min_bars[27] = IntradayBar(**{**sub_min_bars[27].__dict__, "open_bid_depth_usd": 400_000.0})
    sim_sub = simulate_intraday_breadth_engine(
        sub_min_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=sigs_close
    )
    entry_w_sub = sim_sub["executed_weights"][25]
    assert entry_w_sub > 0.20
    # Bar 26 ($5 max fill < $10 min notional): REJECTED with strictly ZERO fill and ZERO partial_fills!
    assert sim_sub["open_exec_deltas"][26] == 0.0
    assert sim_sub["open_exec_prices"][26] is None
    assert sim_sub["executed_weights"][26] == pytest.approx(entry_w_sub, abs=1e-6)
    assert sim_sub["partial_fills"] == 0
    assert sim_sub["rejected_orders"] >= 1
    # Bar 27 ($400k bid depth): pending close finishes cleanly to 0.0!
    assert sim_sub["open_exec_deltas"][27] == pytest.approx(-entry_w_sub, abs=1e-6)
    assert sim_sub["executed_weights"][27] == 0.0
    assert sim_sub["pending_reduce_only"] is False

    # --- Sub-case (c): Zero-depth close CANNOT be overwritten by newer long (+0.35) OR short (-0.25) signal ---
    for new_open_w in (0.35, -0.25):
        sigs_override = list(base_sigs)
        # Bar 25 requests full close (target=0.0) arriving at bar 26 open (where bid depth == $0)
        sigs_override[25] = ibe.CombinedIntradaySignal(
            **{**sigs_override[25].__dict__, "target_weight": 0.0, "proposed_weight": 0.0, "status": "TIME_EXIT_FLAT"}
        )
        # Bar 26 emits a brand-new opening signal BEFORE the pending close executed!
        sigs_override[26] = ibe.CombinedIntradaySignal(
            **{
                **sigs_override[26].__dict__,
                "target_weight": new_open_w,
                "proposed_weight": new_open_w,
                "status": "REBALANCE_EXECUTED",
            }
        )
        sigs_override[27] = ibe.CombinedIntradaySignal(
            **{
                **sigs_override[27].__dict__,
                "target_weight": new_open_w,
                "proposed_weight": new_open_w,
                "status": "REBALANCE_EXECUTED",
            }
        )

        override_bars = list(base_bars)
        override_bars[26] = IntradayBar(**{**override_bars[26].__dict__, "open_bid_depth_usd": 0.0})
        override_bars[27] = IntradayBar(
            **{**override_bars[27].__dict__, "open_bid_depth_usd": 400_000.0, "open_ask_depth_usd": 400_000.0}
        )
        override_bars[28] = IntradayBar(
            **{**override_bars[28].__dict__, "open_bid_depth_usd": 400_000.0, "open_ask_depth_usd": 400_000.0}
        )

        sim_ov = simulate_intraday_breadth_engine(
            override_bars, cfg=cfg, starting_capital_usd=200_000.0, precomputed_signals=sigs_override
        )
        entry_w_ov = sim_ov["executed_weights"][25]
        assert entry_w_ov > 0.20
        # Bar 26 ($0 bid depth): zero fill, position carried forward
        assert sim_ov["open_exec_deltas"][26] == 0.0
        assert sim_ov["executed_weights"][26] == pytest.approx(entry_w_ov, abs=1e-6)
        # Bar 27: MUST execute the pending reduce-only close to 0.0 (NOT overwritten by +0.35 or -0.25!)
        assert sim_ov["open_exec_deltas"][27] == pytest.approx(-entry_w_ov, abs=1e-6)
        assert sim_ov["executed_weights"][27] == 0.0
        # Only AFTER bar 27 completes the pending close can bar 28 open the new position!
        assert sim_ov["executed_weights"][28] == pytest.approx(new_open_w, abs=1e-4)
        assert sim_ov["pending_reduce_only"] is False


def test_audit_a3_h5_full_close_enforces_min_notional_and_retains_pending_close() -> None:
    """Audit A3 H5: Even with ample depth, a full close below $10 min_order_usd MUST reject and retain pending close."""
    cfg = IntradayBreadthConfig(
        edge_to_cost_ratio=1.1,
        min_rebalance_delta=0.05,
        max_depth_participation=0.25,
        min_order_usd=10.0,
        lot_size=0.001,
        tick_size=0.01,
    )
    base_bars = _make_timely_impulse_bars(n_warmup=24, tail_bars=5)
    base_sigs = list(combine_intraday_signals_causal(base_bars, cfg))

    # Open 0.004 units (~$12 at $3,000) with $60 starting capital at bar 25, then request full close at bar 26
    # when open bid drops to $2,199.99 (0.004 * 2199.99 = ~$8.80 < $10 min_order_usd) with ample depth!
    sigs = list(base_sigs)
    sigs[24] = ibe.CombinedIntradaySignal(
        **{**sigs[24].__dict__, "target_weight": 0.20, "proposed_weight": 0.20, "status": "REBALANCE_EXECUTED"}
    )
    for idx in (25, 26, 27, 28):
        sigs[idx] = ibe.CombinedIntradaySignal(
            **{**sigs[idx].__dict__, "target_weight": 0.0, "proposed_weight": 0.0, "status": "TIME_EXIT_FLAT"}
        )

    bars = list(base_bars)
    bars[25] = IntradayBar(
        **{
            **bars[25].__dict__,
            "open_px": 3000.0,
            "open_bid_px": 2999.99,
            "open_ask_px": 3000.00,
            "close_px": 2200.0,
            "high_px": 3010.0,
            "low_px": 2195.0,
            "open_bid_depth_usd": 500_000.0,
            "open_ask_depth_usd": 500_000.0,
        }
    )
    bars[26] = IntradayBar(
        **{
            **bars[26].__dict__,
            "open_px": 2200.0,
            "open_bid_px": 2199.99,
            "open_ask_px": 2200.01,
            "close_px": 2600.0,
            "high_px": 2610.0,
            "low_px": 2195.0,
            "open_bid_depth_usd": 500_000.0,
            "open_ask_depth_usd": 500_000.0,
        }
    )
    bars[27] = IntradayBar(
        **{
            **bars[27].__dict__,
            "open_px": 2600.0,
            "open_bid_px": 2599.99,
            "open_ask_px": 2600.01,
            "close_px": 2605.0,
            "high_px": 2615.0,
            "low_px": 2595.0,
            "open_bid_depth_usd": 500_000.0,
            "open_ask_depth_usd": 500_000.0,
        }
    )

    sim = simulate_intraday_breadth_engine(
        bars, cfg=cfg, starting_capital_usd=60.0, precomputed_signals=sigs
    )
    assert sim["executed_weights"][25] > 0.0
    # Bar 26: ~$8.80 < $10 min_order_usd -> full close MUST reject and keep position open!
    assert sim["open_exec_deltas"][26] == 0.0
    assert sim["open_exec_prices"][26] is None
    assert sim["executed_weights"][26] > 0.0
    assert sim["rejected_orders"] >= 1
    # Bar 27: bid $2,599.99 -> 0.004 * 2599.99 = ~$10.40 >= $10 -> pending full close executes cleanly!
    assert sim["open_exec_deltas"][27] < 0.0
    assert sim["executed_weights"][27] == 0.0
    assert sim["pending_reduce_only"] is False
