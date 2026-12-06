"""Wave 49-S5 (Pure Lane A) test suite:
- All 8 upgraded causal Missed Frontiers (F01-F08) under apex/frontiers/
- Zero-copy DuckDB data/depth + data/m1 mining & CI offline fallback in apex/data_catalog.py
- Center Book Internal Crossing (P13), BOCPD/Conformal risk scaling, and mechanical Three-Plane Isolation
  in apex/fund/portfolio_router.py & apex/fund/multi_exec_orchestrator.py
- Exact-Decimal DSR / CSCV PBO / Purged Walk-Forward Real-Lake Batch Certifier (F01-F08 & P01-P16)
  in apex/fund/benchmark_certifier.py & apex/replay_harness.py
"""
from __future__ import annotations

import ast
import copy
import json
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from apex import data_catalog
from apex.frontiers import (
    FRONTIER_IDS,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    build_frontiers_v2_suite_snapshot,
    generate_frontier_sleeve_intents,
    verify_frontiers_v2_suite_snapshot,
)
from apex.frontiers.common import (
    STATUS_AWAITING_EXTERNAL_VENUE_DATA,
    STATUS_REAL_DATA_RECORDED_FAILURE,
    STATUS_REAL_DATA_VERIFIED,
    FrontierError,
    assert_viewer_safe,
    canonical_json,
    compute_content_sha256,
    dec,
    prove_prefix_causality,
    verify_frontier_envelope,
)
from apex.frontiers.f01_portfolio_margin import (
    VENUE_MARGIN_TABLES,
    compute_haircut_and_margin_matrix,
    compute_liquidation_distance,
    cross_venue_unnettable_pair,
    optimize_collateral_and_liquidation_distance,
    run_f01_engine,
)
from apex.frontiers.f02_microstructure_l2 import (
    compute_l2_microprice_skew,
    run_f02_engine,
    simulate_maker_queue_fill,
)
from apex.frontiers.f03_kimchi_arb import (
    evaluate_kimchi_rail_economics,
    evaluate_rail_readiness,
    run_f03_engine,
    score_kimchi_premium,
)
from apex.frontiers.f04_cme_weekend_gap import (
    cme_weekend_window_utc,
    compute_weekend_fade_decorrelation,
    evaluate_monday_basis_convergence,
    is_us_dst,
    run_f04_engine,
)
from apex.frontiers.f05_pendle_yield_rotator import (
    evaluate_yt_implied_vs_realized_arb,
    price_pt_convergence,
    route_collateral_stack,
    run_f05_engine,
)
from apex.frontiers.f06_launchpool_premarket import (
    evaluate_premarket_convergence,
    f06_tge_and_unlock_signal,
    run_f06_engine,
    score_post_tge_decay,
)
from apex.frontiers.f07_options_skew_gex import (
    evaluate_25d_skew_surface,
    evaluate_calendar_term_structure,
    evaluate_dealer_gex_pin_h12,
    evaluate_gamma_scalp_dispersion,
    run_f07_engine,
)
from apex.frontiers.f08_bridge_intent_solver import (
    CLEAN_OFA_STRATEGIES,
    DRIFT_PROGRAM_ID,
    MAX_COW_SOLVER_SURPLUS_SHARE_BPS,
    bridge_imbalance_fee_bp,
    enforce_hard_line_1_clean_intent,
    evaluate_intent_solver_fill,
    is_blocked_drift,
    match_cow_two_way_exact,
    plan_multichain_solver_fills,
    run_f08_engine,
)
from apex.fund.benchmark_certifier import (
    ORIGIN_AWAITING_EXTERNAL_DATA,
    ORIGIN_CI_SYNTHETIC_FIXTURE,
    ORIGIN_REAL_LOCAL_LAKE,
    VERDICT_AWAITING_EXTERNAL_VENUE_DATA,
    VERDICT_FAIL_CAUSALITY_LEAK,
    VERDICT_REAL_DATA_RECORDED_FAILURE,
    VERDICT_REAL_DATA_VERIFIED,
    VERDICT_SYNTHETIC_FIXTURE_PLUMBING_ONLY,
    BatchCertCandidate,
    certify_batch_candidates,
    compute_decimal_cscv_pbo,
    compute_decimal_dsr,
    compute_decimal_purged_walk_forward,
    verify_batch_certification_report,
)
from apex.fund.multi_exec_orchestrator import (
    CENTER_BOOK_SCHEMA,
    SleeveExposure,
    run_center_book_multi_exec_cycle,
    run_multi_exec_cycle,
    snapshot_body_digest,
)
from apex.fund.portfolio_router import (
    ALL_CENTER_BOOK_SLEEVES,
    BOCPD_DEFENSIVE_SCALE,
    FRONTIER_SLEEVES,
    BocpdConformalRiskScale,
    PlaneIsolationConfig,
    SleeveBudget,
    SleeveIntent,
    ThreePlaneIsolationError,
    VenueState,
    assert_three_plane_isolation,
    route_center_book_cycle,
)
from apex.replay_harness import (
    FRONTIER_CERT_SPECS,
    PILLAR_CERT_SPECS,
    run_real_lake_batch_certification,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
NO_DATA_DIR = Path("Z:/apex-w49-ci-no-data-dir")
NO_STATE_DIR = Path("Z:/apex-w49-ci-no-state-dir")
FIXED_NOW_MS = 1_796_038_920_192


# ---------------------------------------------------------------------------
# 1. Constitutional, Pure Lane A & Common Invariants
# ---------------------------------------------------------------------------


def test_constitutional_flags_and_zero_live_imports() -> None:
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert data_catalog.PAPER_SHADOW_ONLY is True
    assert data_catalog.LIVE_ORDER_CAPABLE is False

    frontiers_dir = REPO_ROOT / "apex" / "frontiers"
    py_files = sorted(frontiers_dir.glob("*.py"))
    assert len(py_files) == 11  # __init__, common, suite, f01..f08
    for fp in py_files:
        tree = ast.parse(fp.read_text(encoding="utf-8"), filename=str(fp))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("apex.live"), f"forbidden live import in {fp.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("apex.live"), f"forbidden live import in {fp.name}"


def test_common_decimal_fail_closed_and_viewer_safety() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", True, False, None, ""):
        with pytest.raises(FrontierError):
            dec(bad, "bad")

    # Zero raw float on canonical wire
    with pytest.raises(TypeError):
        canonical_json({"x": 1.25})

    # Viewer safety blocks URLs, raw 0x addresses, and host filesystem paths
    with pytest.raises(ValueError):
        assert_viewer_safe({"link": "https://example.com/api"})
    with pytest.raises(ValueError):
        assert_viewer_safe({"wallet": "0x1111111111111111111111111111111111111111"})
    with pytest.raises(ValueError):
        assert_viewer_safe({"path": "C:\\Users\\User\\secret.json"})


def test_prefix_causality_proves_clean_and_catches_leaky_and_vacuous() -> None:
    rng = np.random.default_rng(49_999)
    px = 100.0 * np.exp(np.cumsum(rng.normal(0.001, 0.02, 240)))

    def causal_fn(close: np.ndarray) -> np.ndarray:
        out = np.zeros_like(close)
        for i in range(5, len(close)):
            out[i] = 1.0 if close[i] > close[i - 5] else -1.0
        return out

    proof = prove_prefix_causality(causal_fn, {"close": px}, seed=49)
    assert proof["passed"] is True
    assert proof["vacuous"] is False
    assert proof["negative_control_detected"] is True
    assert len(proof["prefix_sha256"]) == 64

    def leaky_fn(close: np.ndarray) -> np.ndarray:
        out = np.zeros_like(close)
        out[:-1] = np.sign(close[1:] - close[:-1])
        return out

    leaky_proof = prove_prefix_causality(leaky_fn, {"close": px}, seed=49)
    assert leaky_proof["passed"] is False

    def vacuous_fn(close: np.ndarray) -> np.ndarray:
        return np.zeros_like(close)

    vac_proof = prove_prefix_causality(vacuous_fn, {"close": px}, seed=49)
    assert vac_proof["passed"] is False
    assert vac_proof["vacuous"] is True


# ---------------------------------------------------------------------------
# 2. F01-F08 Production-Grade Frontier Engine Tests
# ---------------------------------------------------------------------------


def test_f01_portfolio_margin_matrix_liq_distance_and_unnettable_cross_venue() -> None:
    matrix = compute_haircut_and_margin_matrix()
    for venue in ("OKX_PM", "BYBIT_UTA", "DERIBIT_PM", "HYPERLIQUID_UNIFIED"):
        assert venue in VENUE_MARGIN_TABLES
        assert venue in matrix
        assert matrix[venue]["assets"]["USDC"]["haircut_rate"] == Decimal("0")

    # Same-venue PM strictly increases liquidation distance vs isolated for delta-hedged carry
    pm_liq = compute_liquidation_distance(
        collateral_usd=Decimal("100000"),
        collateral_asset="USDC",
        venue="OKX_PM",
        spot_long_notional_usd=Decimal("100000"),
        perp_short_notional_usd=Decimal("100000"),
        portfolio_margin=True,
    )
    iso_liq = compute_liquidation_distance(
        collateral_usd=Decimal("100000"),
        collateral_asset="USDC",
        venue="OKX_PM",
        spot_long_notional_usd=Decimal("100000"),
        perp_short_notional_usd=Decimal("100000"),
        portfolio_margin=False,
    )
    assert pm_liq["liquidation_distance_pct"] > iso_liq["liquidation_distance_pct"]

    # Cross-venue legs cannot net (pm_lift_multiplier == 1)
    xv = cross_venue_unnettable_pair(Decimal("2.0"), Decimal("10.0"))
    assert xv["pm_lift_multiplier"] == Decimal("1")

    opps = [
        {"venue": "OKX_PM", "instrument": "BTC-PERP", "collateral_asset": "USDC", "net_carry_apr_pct": Decimal("11.0"), "liquidity_usd": Decimal("50000000")},
        {"venue": "BYBIT_UTA", "instrument": "ETH-PERP", "collateral_asset": "USDC", "net_carry_apr_pct": Decimal("9.5"), "liquidity_usd": Decimal("50000000")},
        {"venue": "HYPERLIQUID_UNIFIED", "instrument": "SOL-PERP", "collateral_asset": "USDC", "net_carry_apr_pct": Decimal("10.0"), "liquidity_usd": Decimal("50000000")},
    ]
    alloc_pm = optimize_collateral_and_liquidation_distance(Decimal("100000"), opps, portfolio_margin=True, target_min_liq_distance_pct=Decimal("25"))
    alloc_iso = optimize_collateral_and_liquidation_distance(Decimal("100000"), opps, portfolio_margin=False, target_min_liq_distance_pct=Decimal("25"))
    assert alloc_pm["liq_distance_constraint_met"] is True
    assert alloc_iso["liq_distance_constraint_met"] is True
    assert alloc_pm["return_on_total_capital_pct"] >= alloc_iso["return_on_total_capital_pct"]

    env = run_f01_engine(data_dir=NO_DATA_DIR, state_dir=NO_STATE_DIR, now_ms=FIXED_NOW_MS)
    assert verify_frontier_envelope(env) is True
    assert env["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA
    assert env["causal_proof_passed"] is True


def test_f02_microstructure_l2_queue_fill_and_duckdb_fixture(tmp_path: Path) -> None:
    skew = compute_l2_microprice_skew(
        bids=[(Decimal("60000"), Decimal("30")), (Decimal("59995"), Decimal("20"))],
        asks=[(Decimal("60002"), Decimal("10")), (Decimal("60005"), Decimal("20"))],
    )
    assert skew["imbalance"] > Decimal("0")
    assert skew["microprice"] > skew["mid"]
    assert skew["skew_bp"] > Decimal("0")

    # Never mid-fill when bar low doesn't reach buy limit
    no_fill = simulate_maker_queue_fill(
        side="buy",
        order_notional_usd=Decimal("10000"),
        touch_px=Decimal("60000"),
        offset_bp=Decimal("5"),
        queue_ahead_usd=Decimal("50000"),
        opposing_taker_qvol_usd=Decimal("500000"),
        bar_low=Decimal("59990"),  # limit is 59970 -> never touched
        bar_high=Decimal("60050"),
        exit_px=Decimal("60040"),
    )
    assert no_fill["filled"] is False

    # Touch without depleting queue_ahead -> no fill
    queue_blocked = simulate_maker_queue_fill(
        side="buy",
        order_notional_usd=Decimal("10000"),
        touch_px=Decimal("60000"),
        offset_bp=Decimal("5"),
        queue_ahead_usd=Decimal("200000"),
        opposing_taker_qvol_usd=Decimal("50000"),
        bar_low=Decimal("59970"),
        bar_high=Decimal("60050"),
        exit_px=Decimal("60040"),
    )
    assert queue_blocked["filled"] is False

    # Price-through with slow cancel incurs larger adverse selection than HL <=40ms cancel priority
    fast_hl = simulate_maker_queue_fill(
        side="buy",
        order_notional_usd=Decimal("10000"),
        touch_px=Decimal("60000"),
        offset_bp=Decimal("1"),
        queue_ahead_usd=Decimal("10000"),
        opposing_taker_qvol_usd=Decimal("200000"),
        bar_low=Decimal("59900"),
        bar_high=Decimal("60010"),
        exit_px=Decimal("59980"),
        cancel_rtt_ms=Decimal("20"),
    )
    slow_cex = simulate_maker_queue_fill(
        side="buy",
        order_notional_usd=Decimal("10000"),
        touch_px=Decimal("60000"),
        offset_bp=Decimal("1"),
        queue_ahead_usd=Decimal("10000"),
        opposing_taker_qvol_usd=Decimal("200000"),
        bar_low=Decimal("59900"),
        bar_high=Decimal("60010"),
        exit_px=Decimal("59980"),
        cancel_rtt_ms=Decimal("120"),
    )
    assert fast_hl["filled"] is True and slow_cex["filled"] is True
    assert fast_hl["cancel_priority_credit"] is True
    assert slow_cex["cancel_priority_credit"] is False
    assert fast_hl["adverse_selection_bp"] < slow_cex["adverse_selection_bp"]

    # Zero-copy DuckDB mining on synthetic Parquet lake in tmp_path
    import pandas as pd

    (tmp_path / "m1").mkdir()
    (tmp_path / "depth").mkdir()
    ts_m1 = pd.date_range("2025-01-01 00:00:00", periods=600, freq="1min")
    rng = np.random.default_rng(49_002)
    closes = 60000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.0008, len(ts_m1))))
    df_m1 = pd.DataFrame(
        {
            "0": ts_m1,
            "open": closes,
            "high": closes * 1.001,
            "low": closes * 0.999,
            "close": closes,
            "qvol": rng.uniform(500_000.0, 3_000_000.0, len(ts_m1)),
            "tbq": rng.uniform(200_000.0, 1_500_000.0, len(ts_m1)),
        }
    )
    df_m1.to_parquet(tmp_path / "m1" / "BTC.parquet", index=False)

    ts_d = pd.date_range("2025-01-01 00:00:00", periods=30, freq="1h")
    df_d = pd.DataFrame(
        {
            "depth1": np.full(len(ts_d), 150_000_000.0),
            "depth5": np.full(len(ts_d), 500_000_000.0),
            "skew5": rng.normal(0.02, 0.05, len(ts_d)),
        },
        index=ts_d,
    )
    df_d.to_parquet(tmp_path / "depth" / "BTCUSDT.parquet")

    mined = data_catalog.mine_depth_and_m1_duckdb(tmp_path, "BTC", m1_start_utc="2025-01-01 00:00:00")
    import importlib.util

    if importlib.util.find_spec("duckdb") is not None:
        assert mined["available"] is True
        assert mined["has_m1"] is True
        assert mined["has_depth"] is True
        assert len(mined["m1_bars"]) == 600
        assert mined["depth_summary"]["row_count"] == 30
        assert len(mined["m5_bars"]) >= 100
    else:  # DuckDB is optional (not in requirements.lock, so absent on the CI runner): the miner must degrade honestly, never fabricate
        assert mined["available"] is False

    # Offline CI fallback
    missing = data_catalog.mine_depth_and_m1_duckdb(NO_DATA_DIR, "BTC")
    assert missing["available"] is False
    env_ci = run_f02_engine(data_dir=NO_DATA_DIR, now_ms=FIXED_NOW_MS)
    assert verify_frontier_envelope(env_ci) is True
    assert env_ci["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA


def test_f03_kimchi_dual_venue_economics_and_fail_closed_rail(tmp_path: Path) -> None:
    scored = score_kimchi_premium(
        upbit_krw_px=Decimal("87450000"),
        bithumb_krw_px=Decimal("87650000"),
        global_perp_usd_px=Decimal("61200"),
        fx_krw_per_usd=Decimal("1405"),
    )
    assert scored["best_korean_venue"] == "BITHUMB"
    assert scored["bithumb_premium_bp"] > scored["upbit_premium_bp"] > Decimal("0")

    low_econ = evaluate_kimchi_rail_economics(Decimal("20"))
    high_econ = evaluate_kimchi_rail_economics(Decimal("350"))
    assert low_econ["positive_net_edge"] is False
    assert high_econ["positive_net_edge"] is True
    assert high_econ["net_bp_per_loop"] > low_econ["net_bp_per_loop"]

    # Rail readiness fails closed by default
    blocked = evaluate_rail_readiness()
    assert blocked["lawful_rail_ready"] is False
    assert blocked["compliance_status"] == "BLOCKED_NO_LAWFUL_KRW_RAIL"

    # Fresh live state file in tmp_path parses cleanly while still blocked on rail readiness
    state_fp = tmp_path / "stable_depeg_kimchi_live.json"
    state_fp.write_text(
        json.dumps(
            {
                "generated_at_utc": datetime.fromtimestamp(FIXED_NOW_MS / 1000, tz=timezone.utc).isoformat(),
                "kimchi_samples": [{"premium_bp": "42.5"}, {"premium_bp": "55.0"}],
            }
        ),
        encoding="utf-8",
    )
    env = run_f03_engine(state_dir=tmp_path, now_ms=FIXED_NOW_MS)
    assert verify_frontier_envelope(env) is True
    assert env["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA
    assert env["result"]["rail_readiness"]["lawful_rail_ready"] is False


def test_f04_cme_dst_windows_basis_convergence_and_weekend_fade_decorrelation() -> None:
    assert is_us_dst(date(2025, 7, 11)) is True
    assert is_us_dst(date(2025, 1, 10)) is False
    close_s, open_s = cme_weekend_window_utc(date(2025, 7, 11))
    close_w, open_w = cme_weekend_window_utc(date(2025, 1, 10))
    assert (close_s.hour, open_s.hour) == (21, 22)
    assert (close_w.hour, open_w.hour) == (22, 23)

    conv_pos = evaluate_monday_basis_convergence(cme_open_px=Decimal("61650"), perp_open_px=Decimal("61200"))
    conv_neg = evaluate_monday_basis_convergence(cme_open_px=Decimal("60750"), perp_open_px=Decimal("61200"))
    assert conv_pos["perp_direction"] == "long_perp"
    assert conv_neg["perp_direction"] == "short_perp"
    assert conv_pos["excess_basis_bp"] > Decimal("0")

    # Orthogonal series passes de-correlation; identical series fails
    x = [0.01, -0.02, 0.015, -0.005, 0.02, -0.01, 0.005, -0.015, 0.012, -0.008]
    y_orth = [-0.015, 0.005, 0.02, 0.01, -0.005, 0.015, -0.02, -0.002, 0.004, 0.012]
    decorr = compute_weekend_fade_decorrelation(x, y_orth)
    corr_same = compute_weekend_fade_decorrelation(x, x)
    assert decorr["decorrelated_pass"] is True
    assert decorr["orthogonal_variance_share"] > Decimal("0.80")
    assert corr_same["decorrelated_pass"] is False

    env = run_f04_engine(data_dir=NO_DATA_DIR, now_ms=FIXED_NOW_MS)
    assert verify_frontier_envelope(env) is True
    assert env["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA


def test_f05_pendle_pt_yt_parity_depeg_guard_and_collateral_stack() -> None:
    pt_ok = price_pt_convergence(pt_price=Decimal("0.975"), days_to_maturity=Decimal("90"), notional_usd=Decimal("50000"))
    assert pt_ok["allowed"] is True
    assert pt_ok["pt_price"] + pt_ok["yt_implied_price"] == Decimal("1.000000")
    assert pt_ok["gross_fixed_apy_pct"] > pt_ok["net_fixed_apy_pct"] > Decimal("0")

    # Stablecoin depeg < 0.995 refused
    pt_depeg = price_pt_convergence(
        pt_price=Decimal("0.975"),
        days_to_maturity=Decimal("90"),
        notional_usd=Decimal("50000"),
        underlying_price=Decimal("0.985"),
    )
    assert pt_depeg["allowed"] is False

    yt_long = evaluate_yt_implied_vs_realized_arb(
        pt_price=Decimal("0.975"),
        days_to_maturity=Decimal("90"),
        expected_realized_floating_apy_pct=Decimal("18.0"),
    )
    yt_short = evaluate_yt_implied_vs_realized_arb(
        pt_price=Decimal("0.950"),
        days_to_maturity=Decimal("90"),
        expected_realized_floating_apy_pct=Decimal("6.0"),
    )
    assert yt_long["action"] == "LONG_YT_FLOATING_CHEAP"
    assert yt_short["action"] == "LONG_PT_FIXED_RICH"

    # Collateral stacking router enforces T-Bill floor and excludes depegged slot
    stack = route_collateral_stack(
        capital_usd=Decimal("100000"),
        slots=[
            {"name": "tbill", "bucket": "T_BILL", "gross_apy_pct": Decimal("4.5"), "risk_haircut_bp": Decimal("10"), "max_weight": Decimal("1.0")},
            {"name": "susde", "bucket": "SUSDE", "gross_apy_pct": Decimal("12.0"), "risk_haircut_bp": Decimal("150"), "max_weight": Decimal("0.35"), "depegged": True},
            {"name": "hlp", "bucket": "HLP", "gross_apy_pct": Decimal("11.0"), "risk_haircut_bp": Decimal("200"), "max_weight": Decimal("0.40")},
            {"name": "aave", "bucket": "AAVE_V3_USDC", "gross_apy_pct": Decimal("6.5"), "risk_haircut_bp": Decimal("50"), "max_weight": Decimal("0.50")},
        ],
        min_tbill_floor_share=Decimal("0.20"),
    )
    assert stack["status"] == "OK"
    by_slot = {row["name"]: row for row in stack["allocations"]}
    assert by_slot["tbill"]["weight"] >= Decimal("0.20")
    assert "susde" not in by_slot
    assert "susde" in stack["excluded"]

    env = run_f05_engine(data_dir=NO_DATA_DIR, state_dir=NO_STATE_DIR, now_ms=FIXED_NOW_MS)
    assert verify_frontier_envelope(env) is True
    assert env["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA


def test_f06_launchpool_premarket_venues_and_tge_decay() -> None:
    for venue in ("HL_HYPERP", "BINANCE_LAUNCHPOOL", "BYBIT_PREMARKET"):
        res = evaluate_premarket_convergence(
            venue=venue,
            premarket_perp_px=Decimal("1.30"),
            expected_spot_tge_px=Decimal("1.00"),
            funding_apr_pct=Decimal("25.0"),
            days_to_tge=Decimal("7"),
            launchpool_supply_pct_of_float=Decimal("12.0"),
            borrow_cost_apr_pct=Decimal("8.0"),
        )
        assert res["venue"] == venue
        assert res["gross_basis_bp"] > Decimal("0")

    high_decay = score_post_tge_decay(
        fdv_to_mcap_ratio=Decimal("12.0"),
        launchpool_airdrop_pct_of_float=Decimal("25.0"),
        day3_vs_day1_volume_ratio=Decimal("0.18"),
        perp_funding_8h_bp=Decimal("8.0"),
    )
    assert high_decay["verdict"] == "HIGH_DECAY_SHORT_CANDIDATE"
    assert high_decay["decay_pressure_score"] >= Decimal("65")

    # Unlock signal stays causal
    unlocked = np.concatenate([np.full(50, 100.0), np.full(50, 110.0), np.full(50, 125.0)])
    qvol = np.full(150, 5_000_000.0)
    sig = f06_tge_and_unlock_signal(unlocked, qvol)
    assert np.any(sig != 0.0)

    env = run_f06_engine(data_dir=NO_DATA_DIR, now_ms=FIXED_NOW_MS)
    assert verify_frontier_envelope(env) is True
    assert env["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA


def test_f07_options_25d_skew_calendar_gamma_scalp_and_h12_gex() -> None:
    skew = evaluate_25d_skew_surface(
        deribit_atm_iv=Decimal("0.55"),
        deribit_put25_iv=Decimal("0.60"),
        deribit_call25_iv=Decimal("0.53"),
        ibit_atm_iv=Decimal("0.51"),
        ibit_put25_iv=Decimal("0.55"),
        ibit_call25_iv=Decimal("0.52"),
    )
    assert skew["deribit_rr25_vol_pts"] == Decimal("-7.0000")
    assert skew["deribit_minus_ibit_atm_vol_pts"] == Decimal("4.0000")

    cal = evaluate_calendar_term_structure(
        spot=Decimal("61200"),
        strike=Decimal("61200"),
        iv_front=Decimal("0.62"),
        iv_back=Decimal("0.56"),
        front_days=Decimal("7"),
        back_days=Decimal("30"),
    )
    assert cal["vega_neutral_front_per_back"] > Decimal("1")
    assert cal["term_regime"] == "BACKWARDATION_CALENDAR_FAVORABLE"

    gscalp = evaluate_gamma_scalp_dispersion(
        spot=Decimal("61200"),
        implied_vol=Decimal("0.50"),
        expected_realized_vol=Decimal("0.68"),
        tenor_days=Decimal("7"),
    )
    assert gscalp["daily_breakeven_move_pct"] > Decimal("0")
    assert gscalp["action"] == "LONG_GAMMA_SCALP"

    # H12 Dealer GEX pinning: positive GEX magnet vs negative GEX breakout caution
    pos_gex = evaluate_dealer_gex_pin_h12(
        spot=Decimal("61200"),
        hours_to_expiry=Decimal("12"),
        oi_strikes=[
            {"strike": Decimal("60000"), "call_oi": Decimal("400"), "put_oi": Decimal("900"), "iv": Decimal("0.55")},
            {"strike": Decimal("62000"), "call_oi": Decimal("2500"), "put_oi": Decimal("200"), "iv": Decimal("0.52")},
        ],
    )
    assert pos_gex["dealer_gamma_regime"] == "POSITIVE_GAMMA_PINNING"
    assert pos_gex["magnet_strike"] == Decimal("62000.0000")
    assert pos_gex["h12_action"] == "TRADE_TOWARD_MAGNET_PIN"
    assert pos_gex["h12_direction"] == 1

    neg_gex = evaluate_dealer_gex_pin_h12(
        spot=Decimal("61200"),
        hours_to_expiry=Decimal("12"),
        oi_strikes=[
            {"strike": Decimal("60000"), "call_oi": Decimal("100"), "put_oi": Decimal("2500"), "iv": Decimal("0.58")},
            {"strike": Decimal("62000"), "call_oi": Decimal("100"), "put_oi": Decimal("1200"), "iv": Decimal("0.55")},
        ],
    )
    assert neg_gex["dealer_gamma_regime"] == "NEGATIVE_GAMMA_ACCELERATION"
    assert neg_gex["h12_action"] == "GAMMA_BREAKOUT_CAUTION_NO_FADE"

    # Duplicate strikes fail closed
    with pytest.raises(FrontierError):
        evaluate_dealer_gex_pin_h12(
            spot=Decimal("61200"),
            hours_to_expiry=Decimal("12"),
            oi_strikes=[
                {"strike": Decimal("62000"), "call_oi": Decimal("100"), "put_oi": Decimal("100"), "iv": Decimal("0.5")},
                {"strike": Decimal("62000"), "call_oi": Decimal("200"), "put_oi": Decimal("200"), "iv": Decimal("0.5")},
            ],
        )

    env = run_f07_engine(data_dir=NO_DATA_DIR, state_dir=NO_STATE_DIR, now_ms=FIXED_NOW_MS)
    assert verify_frontier_envelope(env) is True
    assert env["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA


def test_f08_hard_line_1_drift_block_cow_clearing_and_solver_planner() -> None:
    assert "cow_p2p_match" in CLEAN_OFA_STRATEGIES
    assert MAX_COW_SOLVER_SURPLUS_SHARE_BPS == Decimal("5000")
    assert is_blocked_drift(DRIFT_PROGRAM_ID) is True
    assert is_blocked_drift("drift_v2_perp") is True
    assert is_blocked_drift("across") is False

    # Hard Line 1 clean intent enforcement
    ok = enforce_hard_line_1_clean_intent(strategy_class="cow_p2p_match", protocol="cow")
    assert ok["compliant"] is True
    for bad_kwargs in (
        {"strategy_class": "sandwich_attack", "protocol": "uniswapx"},
        {"strategy_class": "cow_p2p_match", "protocol": DRIFT_PROGRAM_ID},
        {"strategy_class": "cow_p2p_match", "protocol": "cow", "is_sandwich": True},
        {"strategy_class": "cow_p2p_match", "protocol": "cow", "is_frontrun": True},
        {"strategy_class": "cow_p2p_match", "protocol": "cow", "extracts_user_slippage": True},
        {"strategy_class": "cow_p2p_match", "protocol": "cow", "tx_index": 5, "target_tx_index": 6},
    ):
        with pytest.raises(FrontierError):
            enforce_hard_line_1_clean_intent(**bad_kwargs)

    # Quadratic bridge fee monotonicity
    assert bridge_imbalance_fee_bp(Decimal("0.4")) > bridge_imbalance_fee_bp(Decimal("0.8")) > bridge_imbalance_fee_bp(Decimal("1.0"))

    # Exact 2-way CoW uniform clearing & >5000 bps cap refusal
    cow = match_cow_two_way_exact(
        sell_a=Decimal("10000"),
        min_buy_b=Decimal("9950"),
        sell_b=Decimal("10100"),
        min_buy_a=Decimal("9900"),
        solver_surplus_share_bps=Decimal("2500"),
    )
    assert cow["matched"] is True
    assert cow["amm_fee_paid"] == Decimal("0")
    assert cow["user1_surplus_b"] > Decimal("0") and cow["user2_surplus_a"] > Decimal("0")

    with pytest.raises(FrontierError):
        match_cow_two_way_exact(
            sell_a=Decimal("10000"),
            min_buy_b=Decimal("9950"),
            sell_b=Decimal("10100"),
            min_buy_a=Decimal("9900"),
            solver_surplus_share_bps=Decimal("5001"),
        )

    # All 4 protocols supported; Drift refused hard
    for proto in ("across", "stargate", "cow", "uniswapx"):
        fill = evaluate_intent_solver_fill(fill_usd=Decimal("25000"), protocol=proto, balance_ratio=Decimal("0.55"))
        assert fill["protocol"] == proto.upper()
        assert fill["fill_rate_prob"] > Decimal("0")

    with pytest.raises(FrontierError, match="BLOCKED_PROTOCOL_DRIFT"):
        evaluate_intent_solver_fill(fill_usd=Decimal("25000"), protocol="drift_v2")

    plan = plan_multichain_solver_fills(
        opportunities=[
            {"id": "op1", "chain": "arbitrum", "protocol": "across", "fill_usd": Decimal("10000"), "balance_ratio": Decimal("0.50")},
            {"id": "op2", "chain": "base", "protocol": "cow", "fill_usd": Decimal("10000"), "balance_ratio": Decimal("0.60")},
        ],
        inventory_usd_by_chain={"arbitrum": Decimal("20000"), "base": Decimal("20000")},
    )
    assert len(plan["chosen"]) >= 1

    env = run_f08_engine(now_ms=FIXED_NOW_MS)
    assert verify_frontier_envelope(env) is True
    assert env["honest_status"] == STATUS_AWAITING_EXTERNAL_VENUE_DATA


def test_frontiers_suite_snapshot_tamper_detection_and_intent_bridge() -> None:
    snap = build_frontiers_v2_suite_snapshot(
        data_dir=NO_DATA_DIR,
        state_dir=NO_STATE_DIR,
        now_ms=FIXED_NOW_MS,
    )
    assert verify_frontiers_v2_suite_snapshot(snap) is True
    assert snap["summary"]["frontiers_built"] == 8
    assert snap["summary"]["causal_proofs_passed"] == 8
    assert snap["summary"]["by_honest_status"][STATUS_REAL_DATA_VERIFIED] == 0
    assert snap["summary"]["by_honest_status"][STATUS_AWAITING_EXTERNAL_VENUE_DATA] == 8

    # Tampering any field breaks suite verification
    tampered = copy.deepcopy(snap)
    tampered["frontiers"][0]["honest_status"] = STATUS_REAL_DATA_VERIFIED
    assert verify_frontiers_v2_suite_snapshot(tampered) is False

    # Intent bridge emits valid frontier_f01..frontier_f08 intents
    intents = generate_frontier_sleeve_intents(snap, base_notional_usd=Decimal("2000"))
    assert len(intents) == 8
    assert {it.sleeve for it in intents} == set(FRONTIER_SLEEVES)
    assert all(it.qty > Decimal("0") and it.reduce_only is False for it in intents)


# ---------------------------------------------------------------------------
# 3. Center Book Internal Crossing (P13), BOCPD Scaling & Three-Plane Isolation
# ---------------------------------------------------------------------------


def _make_isolation() -> PlaneIsolationConfig:
    return PlaneIsolationConfig(
        apex_trading_address="0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        apex_account_mode="unified",
        intafaced_builder_address="0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        intafaced_builder_mode="standard",
    )


def _make_venues() -> dict[str, VenueState]:
    return {
        "hyperliquid": VenueState(
            venue="hyperliquid",
            equity_usd=Decimal("1000000"),
            margin_used_usd=Decimal("100000"),
            margin_tier="GREEN",
            health="up",
            max_margin_use=Decimal("0.80"),
        )
    }


def _make_budgets() -> dict[str, SleeveBudget]:
    return {
        sleeve: SleeveBudget(
            sleeve=sleeve,
            capital_usd=Decimal("250000"),
            max_gross_usd=Decimal("250000"),
            max_net_usd=Decimal("250000"),
            max_drawdown_pct=Decimal("10"),
            allowed_venues=("hyperliquid",),
        )
        for sleeve in ALL_CENTER_BOOK_SLEEVES
    }


def test_center_book_internal_crossing_bocpd_scaling_and_reduction_immunity() -> None:
    iso = _make_isolation()
    venues = _make_venues()
    budgets = _make_budgets()
    mid = Decimal("60000")

    intents = [
        # Standard sleeve buy 2 BTC ($120,000) -> scaled by 0.50 under TRANSITION_WATCH -> 1 BTC ($60,000)
        SleeveIntent(
            intent_id="std-buy-1",
            sleeve="prop_mm",
            venue="hyperliquid",
            symbol="BTC",
            side="buy",
            qty=Decimal("2"),
            limit_px=Decimal("60060"),
            mid_px=mid,
            reduce_only=False,
            reason="mm_rebalance",
        ),
        # Frontier F01 sell 1 BTC ($60,000) -> stale BOCPD fails closed to 0.15x -> 0.15 BTC ($9,000)
        SleeveIntent(
            intent_id="f01-sell-1",
            sleeve="frontier_f01",
            venue="hyperliquid",
            symbol="BTC",
            side="sell",
            qty=Decimal("1"),
            limit_px=Decimal("59940"),
            mid_px=mid,
            reduce_only=False,
            reason="f01_carry_hedge",
        ),
        # Frontier F04 sell 0.50 BTC reduce_only=True -> MUST BE 100% IMMUNE even under stale BOCPD!
        SleeveIntent(
            intent_id="f04-reduce-1",
            sleeve="frontier_f04",
            venue="hyperliquid",
            symbol="BTC",
            side="sell",
            qty=Decimal("0.5"),
            limit_px=Decimal("59940"),
            mid_px=mid,
            reduce_only=True,
            reason="risk_flatten",
        ),
    ]

    bocpd = {
        "prop_mm": BocpdConformalRiskScale(
            sleeve="prop_mm",
            changepoint_prob=Decimal("0.45"),
            conformal_uncertainty_ratio=Decimal("1.20"),
            size_multiplier=Decimal("0.80"),
            regime_state="TRANSITION_WATCH",
            as_of_ms=FIXED_NOW_MS - 5_000,
        ),
        "frontier_f01": BocpdConformalRiskScale(
            sleeve="frontier_f01",
            changepoint_prob=Decimal("0.10"),
            conformal_uncertainty_ratio=Decimal("1.00"),
            size_multiplier=Decimal("1.00"),
            regime_state="STABLE",
            as_of_ms=FIXED_NOW_MS - 10_000_000,  # STALE -> fail closed to 0.15x!
            max_age_ms=3_600_000,
        ),
        "frontier_f04": BocpdConformalRiskScale(
            sleeve="frontier_f04",
            changepoint_prob=Decimal("0.99"),
            conformal_uncertainty_ratio=Decimal("5.00"),
            size_multiplier=Decimal("0.00"),
            regime_state="CHANGEPOINT_TRIGGER",
            as_of_ms=FIXED_NOW_MS - 10_000_000,  # STALE + ZERO -> MUST NOT block reduce_only!
            max_age_ms=3_600_000,
        ),
    }

    cb = route_center_book_cycle(
        intents,
        isolation=iso,
        now_ms=FIXED_NOW_MS,
        budgets=budgets,
        venues=venues,
        sleeve_positions_usd={s: {} for s in ALL_CENTER_BOOK_SLEEVES},
        sleeve_drawdowns_pct={s: Decimal("0") for s in ALL_CENTER_BOOK_SLEEVES},
        fee_rates={"hyperliquid": Decimal("0.00045")},
        bocpd_scales=bocpd,
    )
    assert cb.three_plane_isolated is True
    assert len(cb.center_book_sha256) == 64
    assert "prop_mm" in cb.standard_sleeves_active
    assert set(cb.frontier_sleeves_active) == {"frontier_f01", "frontier_f04"}

    adj_by_id = {a.intent_id: a for a in cb.bocpd_adjustments}
    assert adj_by_id["std-buy-1"].applied_multiplier == Decimal("0.50")
    assert adj_by_id["std-buy-1"].scaled_qty == Decimal("1.00")
    assert adj_by_id["std-buy-1"].degraded_fail_closed is False

    assert adj_by_id["f01-sell-1"].applied_multiplier == BOCPD_DEFENSIVE_SCALE
    assert adj_by_id["f01-sell-1"].scaled_qty == Decimal("0.15")
    assert adj_by_id["f01-sell-1"].degraded_fail_closed is True

    # Reduction never appears in bocpd_adjustments and keeps full 0.5 BTC qty
    assert "f04-reduce-1" not in adj_by_id
    acc_by_id = {leg.intent_id: leg for leg in cb.plan.accepted_intents}
    assert acc_by_id["f04-reduce-1"].qty == Decimal("0.5")

    # Exact Decimal notional conservation & internal crossing savings > 0
    assert cb.internal_crossed_side_notional_usd + cb.external_routed_notional_usd == cb.gross_accepted_notional_usd
    assert cb.internal_matched_notional_usd == Decimal("0.65") * mid
    assert cb.estimated_fee_savings_usd > Decimal("0")


def test_mechanical_three_plane_isolation_blocks_intafaced_customer_and_secret_keys() -> None:
    iso = _make_isolation()
    secret_val = "ULTRA_SECRET_TOKEN_999"

    for bad_key in (
        "customer_orders",
        "intafaced_customer_id",
        "client_order_book",
        "custodial_wallet",
        "private_key",
        "customer_balances",
    ):
        with pytest.raises(ThreePlaneIsolationError) as exc_info:
            assert_three_plane_isolation(iso, {bad_key: secret_val})
        assert secret_val not in str(exc_info.value)

    # Same-address violation between APEX unified trading account and Intafaced builder address
    bad_iso = PlaneIsolationConfig(
        apex_trading_address="0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        apex_account_mode="unified",
        intafaced_builder_address="0xAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        intafaced_builder_mode="standard",
    )
    with pytest.raises(ThreePlaneIsolationError):
        assert_three_plane_isolation(bad_iso)


def test_multi_exec_orchestrator_center_book_cycle_and_address_masking() -> None:
    iso = _make_isolation()
    venues = list(_make_venues().values())
    budgets = list(_make_budgets().values())
    snap = build_frontiers_v2_suite_snapshot(data_dir=NO_DATA_DIR, state_dir=NO_STATE_DIR, now_ms=FIXED_NOW_MS)
    frontier_intents = generate_frontier_sleeve_intents(snap, base_notional_usd=Decimal("3000"))

    std_intent = SleeveIntent(
        intent_id="mm-counter-1",
        sleeve="prop_mm",
        venue="hyperliquid",
        symbol="BTC",
        side="buy",
        qty=Decimal("0.20"),
        limit_px=Decimal("61261.2"),
        mid_px=Decimal("61200"),
        reduce_only=False,
        reason="mm_counter",
    )
    bocpd = {
        "*": BocpdConformalRiskScale(
            sleeve="*",
            changepoint_prob=Decimal("0.15"),
            conformal_uncertainty_ratio=Decimal("1.05"),
            size_multiplier=Decimal("0.85"),
            regime_state="STABLE",
            as_of_ms=FIXED_NOW_MS - 1_000,
        )
    }

    exposures = {s: SleeveExposure(positions_usd={}, drawdown_pct=Decimal("0")) for s in ALL_CENTER_BOOK_SLEEVES}
    cb_snap = run_center_book_multi_exec_cycle(
        now_ms=FIXED_NOW_MS,
        isolation=iso,
        venue_states=venues,
        sleeve_budgets=budgets,
        sleeve_exposures=exposures,
        sleeve_intents=[std_intent],
        frontier_intents=frontier_intents,
        bocpd_conformal_scales=bocpd,
        fee_bp_by_venue={"hyperliquid": Decimal("4.5")},
    )
    assert cb_snap["schema"] == CENTER_BOOK_SCHEMA
    assert cb_snap["paper_shadow_only"] is True
    assert cb_snap["live_order_capable"] is False
    assert cb_snap["three_plane_isolated"] is True
    assert cb_snap["kpis"]["internal_cross_count"] >= 1
    assert Decimal(cb_snap["kpis"]["estimated_fee_savings_usd"]) > Decimal("0")
    assert cb_snap["snapshot_sha256"] == snapshot_body_digest(cb_snap)

    # Zero raw 40-hex 0x addresses leaked into serialized snapshot
    raw = json.dumps(cb_snap)
    assert re.search(r"0x[0-9a-fA-F]{40}", raw) is None

    # Backwards-compatible run_multi_exec_cycle also accepts frontier_intents + bocpd_conformal_scales
    multi_snap = run_multi_exec_cycle(
        now_ms=FIXED_NOW_MS,
        isolation=iso,
        telemetry_snapshot=None,
        venue_states=venues,
        sleeve_budgets=budgets,
        sleeve_exposures={"prop_mm": SleeveExposure(positions_usd={}, drawdown_pct=Decimal("0"))},
        mm_intents=[std_intent],
        frontier_intents=frontier_intents[:2],
        bocpd_conformal_scales=bocpd,
    )
    assert multi_snap["snapshot_sha256"] == snapshot_body_digest(multi_snap)
    assert re.search(r"0x[0-9a-fA-F]{40}", json.dumps(multi_snap)) is None


# ---------------------------------------------------------------------------
# 4. Exact-Decimal Batch Certifier & Real-Lake Replay Harness (F01-F08 & P01-P16)
# ---------------------------------------------------------------------------


def test_decimal_dsr_cscv_pbo_and_purged_walk_forward() -> None:
    rng = np.random.default_rng(49_123)
    rets = tuple(Decimal(repr(round(float(x), 6))) for x in rng.normal(0.0015, 0.01, 200))

    dsr_1 = compute_decimal_dsr(rets, n_trials=1)
    dsr_320 = compute_decimal_dsr(rets, n_trials=320)
    assert dsr_1["n"] == 200 and dsr_320["n"] == 200
    assert Decimal(dsr_320["dsr"]) <= Decimal(dsr_1["dsr"])

    mat = tuple(
        tuple(Decimal(repr(round(float(x), 6))) for x in row)
        for row in rng.normal(0.0005, 0.01, size=(160, 4))
    )
    pbo = compute_decimal_cscv_pbo(mat, n_splits=8)
    assert pbo["n_periods"] == 160
    assert Decimal("0") <= Decimal(pbo["pbo"]) <= Decimal("1")
    assert pbo["combinations_evaluated"] == 70

    wf = compute_decimal_purged_walk_forward(rets, n_splits=5, embargo=3)
    assert wf["n_bars"] == 200
    assert wf["embargo_bars"] == 3
    for fold in wf["folds"]:
        assert fold["embargo_gap_bars"] == 3
        assert fold["test_start"] - fold["train_bars"] == 3


def test_batch_certifier_prevents_synthetic_mislabeling_and_detects_tamper() -> None:
    strong_rets = tuple(Decimal("0.01") if i % 4 != 0 else Decimal("-0.002") for i in range(160))
    strong_mat = tuple((r, r * Decimal("0.9"), r * Decimal("0.8"), r * Decimal("0.7")) for r in strong_rets)
    good_proof = {"passed": True, "prefix_sha256": "a" * 64}
    leaky_proof = {"passed": False, "prefix_sha256": "b" * 64}

    report = certify_batch_candidates(
        [
            BatchCertCandidate(
                spec_id="F01",
                spec_kind="FRONTIER",
                title="Synthetic High Sharpe Must Stay Plumbing Only",
                data_origin=ORIGIN_CI_SYNTHETIC_FIXTURE,
                returns=strong_rets,
                candidate_matrix=strong_mat,
                causal_proof=good_proof,
            ),
            BatchCertCandidate(
                spec_id="F02",
                spec_kind="FRONTIER",
                title="Leaky Causal Proof Rejected",
                data_origin=ORIGIN_REAL_LOCAL_LAKE,
                returns=strong_rets,
                candidate_matrix=strong_mat,
                causal_proof=leaky_proof,
            ),
            BatchCertCandidate(
                spec_id="F03",
                spec_kind="FRONTIER",
                title="Awaiting External Venue Data",
                data_origin=ORIGIN_AWAITING_EXTERNAL_DATA,
                returns=(),
                causal_proof=good_proof,
            ),
        ]
    )
    assert verify_batch_certification_report(report) is True
    by_id = {r["spec_id"]: r for r in report["results"]}
    assert by_id["F01"]["verdict"] == VERDICT_SYNTHETIC_FIXTURE_PLUMBING_ONLY
    assert by_id["F01"]["real_data_certified"] is False
    assert by_id["F02"]["verdict"] == VERDICT_FAIL_CAUSALITY_LEAK
    assert by_id["F02"]["real_data_certified"] is False
    assert by_id["F03"]["verdict"] == VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    assert report["summary"]["real_data_certified_count"] == 0

    # Tampering synthetic fixture verdict to REAL_DATA_VERIFIED fails report verification
    tampered = copy.deepcopy(report)
    tampered["results"][0]["verdict"] = VERDICT_REAL_DATA_VERIFIED
    tampered["results"][0]["real_data_certified"] = True
    assert verify_batch_certification_report(tampered) is False


def test_run_real_lake_batch_certification_ci_offline_mode() -> None:
    assert len(FRONTIER_CERT_SPECS) == 8
    assert len(PILLAR_CERT_SPECS) == 16

    report = run_real_lake_batch_certification(
        data_dir=NO_DATA_DIR,
        state_dir=NO_STATE_DIR,
        now_ms=FIXED_NOW_MS,
    )
    assert verify_batch_certification_report(report) is True
    assert report["summary"]["total_specs"] == 24
    assert report["summary"]["frontiers_count"] == 8
    assert report["summary"]["pillars_count"] == 16
    assert report["summary"]["causality_passed_count"] == 24
    assert report["summary"]["real_data_certified_count"] == 0
    assert report["summary"]["by_verdict"][VERDICT_SYNTHETIC_FIXTURE_PLUMBING_ONLY] == 24
    assert report["summary"]["by_verdict"][VERDICT_REAL_DATA_VERIFIED] == 0


def test_optional_local_real_lake_smoke() -> None:
    """When the developer machine's local data/ lake is available, verify real-lake honesty end-to-end."""
    dpath = data_catalog.discover_local_data_dir(None)
    if dpath is None:
        pytest.skip("local real data/ lake not present in CI")

    suite = build_frontiers_v2_suite_snapshot(now_ms=FIXED_NOW_MS, max_m1_rows=30_000)
    assert verify_frontiers_v2_suite_snapshot(suite) is True
    assert suite["summary"]["causal_proofs_passed"] == 8
    assert suite["summary"]["by_honest_status"][STATUS_REAL_DATA_RECORDED_FAILURE] >= 1

    batch = run_real_lake_batch_certification(now_ms=FIXED_NOW_MS, max_m1_rows=30_000)
    assert verify_batch_certification_report(batch) is True
    assert batch["summary"]["total_specs"] == 24
    assert batch["summary"]["causality_passed_count"] == 24
    assert batch["summary"]["by_verdict"][VERDICT_REAL_DATA_RECORDED_FAILURE] >= 1
    assert batch["summary"]["by_verdict"][VERDICT_SYNTHETIC_FIXTURE_PLUMBING_ONLY] == 0
