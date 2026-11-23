"""Offline deterministic verification suite for APEX Wave 14 Engine #1:
Mark-vs-Oracle Basis Dislocation & Liquidation-Backstop Spread Harvester
(`apex/strategies/oracle_index_mark_arb.py`).

Verifies:
1. AST pure-stdlib & offline safety invariants (zero third-party imports, zero network/I/O/RNG,
   PAPER_SHADOW_ONLY, live_order_capable == False, fee_schedule_verified == False).
2. Fail-closed `PermissionError` on `live=True` or non-paper execution modes across all entry points.
3. Fail-closed oracle health, staleness, frozen-oracle trap, and Mango/XMR1 cross-spot dispersion
   manipulation vetoes (`0.0` weight, `ORACLE_STALE_OR_DISPERSED`).
4. NaN / Inf / negative price, crossed book, non-monotonic timestamp (`UNKNOWN_TIMESTAMP`),
   and unarrived-bar fail-closed handling.
5. Causal Mark-vs-Oracle dislocation scoring, cost-hurdle gating, funding normalization,
   and HLP-style 30/60/120 bp post-only liquidation-backstop ladder with inventory cap & time-stop.
6. Mandatory `GROUND_TRUTH.md` §6.5 bit-for-bit prefix invariance Lookahead Shuffling Proof on
   BOTH `score_mark_oracle_dislocation_causal` AND `simulate_oracle_mark_arb`.
7. Institutional benchmark summary (`build_oracle_mark_arb_summary(starting_capital_usd=200_000.0)`):
   1.0x/1.5x/2.0x/3.0x cost stress monotonicity, $100k->$250M Almgren-Chriss capacity decay,
   positive volatility convexity, Purged Walk-Forward OOS, DSR (N=320, FIRM_SR_SD=0.91),
   CSCV PBO, all 7 historical crypto crises (2020-03..2025-10), and strict RFC-8259 JSON.
"""
from __future__ import annotations

import ast
import json
import math
from pathlib import Path
from typing import Any, Dict, List

import pytest

import apex.strategies.oracle_index_mark_arb as oma
from apex.strategies.oracle_index_mark_arb import (
    ADVISORY_ONLY,
    CANDIDATE_STATUS,
    EXECUTION_MODE,
    FIRM_REGISTRY_TRIALS,
    FIRM_SR_SD,
    FLAG_OK,
    FLAG_ORACLE_STALE_OR_DISPERSED,
    FLAG_UNKNOWN_TIMESTAMP,
    LIVE_ORDER_CAPABLE,
    OracleMarkArbConfig,
    OracleMarkBar,
    PAPER_SHADOW_ONLY,
    annualize_funding_rate,
    build_oracle_mark_arb_summary,
    compute_almgren_chriss_capacity_curve,
    compute_cscv_pbo,
    compute_return_diagnostics,
    dumps_strict_json,
    evaluate_oracle_health_causal,
    funding_rate_per_bar,
    live_order_capable,
    make_synthetic_oracle_mark_series,
    run_cost_stress_ladder,
    run_lookahead_shuffling_test,
    run_purged_walk_forward_oos,
    run_seven_crisis_replay,
    score_backstop_liquidation_bid_causal,
    score_mark_oracle_dislocation_causal,
    simulate_oracle_mark_arb,
)
from apex.trials import REGISTRY_TRIALS

MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "apex" / "strategies" / "oracle_index_mark_arb.py"
)

ALLOWED_STDLIB_MODULES = frozenset(
    {
        "__future__",
        "dataclasses",
        "decimal",
        "hashlib",
        "itertools",
        "json",
        "math",
        "statistics",
        "typing",
    }
)


def _make_clean_bar(
    idx: int,
    *,
    oracle_px: float = 3_000.0,
    basis_bp: float = 0.0,
    half_spread_bp: float = 1.5,
    oracle_age_s: float = 1.0,
    spot_venues_px: Dict[str, float] | None = None,
    funding_rate: float = 0.000015,
    liquidation_vol_usd: float = 50_000.0,
    available_depth_usd: float = 500_000.0,
    bar_open_ts_ms: int | None = None,
    arrival_offset_ms: int = 200,
    wick_dn_bp: float = 10.0,
    wick_up_bp: float = 10.0,
) -> OracleMarkBar:
    base_ts = 1_735_689_600_000
    hour_ms = 3_600_000
    open_ts = (base_ts + idx * hour_ms) if bar_open_ts_ms is None else bar_open_ts_ms
    close_ts = open_ts + hour_ms
    perp_px = oracle_px * (1.0 + basis_bp / 10_000.0)
    mark_px = oracle_px * (1.0 + 0.55 * basis_bp / 10_000.0)
    bid_px = perp_px * (1.0 - half_spread_bp / 10_000.0)
    ask_px = perp_px * (1.0 + half_spread_bp / 10_000.0)
    low_px = perp_px * (1.0 - wick_dn_bp / 10_000.0)
    high_px = perp_px * (1.0 + wick_up_bp / 10_000.0)
    venues = (
        spot_venues_px
        if spot_venues_px is not None
        else {
            "binance": oracle_px * 0.9999,
            "coinbase": oracle_px * 1.0001,
            "okx": oracle_px,
            "bybit": oracle_px * 1.00005,
        }
    )
    return OracleMarkBar(
        bar_open_ts_ms=open_ts,
        arrival_ts_ms=close_ts + arrival_offset_ms,
        symbol="ETH",
        venue="hyperliquid",
        perp_open_px=perp_px,
        perp_high_px=high_px,
        perp_low_px=low_px,
        perp_close_px=perp_px,
        perp_bid_px=bid_px,
        perp_ask_px=ask_px,
        mark_px=mark_px,
        oracle_px=oracle_px,
        spot_venues_px=venues,
        oracle_age_s=oracle_age_s,
        funding_rate=funding_rate,
        funding_interval_h=1,
        liquidation_vol_usd=liquidation_vol_usd,
        total_vol_usd=2_500_000.0,
        available_depth_usd=available_depth_usd,
        bar_hours=1.0,
    )


# ---------------------------------------------------------------------------
# 1. Pure-Stdlib AST, Safety Constants & Fail-Closed `live=True` Guards
# ---------------------------------------------------------------------------


