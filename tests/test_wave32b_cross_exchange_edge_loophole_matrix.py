"""Comprehensive pytest suite for Wave 32-B (Pure Lane A):
15-Venue Global Exchange Reference Matrix, 12 Legal Cross-Exchange Structural
Edges/Loopholes Scanner, 3-Phase Setup Blueprint & Viewer-Safe Canonical Snapshot.
"""
from __future__ import annotations

import ast
import copy
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import apex.cross_exchange_edge_loophole_matrix as mod
from apex.cross_exchange_edge_loophole_matrix import (
    CONTROL_CENTER_TARGET_VERSION,
    DRIFT_PROGRAM_ID,
    EDGE_CEX_SPOT_DELIST_VS_HL,
    EDGE_CROSS_CHAIN_BRIDGE_GAP,
    EDGE_DERIBIT_GAMMA_PIN_VRP,
    EDGE_GROUND_TRUTH_PRED_UNLOCK,
    EDGE_HIP3_GROWTH_SPOT_2X,
    EDGE_HL_1H_VS_CEX_8H,
    EDGE_HL_CANCEL_PRIORITY_LEAD_LAG,
    EDGE_HL_XYZ_OVERNIGHT_WEEKEND,
    EDGE_HYPEREVM_COREWRITER_ARB,
    EDGE_IDS,
    EDGE_MAKER_H7_SNAPBACK,
    EDGE_SPX_DERIBIT_BOX_CARRY,
    EDGE_UPBIT_KIMCHI_LISTING_POP,
    EXCHANGE_REFERENCE_MATRIX,
    EXECUTION_MODE,
    HARD_BLOCKED_VENUES,
    KAMINO_ASSUMED_FLASH_FEE_BP,
    KAMINO_DISABLED_SF,
    LEGAL_HARD_LINE_1_COMPLIANT,
    LIVE_ORDER_CAPABLE,
    MT5_DEMO_ONLY,
    MT5_LIVE_FORBIDDEN,
    PAPER_SHADOW_ONLY,
    R2_MIN_NET_SPREAD_BPS,
    SAMPLE_NOW_MS,
    SCHEMA,
    VALID_CAPITAL_TIERS,
    VALID_VENUE_STATUSES,
    VALID_VERDICTS,
    VENUE_IDS,
    CrossExchangeLoopholeScanner,
    EdgeMatrixValidationError,
    HardBlockedVenueError,
    HardLine1ViolationError,
    MT5LiveBlockedError,
    assert_legal_hard_line_1,
    assert_mt5_demo_only,
    assert_venue_allowed,
    build_cross_exchange_edge_matrix_snapshot,
    build_default_reference_quotes,
    build_exchange_setup_blueprint,
    find_viewer_safety_violations,
    get_venue_spec,
    is_hard_blocked_venue,
    prove_causality_prefix_sha256,
    validate_kamino_flash_fee,
    verify_snapshot_integrity,
)
from apex.onchain_flow_engine import viewer_safe_violations as onchain_viewer_safe_violations

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "apex" / "cross_exchange_edge_loophole_matrix.py"
DOC_PATH = ROOT / "docs" / "pending" / "cross_exchange_edges_gaps_loopholes_blueprint.md"

D = Decimal


def _assert_no_floats(obj: Any, path: str = "$") -> None:
    assert not isinstance(obj, float), f"Unexpected float at {path}: {obj!r}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _assert_no_floats(item, f"{path}[{i}]")


# ---------------------------------------------------------------------------
# 1. Constitutional, Pure Lane A, 15-Venue Registry & Hard-Block Tests
# ---------------------------------------------------------------------------


def test_module_constitutional_flags_and_zero_live_imports() -> None:
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert SCHEMA == "apex.cross_exchange_edge_matrix.v1"
    assert CONTROL_CENTER_TARGET_VERSION == "21.12.0"
    assert LEGAL_HARD_LINE_1_COMPLIANT is True
    assert MT5_DEMO_ONLY is True
    assert MT5_LIVE_FORBIDDEN is True
    assert HARD_BLOCKED_VENUES == frozenset({
        "drift",
        "drift_v2",
        "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH",
    })

    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"), filename=str(MODULE_PATH))
    forbidden_roots = {
        "ccxt", "web3", "eth_account", "hyperliquid", "solana", "solders",
        "requests", "urllib", "httpx", "aiohttp", "socket",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), f"Forbidden import: {alias.name}"
                assert alias.name.split(".")[0] not in forbidden_roots
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), f"Forbidden import: {node.module}"
            assert node.module.split(".")[0] not in forbidden_roots


def test_all_15_venues_complete_valid_and_exact_colocation_regions() -> None:
    assert len(EXCHANGE_REFERENCE_MATRIX) == 15
    assert len(VENUE_IDS) == 15
    assert len(set(VENUE_IDS)) == 15

    expected_regions = {
        "hyperliquid": "Tokyo",
        "binance": "Tokyo",
        "bybit": "Singapore/Tokyo",
        "okx": "Hong Kong/Tokyo",
        "coinbase": "US-East",
        "upbit": "Seoul/Tokyo",
        "deribit": "Amsterdam/London",
        "ibkr": "NY/NJ",
        "icmarkets_mt5_demo": "London/NY",
        "polymarket_kalshi": "US/EU",
        "solana_defi_jito": "Frankfurt/Amsterdam/NY",
        "ethereum_l2_evm": "Frankfurt/US-East",
        "hyperevm": "Tokyo",
        "sui_defi": "Singapore/Tokyo",
        "collateral_yield_rails": "Global",
    }
    assert set(EXCHANGE_REFERENCE_MATRIX.keys()) == set(expected_regions.keys())

    ranks = []
    seen_statuses = set()
    for vid, expected_region in expected_regions.items():
        spec = get_venue_spec(vid)
        ranks.append(spec.rank_index)
        seen_statuses.add(spec.status)
        assert spec.colocation_region == expected_region
        assert spec.status in VALID_VENUE_STATUSES
        assert isinstance(spec.maker_fee_bps, Decimal)
        assert isinstance(spec.taker_fee_bps, Decimal)
        assert isinstance(spec.best_rebate_tier_bps, Decimal)
        assert spec.asset_classes
        assert spec.setup_prerequisites
        assert spec.unique_structural_edge
        assert spec.setup_phase in (1, 2, 3)
        assert spec.live_order_capable is False
        assert spec.hard_line_1_compliant is True
        assert not is_hard_blocked_venue(spec.venue_id)
        assert not is_hard_blocked_venue(spec.display_name)

    assert sorted(ranks) == list(range(1, 16))
    # All 4 status tiers meaningfully represented
    assert seen_statuses == VALID_VENUE_STATUSES
    # Explicit Drift & MT5 live block markers on relevant specs
    assert "drift" in EXCHANGE_REFERENCE_MATRIX["solana_defi_jito"].blocked_protocols
    assert "drift" in EXCHANGE_REFERENCE_MATRIX["collateral_yield_rails"].blocked_protocols
    assert "icmarkets_mt5_live" in EXCHANGE_REFERENCE_MATRIX["icmarkets_mt5_demo"].blocked_protocols
    assert EXCHANGE_REFERENCE_MATRIX["icmarkets_mt5_demo"].status == "DEMO_READY"