def test_ast_pure_stdlib_zero_io_zero_network_and_safety_constants() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module and getattr(node, "module", None) != "apex.trials":
            imported_roots.add(node.module.split(".")[0])

    unexpected = imported_roots - ALLOWED_STDLIB_MODULES
    assert not unexpected, f"Non-stdlib or unapproved imports found: {sorted(unexpected)}"

    forbidden_calls = {"open", "eval", "exec", "__import__", "compile"}
    forbidden_attrs = {"now", "utcnow", "system", "popen", "urlopen", "create_connection"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call: {node.func.id}"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs, f"Forbidden attr: {node.func.attr}"

    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert CANDIDATE_STATUS == "UNREGISTERED_RESEARCH_CANDIDATE"
    assert ADVISORY_ONLY is True
    assert FIRM_REGISTRY_TRIALS == REGISTRY_TRIALS
    assert FIRM_SR_SD == 0.91
    assert oma.VENUE_PROFILES["hyperliquid"]["fee_schedule_verified"] is False


def test_live_true_raises_permission_error_everywhere() -> None:
    bars = [_make_clean_bar(i) for i in range(25)]

    with pytest.raises(PermissionError):
        OracleMarkArbConfig(live=True)
    with pytest.raises(PermissionError):
        OracleMarkArbConfig(live_order_capable=True)
    with pytest.raises(PermissionError):
        OracleMarkArbConfig(execution_mode="LIVE")
    with pytest.raises(PermissionError):
        score_mark_oracle_dislocation_causal(bars, live=True)
    with pytest.raises(PermissionError):
        score_backstop_liquidation_bid_causal(
            3000.0,
            2999.0,
            3001.0,
            {"binance": 3000.0, "coinbase": 3000.2, "okx": 2999.9},
            1.0,
            live=True,
        )
    with pytest.raises(PermissionError):
        simulate_oracle_mark_arb(bars, live=True)
    with pytest.raises(PermissionError):
        build_oracle_mark_arb_summary(starting_capital_usd=200_000.0, live=True)
    with pytest.raises(PermissionError):
        run_purged_walk_forward_oos(bars, live=True)
    with pytest.raises(PermissionError):
        run_seven_crisis_replay(live=True)


# ---------------------------------------------------------------------------
# 2. Oracle Health, Stale-Oracle Freeze & Cross-Spot Manipulation Vetoes
# ---------------------------------------------------------------------------


def test_evaluate_oracle_health_healthy_mapping_and_sequence() -> None:
    v_map = evaluate_oracle_health_causal(
        oracle_px=3000.0,
        spot_venues_px={"binance": 2999.5, "coinbase": 3000.5, "okx": 3000.0, "bybit": 3000.2},
        oracle_age_s=2.5,
    )
    assert v_map.healthy is True
    assert v_map.weight_cap == 1.0
    assert v_map.flag == FLAG_OK
    assert v_map.reason_codes == ()
    assert v_map.valid_venue_count == 4
    assert v_map.spot_dispersion_bp < 5.0

    v_seq = evaluate_oracle_health_causal(
        oracle_px=3000.0,
        spot_venues_px=[2999.5, 3000.5, 3000.0],
        oracle_age_s=1.0,
    )
    assert v_seq.healthy is True
    assert v_seq["weight_cap"] == 1.0


def test_oracle_stale_and_cross_spot_dispersion_manipulation_vetoes() -> None:
    # 1. Stale oracle age (> max_oracle_age_s = 15s)
    stale = evaluate_oracle_health_causal(
        oracle_px=3000.0,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.2, "okx": 2999.9},
        oracle_age_s=24.0,
        max_oracle_age_s=15.0,
    )
    assert stale.healthy is False
    assert stale.weight_cap == 0.0
    assert stale.flag == FLAG_ORACLE_STALE_OR_DISPERSED
    assert "ORACLE_STALE_AGE" in stale.reason_codes

    # 2. Cross-spot manipulation dispersion (Mango / XMR1 attack: one venue prints +120 bp)
    disp = evaluate_oracle_health_causal(
        oracle_px=3000.0,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.1, "okx": 3036.0},
        oracle_age_s=1.0,
        max_spot_dispersion_bp=40.0,
    )
    assert disp.healthy is False
    assert disp.weight_cap == 0.0
    assert disp.flag == FLAG_ORACLE_STALE_OR_DISPERSED
    assert "SPOT_DISPERSION_EXCEEDED" in disp.reason_codes
    assert disp.spot_dispersion_bp > 100.0

    # 3. Oracle diverging from tight spot median (> 25 bp)
    div = evaluate_oracle_health_causal(
        oracle_px=3012.0,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.2, "okx": 2999.9},
        oracle_age_s=1.0,
        max_oracle_median_dev_bp=25.0,
    )
    assert div.healthy is False
    assert div.weight_cap == 0.0
    assert div.flag == FLAG_ORACLE_STALE_OR_DISPERSED
    assert "ORACLE_MEDIAN_DIVERGENCE" in div.reason_codes

    # 4. Frozen-oracle trap: oracle unchanged for 6 bars while perp crashes 120 bp
    frozen = evaluate_oracle_health_causal(
        oracle_px=3000.0,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.1, "okx": 2999.9},
        oracle_age_s=2.0,
        oracle_unchanged_bars=6,
        max_frozen_bars=4,
        perp_move_bp=-120.0,
        frozen_perp_move_bp=50.0,
    )
    assert frozen.healthy is False
    assert frozen.weight_cap == 0.0
    assert frozen.flag == FLAG_ORACLE_STALE_OR_DISPERSED
    assert "ORACLE_FROZEN_TRAP" in frozen.reason_codes

    # 5. Insufficient spot venue quorum (< 3 venues)
    thin = evaluate_oracle_health_causal(
        oracle_px=3000.0,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.1},
        oracle_age_s=1.0,
        min_spot_venues=3,
    )
    assert thin.healthy is False
    assert thin.weight_cap == 0.0
    assert "INSUFFICIENT_SPOT_VENUES" in thin.reason_codes