@pytest.mark.parametrize(
    "blocked_id",
    [
        "drift",
        "DRIFT",
        "drift_v2",
        "drift-v2",
        "DriftV2",
        "drift_protocol",
        "solana_drift_pool",
        DRIFT_PROGRAM_ID,
        DRIFT_PROGRAM_ID.lower(),
        f"sol:{DRIFT_PROGRAM_ID}",
    ],
)
def test_drift_permanently_hard_blocked_everywhere(blocked_id: str) -> None:
    assert is_hard_blocked_venue(blocked_id) is True
    with pytest.raises(HardBlockedVenueError) as exc_info:
        assert_venue_allowed(blocked_id)
    assert exc_info.value.code == "HARD_BLOCKED_VENUE_DRIFT"

    with pytest.raises(HardBlockedVenueError):
        get_venue_spec(blocked_id)

    with pytest.raises(HardBlockedVenueError):
        validate_kamino_flash_fee(blocked_id, D("0"))

    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    with pytest.raises(HardBlockedVenueError):
        scanner.evaluate_cross_chain_bridge_congestion_gap(
            chain_a_venue=blocked_id,
            chain_b_venue="hyperevm",
            gross_gap_bps=D("50"),
        )
    with pytest.raises(HardBlockedVenueError):
        scanner.evaluate_cross_chain_bridge_congestion_gap(
            chain_a_venue="solana_defi_jito",
            chain_b_venue="hyperevm",
            gross_gap_bps=D("50"),
            flash_provider=blocked_id,
        )


def test_mt5_live_permanently_hard_blocked_and_demo_allowed() -> None:
    # Valid IC Markets Demo passes
    assert_mt5_demo_only("DEMO")
    assert_mt5_demo_only("demo", server_name="ICMarketsSC-Demo02")
    assert_mt5_demo_only("DEMO", server_name="ICMarketsEU-Demo")

    # Any live/real/unknown mode or non-demo server fails closed
    for bad_mode in ("LIVE", "live", "REAL", "production", "", None):
        with pytest.raises(MT5LiveBlockedError):
            assert_mt5_demo_only(bad_mode)  # type: ignore[arg-type]

    for bad_server in ("ICMarketsSC-Live01", "ICMarkets-Real", "UnknownBroker-Demo", ""):
        with pytest.raises(MT5LiveBlockedError):
            assert_mt5_demo_only("DEMO", server_name=bad_server)

    with pytest.raises(MT5LiveBlockedError):
        get_venue_spec("icmarkets_mt5_live")

    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    with pytest.raises(MT5LiveBlockedError):
        scanner.evaluate_hl_xyz_24_7_overnight_weekend(
            weekend_move_bps=D("180"),
            mt5_account_mode="LIVE",
        )


@pytest.mark.parametrize(
    "bad_tactic",
    [
        "spoofing",
        "wash_trading",
        "oracle_manipulation",
        "mango_attack",
        "bundled_rug_launch",
        "frontrun_sandwich",
        "insider_leak",
        "mnpi",
        "custom_spoof_layer",
    ],
)
def test_hard_line_1_blocks_all_manipulation_and_non_public_edges(bad_tactic: str) -> None:
    with pytest.raises(HardLine1ViolationError):
        assert_legal_hard_line_1(tactic_tags=(bad_tactic,))

    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    with pytest.raises(HardLine1ViolationError):
        scanner.evaluate_hl_cancel_priority_vs_binance_lead_lag(
            quoted_half_spread_bps=D("5"),
            lead_lag_alpha_bps=D("3"),
            tactic_tags=(bad_tactic,),
        )

    # Self-match wash trading blocked
    with pytest.raises(HardLine1ViolationError):
        scanner.evaluate_hl_cancel_priority_vs_binance_lead_lag(
            quoted_half_spread_bps=D("5"),
            lead_lag_alpha_bps=D("3"),
            no_wash_self_match=False,
        )

    # Artificial wash-volume tier farming blocked
    with pytest.raises(HardLine1ViolationError):
        scanner.evaluate_hip3_growth_mode_and_spot_2x_fee_tier(
            genuine_economic_flow=False,
        )

    # Non-public / leaked feeds blocked on prediction & listing edges
    with pytest.raises(HardLine1ViolationError):
        scanner.evaluate_ground_truth_public_feed_vs_prediction_and_unlock(
            source_visibility="INSIDER_LEAK",
        )
    with pytest.raises(HardLine1ViolationError):
        scanner.evaluate_upbit_kimchi_and_cex_listing_pop(
            gross_dislocation_bps=D("200"),
            is_publicly_verifiable=False,
        )


# ---------------------------------------------------------------------------
# 2. All 12 Legal Cross-Exchange Structural Loophole Evaluators
# ---------------------------------------------------------------------------


def test_all_12_edges_exact_decimal_accounting_conservation() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    results = scanner.scan_all()
    assert len(results) == 12
    assert tuple(r.edge_id for r in results) == EDGE_IDS

    for res in results:
        assert isinstance(res.gross_edge_bps, Decimal)
        assert isinstance(res.all_in_cost_bps, Decimal)
        assert isinstance(res.net_edge_bps, Decimal)
        assert isinstance(res.annualized_net_bps, Decimal)
        assert res.capital_efficiency_tier in VALID_CAPITAL_TIERS
        assert res.verdict in VALID_VERDICTS
        assert res.legal_hard_line_1_verified is True
        # Exact Decimal conservation laws
        assert sum(res.cost_breakdown_bps.values(), D("0")) == res.all_in_cost_bps
        assert res.gross_edge_bps - res.all_in_cost_bps == res.net_edge_bps


def test_edge1_hl_1h_vs_cex_8h_funding_schedule_mismatch() -> None:
    scanner_default = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    # Bybit needs account setup by default -> WAIT_FOR_SETUP
    res_wait = scanner_default.evaluate_hl_1h_vs_cex_8h_funding_mismatch(
        cex_venue="bybit",
        hl_hourly_rate_bps=D("2.5"),
        cex_settlement_rate_bps=D("22.0"),
        cex_interval_hours=8,
        cex_settlements_crossed=1,
        hl_hours_exposed=1,
        hl_maker=True,
        cex_maker=True,
        slippage_bps_per_leg=D("1.0"),
        basis_haircut_bps=D("2.0"),
        settlement_drift_bps=D("3.0"),
    )
    # gross = |22 - 2.5| + 3.0 = 22.5; cost = 2*1.5 + 2*2.0 + 4*1.0 + 2.0 = 13.0; net = 9.5
    assert res_wait.gross_edge_bps == D("22.5000")
    assert res_wait.all_in_cost_bps == D("13.0000")
    assert res_wait.net_edge_bps == D("9.5000")
    assert res_wait.verdict == "WAIT_FOR_SETUP"
    assert res_wait.required_setup_venues == ("bybit",)

    # With Bybit activated -> ACTIONABLE_SHADOW
    scanner_active = CrossExchangeLoopholeScanner(
        now_ms=SAMPLE_NOW_MS,
        active_venues=("hyperliquid", "bybit"),
    )
    res_ok = scanner_active.evaluate_hl_1h_vs_cex_8h_funding_mismatch(
        cex_venue="bybit",
        hl_hourly_rate_bps=D("2.5"),
        cex_settlement_rate_bps=D("22.0"),
        settlement_drift_bps=D("3.0"),
    )
    assert res_ok.verdict == "ACTIONABLE_SHADOW"
    assert res_ok.required_setup_venues == ()

    # Taker fees eat the spread -> BELOW_COST_HURDLE
    res_low = scanner_active.evaluate_hl_1h_vs_cex_8h_funding_mismatch(
        cex_venue="bybit",
        hl_hourly_rate_bps=D("2.5"),
        cex_settlement_rate_bps=D("16.0"),
        hl_maker=False,
        cex_maker=False,
    )
    assert res_low.net_edge_bps < D("0")
    assert res_low.verdict == "BELOW_COST_HURDLE"

    # Unhedged (0 HL hours) -> VETOED
    res_unhedged = scanner_active.evaluate_hl_1h_vs_cex_8h_funding_mismatch(
        cex_venue="bybit",
        hl_hourly_rate_bps=D("2.5"),
        cex_settlement_rate_bps=D("25.0"),
        hl_hours_exposed=0,
    )
    assert res_unhedged.verdict == "VETOED"
    assert "UNHEDGED_LEG_EXPOSURE" in res_unhedged.veto_reasons
    assert res_unhedged.annualized_net_bps == D("0.00")


def test_edge2_h7_taker_refused_vs_alo_maker_accepted_and_cap_pin_guard() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)

    # ALO Maker-Only with releasing cap -> ACCEPTED (ACTIONABLE_SHADOW)
    maker_res = scanner.evaluate_maker_only_funding_cap_snapback(
        cex_venue="binance",
        execution_mode="ALO_MAKER",
        is_maker_only=True,
        hl_last_hourly_funding_bps=D("32.0"),
        hl_prev_hourly_funding_bps=D("48.0"),
        residual_premium_bps=D("55.0"),
        convergence_capture_frac=D("0.60"),
        expected_funding_carry_bps=D("6.0"),
        hl_maker_fee_bps=D("1.5"),
        cex_maker_fee_bps=D("2.0"),
        adverse_selection_bps=D("3.0"),
        reprice_latency_bps=D("1.0"),
    )
    # gross = 55*0.60 + 6.0 = 39.0; cost = 3.0 + 4.0 + 3.0 + 1.0 = 11.0; net = 28.0
    assert maker_res.gross_edge_bps == D("39.0000")
    assert maker_res.all_in_cost_bps == D("11.0000")
    assert maker_res.net_edge_bps == D("28.0000")
    assert maker_res.verdict == "ACTIONABLE_SHADOW"
    assert maker_res.veto_reasons == ()

    # Taker execution -> HARD VETOED (honoring W28-C ablation!)
    taker_res = scanner.evaluate_maker_only_funding_cap_snapback(
        cex_venue="binance",
        execution_mode="IOC_TAKER",
        is_maker_only=False,
        hl_last_hourly_funding_bps=D("32.0"),
        hl_prev_hourly_funding_bps=D("48.0"),
        residual_premium_bps=D("55.0"),
    )
    assert taker_res.verdict == "VETOED"
    assert "H7_TAKER_FORBIDDEN_W28C_ABLATION" in taker_res.veto_reasons
    assert taker_res.all_in_cost_bps > maker_res.all_in_cost_bps
    assert taker_res.annualized_net_bps == D("0.00")

    # Also refuses is_maker_only=False even if execution_mode says ALO_MAKER
    mixed_res = scanner.evaluate_maker_only_funding_cap_snapback(
        cex_venue="binance",
        execution_mode="ALO_MAKER",
        is_maker_only=False,
        hl_last_hourly_funding_bps=D("32.0"),
        hl_prev_hourly_funding_bps=D("48.0"),
        residual_premium_bps=D("55.0"),
    )
    assert mixed_res.verdict == "VETOED"
    assert "H7_TAKER_FORBIDDEN_W28C_ABLATION" in mixed_res.veto_reasons

    # Cap still pinned & accelerating (>= 45 bp/h and >= prev) -> WAIT_FOR_CAP_RELEASE
    pinned_res = scanner.evaluate_maker_only_funding_cap_snapback(
        cex_venue="binance",
        execution_mode="ALO_MAKER",
        is_maker_only=True,
        hl_last_hourly_funding_bps=D("50.0"),
        hl_prev_hourly_funding_bps=D("46.0"),
        residual_premium_bps=D("80.0"),
    )
    assert pinned_res.verdict == "VETOED"
    assert "H7_WAIT_FOR_CAP_RELEASE" in pinned_res.veto_reasons

    # Residual premium below 25 bp threshold -> VETOED
    small_res = scanner.evaluate_maker_only_funding_cap_snapback(
        cex_venue="binance",
        execution_mode="ALO_MAKER",
        is_maker_only=True,
        hl_last_hourly_funding_bps=D("20.0"),
        hl_prev_hourly_funding_bps=D("30.0"),
        residual_premium_bps=D("12.0"),
    )
    assert small_res.verdict == "VETOED"
    assert "H7_INSUFFICIENT_DISLOCATION" in small_res.veto_reasons