def test_stale_and_dispersed_oracle_force_zero_weight_in_signal_and_backstop() -> None:
    # Live ticking oracle on healthy bars so frozen-oracle trap does not fire on bar 14
    bars = [_make_clean_bar(i, oracle_px=3000.0 + 0.5 * i, basis_bp=2.0 + (i % 3)) for i in range(12)]
    # Bar 12: huge -120 bp discount BUT stale oracle (60s old) -> MUST veto to 0.0!
    bars.append(_make_clean_bar(12, oracle_px=3006.0, basis_bp=-120.0, oracle_age_s=60.0))
    # Bar 13: huge +120 bp premium BUT spot venue manipulation dispersion -> MUST veto to 0.0!
    bars.append(
        _make_clean_bar(
            13,
            oracle_px=3006.5,
            basis_bp=120.0,
            oracle_age_s=1.0,
            spot_venues_px={"binance": 3006.5, "coinbase": 3006.7, "okx": 3052.0, "bybit": 3006.3},
        )
    )
    # Bar 14: genuine -120 bp liquidation discount with healthy live oracle -> MUST trade LONG (+1)!
    bars.append(_make_clean_bar(14, oracle_px=3007.2, basis_bp=-120.0, oracle_age_s=1.0))

    sigs = score_mark_oracle_dislocation_causal(bars)
    assert sigs[12].oracle_healthy is False
    assert sigs[12].oracle_flag == FLAG_ORACLE_STALE_OR_DISPERSED
    assert sigs[12].target_weight == 0.0
    assert sigs[12].direction == 0

    assert sigs[13].oracle_healthy is False
    assert sigs[13].oracle_flag == FLAG_ORACLE_STALE_OR_DISPERSED
    assert sigs[13].target_weight == 0.0
    assert sigs[13].direction == 0

    assert sigs[14].oracle_healthy is True
    assert sigs[14].direction == 1
    assert sigs[14].target_weight > 0.0
    assert sigs[14].net_edge_bp > 0.0

    # Backstop quote engine MUST pull all quotes on stale or dispersed oracle
    q_stale = score_backstop_liquidation_bid_causal(
        oracle_px=3000.0,
        perp_bid_px=2999.0,
        perp_ask_px=3001.0,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.1, "okx": 2999.9},
        oracle_age_s=45.0,
    )
    assert q_stale.oracle_healthy is False
    assert q_stale.flag == FLAG_ORACLE_STALE_OR_DISPERSED
    assert q_stale.total_bid_weight == 0.0
    assert q_stale.total_ask_weight == 0.0
    assert q_stale.bid_tiers == () and q_stale.ask_tiers == ()

    q_disp = score_backstop_liquidation_bid_causal(
        oracle_px=3000.0,
        perp_bid_px=2999.0,
        perp_ask_px=3001.0,
        spot_venues_px={"binance": 2970.0, "coinbase": 3035.0, "okx": 3000.0},
        oracle_age_s=1.0,
    )
    assert q_disp.oracle_healthy is False
    assert q_disp.flag == FLAG_ORACLE_STALE_OR_DISPERSED
    assert q_disp.total_bid_weight == 0.0 and q_disp.total_ask_weight == 0.0


# ---------------------------------------------------------------------------
# 3. NaN / Inf / Negative Price / Crossed Book / Non-Monotonic Timestamp Guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf"), 0.0, -100.0])
def test_nan_inf_negative_prices_fail_closed(bad_val: float) -> None:
    # Oracle health gate
    v = evaluate_oracle_health_causal(
        oracle_px=bad_val,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.1, "okx": 2999.9},
        oracle_age_s=1.0,
    )
    assert v.healthy is False and v.weight_cap == 0.0

    # Backstop ladder
    q = score_backstop_liquidation_bid_causal(
        oracle_px=bad_val,
        perp_bid_px=2999.0,
        perp_ask_px=3001.0,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.1, "okx": 2999.9},
        oracle_age_s=1.0,
    )
    assert q.oracle_healthy is False
    assert q.total_bid_weight == 0.0 and q.total_ask_weight == 0.0

    # Dislocation scorer & simulator survive corrupt bar cleanly with zero NaN leakage
    bars = [_make_clean_bar(i) for i in range(10)]
    bad_bar = OracleMarkBar(
        bar_open_ts_ms=bars[-1].bar_open_ts_ms + 3_600_000,
        arrival_ts_ms=bars[-1].bar_open_ts_ms + 7_200_200,
        symbol="ETH",
        venue="hyperliquid",
        perp_open_px=3000.0,
        perp_high_px=3010.0,
        perp_low_px=2990.0,
        perp_close_px=bad_val,
        perp_bid_px=2999.0,
        perp_ask_px=3001.0,
        mark_px=3000.0,
        oracle_px=3000.0,
        spot_venues_px={"binance": 3000.0, "coinbase": 3000.1, "okx": 2999.9},
        oracle_age_s=1.0,
        funding_rate=0.00001,
    )
    bars.append(bad_bar)
    sigs = score_mark_oracle_dislocation_causal(bars)
    assert sigs[-1].target_weight == 0.0
    assert sigs[-1].oracle_healthy is False

    sim = simulate_oracle_mark_arb(bars)
    # Strict RFC-8259 JSON serialization proves zero NaN/Inf anywhere
    raw_json = dumps_strict_json(sim)
    assert "NaN" not in raw_json and "Infinity" not in raw_json


def test_crossed_book_non_monotonic_timestamp_and_unarrived_bar_fail_closed() -> None:
    bars = [_make_clean_bar(i) for i in range(10)]
    # Bar 10: non-monotonic timestamp (earlier than bar 9)
    bars.append(_make_clean_bar(10, bar_open_ts_ms=bars[8].bar_open_ts_ms))
    # Bar 11: crossed book (bid >= ask)
    b11_base = _make_clean_bar(11)
    bars.append(
        OracleMarkBar(
            bar_open_ts_ms=b11_base.bar_open_ts_ms,
            arrival_ts_ms=b11_base.arrival_ts_ms,
            symbol="ETH",
            venue="hyperliquid",
            perp_open_px=3000.0,
            perp_high_px=3010.0,
            perp_low_px=2990.0,
            perp_close_px=3000.0,
            perp_bid_px=3002.0,  # crossed!
            perp_ask_px=3000.0,
            mark_px=3000.0,
            oracle_px=3000.0,
            spot_venues_px=b11_base.spot_venues_px,
            oracle_age_s=1.0,
            funding_rate=0.00001,
        )
    )
    sigs = score_mark_oracle_dislocation_causal(bars)
    assert sigs[10].state == FLAG_UNKNOWN_TIMESTAMP
    assert sigs[10].target_weight == 0.0
    assert sigs[11].target_weight == 0.0
    assert sigs[11].oracle_healthy is False

    # Unarrived bar: decision_ts earlier than bar_avail_ts_ms -> REJECT_UNARRIVED
    clean = [_make_clean_bar(i) for i in range(10)]
    dec_ts = [b.bar_avail_ts_ms for b in clean]
    dec_ts[-1] = clean[-1].bar_open_ts_ms + 1000  # before bar closed!
    sigs_unarr = score_mark_oracle_dislocation_causal(clean, decision_ts_series=dec_ts)
    assert sigs_unarr[-1].state == "REJECT_UNARRIVED"
    assert sigs_unarr[-1].target_weight == 0.0

    with pytest.raises(ValueError):
        build_oracle_mark_arb_summary(starting_capital_usd=0.0)
    with pytest.raises(ValueError):
        build_oracle_mark_arb_summary(starting_capital_usd=float("nan"))