def test_edge3_cancel_priority_lead_lag_and_latency_window() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)

    # Tokyo VPS 8 ms RTT with negative maker rebate (-0.3 bp)
    fast = scanner.evaluate_hl_cancel_priority_vs_binance_lead_lag(
        quoted_half_spread_bps=D("4.0"),
        lead_lag_alpha_bps=D("3.0"),
        hl_maker_fee_bps=D("-0.3"),
        raw_toxic_adverse_bps=D("6.0"),
        cancel_priority_shield_frac=D("0.75"),
        tokyo_rtt_ms=D("8.0"),
        inventory_hedge_cost_bps=D("1.0"),
    )
    # gross = 4 + 3 + 0.3 = 7.3; cost = 0 + 6*(0.25) + 1.0 = 2.5; net = 4.8
    assert fast.gross_edge_bps == D("7.3000")
    assert fast.all_in_cost_bps == D("2.5000")
    assert fast.net_edge_bps == D("4.8000")
    assert fast.verdict == "ACTIONABLE_SHADOW"

    # Home PC 120 ms RTT loses cancel-priority shield -> VETOED
    slow = scanner.evaluate_hl_cancel_priority_vs_binance_lead_lag(
        quoted_half_spread_bps=D("4.0"),
        lead_lag_alpha_bps=D("3.0"),
        tokyo_rtt_ms=D("120.0"),
    )
    assert slow.verdict == "VETOED"
    assert "LATENCY_EXCEEDS_CANCEL_PRIORITY_WINDOW" in slow.veto_reasons


def test_edge4_hip3_growth_mode_and_spot_2x_tier_climb() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)

    # Spot 2x multiplier: 200M perp + 2 * 1B spot = 2.2B effective -> -0.3 bp negative maker rebate!
    high_tier = scanner.evaluate_hip3_growth_mode_and_spot_2x_fee_tier(
        hip3_growth_mode_enabled=True,
        use_maker_on_hip3=True,
        perp_14d_volume_usd=D("200000000"),
        spot_14d_volume_usd=D("1000000000"),
        spot_basis_amortized_cost_bps=D("0.40"),
        registered_hedged_legs=("leg_a", "leg_b"),
        spot_leg_ledger=[
            {"leg_id": leg, "venue": "hyperliquid", "market_type": "spot", "notional_usd": D("500000000"),
             "net_pnl_usd": D("20000")}
            for leg in ("leg_a", "leg_b")
        ],
    )
    # hip3 saving = 3.0 - 0.3 = 2.7; tier gain = 1.5 - (-0.3) = 1.8; gross = 4.5
    # cost = 0.3 + 0.4 = 0.7; net = 3.8
    assert high_tier.gross_edge_bps == D("4.5000")
    assert high_tier.all_in_cost_bps == D("0.7000")
    assert high_tier.net_edge_bps == D("3.8000")
    assert high_tier.verdict == "ACTIONABLE_SHADOW"

    # Growth mode off + base volume -> BELOW_COST_HURDLE
    no_growth = scanner.evaluate_hip3_growth_mode_and_spot_2x_fee_tier(
        hip3_growth_mode_enabled=False,
        perp_14d_volume_usd=D("1000000"),
        spot_14d_volume_usd=D("0"),
        spot_basis_amortized_cost_bps=D("0.50"),
    )
    assert no_growth.net_edge_bps < D("0")
    assert no_growth.verdict == "BELOW_COST_HURDLE"


def test_edge5_spx_deribit_box_to_carry_r2_200bp_gate_and_european_only() -> None:
    scanner_active = CrossExchangeLoopholeScanner(
        now_ms=SAMPLE_NOW_MS,
        active_venues=("ibkr", "deribit", "hyperliquid"),
    )

    # Strictly > 200 bp passes (201 bp net)
    pass_res = scanner_active.evaluate_spx_deribit_box_to_carry_financing(
        box_venue="ibkr",
        deploy_venue="hyperliquid",
        exercise_style="EUROPEAN",
        box_implied_rate_bps=D("465.0"),
        tbill_benchmark_bps=D("430.0"),
        target_carry_yield_bps=D("741.0"),
        box_4leg_crossing_bps=D("25.0"),
        option_commission_bps=D("10.0"),
        collateral_haircut_bps=D("40.0"),
        borrowed_to_equity_ratio=D("0.40"),
    )
    # gross = 741 - 465 = 276; cost = 75; net = 201 > 200
    assert pass_res.net_edge_bps == D("201.0000")
    assert pass_res.verdict == "ACTIONABLE_SHADOW"

    # Exact boundary == 200 bp FAILS (> 200 bp strict gate!)
    boundary_res = scanner_active.evaluate_spx_deribit_box_to_carry_financing(
        box_venue="ibkr",
        deploy_venue="hyperliquid",
        exercise_style="EUROPEAN",
        box_implied_rate_bps=D("465.0"),
        tbill_benchmark_bps=D("430.0"),
        target_carry_yield_bps=D("740.0"),
        box_4leg_crossing_bps=D("25.0"),
        option_commission_bps=D("10.0"),
        collateral_haircut_bps=D("40.0"),
    )
    assert boundary_res.net_edge_bps == R2_MIN_NET_SPREAD_BPS
    assert boundary_res.verdict == "VETOED"
    assert "R2_NET_SPREAD_AT_OR_BELOW_200BP_GATE" in boundary_res.veto_reasons

    # American options unconditionally vetoed
    american = scanner_active.evaluate_spx_deribit_box_to_carry_financing(
        box_venue="ibkr",
        deploy_venue="hyperliquid",
        exercise_style="AMERICAN",
        box_implied_rate_bps=D("465.0"),
        target_carry_yield_bps=D("1450.0"),
    )
    assert american.verdict == "VETOED"
    assert "AMERICAN_OPTION_ASSIGNMENT_RISK" in american.veto_reasons

    # Box stress >= 100 bp over T-bill triggers deleverage veto
    stressed = scanner_active.evaluate_spx_deribit_box_to_carry_financing(
        box_venue="ibkr",
        deploy_venue="hyperliquid",
        box_implied_rate_bps=D("550.0"),
        tbill_benchmark_bps=D("430.0"),
        target_carry_yield_bps=D("1500.0"),
    )
    assert stressed.verdict == "VETOED"
    assert "BOX_STRESS_DELEVERAGE_ACTIVE" in stressed.veto_reasons

    # Borrow > 50% equity vetoed
    over_lev = scanner_active.evaluate_spx_deribit_box_to_carry_financing(
        box_venue="ibkr",
        deploy_venue="hyperliquid",
        box_implied_rate_bps=D("465.0"),
        target_carry_yield_bps=D("1450.0"),
        borrowed_to_equity_ratio=D("0.55"),
    )
    assert over_lev.verdict == "VETOED"
    assert "R3_BORROW_EXCEEDS_50PCT_EQUITY_CAP" in over_lev.veto_reasons

    # Offshore Deribit > 25% equity cap vetoed
    deribit_cap = scanner_active.evaluate_spx_deribit_box_to_carry_financing(
        box_venue="deribit",
        deploy_venue="hyperliquid",
        box_implied_rate_bps=D("500.0"),
        tbill_benchmark_bps=D("430.0"),
        target_carry_yield_bps=D("1500.0"),
        offshore_equity_frac=D("0.30"),
    )
    assert deribit_cap.verdict == "VETOED"
    assert "DERIBIT_OFFSHORE_EQUITY_CAP_EXCEEDED" in deribit_cap.veto_reasons


def test_edge6_deribit_gamma_pin_wing_vrp_guards() -> None:
    scanner = CrossExchangeLoopholeScanner(
        now_ms=SAMPLE_NOW_MS,
        active_venues=("deribit", "hyperliquid"),
    )
    # Option premium 16 bp -> 12.5% cap = 2.0 bp (< 3.0 bp underlying fee!)
    res = scanner.evaluate_deribit_friday_gamma_pin_and_wing_vrp(
        vrp_spread_bps=D("30.0"),
        gamma_pin_pull_bps=D("12.0"),
        option_premium_bps=D("16.0"),
        wing_hedge_cost_bps=D("10.0"),
        hl_perp_hedge_fee_bps=D("3.0"),
        slippage_bps=D("2.0"),
    )
    assert res.cost_breakdown_bps["deribit_option_fee_bps"] == D("2.0000")
    assert res.net_edge_bps == D("25.0000")
    assert res.verdict == "ACTIONABLE_SHADOW"

    # Unhedged short vol vetoed
    unhedged = scanner.evaluate_deribit_friday_gamma_pin_and_wing_vrp(
        vrp_spread_bps=D("40.0"),
        gamma_pin_pull_bps=D("15.0"),
        wing_hedge_attached=False,
    )
    assert unhedged.verdict == "VETOED"
    assert "UNHEDGED_SHORT_VOL_FORBIDDEN" in unhedged.veto_reasons

    # Bear regime (BTC below MA200) vetoed
    bear = scanner.evaluate_deribit_friday_gamma_pin_and_wing_vrp(
        vrp_spread_bps=D("40.0"),
        gamma_pin_pull_bps=D("15.0"),
        btc_above_ma200=False,
    )
    assert bear.verdict == "VETOED"
    assert "VOL_REGIME_GATE_BLOCKED" in bear.veto_reasons


def test_edge7_hl_xyz_unfiltered_weekend_fade_and_s1_overnight() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    # Growth mode unfiltered weekend fade: gross = 180*0.35 = 63; cost = 2*0.9 + 3*1.0 + 1.2 = 6.0; net = 57.0
    fade = scanner.evaluate_hl_xyz_24_7_overnight_weekend(
        strategy_mode="WEEKEND_FADE_UNFILTERED",
        weekend_move_bps=D("-180.0"),
        expected_reversion_frac=D("0.35"),
        growth_mode_enabled=True,
        use_maker=False,
        slippage_tier="TOP_10",
        funding_cost_bps=D("1.2"),
    )
    assert fade.gross_edge_bps == D("63.0000")
    assert fade.all_in_cost_bps == D("6.0000")
    assert fade.net_edge_bps == D("57.0000")
    assert fade.verdict == "ACTIONABLE_SHADOW"

    # Move below 100 bp weekend threshold -> VETOED
    tiny = scanner.evaluate_hl_xyz_24_7_overnight_weekend(
        strategy_mode="WEEKEND_FADE_UNFILTERED",
        weekend_move_bps=D("85.0"),
    )
    assert tiny.verdict == "VETOED"
    assert "WEEKEND_MOVE_BELOW_100BP_ENTRY_THRESHOLD" in tiny.veto_reasons

    # S1 overnight with IC Markets Demo companion verified
    s1 = scanner.evaluate_hl_xyz_24_7_overnight_weekend(
        strategy_mode="S1_OVERNIGHT_TUG_OF_WAR",
        overnight_drift_bps=D("16.0"),
        growth_mode_enabled=True,
        use_maker=True,
        slippage_tier="TOP_10",
        funding_cost_bps=D("0.4"),
        mt5_account_mode="DEMO",
        mt5_server_name="ICMarketsSC-Demo01",
    )
    # cost = 2*0.3 + 2*1.0 + 0.4 = 3.0; net = 13.0
    assert s1.all_in_cost_bps == D("3.0000")
    assert s1.net_edge_bps == D("13.0000")
    assert s1.verdict == "ACTIONABLE_SHADOW"


def test_edge8_upbit_kimchi_and_listing_pop_latency_gate() -> None:
    scanner = CrossExchangeLoopholeScanner(
        now_ms=SAMPLE_NOW_MS,
        active_venues=("upbit", "hyperliquid"),
    )
    pop = scanner.evaluate_upbit_kimchi_and_cex_listing_pop(
        catalyst_mode="M8_LISTING_POP",
        listing_venue="upbit",
        hedge_venue="hyperliquid",
        gross_dislocation_bps=D("140.0"),
        reaction_delay_ms=2_500,
        latency_decay_bps_per_sec=D("8.0"),
        slippage_bps=D("18.0"),
    )
    # fees = 2*4.5 = 9; decay = 8 * 2.5 = 20; slip = 18; fx = 0 -> cost = 47; net = 93
    assert pop.all_in_cost_bps == D("47.0000")
    assert pop.net_edge_bps == D("93.0000")
    assert pop.verdict == "ACTIONABLE_SHADOW"

    # Too slow -> VETOED
    slow = scanner.evaluate_upbit_kimchi_and_cex_listing_pop(
        catalyst_mode="M8_LISTING_POP",
        gross_dislocation_bps=D("140.0"),
        reaction_delay_ms=20_000,
        max_reaction_delay_ms=15_000,
    )
    assert slow.verdict == "VETOED"
    assert "LISTING_REACTION_TOO_SLOW" in slow.veto_reasons

    # Kimchi premium applies FX KRW conversion and uses CROSS_MARGIN tier
    kimchi = scanner.evaluate_upbit_kimchi_and_cex_listing_pop(
        catalyst_mode="H13_KIMCHI_PREMIUM",
        listing_venue="upbit",
        hedge_venue="hyperliquid",
        gross_dislocation_bps=D("90.0"),
        fx_krw_conversion_bps=D("12.0"),
        slippage_bps=D("10.0"),
    )
    assert kimchi.capital_efficiency_tier == "CROSS_MARGIN"
    assert kimchi.cost_breakdown_bps["fx_krw_conversion_bps"] == D("12.0000")