# ---------------------------------------------------------------------------
# 4. Backstop 30/60/120 bp Ladder, Cost Hurdle & Funding Clock Normalization
# ---------------------------------------------------------------------------


def test_backstop_ladder_tiers_post_only_inventory_cap_and_time_stop() -> None:
    cfg = OracleMarkArbConfig(max_inventory_weight=0.30, backstop_max_weight=0.30, max_hold_bars=6)
    spots = {"binance": 3000.0, "coinbase": 3000.2, "okx": 2999.9, "bybit": 3000.1}

    q = score_backstop_liquidation_bid_causal(
        oracle_px=3000.0,
        perp_bid_px=2999.5,
        perp_ask_px=3000.5,
        spot_venues_px=spots,
        oracle_age_s=1.0,
        current_inventory_weight=0.0,
        inventory_age_bars=0,
        cfg=cfg,
    )
    assert q.oracle_healthy is True
    assert len(q.bid_tiers) == 3
    assert len(q.ask_tiers) == 3
    assert [t.offset_bp for t in q.bid_tiers] == [30.0, 60.0, 120.0]
    assert [t.offset_bp for t in q.ask_tiers] == [30.0, 60.0, 120.0]
    # Post-only non-crossing invariant & monotonic deeper pricing
    for b_tier in q.bid_tiers:
        assert b_tier.post_only is True
        assert b_tier.limit_px <= 2999.5 - cfg.tick_size + 1e-12
        assert 0.0 < b_tier.fill_prob_est <= 1.0
    assert q.bid_tiers[0].limit_px > q.bid_tiers[1].limit_px > q.bid_tiers[2].limit_px
    assert q.bid_tiers[0].fill_prob_est >= q.bid_tiers[1].fill_prob_est >= q.bid_tiers[2].fill_prob_est

    for a_tier in q.ask_tiers:
        assert a_tier.post_only is True
        assert a_tier.limit_px >= 3000.5 + cfg.tick_size - 1e-12
    assert q.ask_tiers[0].limit_px < q.ask_tiers[1].limit_px < q.ask_tiers[2].limit_px
    assert q.total_bid_weight <= cfg.max_inventory_weight + 1e-12
    assert q.total_ask_weight <= cfg.max_inventory_weight + 1e-12

    # At full long inventory cap -> zero additional bid weight, ask headroom still available
    q_capped = score_backstop_liquidation_bid_causal(
        oracle_px=3000.0,
        perp_bid_px=2999.5,
        perp_ask_px=3000.5,
        spot_venues_px=spots,
        oracle_age_s=1.0,
        current_inventory_weight=0.30,
        inventory_age_bars=2,
        cfg=cfg,
    )
    assert q_capped.total_bid_weight == 0.0
    assert q_capped.total_ask_weight > 0.0
    assert q_capped.inventory_skew_bp > 0.0

    # Time-stop reached -> pull quotes & flatten
    q_stop = score_backstop_liquidation_bid_causal(
        oracle_px=3000.0,
        perp_bid_px=2999.5,
        perp_ask_px=3000.5,
        spot_venues_px=spots,
        oracle_age_s=1.0,
        current_inventory_weight=0.15,
        inventory_age_bars=6,
        cfg=cfg,
    )
    assert q_stop.time_stop_triggered is True
    assert q_stop.recommended_action == "TIME_STOP_FLATTEN"
    assert q_stop.total_bid_weight == 0.0 and q_stop.total_ask_weight == 0.0


def test_cost_hurdle_blocks_marginal_dislocation_and_funding_clock_normalizes() -> None:
    bars = [_make_clean_bar(i, oracle_px=3000.0 + 0.5 * i, basis_bp=1.0 + (i % 2)) for i in range(12)]
    # Bar 12: 38 bp dislocation with 12 bp half-spread -> rt_cost > capture -> MUST NOT enter!
    bars.append(_make_clean_bar(12, oracle_px=3006.5, basis_bp=-38.0, half_spread_bp=12.0))
    sigs = score_mark_oracle_dislocation_causal(bars)
    assert sigs[12].state == "BELOW_COST_HURDLE"
    assert sigs[12].target_weight == 0.0
    assert sigs[12].net_edge_bp < 0.0

    # Funding clock normalization (GROUND_TRUTH §1.2): 0.0000125/h == 0.0001/8h == 10.95%/yr
    ann_1h = annualize_funding_rate(0.0000125, 1)
    ann_8h = annualize_funding_rate(0.0001, 8)
    assert math.isclose(ann_1h, ann_8h, rel_tol=1e-12)
    assert math.isclose(ann_1h, 0.1095, rel_tol=1e-12)
    assert math.isclose(funding_rate_per_bar(0.0001, 8, 1.0), 0.0000125, rel_tol=1e-12)


# ---------------------------------------------------------------------------
# 5. Mandatory Bit-for-Bit Prefix Invariance Lookahead Shuffling Proof
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cutoff_idx", [80, 160, 260])
def test_lookahead_shuffling_bit_for_bit_prefix_invariance(cutoff_idx: int) -> None:
    bars = make_synthetic_oracle_mark_series(n_bars=360, seed=9090)
    cfg = OracleMarkArbConfig()

    audit = run_lookahead_shuffling_test(bars, cfg, cutoff_idx=cutoff_idx, seed=cutoff_idx + 17)
    assert audit["passed"] is True
    assert audit["signal_mismatches"] == 0
    assert audit["sim_mismatches"] == 0
    assert audit["checked_prefix_bars"] == cutoff_idx + 1

    # Also prove strict truncation invariance: running on bars[:cutoff+1] == prefix of full run
    full_sigs = score_mark_oracle_dislocation_causal(bars, cfg)
    trunc_sigs = score_mark_oracle_dislocation_causal(bars[: cutoff_idx + 1], cfg)
    assert full_sigs[: cutoff_idx + 1] == trunc_sigs

    full_sim = simulate_oracle_mark_arb(bars, cfg)
    trunc_sim = simulate_oracle_mark_arb(bars[: cutoff_idx + 1], cfg)
    assert full_sim["net_returns"][: cutoff_idx + 1] == trunc_sim["net_returns"]
    assert full_sim["gross_returns"][: cutoff_idx + 1] == trunc_sim["gross_returns"]
    assert full_sim["held_weights"][: cutoff_idx + 1] == trunc_sim["held_weights"]
    assert full_sim["executed_weights"][: cutoff_idx + 1] == trunc_sim["executed_weights"]
    assert full_sim["equity_curve"][: cutoff_idx + 1] == trunc_sim["equity_curve"]