def test_edge9_cex_spot_delist_vs_closed_futures_delist_and_squeeze_guard() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    ok = scanner.evaluate_cex_spot_delist_vs_hl_perp(
        delisting_cex="binance",
        delist_market_type="SPOT",
        hl_perp_still_active=True,
        expected_forced_sell_drop_bps=D("145.0"),
        hl_short_funding_rate_bps_hr=D("-2.0"),
        hold_hours=18,
        slippage_bps=D("12.0"),
        squeeze_stop_buffer_bps=D("20.0"),
    )
    # cost = 9.0 + 12.0 + 36.0 + 20.0 = 77.0; net = 68.0
    assert ok.all_in_cost_bps == D("77.0000")
    assert ok.net_edge_bps == D("68.0000")
    assert ok.verdict == "ACTIONABLE_SHADOW"

    # Futures delistings closed (HL_EDGE 140) -> VETOED
    fut = scanner.evaluate_cex_spot_delist_vs_hl_perp(
        delist_market_type="FUTURES",
        expected_forced_sell_drop_bps=D("145.0"),
    )
    assert fut.verdict == "VETOED"
    assert "H10_FUTURES_DELIST_CLOSED_HL_EDGE_140" in fut.veto_reasons

    # Crowded short squeeze funding (-30 bp/h) -> VETOED
    squeeze = scanner.evaluate_cex_spot_delist_vs_hl_perp(
        delist_market_type="SPOT",
        expected_forced_sell_drop_bps=D("200.0"),
        hl_short_funding_rate_bps_hr=D("-30.0"),
    )
    assert squeeze.verdict == "VETOED"
    assert "H10_CROWDED_SHORT_SQUEEZE_RISK" in squeeze.veto_reasons


def test_edge10_hyperevm_corewriter_delay_buffer_and_gas_gating() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    # Morpho Blue 0 bp flash + 2000ms CoreWriter delay + 85% vol + z=1.645
    ok = scanner.evaluate_hyperevm_corewriter_delay_buffered_arb(
        gross_spread_bps=D("28.0"),
        evm_amm_fee_bps=D("5.0"),
        hl_core_fee_bps=D("4.5"),
        l2_walk_slippage_bps=D("2.0"),
        flash_provider="morpho_blue",
        gas_cost_bps=D("0.5"),
        tx_gas_units=420_000,
        corewriter_delay_ms=2_000,
        ann_vol_frac=D("0.85"),
        z_adverse=D("1.645"),
    )
    # Independent check: 1.645 * 0.85 * sqrt(2 / 31536000) * 10000 = 3.5212 bp
    assert ok.cost_breakdown_bps["flash_loan_fee_bps"] == D("0.0000")
    assert ok.cost_breakdown_bps["corewriter_delay_buffer_bps"] == D("3.5212")
    assert ok.all_in_cost_bps == D("15.5212")
    assert ok.net_edge_bps == D("12.4788")
    assert ok.capital_efficiency_tier == "ZERO_CAP_FLASH"
    assert ok.verdict == "ACTIONABLE_SHADOW"

    # HyperLend adds exact 4.0 bp flash fee
    hyperlend = scanner.evaluate_hyperevm_corewriter_delay_buffered_arb(
        gross_spread_bps=D("28.0"),
        flash_provider="hyperlend",
        corewriter_delay_ms=2_000,
    )
    assert hyperlend.cost_breakdown_bps["flash_loan_fee_bps"] == D("4.0000")
    assert hyperlend.net_edge_bps == ok.net_edge_bps - D("4.0000")

    # CoreWriter delay-option volatility buffer exceeds gross spread -> VETOED
    buf_veto = scanner.evaluate_hyperevm_corewriter_delay_buffered_arb(
        gross_spread_bps=D("10.0"),
        corewriter_delay_ms=9_000,
        ann_vol_frac=D("2.50"),
        z_adverse=D("2.326"),
    )
    assert buf_veto.verdict == "VETOED"
    assert "COREWRITER_DELAY_BUFFER_EXCEEDS_GROSS_SPREAD" in buf_veto.veto_reasons

    # CoreWriter delay > 10s -> VETOED
    slow_cw = scanner.evaluate_hyperevm_corewriter_delay_buffered_arb(
        gross_spread_bps=D("100.0"),
        corewriter_delay_ms=12_000,
    )
    assert slow_cw.verdict == "VETOED"
    assert "COREWRITER_DELAY_EXCEEDS_CAP" in slow_cw.veto_reasons

    # Gas > 2.7M small-block safe limit -> VETOED
    gas_veto = scanner.evaluate_hyperevm_corewriter_delay_buffered_arb(
        gross_spread_bps=D("50.0"),
        tx_gas_units=2_800_000,
    )
    assert gas_veto.verdict == "VETOED"
    assert "HYPEREVM_SMALL_BLOCK_GAS_EXCEEDED" in gas_veto.veto_reasons