# ---------------------------------------------------------------------------
# 6. Full Institutional Benchmark Summary, Cost Stress, Capacity, 7 Crises & JSON
# ---------------------------------------------------------------------------


def test_build_oracle_mark_arb_summary_full_institutional_benchmark() -> None:
    summary = build_oracle_mark_arb_summary(starting_capital_usd=200_000.0)
    summary_repeat = build_oracle_mark_arb_summary(starting_capital_usd=200_000.0)

    # 1. Bit-for-bit determinism & strict RFC-8259 JSON compliance
    assert summary["summary_sha256"] == summary_repeat["summary_sha256"]
    assert len(summary["summary_sha256"]) == 64
    strict_blob = json.dumps(summary, allow_nan=False, sort_keys=True)
    assert "NaN" not in strict_blob and "Infinity" not in strict_blob
    assert json.loads(strict_blob)["engine"] == "oracle_index_mark_arb"

    # 2. Constitutional metadata
    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["live_order_capable"] is False
    assert summary["fee_schedule_verified"] is False
    assert summary["starting_capital_usd"] == 200_000.0

    # 3. Baseline performance & DSR (N=320, FIRM_SR_SD=0.91)
    net = summary["baseline"]["net_metrics"]
    exec_stats = summary["baseline"]["execution_stats"]
    assert net["n_trials"] == REGISTRY_TRIALS
    assert net["firm_sr_sd"] == 0.91
    assert net["sharpe"] > 1.0
    assert net["cumulative_return"] > 0.0
    assert 0.0 <= net["psr"] <= 1.0
    assert 0.0 <= net["dsr"] <= 1.0
    assert net["expected_max_sharpe_ann"] > 2.0
    assert exec_stats["total_trades"] >= 50
    assert exec_stats["backstop_fills"] > 0
    assert exec_stats["oracle_vetoes"] > 0

    # 4. Positive volatility convexity: higher Sharpe during high-vol liquidation waves
    vc = summary["volatility_convexity"]
    assert vc["high_vol_bars"] > 0 and vc["low_vol_bars"] > 0
    assert vc["high_vol_sharpe"] > vc["low_vol_sharpe"]
    assert vc["positive_convexity_verified"] is True

    # 5. Cost stress 1.0x / 1.5x / 2.0x / 3.0x monotonicity
    cs = summary["cost_stress"]
    ladder = cs["ladder"]
    assert [row["cost_mult"] for row in ladder] == [1.0, 1.5, 2.0, 3.0]
    assert cs["monotonic_return_decay"] is True
    assert cs["monotonic_sharpe_decay"] is True
    for i in range(len(ladder) - 1):
        assert ladder[i]["cumulative_return"] >= ladder[i + 1]["cumulative_return"]
        assert ladder[i]["sharpe"] >= ladder[i + 1]["sharpe"]
    # Strategy survives 2.0x cost stress profitably
    row_2x = [r for r in ladder if r["cost_mult"] == 2.0][0]
    assert row_2x["cumulative_return"] > 0.0
    assert cs["cost_breakeven_mult"] > 2.0

    # 6. Almgren-Chriss $100k -> $250M capacity decay
    cap = summary["capacity_scaling"]
    pts = cap["points"]
    assert [p["aum_usd"] for p in pts] == [100_000.0, 1_000_000.0, 10_000_000.0, 50_000_000.0, 250_000_000.0]
    assert cap["monotonic_decay_verified"] is True
    for i in range(len(pts) - 1):
        assert pts[i]["net_sharpe"] >= pts[i + 1]["net_sharpe"]
        assert pts[i]["impact_bp"] <= pts[i + 1]["impact_bp"]
    assert pts[0]["net_sharpe"] > pts[-1]["net_sharpe"]
    assert cap["breakeven_aum_usd"] > 100_000.0

    # 7. Purged Walk-Forward OOS
    pwf = summary["purged_walk_forward"]
    assert pwf["n_splits"] == 4
    assert pwf["purge_bars"] >= 1
    assert pwf["embargo_bars"] >= 1
    assert pwf["total_oos_bars"] > 100
    assert pwf["oos_net_metrics"]["sharpe"] > 0.5

    # 8. CSCV PBO
    pbo = summary["cscv_pbo"]
    assert pbo["n_blocks"] == 8
    assert pbo["n_cscv_splits"] == 70
    assert 0.0 <= pbo["pbo"] <= 1.0

    # 9. All 7 historical crypto crises (2020-03..2025-10)
    crises = summary["seven_crisis_stress"]
    assert crises["total_scenarios"] == 7
    date_tags = [s["date_tag"] for s in crises["scenarios"]]
    assert date_tags == ["2020-03", "2021-05", "2022-05", "2022-11", "2023-03", "2024-08", "2025-10"]
    assert crises["all_survived"] is True
    assert crises["survived_count"] == 7
    assert crises["positive_return_count"] >= 5
    assert crises["average_crisis_return"] > 0.0

    # 10. Built-in lookahead audit passed
    assert summary["lookahead_audit"]["passed"] is True
    assert summary["lookahead_audit"]["signal_mismatches"] == 0
    assert summary["lookahead_audit"]["sim_mismatches"] == 0

    # 11. Zero secret-like keys anywhere in serialized payload
    forbidden_keys = {"api_key", "apikey", "secret", "api_secret", "private_key", "mnemonic", "bearer", "password"}

    def _walk_keys(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert str(k).lower() not in forbidden_keys, f"Forbidden key in summary: {k}"
                _walk_keys(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk_keys(item)

    _walk_keys(summary)


def test_multi_venue_profiles_dict_bar_coercion_and_min_notional_rejection() -> None:
    # All venue fee schedules explicitly marked unverified per GROUND_TRUTH §1.1-1.2
    for v_name in ("hyperliquid", "binance", "bybit", "okx"):
        prof = oma.get_venue_profile(v_name)
        assert prof["fee_schedule_verified"] is False
        assert prof["taker_bp"] >= prof["maker_bp"] > 0.0

    # Mapping / dict coercion matches OracleMarkBar dataclass scoring identically
    bars = make_synthetic_oracle_mark_series(n_bars=80, seed=777)
    dict_bars = [
        {
            "bar_open_ts_ms": b.bar_open_ts_ms,
            "arrival_ts_ms": b.arrival_ts_ms,
            "symbol": b.symbol,
            "venue": b.venue,
            "perp_open_px": b.perp_open_px,
            "perp_high_px": b.perp_high_px,
            "perp_low_px": b.perp_low_px,
            "perp_close_px": b.perp_close_px,
            "perp_bid_px": b.perp_bid_px,
            "perp_ask_px": b.perp_ask_px,
            "mark_px": b.mark_px,
            "oracle_px": b.oracle_px,
            "spot_venues_px": dict(b.spot_venues_px),
            "oracle_age_s": b.oracle_age_s,
            "funding_rate": b.funding_rate,
            "funding_interval_h": b.funding_interval_h,
            "liquidation_vol_usd": b.liquidation_vol_usd,
            "total_vol_usd": b.total_vol_usd,
            "available_depth_usd": b.available_depth_usd,
            "bar_hours": b.bar_hours,
        }
        for b in bars
    ]
    assert score_mark_oracle_dislocation_causal(bars) == score_mark_oracle_dislocation_causal(dict_bars)

    # Tiny equity ($25) triggers $10 HL minimum notional rejections cleanly without crashing
    tiny_sim = simulate_oracle_mark_arb(bars, starting_capital_usd=25.0)
    assert tiny_sim["execution_stats"]["rejections_by_reason"]["minNotionalRejected"] > 0
    assert tiny_sim["execution_stats"]["rejected_orders"] > 0
    assert math.isfinite(tiny_sim["final_equity_usd"])


# ---------------------------------------------------------------------------
# 7. Standalone Audit Regression Tests (Finding #11)
# ---------------------------------------------------------------------------


def test_regression_finding11_closing_oracle_change_never_alters_posted_backstop_fill_price() -> None:
    cfg = OracleMarkArbConfig(
        enable_backstop_ladder=True,
        enable_dislocation_sleeve=False,
        static_quote_vol_pad_mult=0.0,
        backstop_tiers_bp=(30.0, 60.0, 120.0),
        backstop_tier_shares=(0.25, 0.35, 0.40),
        max_inventory_weight=0.25,
        backstop_max_weight=0.20,
    )
    # Warmup bars 0..9 at constant oracle_px=3000.0 -> bar 9 posts exact tick-rounded bid tiers
    # at -30bp (~2991.00), -60bp (~2982.00), -120bp (~2964.00) strictly from bar 9's oracle!
    prefix = [_make_clean_bar(i, oracle_px=3_000.0, basis_bp=0.0, wick_dn_bp=5.0, wick_up_bp=5.0) for i in range(10)]

    expected_ladder = score_backstop_liquidation_bid_causal(
        oracle_px=prefix[-1].oracle_px,
        perp_bid_px=prefix[-1].perp_bid_px,
        perp_ask_px=prefix[-1].perp_ask_px,
        spot_venues_px=prefix[-1].spot_venues_px,
        oracle_age_s=prefix[-1].oracle_age_s,
        mark_px=prefix[-1].mark_px,
        ema_basis_bp=0.0,
        current_inventory_weight=0.0,
        inventory_age_bars=0,
        available_depth_usd=prefix[-1].available_depth_usd,
        equity_usd=200_000.0,
        cfg=cfg,
    )
    expected_posted_bids = [t.limit_px for t in expected_ladder.bid_tiers]
    assert len(expected_posted_bids) == 3

    def _run_with_bar10_oracle(closing_oracle_px: float) -> List[Dict[str, Any]]:
        b10_open_ts = prefix[-1].bar_open_ts_ms + 3_600_000
        # Keep bar 10's traded low fixed at 2975.0 (hits tier 0 ~2991 & tier 1 ~2982, misses tier 2 ~2964),
        # while drastically shifting bar 10's CLOSING oracle_px!
        b10 = OracleMarkBar(
            bar_open_ts_ms=b10_open_ts,
            arrival_ts_ms=b10_open_ts + 3_600_200,
            symbol="ETH",
            venue="hyperliquid",
            perp_open_px=3_000.0,
            perp_high_px=3_002.0,
            perp_low_px=2_975.0,
            perp_close_px=2_998.0,
            perp_bid_px=2_997.5,
            perp_ask_px=2_998.5,
            mark_px=0.5 * (2_998.0 + closing_oracle_px),
            oracle_px=closing_oracle_px,
            spot_venues_px={
                "binance": closing_oracle_px * 0.9999,
                "coinbase": closing_oracle_px * 1.0001,
                "okx": closing_oracle_px,
                "bybit": closing_oracle_px * 1.00005,
            },
            oracle_age_s=1.0,
            funding_rate=0.000015,
            funding_interval_h=1,
            liquidation_vol_usd=1_000_000.0,
            total_vol_usd=2_500_000.0,
            available_depth_usd=500_000.0,
            bar_hours=1.0,
        )
        sim = simulate_oracle_mark_arb(prefix + [b10], cfg, starting_capital_usd=200_000.0)
        return [ev for ev in sim["backstop_fill_events"] if ev["bar_index"] == 10]

    ev_flat = _run_with_bar10_oracle(3_000.0)
    ev_low_oracle = _run_with_bar10_oracle(2_850.0)
    ev_high_oracle = _run_with_bar10_oracle(3_150.0)

    # Exactly tiers 0 and 1 fill at the exact tick-rounded limit prices posted on bar 9!
    assert len(ev_flat) == 2
    assert [e["tier_index"] for e in ev_flat] == [0, 1]
    assert [e["fill_px"] for e in ev_flat] == expected_posted_bids[:2]
    assert [e["posted_limit_px"] for e in ev_flat] == expected_posted_bids[:2]

    # Mutating bar 10's closing oracle by +/-5% MUST leave fill_px, tier_index, qty, and fill_usd IDENTICAL!
    for alt_ev in (ev_low_oracle, ev_high_oracle):
        assert len(alt_ev) == len(ev_flat)
        for a, b in zip(alt_ev, ev_flat):
            assert a["tier_index"] == b["tier_index"]
            assert a["posted_limit_px"] == b["posted_limit_px"]
            assert a["fill_px"] == b["fill_px"]
            assert a["qty"] == b["qty"]
            assert a["fill_usd"] == b["fill_usd"]


def test_regression_finding11_all_three_backstop_tiers_share_single_bar_depth_budget() -> None:
    cfg = OracleMarkArbConfig(
        enable_backstop_ladder=True,
        enable_dislocation_sleeve=False,
        static_quote_vol_pad_mult=0.0,
        backstop_tiers_bp=(30.0, 60.0, 120.0),
        backstop_tier_shares=(0.25, 0.35, 0.40),
        max_inventory_weight=0.25,
        backstop_max_weight=0.20,
        max_depth_participation=0.25,
    )
    # Bar 0..9 healthy at 3000 with ample depth so all 3 tiers post full desired sizes (~$10k, $14k, $16k = $40k total)
    prefix = [
        _make_clean_bar(i, oracle_px=3_000.0, basis_bp=0.0, available_depth_usd=1_000_000.0, wick_dn_bp=5.0, wick_up_bp=5.0)
        for i in range(10)
    ]

    # Bar 10 crashes through ALL 3 bid tiers (30bp, 60bp, 120bp -> low=2900) AND rallies through ALL 3 ask tiers
    # (high=3100), while bar 10 has tight available_depth_usd = $48,000 -> ONE shared depth budget = $12,000!
    b10_open_ts = prefix[-1].bar_open_ts_ms + 3_600_000
    tight_depth_usd = 48_000.0
    shared_budget_usd = cfg.max_depth_participation * tight_depth_usd  # $12,000.0
    b10 = OracleMarkBar(
        bar_open_ts_ms=b10_open_ts,
        arrival_ts_ms=b10_open_ts + 3_600_200,
        symbol="ETH",
        venue="hyperliquid",
        perp_open_px=3_000.0,
        perp_high_px=3_100.0,
        perp_low_px=2_900.0,
        perp_close_px=2_999.0,
        perp_bid_px=2_998.5,
        perp_ask_px=2_999.5,
        mark_px=2_999.5,
        oracle_px=3_000.0,
        spot_venues_px={"binance": 2_999.8, "coinbase": 3_000.2, "okx": 3_000.0, "bybit": 3_000.1},
        oracle_age_s=1.0,
        funding_rate=0.000015,
        funding_interval_h=1,
        liquidation_vol_usd=2_000_000.0,
        total_vol_usd=2_500_000.0,
        available_depth_usd=tight_depth_usd,
        bar_hours=1.0,
    )

    sim = simulate_oracle_mark_arb(prefix + [b10], cfg, starting_capital_usd=200_000.0)
    bar10_events = [ev for ev in sim["backstop_fill_events"] if ev["bar_index"] == 10]
    assert len(bar10_events) >= 2  # Tier 0 fills first (~$10k), Tier 1 consumes remaining (~$2k), Tier 2+ capped out!
    assert bar10_events[0]["tier_index"] == 0
    assert bar10_events[1]["tier_index"] == 1

    total_filled_usd = sum(ev["fill_usd"] for ev in bar10_events)
    assert total_filled_usd > 0.0
    assert total_filled_usd <= shared_budget_usd + 1e-6, (
        f"Combined tier fills ${total_filled_usd:.2f} exceeded single shared bar depth budget ${shared_budget_usd:.2f}!"
    )
    # Remaining depth strictly decreases across sequential tier fills and never goes negative
    for i in range(len(bar10_events)):
        assert bar10_events[i]["remaining_depth_after_usd"] >= -1e-9
        if i > 0:
            assert bar10_events[i]["remaining_depth_after_usd"] <= bar10_events[i - 1]["remaining_depth_after_usd"] + 1e-9
    # Verify remaining tiers were partially filled / rejected rather than double-counting depth
    assert sim["execution_stats"]["partial_fills"] >= 1
    assert sim["execution_stats"]["rejected_orders"] >= 1


# ---------------------------------------------------------------------------
# 8. Standalone Audit A Clearance Regression Tests (Findings M2 & M3)
# ---------------------------------------------------------------------------


def test_regression_finding_m2_report_and_summary_never_claim_verified_fees_on_unverified_venue() -> None:
    """Audit A Finding M2: Passing OracleMarkArbConfig(fee_schedule_verified=True) on Hyperliquid
    (whose venue profile is unverified) MUST report fee_schedule_verified=False across signals,
    simulation report, AND benchmark summary (never blindly echoing config=True)."""
    cfg_claimed = OracleMarkArbConfig(venue="hyperliquid", fee_schedule_verified=True)
    bars = make_synthetic_oracle_mark_series(n_bars=80, seed=2026, venue="hyperliquid")

    sigs = score_mark_oracle_dislocation_causal(bars, cfg_claimed, live=False)
    assert len(sigs) == 80
    assert all(s.fee_schedule_verified is False for s in sigs)

    sim = simulate_oracle_mark_arb(bars, cfg_claimed, starting_capital_usd=200_000.0, live=False)
    assert sim["fee_schedule_verified"] is False

    summary = build_oracle_mark_arb_summary(
        starting_capital_usd=200_000.0, cfg=cfg_claimed, n_bars=480, seed=2026, live=False
    )
    assert summary["fee_schedule_verified"] is False


def test_regression_finding_m3_rejects_bool_funding_interval_and_resolves_canonical_venue_clock() -> None:
    """Audit A Finding M3:
      (a) Boolean funding_interval_h (True/False) MUST be rejected BEFORE numeric coercion;
      (b) Omitting funding_interval_h on Binance/OKX/Bybit MUST resolve canonical 8h clock
          (0.001 -> 1.095 annualized, NOT 8.76 under 1h);
      (c) Omitting funding_interval_h on an unknown venue MUST fail closed with ValueError."""
    base_bar = _make_clean_bar(0, funding_rate=0.001)
    base_mapping = {
        "bar_open_ts_ms": base_bar.bar_open_ts_ms,
        "arrival_ts_ms": base_bar.arrival_ts_ms,
        "symbol": "ETH",
        "venue": "hyperliquid",
        "perp_open_px": base_bar.perp_open_px,
        "perp_high_px": base_bar.perp_high_px,
        "perp_low_px": base_bar.perp_low_px,
        "perp_close_px": base_bar.perp_close_px,
        "perp_bid_px": base_bar.perp_bid_px,
        "perp_ask_px": base_bar.perp_ask_px,
        "mark_px": base_bar.mark_px,
        "oracle_px": base_bar.oracle_px,
        "spot_venues_px": dict(base_bar.spot_venues_px),
        "oracle_age_s": base_bar.oracle_age_s,
        "funding_rate": 0.001,
        "bar_hours": 1.0,
    }

    # 1. Boolean funding_interval_h strictly rejected everywhere
    for bad_bool in (True, False):
        bad_map = dict(base_mapping, funding_interval_h=bad_bool)
        with pytest.raises(ValueError, match="bool|funding_interval_h"):
            oma._coerce_bar(bad_map)
        with pytest.raises(ValueError, match="bool|funding_interval_h"):
            score_mark_oracle_dislocation_causal([bad_map])
        with pytest.raises(ValueError, match="bool|funding_interval_h"):
            simulate_oracle_mark_arb([bad_map])
        with pytest.raises(ValueError, match="bool|funding_interval_h"):
            annualize_funding_rate(0.001, bad_bool)
        with pytest.raises(ValueError, match="bool|funding_interval_h"):
            funding_rate_per_bar(0.001, bad_bool, 1.0)
        with pytest.raises(ValueError, match="bool|funding_interval_h"):
            OracleMarkBar(**{**base_bar.__dict__, "funding_interval_h": bad_bool})

    # 2. Omitted funding_interval_h on Binance resolves canonical 8h clock (0.001 -> 1.095, NOT 8.76!)
    binance_map = dict(base_mapping, venue="binance")
    assert "funding_interval_h" not in binance_map
    coerced_binance = oma._coerce_bar(binance_map)
    assert coerced_binance.funding_interval_h == 8
    ann_binance = annualize_funding_rate(coerced_binance.funding_rate, coerced_binance.funding_interval_h)
    assert ann_binance == pytest.approx(1.095, rel=1e-12)
    assert ann_binance != pytest.approx(8.76, rel=1e-3)

    # Verify signal scorer uses the canonical 8h clock (not 1h) for Binance omitted interval
    cfg = OracleMarkArbConfig(expected_hold_bars=3.0)
    sig_binance = score_mark_oracle_dislocation_causal([binance_map], cfg=cfg)[0]
    expected_carry_bp = (0.001 / 8.0) * 3.0 * 10_000.0  # 3.75 bp (NOT 30.0 bp!)
    assert sig_binance.funding_implied_carry_bp == pytest.approx(expected_carry_bp, abs=1e-4)

    # Canonical venue lookup across OKX, Bybit, and Hyperliquid
    assert oma._coerce_bar(dict(base_mapping, venue="okx")).funding_interval_h == 8
    assert oma._coerce_bar(dict(base_mapping, venue="bybit")).funding_interval_h == 8
    assert oma._coerce_bar(dict(base_mapping, venue="hyperliquid")).funding_interval_h == 1

    # 3. Unknown venue with omitted funding_interval_h MUST fail closed (ValueError)
    unknown_map = dict(base_mapping, venue="unknown_dex_xyz")
    with pytest.raises(ValueError, match="unknown venue"):
        oma._coerce_bar(unknown_map)
    with pytest.raises(ValueError, match="unknown venue"):
        score_mark_oracle_dislocation_causal([unknown_map])
    with pytest.raises(ValueError, match="unknown venue"):
        simulate_oracle_mark_arb([unknown_map])

    # Explicit valid interval on an unknown venue is still accepted (with fee_schedule_verified=False)
    unknown_explicit = dict(base_mapping, venue="unknown_dex_xyz", funding_interval_h=8)
    coerced_unk = oma._coerce_bar(unknown_explicit)
    assert coerced_unk.funding_interval_h == 8


def test_audit_a2_m3_synthetic_series_resolves_canonical_funding_interval_and_scales_rate() -> None:
    """Audit A2 Finding M3: `make_synthetic_oracle_mark_series(..., venue=...)` MUST resolve
    `funding_interval_h = _resolve_canonical_funding_interval_h(venue)` (`8` for Binance/OKX/Bybit,
    `1` for Hyperliquid) and convert the generated hourly funding rate to a per-settlement rate
    (`hourly_rate * interval_h`) before constructing each bar."""
    bars_bin = make_synthetic_oracle_mark_series(n_bars=96, venue="binance", seed=20261122)
    bars_hl = make_synthetic_oracle_mark_series(n_bars=96, venue="hyperliquid", seed=20261122)

    assert len(bars_bin) == 96
    assert len(bars_hl) == 96
    for b_bin, b_hl in zip(bars_bin, bars_hl):
        assert b_bin.venue == "binance"
        assert b_bin.funding_interval_h == 8
        assert b_hl.venue == "hyperliquid"
        assert b_hl.funding_interval_h == 1
        # Per-settlement 8h rate == 8 * 1h rate, so annualized & per-bar funding rates match!
        assert b_bin.funding_rate == pytest.approx(b_hl.funding_rate * 8.0, abs=1e-7)
        assert annualize_funding_rate(b_bin.funding_rate, b_bin.funding_interval_h) == pytest.approx(
            annualize_funding_rate(b_hl.funding_rate, b_hl.funding_interval_h),
            abs=1e-3,
        )
        assert funding_rate_per_bar(
            b_bin.funding_rate, b_bin.funding_interval_h, b_bin.bar_hours
        ) == pytest.approx(
            funding_rate_per_bar(b_hl.funding_rate, b_hl.funding_interval_h, b_hl.bar_hours),
            abs=1e-7,
        )

    # Also verify OKX/Bybit resolve 8h canonical clock and unknown venue fails closed
    for v_8h in ("okx", "bybit"):
        v_bars = make_synthetic_oracle_mark_series(n_bars=24, venue=v_8h, seed=7)
        assert all(b.funding_interval_h == 8 for b in v_bars)

    with pytest.raises(ValueError, match="unknown venue"):
        make_synthetic_oracle_mark_series(n_bars=24, venue="unknown_dex_xyz")