def test_edge11_cross_chain_gap_kamino_0bp_refusal_marginfi_0bp_and_bridge_pause() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)

    # Direct guard: Kamino explicit 0 bp without decoded reserve MUST fail closed
    with pytest.raises(EdgeMatrixValidationError) as exc_info:
        validate_kamino_flash_fee("kamino", D("0"), kamino_reserve_decoded=False)
    assert exc_info.value.code == "KAMINO_ZERO_FLASH_FEE_UNVERIFIED"

    # Omitted Kamino fee defaults conservatively to 1.0 bp (never 0)
    assert validate_kamino_flash_fee("kamino", None) == KAMINO_ASSUMED_FLASH_FEE_BP

    # On-chain decoded Kamino sf=0 accepted as fact
    assert validate_kamino_flash_fee("kamino", None, kamino_flash_loan_fee_sf=0) == D("0.0000")

    # Disabled Kamino reserve (u64::MAX) rejected
    with pytest.raises(EdgeMatrixValidationError) as dis_exc:
        validate_kamino_flash_fee("kamino", None, kamino_flash_loan_fee_sf=KAMINO_DISABLED_SF)
    assert dis_exc.value.code == "KAMINO_FLASH_LOAN_DISABLED"

    # Inside Edge 11 scanner: Kamino explicit 0 bp unverified -> VETOED
    kamino_zero_veto = scanner.evaluate_cross_chain_bridge_congestion_gap(
        chain_a_venue="solana_defi_jito",
        chain_b_venue="hyperevm",
        gross_gap_bps=D("40.0"),
        flash_provider="kamino",
        flash_fee_bps=D("0"),
        kamino_reserve_decoded=False,
    )
    assert kamino_zero_veto.verdict == "VETOED"
    assert "KAMINO_ZERO_FLASH_FEE_UNVERIFIED" in kamino_zero_veto.veto_reasons
    assert kamino_zero_veto.annualized_net_bps == D("0.00")

    # Verified MarginFi V2 0 bp flash loan -> ACCEPTED (ACTIONABLE_SHADOW)
    mfi_ok = scanner.evaluate_cross_chain_bridge_congestion_gap(
        chain_a_venue="solana_defi_jito",
        chain_b_venue="hyperevm",
        gross_gap_bps=D("40.0"),
        flash_provider="marginfi_v2",
        verified_marginfi_v2=True,
    )
    assert mfi_ok.cost_breakdown_bps["flash_loan_fee_bps"] == D("0.0000")
    assert mfi_ok.verdict == "ACTIONABLE_SHADOW"

    # Paused bridge -> fail-closed VETOED
    paused = scanner.evaluate_cross_chain_bridge_congestion_gap(
        chain_a_venue="solana_defi_jito",
        chain_b_venue="sui_defi",
        gross_gap_bps=D("80.0"),
        bridge_paused=True,
    )
    assert paused.verdict == "VETOED"
    assert "BRIDGE_PAUSED_FAIL_CLOSED" in paused.veto_reasons


def test_edge12_ground_truth_weather_prediction_and_unlock_perp() -> None:
    scanner = CrossExchangeLoopholeScanner(
        now_ms=SAMPLE_NOW_MS,
        active_venues=("polymarket_kalshi", "hyperliquid", "binance"),
    )
    # I2 Weather ensemble: (0.60 - 0.50)*10000 = 1000 bp; cost = 120 bp; net = 880 bp
    weather = scanner.evaluate_ground_truth_public_feed_vs_prediction_and_unlock(
        sub_edge="I2_WEATHER_ENSEMBLE",
        model_prob=D("0.60"),
        market_ask_prob=D("0.50"),
        venue_fee_bps=D("10.0"),
        slippage_bps=D("15.0"),
        calibration_or_stop_haircut_bps=D("80.0"),
        capital_lock_or_funding_bps=D("15.0"),
    )
    assert weather.gross_edge_bps == D("1000.0000")
    assert weather.all_in_cost_bps == D("120.0000")
    assert weather.net_edge_bps == D("880.0000")
    assert weather.verdict == "ACTIONABLE_SHADOW"

    # G2/M10 on-chain unlock short on HL perp
    unlock = scanner.evaluate_ground_truth_public_feed_vs_prediction_and_unlock(
        sub_edge="G2_M10_UNLOCK_SHORT",
        expected_unlock_drop_bps=D("180.0"),
        venue_fee_bps=D("9.0"),
        slippage_bps=D("12.0"),
        calibration_or_stop_haircut_bps=D("40.0"),
        capital_lock_or_funding_bps=D("15.0"),
    )
    assert unlock.venue_pair == ("hyperliquid", "binance")
    assert unlock.net_edge_bps == D("104.0000")
    assert unlock.verdict == "ACTIONABLE_SHADOW"


# ---------------------------------------------------------------------------
# 3. Prioritized 3-Phase Setup Blueprint Completeness & Ranking
# ---------------------------------------------------------------------------


def test_setup_blueprint_phases_ranking_and_completeness() -> None:
    bp = build_exchange_setup_blueprint(now_ms=SAMPLE_NOW_MS)
    assert set(bp.phases.keys()) == {1, 2, 3}
    assert "Tokyo" in bp.phases[1]["label"]
    assert "Deribit" in bp.phases[2]["label"] and "IBKR" in bp.phases[2]["label"]
    assert "Upbit" in bp.phases[3]["label"] and "MT5 Demo" in bp.phases[3]["label"]

    # Every one of the 15 venues and 12 edges is covered in the setup blueprint
    covered_venues = {v for a in bp.ranked_actions for v in a.venues_unlocked}
    covered_edges = {e for a in bp.ranked_actions for e in a.edge_ids_unlocked}
    assert covered_venues == set(VENUE_IDS)
    assert covered_edges == set(EDGE_IDS)

    # Global ROI ranks strictly 1..N and monotonic descending by cumulative_net_bps_yr
    assert [a.roi_rank for a in bp.ranked_actions] == list(range(1, len(bp.ranked_actions) + 1))
    cum_values = [a.cumulative_net_bps_yr for a in bp.ranked_actions]
    assert cum_values == sorted(cum_values, reverse=True)
    assert all(a.owner_approval_required is True for a in bp.ranked_actions)

    # Within each phase, actions are also sorted descending by cumulative_net_bps_yr
    for p in (1, 2, 3):
        p_vals = [a.cumulative_net_bps_yr for a in bp.phases[p]["actions"]]
        assert p_vals == sorted(p_vals, reverse=True)
        assert bp.phases[p]["phase_net_bps_yr"] > D("0")

    # Dynamic re-ranking responds when an edge is vetoed (e.g., H7 taker veto reduces CEX triad score)
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    vetoed_evals = scanner.scan_all(
        market_quotes={
            EDGE_MAKER_H7_SNAPBACK: {
                "execution_mode": "IOC_TAKER",
                "is_maker_only": False,
            }
        }
    )
    bp_after = build_exchange_setup_blueprint(vetoed_evals, now_ms=SAMPLE_NOW_MS)
    before_triad = next(a for a in bp.ranked_actions if a.action_id == "P1_CEX_TRIAD_BINANCE_BYBIT_OKX")
    after_triad = next(a for a in bp_after.ranked_actions if a.action_id == "P1_CEX_TRIAD_BINANCE_BYBIT_OKX")
    assert after_triad.cumulative_net_bps_yr < before_triad.cumulative_net_bps_yr


# ---------------------------------------------------------------------------
# 4. Fail-Closed Telemetry Validation (NaN/Inf/Float/Bool/Stale/Future/Secrets)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_val",
    [
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "NaN",
        "Inf",
        "-Inf",
        12.5,        # raw Python float forbidden
        True,        # bool forbidden
        False,       # bool forbidden
        None,        # None forbidden
        "",          # empty string forbidden
    ],
)
def test_fail_closed_numeric_rejection(bad_val: Any) -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS)
    with pytest.raises(EdgeMatrixValidationError):
        scanner.evaluate_hyperevm_corewriter_delay_buffered_arb(
            gross_spread_bps=bad_val,
        )


def test_fail_closed_stale_future_and_forbidden_secret_inputs() -> None:
    scanner = CrossExchangeLoopholeScanner(now_ms=SAMPLE_NOW_MS, max_quote_age_ms=60_000)

    # Stale quote (> 60s old) fails closed
    with pytest.raises(EdgeMatrixValidationError) as stale_exc:
        scanner.evaluate_hyperevm_corewriter_delay_buffered_arb(
            gross_spread_bps=D("30"),
            quote_ts_ms=SAMPLE_NOW_MS - 60_001,
        )
    assert stale_exc.value.code == "STALE_TELEMETRY"

    # Future timestamp (> now_ms) fails closed
    with pytest.raises(EdgeMatrixValidationError) as fut_exc:
        scanner.evaluate_hyperevm_corewriter_delay_buffered_arb(
            gross_spread_bps=D("30"),
            quote_ts_ms=SAMPLE_NOW_MS + 1,
        )
    assert fut_exc.value.code == "FUTURE_TIMESTAMP"

    # Forbidden secret/PII keys in market_quotes rejected immediately
    for bad_key in ("api_key", "private_key", "secret", "password", "customer_order", "token"):
        with pytest.raises(EdgeMatrixValidationError) as key_exc:
            build_cross_exchange_edge_matrix_snapshot(
                market_quotes={
                    EDGE_HYPEREVM_COREWRITER_ARB: {bad_key: "redacted"},
                },
                now_ms=SAMPLE_NOW_MS,
            )
        assert key_exc.value.code == "FORBIDDEN_INPUT_KEY"


# ---------------------------------------------------------------------------
# 5. Viewer-Safe Canonical Snapshot, Tamper Detection & Causality Proof
# ---------------------------------------------------------------------------


def test_viewer_safe_canonical_snapshot_integrity_and_zero_secrets() -> None:
    snap1 = build_cross_exchange_edge_matrix_snapshot(market_quotes=None, now_ms=SAMPLE_NOW_MS)
    snap2 = build_cross_exchange_edge_matrix_snapshot(market_quotes=None, now_ms=SAMPLE_NOW_MS)

    assert snap1["schema"] == "apex.cross_exchange_edge_matrix.v1"
    assert snap1["control_center_target_version"] == "21.12.0"
    assert snap1["paper_shadow_only"] is True
    assert snap1["live_order_capable"] is False
    assert snap1["legal_hard_line_1_verified"] is True
    assert snap1["mt5_live_forbidden"] is True
    assert snap1["drift_permanently_blocked"] is True
    assert snap1["venue_count"] == 15
    assert snap1["edge_count"] == 12
    assert snap1["viewer_safe"] is True
    assert snap1["snapshot_sha256"] == snap2["snapshot_sha256"]
    assert verify_snapshot_integrity(snap1) is True

    # Zero floats anywhere, strict RFC-8259 JSON, zero URLs/secrets/raw wallets
    _assert_no_floats(snap1)
    raw_json = json.dumps(snap1, sort_keys=True, allow_nan=False)
    assert "http://" not in raw_json.lower()
    assert "https://" not in raw_json.lower()
    assert "wss://" not in raw_json.lower()
    assert DRIFT_PROGRAM_ID not in raw_json
    assert find_viewer_safety_violations(snap1) == []
    assert onchain_viewer_safe_violations(snap1) == []

    # Tampering breaks SHA-256 verification
    tampered = copy.deepcopy(snap1)
    tampered["edges"][0]["net_edge_bps"] = "999.0000"
    assert verify_snapshot_integrity(tampered) is False

    # Viewer-safety detector catches injected URLs, raw 0x wallet, or secret tokens
    assert any("RAW_URL" in v for v in find_viewer_safety_violations({"note": "https://example.com"}))
    assert any("RAW_EVM_ADDRESS" in v for v in find_viewer_safety_violations({"addr": "0x" + "ab" * 20}))
    assert any("FORBIDDEN_KEY" in v for v in find_viewer_safety_violations({"api_key": "placeholder"}))
    assert any("FLOAT_FORBIDDEN" in v for v in find_viewer_safety_violations({"val": 1.23}))


def test_causality_prefix_sha256_invariance() -> None:
    t0 = SAMPLE_NOW_MS
    t1 = SAMPLE_NOW_MS + 60_000
    t2 = SAMPLE_NOW_MS + 120_000

    q0 = build_default_reference_quotes(t0)
    q1 = build_default_reference_quotes(t1)
    q2 = build_default_reference_quotes(t2)

    q2_mut = copy.deepcopy(q2)
    q2_mut[EDGE_HYPEREVM_COREWRITER_ARB]["gross_spread_bps"] = D("45.0")

    proof = prove_causality_prefix_sha256(
        frames=[(t0, q0), (t1, q1), (t2, q2)],
        cutoff_index=1,
        mutated_future_frames=[(t0, q0), (t1, q1), (t2, q2_mut)],
    )
    assert proof["causal_invariant_holds"] is True
    assert proof["prefix_identical"] is True
    assert proof["full_changed"] is True


def test_reference_blueprint_doc_exists_and_matches_matrix() -> None:
    assert DOC_PATH.is_file()
    text = DOC_PATH.read_text(encoding="utf-8")
    for eid in EDGE_IDS:
        assert eid in text, f"Missing edge_id {eid} in blueprint manual"
    for vid in VENUE_IDS:
        assert vid in text, f"Missing venue_id {vid} in blueprint manual"
    assert "Drift" in text and "hard-blocked" in text.lower()
    assert "MT5" in text and "Demo" in text
    assert "200 bp" in text
    assert "ALO" in text
    assert "KAMINO_ZERO_FLASH_FEE_UNVERIFIED" in text


def test_cli_json_output(capsys: pytest.CaptureFixture[str]) -> None:
    rc = mod.main(["--json", "--now-ms", str(SAMPLE_NOW_MS)])
    assert rc == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["schema"] == SCHEMA
    assert verify_snapshot_integrity(parsed) is True
