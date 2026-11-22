"""Offline test suite for APEX Wave 15 System Engine #1 — Cross-Venue Automated Margin,
Collateral & Liquidation-Avoidance Auto-Rebalancer.

Covers:
1. AST pure-stdlib, offline, zero-I/O, zero-wall-clock, and constitutional PAPER_SHADOW_ONLY
   safety verification (including fail-closed PermissionError on live=True and assert_no_secrets).
2. Exact Decimal (ROUND_HALF_UP) margin health ratio, free withdrawable margin, concentration
   share, causal TTL, and funding-clock annualization verification.
3. Fail-closed telemetry hygiene on NaN, +-Inf, bool-as-number, negative equity, stale quotes,
   clock inversion, and future-arrival lookahead -> VENUE_TELEMETRY_STALE + emergency reduce-only
   + strict RFC-8259 allow_nan=False JSON.
4. Mode 1 (PLANNED_REBALANCE_TRANSFER): exact Decimal USD conservation
   (sum(outflows) == sum(inflows) + sum(fees)), minimum-cost routing, cycle-free graph,
   <= 35% per-venue concentration cap, donor protection, and approval_required=True on every transfer.
5. Mode 2 (EMERGENCY_CROSS_VENUE_DELEVERAGE): fail-closed fallback on latency >= 0.35 * TTL,
   donor withdrawal freeze (FTX), bridge pause / congestion guard (SVB/USDC), critical buffer
   breach (< 25%), paired delta-neutral reduce-only cuts, and no-mid-fill execution cost realism.
6. Mandatory GROUND_TRUTH §6.5 bit-for-bit prefix_sha256 lookahead invariance test on
   simulate_cross_venue_crisis_rebalancing (future mutation, permutation, and prefix truncation).
7. All 7 mandatory historical crypto crisis replays (2020-03, 2021-05, 2022-05, 2022-11,
   2023-03, 2024-08, 2025-10) proving 0/7 protected forced liquidations vs baseline liquidations,
   deterministic 64-hex certificate_sha256, and strict RFC-8259 JSON compliance.
"""
from __future__ import annotations

import ast
from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
from typing import Any, List

import pytest

import apex.desk.cross_venue_margin_rebalancer as cvmr
from apex.desk.cross_venue_margin_rebalancer import (
    ADVISORY_ONLY,
    AUTO_TRANSFER_EXECUTED,
    CrisisBar,
    EXECUTION_MODE,
    FEE_SCHEDULE_VERIFIED,
    FLAG_COLLATERAL_DEPEG,
    FLAG_VENUE_CONCENTRATION_BREACH,
    FLAG_VENUE_CRITICAL_BUFFER,
    FLAG_VENUE_FUTURE_TIMESTAMP,
    FLAG_VENUE_NEGATIVE_EQUITY,
    FLAG_VENUE_TELEMETRY_STALE,
    LIVE_ORDER_CAPABLE,
    MANDATORY_CRISIS_IDS,
    MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE,
    MODE_HEALTHY,
    MODE_PLANNED_REBALANCE_TRANSFER,
    PAPER_SHADOW_ONLY,
    RebalancerConfig,
    TransferRoute,
    VenueMarginSnapshot,
    VerifiedInFlightTransfer,
    annualize_funding_rate_dec,
    assert_no_secrets,
    assert_paper_shadow_only,
    assess_cross_venue_margin_health,
    build_crisis_bars,
    build_margin_rebalancer_summary,
    default_transfer_routes,
    dumps_strict_json,
    fee_schedule_verified,
    live_order_capable,
    plan_margin_rebalance_causal,
    quantize_usd,
    simulate_cross_venue_crisis_rebalancing,
    verify_crisis_replay_no_lookahead,
)

MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "apex"
    / "desk"
    / "cross_venue_margin_rebalancer.py"
)

ALLOWED_STDLIB_MODULES = frozenset(
    {
        "__future__",
        "dataclasses",
        "decimal",
        "hashlib",
        "json",
        "math",
        "re",
        "typing",
    }
)


# ---------------------------------------------------------------------------
# Helpers for deterministic 4-venue delta-neutral test fixtures
# ---------------------------------------------------------------------------


def _make_4venue_book(
    *,
    hl_eq: Any = Decimal("50000.00"),
    bin_eq: Any = Decimal("50000.00"),
    okx_eq: Any = Decimal("50000.00"),
    byb_eq: Any = Decimal("50000.00"),
    hl_not: Any = Decimal("175000.00"),
    bin_not: Any = Decimal("-175000.00"),
    okx_not: Any = Decimal("175000.00"),
    byb_not: Any = Decimal("-175000.00"),
    mmr: Decimal = Decimal("0.05"),
    imr: Decimal = Decimal("0.10"),
    vol: Any = Decimal("0.012"),
    ts_ms: int = 1_760_000_000_000,
    bin_wd_paused: bool = False,
    byb_wd_paused: bool = False,
    okx_wd_paused: bool = False,
    hl_dep_paused: bool = False,
    bin_halted: bool = False,
    hl_depeg: Any = Decimal("0.00"),
) -> List[VenueMarginSnapshot]:
    def _mm(n: Any) -> Any:
        if isinstance(n, Decimal):
            return quantize_usd(abs(n) * mmr)
        return Decimal("8750.00")

    def _im(n: Any) -> Any:
        if isinstance(n, Decimal):
            return quantize_usd(abs(n) * imr)
        return Decimal("17500.00")

    return [
        VenueMarginSnapshot(
            venue="hyperliquid",
            equity_usd=hl_eq,
            maintenance_margin_usd=_mm(hl_not),
            initial_margin_usd=_im(hl_not),
            net_notional_usd=hl_not,
            intraday_vol_hourly=vol,
            event_ts_ms=ts_ms,
            arrival_ts_ms=ts_ms + 200,
            deposits_paused=hl_dep_paused,
            collateral_asset="USDC",
            collateral_depeg_pct=hl_depeg,
            funding_interval_h=1,
        ),
        VenueMarginSnapshot(
            venue="binance",
            equity_usd=bin_eq,
            maintenance_margin_usd=_mm(bin_not),
            initial_margin_usd=_im(bin_not),
            net_notional_usd=bin_not,
            intraday_vol_hourly=vol,
            event_ts_ms=ts_ms,
            arrival_ts_ms=ts_ms + 200,
            withdrawals_paused=bin_wd_paused,
            trading_halted=bin_halted,
            collateral_asset="USDT",
            funding_interval_h=8,
        ),
        VenueMarginSnapshot(
            venue="okx",
            equity_usd=okx_eq,
            maintenance_margin_usd=_mm(okx_not),
            initial_margin_usd=_im(okx_not),
            net_notional_usd=okx_not,
            intraday_vol_hourly=vol,
            event_ts_ms=ts_ms,
            arrival_ts_ms=ts_ms + 200,
            withdrawals_paused=okx_wd_paused,
            collateral_asset="USDT",
            funding_interval_h=8,
        ),
        VenueMarginSnapshot(
            venue="bybit",
            equity_usd=byb_eq,
            maintenance_margin_usd=_mm(byb_not),
            initial_margin_usd=_im(byb_not),
            net_notional_usd=byb_not,
            intraday_vol_hourly=vol,
            event_ts_ms=ts_ms,
            arrival_ts_ms=ts_ms + 200,
            withdrawals_paused=byb_wd_paused,
            collateral_asset="USDT",
            funding_interval_h=8,
        ),
    ]


# ---------------------------------------------------------------------------
# 1. AST Pure-Stdlib, Offline Safety, Secret Guard & Live=True PermissionError
# ---------------------------------------------------------------------------


def test_ast_pure_stdlib_and_constitutional_constants() -> None:
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MODULE_PATH))

    imported_roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    unexpected = imported_roots - ALLOWED_STDLIB_MODULES
    assert not unexpected, f"Non-whitelisted imports found: {sorted(unexpected)}"

    forbidden_calls = {"open", "eval", "exec", "compile", "__import__"}
    forbidden_attrs = {"now", "utcnow", "system", "popen", "urlopen", "create_connection"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"Forbidden call: {node.func.id}()"
            elif isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs, f"Forbidden attr: .{node.func.attr}()"

    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert live_order_capable is False
    assert FEE_SCHEDULE_VERIFIED is False
    assert fee_schedule_verified is False
    assert ADVISORY_ONLY is True
    assert AUTO_TRANSFER_EXECUTED is False


def test_live_true_raises_permission_error_everywhere() -> None:
    venues = _make_4venue_book()
    routes = default_transfer_routes(("hyperliquid", "binance", "okx", "bybit"))

    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live=True)
    with pytest.raises(PermissionError):
        assert_paper_shadow_only(live="yes")  # type: ignore[arg-type]
    with pytest.raises(PermissionError):
        assess_cross_venue_margin_health(venues, live=True)
    with pytest.raises(PermissionError):
        plan_margin_rebalance_causal(venues, routes, live=True)
    with pytest.raises(PermissionError):
        simulate_cross_venue_crisis_rebalancing("black_thursday_2020", live=True)
    with pytest.raises(PermissionError):
        verify_crisis_replay_no_lookahead("black_thursday_2020", live=True)
    with pytest.raises(PermissionError):
        build_margin_rebalancer_summary(200_000.0, live=True)


def test_assert_no_secrets_rejects_nested_keys_without_echoing_value() -> None:
    sentinel_secret = "SUPER_SECRET_RAW_VALUE_DO_NOT_ECHO"
    payload = {
        "venue": "hyperliquid",
        "nested": [{"apiSecret": sentinel_secret}],
    }
    with pytest.raises(ValueError) as exc_info:
        assert_no_secrets(payload)
    msg = str(exc_info.value)
    assert "apiSecret" in msg
    assert sentinel_secret not in msg


# ---------------------------------------------------------------------------
# 2. Exact Decimal Margin Health, TTL, Funding Normalization & Rounding
# ---------------------------------------------------------------------------


def test_exact_decimal_rounding_and_margin_health_formulas() -> None:
    # Verify ROUND_HALF_UP exact cent tie-breaking and -0.00 normalization.
    assert quantize_usd(Decimal("10.005")) == Decimal("10.01")
    assert quantize_usd(Decimal("10.015")) == Decimal("10.02")
    assert quantize_usd(Decimal("-0.0001")) == Decimal("0.00")

    # Verify cross-venue funding clock normalization (1h vs 8h).
    ann_1h = annualize_funding_rate_dec(Decimal("0.0000125"), 1)
    ann_8h = annualize_funding_rate_dec(Decimal("0.0001000"), 8)
    assert ann_1h == ann_8h == Decimal("0.109500")

    # Hand-verify exact h_v, d_liq, TTL_v, and concentration share.
    venues = _make_4venue_book(
        hl_eq=Decimal("50000.00"),
        bin_eq=Decimal("50000.00"),
        okx_eq=Decimal("50000.00"),
        byb_eq=Decimal("50000.00"),
        hl_not=Decimal("150000.00"),
        bin_not=Decimal("-150000.00"),
        okx_not=Decimal("150000.00"),
        byb_not=Decimal("-150000.00"),
        vol=Decimal("0.02"),
        ts_ms=1_760_000_000_000,
    )
    res = assess_cross_venue_margin_health(venues, decision_ts_ms=1_760_000_001_000)
    json.dumps(res, allow_nan=False)

    assert res["portfolio_equity_usd_exact"] == "200000.00"
    assert res["portfolio_net_delta_usd_exact"] == "0.00"
    assert res["emergency_reduce_only"] is False
    assert res["fee_schedule_verified"] is False
    assert res["live_order_capable"] is False

    hl = res["venues_by_id"]["hyperliquid"]
    # E=50000, MM=7500 -> h = (50000 - 7500)/50000 = 0.85
    assert hl["margin_health_ratio"] == pytest.approx(0.85, abs=1e-9)
    assert hl["concentration_share"] == pytest.approx(0.25, abs=1e-9)
    # d_liq = 42500 / (150000 + 7500) = 0.269841; z*sigma = 2.5 * 0.02 = 0.05
    # TTL = 3600 * (0.269841 / 0.05)^2 = 104852.40 s
    assert hl["adverse_liq_move_pct"] == pytest.approx(42500.0 / 157500.0, abs=1e-5)
    assert hl["ttl_seconds"] > 100_000.0
    assert hl["safe_transfer_latency_budget_s"] == pytest.approx(hl["ttl_seconds"] * 0.35, rel=1e-4)


def test_collateral_depeg_haircut_reduces_effective_equity() -> None:
    venues = _make_4venue_book(hl_eq=Decimal("20000.00"), hl_depeg=Decimal("0.13"))
    res = assess_cross_venue_margin_health(venues)
    hl = res["venues_by_id"]["hyperliquid"]
    # 20000 * 0.87 = 17400.00
    assert hl["nominal_equity_usd_exact"] == "20000.00"
    assert hl["effective_equity_usd_exact"] == "17400.00"
    assert FLAG_COLLATERAL_DEPEG in hl["flags"]


def test_healthy_book_no_op_mapping_inputs_and_validation_guards() -> None:
    # Plain dict inputs work identically and healthy 4-venue book returns MODE_HEALTHY no-op.
    ts = 1_760_000_000_000
    dict_venues = [
        {"venue": "hyperliquid", "equity_usd": 50000.0, "maintenance_margin_usd": 5000.0, "net_notional_usd": 100000.0, "event_ts_ms": ts},
        {"venue": "binance", "equity_usd": 50000.0, "maintenance_margin_usd": 5000.0, "net_notional_usd": -100000.0, "event_ts_ms": ts},
        {"venue": "okx", "equity_usd": 50000.0, "maintenance_margin_usd": 5000.0, "net_notional_usd": 100000.0, "event_ts_ms": ts},
        {"venue": "bybit", "equity_usd": 50000.0, "maintenance_margin_usd": 5000.0, "net_notional_usd": -100000.0, "event_ts_ms": ts},
    ]
    plan = plan_margin_rebalance_causal(dict_venues, decision_ts_ms=ts + 100)
    assert plan["action_mode"] == MODE_HEALTHY
    assert plan["transfer_count"] == 0
    assert plan["deleverage_order_count"] == 0
    assert plan["approval_required"] is False
    assert plan["conservation"]["conserved"] is True
    assert plan["conservation"]["cycle_free"] is True

    # Duplicate venue rejected fail-closed.
    with pytest.raises(ValueError, match="Duplicate venue"):
        assess_cross_venue_margin_health([dict_venues[0], dict_venues[0]])

    # Invalid threshold order or NaN config rejected fail-closed.
    with pytest.raises(ValueError):
        RebalancerConfig(critical_buffer_pct=Decimal("0.50"), warning_buffer_pct=Decimal("0.40"))
    with pytest.raises(ValueError):
        RebalancerConfig(max_venue_concentration_pct=Decimal("NaN"))


# ---------------------------------------------------------------------------
# 3. Fail-Closed NaN / +-Inf / Negative Equity / Stale / Lookahead Telemetry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_field,bad_value,expected_flag",
    [
        ("equity_usd", float("nan"), FLAG_VENUE_TELEMETRY_STALE),
        ("equity_usd", float("inf"), FLAG_VENUE_TELEMETRY_STALE),
        ("equity_usd", float("-inf"), FLAG_VENUE_TELEMETRY_STALE),
        ("equity_usd", Decimal("NaN"), FLAG_VENUE_TELEMETRY_STALE),
        ("equity_usd", True, FLAG_VENUE_TELEMETRY_STALE),
        ("equity_usd", Decimal("-2500.00"), FLAG_VENUE_NEGATIVE_EQUITY),
        ("maintenance_margin_usd", float("nan"), FLAG_VENUE_TELEMETRY_STALE),
        ("intraday_vol_hourly", float("inf"), FLAG_VENUE_TELEMETRY_STALE),
        ("net_notional_usd", float("nan"), FLAG_VENUE_TELEMETRY_STALE),
    ],
)
def test_fail_closed_corrupt_telemetry_emits_stale_emergency_and_strict_json(
    bad_field: str,
    bad_value: Any,
    expected_flag: str,
) -> None:
    ts = 1_760_000_000_000
    base = _make_4venue_book(ts_ms=ts)
    kwargs = dict(
        venue="hyperliquid",
        equity_usd=Decimal("50000.00"),
        maintenance_margin_usd=Decimal("8750.00"),
        initial_margin_usd=Decimal("17500.00"),
        net_notional_usd=Decimal("175000.00"),
        intraday_vol_hourly=Decimal("0.015"),
        event_ts_ms=ts,
        arrival_ts_ms=ts + 100,
    )
    kwargs[bad_field] = bad_value
    corrupt_snap = VenueMarginSnapshot(**kwargs)
    venues = [corrupt_snap] + base[1:]

    health = assess_cross_venue_margin_health(venues, decision_ts_ms=ts + 500)
    # Strict RFC-8259 JSON check must never emit NaN/Inf.
    raw_h = json.dumps(health, allow_nan=False)
    assert "NaN" not in raw_h and "Infinity" not in raw_h

    hl = health["venues_by_id"]["hyperliquid"]
    assert hl["telemetry_valid"] is False
    assert FLAG_VENUE_TELEMETRY_STALE in hl["flags"]
    assert expected_flag in hl["flags"]
    assert hl["emergency_reduce_only"] is True
    assert hl["free_withdrawable_usd"] == 0.0
    assert hl["ttl_seconds"] == 0.0
    assert health["emergency_reduce_only"] is True
    assert health["has_stale_or_corrupt_telemetry"] is True

    # Planner must NEVER use corrupt venue as donor and MUST escalate to emergency deleverage.
    plan = plan_margin_rebalance_causal(venues, decision_ts_ms=ts + 500)
    raw_p = json.dumps(plan, allow_nan=False)
    assert "NaN" not in raw_p and "Infinity" not in raw_p
    assert plan["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    assert plan["deleverage_order_count"] >= 1
    assert all(tx["source_venue"] != "hyperliquid" for tx in plan["transfer_instructions"])
    assert all(o["reduce_only"] is True for o in plan["deleverage_orders"])


def test_fail_closed_stale_and_future_lookahead_timestamps() -> None:
    now_ms = 1_760_000_100_000
    base = _make_4venue_book(ts_ms=now_ms - 500)

    # 1. Stale venue: 45s old (> 30s default MAX_BBO_AGE_MS).
    stale_v = VenueMarginSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("50000.00"),
        maintenance_margin_usd=Decimal("8750.00"),
        net_notional_usd=Decimal("175000.00"),
        event_ts_ms=now_ms - 45_000,
        arrival_ts_ms=now_ms - 44_900,
    )
    h_stale = assess_cross_venue_margin_health([stale_v] + base[1:], decision_ts_ms=now_ms)
    assert h_stale["venues_by_id"]["hyperliquid"]["telemetry_valid"] is False
    assert FLAG_VENUE_TELEMETRY_STALE in h_stale["venues_by_id"]["hyperliquid"]["flags"]
    assert h_stale["venues_by_id"]["hyperliquid"]["emergency_reduce_only"] is True

    # 2. Future arrival lookahead: arrival_ts_ms > decision_ts_ms.
    future_v = VenueMarginSnapshot(
        venue="hyperliquid",
        equity_usd=Decimal("50000.00"),
        maintenance_margin_usd=Decimal("8750.00"),
        net_notional_usd=Decimal("175000.00"),
        event_ts_ms=now_ms - 500,
        arrival_ts_ms=now_ms + 5_000,
    )
    h_fut = assess_cross_venue_margin_health([future_v] + base[1:], decision_ts_ms=now_ms)
    assert h_fut["venues_by_id"]["hyperliquid"]["telemetry_valid"] is False
    assert FLAG_VENUE_FUTURE_TIMESTAMP in h_fut["venues_by_id"]["hyperliquid"]["flags"]
    assert FLAG_VENUE_TELEMETRY_STALE in h_fut["venues_by_id"]["hyperliquid"]["flags"]


# ---------------------------------------------------------------------------
# 4. Mode 1 (PLANNED_REBALANCE_TRANSFER): Conservation, Min-Cost, Cap & Approval
# ---------------------------------------------------------------------------


def test_planned_rebalance_transfer_exact_conservation_min_cost_cycle_free_and_approval() -> None:
    # Hyperliquid losing leg in warning zone: E=14000, MM=8750 -> h=(14000-8750)/14000=0.375 in [0.25, 0.45)
    # Calm vol (0.005/hr) gives huge TTL (~200,000s) so L_{u->v}=360s << 0.35*TTL.
    # Binance and Bybit are winning short donors with abundant excess margin.
    venues = _make_4venue_book(
        hl_eq=Decimal("14000.00"),
        bin_eq=Decimal("76000.00"),
        okx_eq=Decimal("44000.00"),
        byb_eq=Decimal("66000.00"),
        hl_not=Decimal("175000.00"),
        bin_not=Decimal("-175000.00"),
        okx_not=Decimal("175000.00"),
        byb_not=Decimal("-175000.00"),
        vol=Decimal("0.005"),
    )

    # Provide two routes from binance->hyperliquid (cheap vs expensive) and one from bybit->hyperliquid.
    routes = [
        TransferRoute(
            rail_id="expensive_l1_binance_hl",
            source_venue="binance",
            dest_venue="hyperliquid",
            withdrawal_delay_s=Decimal("300.00"),
            bridge_settlement_s=Decimal("600.00"),
            deposit_credit_s=Decimal("120.00"),
            bridge_fee_bps=Decimal("15.00"),
            gas_usd=Decimal("25.00"),
        ),
        TransferRoute(
            rail_id="cheap_arb_binance_hl",
            source_venue="binance",
            dest_venue="hyperliquid",
            withdrawal_delay_s=Decimal("180.00"),
            bridge_settlement_s=Decimal("90.00"),
            deposit_credit_s=Decimal("60.00"),
            bridge_fee_bps=Decimal("1.00"),
            gas_usd=Decimal("1.50"),
        ),
        TransferRoute(
            rail_id="cheap_arb_bybit_hl",
            source_venue="bybit",
            dest_venue="hyperliquid",
            withdrawal_delay_s=Decimal("180.00"),
            bridge_settlement_s=Decimal("90.00"),
            deposit_credit_s=Decimal("60.00"),
            bridge_fee_bps=Decimal("1.50"),
            gas_usd=Decimal("2.00"),
        ),
    ]

    plan = plan_margin_rebalance_causal(venues, routes)
    json.dumps(plan, allow_nan=False)

    assert plan["action_mode"] == MODE_PLANNED_REBALANCE_TRANSFER
    assert plan["deleverage_order_count"] == 0
    assert plan["transfer_count"] >= 1
    assert plan["approval_required"] is True
    assert plan["all_transfers_require_approval"] is True
    assert plan["auto_transfer_executed"] is False
    assert plan["conservation"]["conserved"] is True
    assert plan["conservation"]["cycle_free"] is True
    assert plan["conservation"]["conservation_error_usd_exact"] == "0.00"

    # Minimum-cost route selected first!
    assert plan["transfer_instructions"][0]["rail_id"] == "cheap_arb_binance_hl"

    # Exact Decimal cent-level conservation across every single instruction and portfolio sum.
    sum_out = Decimal("0.00")
    sum_in = Decimal("0.00")
    sum_fee = Decimal("0.00")
    for tx in plan["transfer_instructions"]:
        out_d = Decimal(tx["outflow_usd_exact"])
        in_d = Decimal(tx["inflow_usd_exact"])
        fee_d = Decimal(tx["fee_usd_exact"])
        bps_d = Decimal(tx["bps_fee_usd_exact"])
        gas_d = Decimal(tx["gas_usd_exact"])
        assert fee_d == bps_d + gas_d
        assert out_d == in_d + fee_d
        assert tx["approval_required"] is True
        assert tx["requires_explicit_owner_approval"] is True
        assert tx["advisory_only"] is True
        assert tx["executed"] is False
        assert tx["execution_mode"] == "PAPER_SHADOW_ONLY"
        assert tx["live_order_capable"] is False
        assert tx["fee_schedule_verified"] is False
        assert tx["latency_to_ttl_ratio"] < 0.35
        sum_out += out_d
        sum_in += in_d
        sum_fee += fee_d

    assert sum_out == sum_in + sum_fee
    assert sum_out == Decimal(plan["conservation"]["total_outflows_usd_exact"])
    assert sum_in == Decimal(plan["conservation"]["total_inflows_usd_exact"])
    assert sum_fee == Decimal(plan["conservation"]["total_fees_usd_exact"])

    # Recipient post-transfer health restored and share <= 35% cap; donor still >= 60% floor.
    hl_proj = plan["post_plan_venue_projections"]["hyperliquid"]
    bin_proj = plan["post_plan_venue_projections"]["binance"]
    assert hl_proj["projected_margin_health_ratio"] >= 0.55 - 1e-6
    assert hl_proj["projected_concentration_share"] <= 0.35 + 1e-6
    assert bin_proj["projected_margin_health_ratio"] >= 0.60 - 1e-6


def test_concentration_cap_blocks_transfer_above_35_pct_and_falls_back_to_deleverage() -> None:
    # Hyperliquid already holds 36% of total equity ($36k of $100k) while holding huge MM ($22k -> h=0.388).
    # Concentration cap <= 35% must forbid sending more collateral into hyperliquid and fall back
    # to paired EMERGENCY_CROSS_VENUE_DELEVERAGE instead!
    venues = _make_4venue_book(
        hl_eq=Decimal("36000.00"),
        bin_eq=Decimal("24000.00"),
        okx_eq=Decimal("20000.00"),
        byb_eq=Decimal("20000.00"),
        hl_not=Decimal("440000.00"),
        bin_not=Decimal("-220000.00"),
        okx_not=Decimal("0.00"),
        byb_not=Decimal("-220000.00"),
        vol=Decimal("0.005"),
    )
    plan = plan_margin_rebalance_causal(venues)
    assert FLAG_VENUE_CONCENTRATION_BREACH in plan["health_assessment"]["venues_by_id"]["hyperliquid"]["flags"]
    assert all(tx["dest_venue"] != "hyperliquid" for tx in plan["transfer_instructions"])
    assert plan["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    assert plan["delta_neutrality"]["delta_preserved"] is True


# ---------------------------------------------------------------------------
# 5. Mode 2 (EMERGENCY_CROSS_VENUE_DELEVERAGE): Freeze, Congestion, TTL & Delta
# ---------------------------------------------------------------------------


def test_withdrawal_freeze_excludes_paused_donors_and_triggers_paired_deleverage() -> None:
    # Winning short venues (binance & bybit) have withdrawals_paused=True (FTX scenario!).
    # Hyperliquid is in warning band (h=0.375) with plenty of TTL, yet ZERO donors can withdraw.
    venues = _make_4venue_book(
        hl_eq=Decimal("14000.00"),
        bin_eq=Decimal("76000.00"),
        okx_eq=Decimal("44000.00"),
        byb_eq=Decimal("66000.00"),
        vol=Decimal("0.006"),
        bin_wd_paused=True,
        byb_wd_paused=True,
        okx_wd_paused=True,
    )
    plan = plan_margin_rebalance_causal(venues)
    json.dumps(plan, allow_nan=False)

    assert plan["health_assessment"]["venues_by_id"]["binance"]["free_withdrawable_usd"] == 0.0
    assert plan["health_assessment"]["venues_by_id"]["bybit"]["free_withdrawable_usd"] == 0.0
    assert plan["transfer_count"] == 0
    assert any(r["reason"] == "DONOR_WITHDRAWALS_PAUSED" for r in plan["route_rejections"])
    assert plan["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    assert plan["deleverage_order_count"] >= 2  # Distressed long leg + paired short counter-legs
    assert plan["all_deleverage_orders_reduce_only"] is True
    assert plan["delta_neutrality"]["net_delta_before_usd_exact"] == "0.00"
    assert plan["delta_neutrality"]["net_delta_after_usd_exact"] == "0.00"
    assert plan["delta_neutrality"]["delta_preserved"] is True

    # Post-deleverage Hyperliquid margin health restored >= 0.55 AFTER paying execution costs!
    hl_proj = plan["post_plan_venue_projections"]["hyperliquid"]
    assert hl_proj["projected_margin_health_ratio"] >= 0.55 - 1e-5
    assert plan["deleverage_summary"]["total_estimated_exec_cost_usd"] > 0.0


def test_bridge_pause_and_congestion_guard_fallback_to_paired_deleverage() -> None:
    venues = _make_4venue_book(
        hl_eq=Decimal("14000.00"),
        bin_eq=Decimal("76000.00"),
        okx_eq=Decimal("44000.00"),
        byb_eq=Decimal("66000.00"),
        vol=Decimal("0.006"),
    )
    # Route 1 paused (SVB/USDC bridge pause); Route 2 congested (> 4.0x guard).
    routes = [
        TransferRoute(
            rail_id="paused_cctp_bin_hl",
            source_venue="binance",
            dest_venue="hyperliquid",
            paused=True,
        ),
        TransferRoute(
            rail_id="congested_arb_byb_hl",
            source_venue="bybit",
            dest_venue="hyperliquid",
            congestion_multiplier=Decimal("5.50"),
            paused=False,
        ),
    ]
    plan = plan_margin_rebalance_causal(venues, routes)
    reasons = {r["reason"] for r in plan["route_rejections"]}
    assert "BRIDGE_PAUSED" in reasons
    assert "BRIDGE_CONGESTION_GUARD" in reasons
    assert plan["transfer_count"] == 0
    assert plan["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    assert plan["delta_neutrality"]["delta_preserved"] is True


def test_latency_exceeding_35pct_ttl_forces_immediate_paired_deleverage() -> None:
    # Elevated crisis intraday vol (0.06/hr) shrinks TTL so fast 360s route exceeds 0.35 * TTL!
    venues = _make_4venue_book(
        hl_eq=Decimal("14000.00"),
        bin_eq=Decimal("76000.00"),
        okx_eq=Decimal("44000.00"),
        byb_eq=Decimal("66000.00"),
        vol=Decimal("0.06"),
    )
    plan = plan_margin_rebalance_causal(venues)
    hl_ttl = plan["health_assessment"]["venues_by_id"]["hyperliquid"]["ttl_seconds"]
    assert hl_ttl * 0.35 < 330.0  # Safe budget strictly below fast route latency
    assert any(r["reason"] == "LATENCY_EXCEEDS_SAFE_TTL" for r in plan["route_rejections"])
    assert plan["transfer_count"] == 0
    assert plan["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    assert plan["delta_neutrality"]["delta_preserved"] is True


def test_critical_buffer_below_25pct_bypasses_transfers_for_instant_deleverage() -> None:
    # E=11000, MM=8750 -> h = (11000 - 8750)/11000 = 0.2045 < 0.25 critical threshold!
    # Even with tiny vol and cheap fast routes, <25% MUST trigger instant emergency deleverage.
    venues = _make_4venue_book(
        hl_eq=Decimal("11000.00"),
        bin_eq=Decimal("79000.00"),
        okx_eq=Decimal("44000.00"),
        byb_eq=Decimal("66000.00"),
        vol=Decimal("0.003"),
    )
    plan = plan_margin_rebalance_causal(venues)
    assert FLAG_VENUE_CRITICAL_BUFFER in plan["health_assessment"]["venues_by_id"]["hyperliquid"]["flags"]
    assert plan["transfer_count"] == 0
    assert plan["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    assert plan["delta_neutrality"]["delta_preserved"] is True
    assert plan["post_plan_venue_projections"]["hyperliquid"]["projected_margin_health_ratio"] >= 0.55 - 1e-5


def test_halted_counter_venue_is_excluded_from_paired_hedge_legs() -> None:
    # Binance is trading_halted=True; Bybit alone must absorb the counter-leg reduction.
    venues = _make_4venue_book(
        hl_eq=Decimal("11000.00"),
        bin_eq=Decimal("79000.00"),
        okx_eq=Decimal("44000.00"),
        byb_eq=Decimal("66000.00"),
        vol=Decimal("0.04"),
        bin_halted=True,
    )
    plan = plan_margin_rebalance_causal(venues)
    counter_venues = [
        o["venue"] for o in plan["deleverage_orders"] if o["role"] == "PAIRED_HEDGE_COUNTER_LEG"
    ]
    assert "binance" not in counter_venues
    assert "bybit" in counter_venues
    assert plan["delta_neutrality"]["delta_preserved"] is True


# ---------------------------------------------------------------------------
# 6. Mandatory Bit-for-Bit Prefix Invariance Lookahead Proof
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario_id,split_index",
    [
        ("black_thursday_2020", 8),
        ("luna_ust_contagion_2022", 11),
        ("usdc_depeg_2023", 12),
    ],
)
def test_lookahead_prefix_invariance_under_future_mutation_and_truncation(
    scenario_id: str,
    split_index: int,
) -> None:
    # 1. Built-in verifier (mutates, reverses & shock-perturbs all bars > split_index).
    audit = verify_crisis_replay_no_lookahead(scenario_id, split_index=split_index)
    assert audit["passed"] is True
    assert audit["prefix_mismatches"] == []
    assert audit["future_actually_perturbed"] is True

    # 2. Independent truncation proof: running on bars[:split_index + 1] produces bit-for-bit
    # identical bar_trace[0..split_index] and prefix_sha256 vs the full 24-bar crisis series.
    full_bars = build_crisis_bars(scenario_id)
    full_rep = simulate_cross_venue_crisis_rebalancing(scenario_id, bars=full_bars)
    trunc_rep = simulate_cross_venue_crisis_rebalancing(
        scenario_id, bars=full_bars[: split_index + 1]
    )

    for k in range(split_index + 1):
        assert (
            full_rep["protected"]["bar_trace"][k]
            == trunc_rep["protected"]["bar_trace"][k]
        ), f"Prefix divergence at bar {k} for {scenario_id}"
        assert (
            full_rep["unrebalanced_baseline"]["bar_trace"][k]
            == trunc_rep["unrebalanced_baseline"]["bar_trace"][k]
        ), f"Baseline prefix divergence at bar {k} for {scenario_id}"


# ---------------------------------------------------------------------------
# 7. All 7 Mandatory Historical Crypto Crises Survival & Summary Certification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scenario_id", MANDATORY_CRISIS_IDS)
def test_all_7_crises_zero_protected_liquidations_vs_baseline(scenario_id: str) -> None:
    rep = simulate_cross_venue_crisis_rebalancing(
        scenario_id, starting_capital_usd=Decimal("200000.00")
    )
    raw = json.dumps(rep, allow_nan=False)
    assert "NaN" not in raw and "Infinity" not in raw

    prot = rep["protected"]
    base = rep["unrebalanced_baseline"]

    assert prot["forced_liquidation_count"] == 0, f"{scenario_id} suffered protected liquidation!"
    assert prot["survived_zero_liquidations"] is True
    assert prot["transfer_conservation_exact"] is True
    assert base["forced_liquidation_count"] > 0, f"{scenario_id} baseline expected forced liquidation"
    assert Decimal(rep["capital_saved_usd_exact"]) > Decimal("0.00")

    # Scenario-specific operational stress proofs:
    if scenario_id == "ftx_venue_insolvency_2022":
        # Withdrawal freeze on winning donors forces emergency deleverage with 0 transfers during freeze.
        assert prot["total_deleverage_orders"] > 0
        assert prot["total_transfer_count"] == 0
    elif scenario_id == "usdc_depeg_2023":
        # Bridge pause + 13% USDC depeg + +24% BTFP squeeze handled via emergency deleverage.
        assert prot["total_deleverage_orders"] > 0
    elif scenario_id == "luna_ust_contagion_2022":
        # Multi-wave contagion exercises BOTH planned transfer (early) AND emergency deleverage (late).
        assert prot["total_transfer_count"] > 0
        assert prot["total_deleverage_orders"] > 0


def test_build_margin_rebalancer_summary_full_certification_and_determinism() -> None:
    s1 = build_margin_rebalancer_summary(starting_capital_usd=200_000.0)
    s2 = build_margin_rebalancer_summary(starting_capital_usd=200_000.0)

    # Strict RFC-8259 JSON serialization.
    raw1 = dumps_strict_json(s1)
    raw2 = json.dumps(s1, allow_nan=False)
    assert len(raw1) > 1000 and len(raw2) > 1000
    assert s1["certificate_sha256"] == s2["certificate_sha256"]
    assert len(s1["certificate_sha256"]) == 64

    # Constitutional & 7-crisis survival assertions.
    assert s1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert s1["live_order_capable"] is False
    assert s1["fee_schedule_verified"] is False
    assert s1["auto_transfer_executed"] is False
    assert s1["is_live_data"] is False
    assert s1["live_claims"] is False
    assert s1["crises_tested"] == 7
    assert tuple(s1["mandatory_crisis_ids"]) == MANDATORY_CRISIS_IDS
    assert s1["protected_crises_with_liquidation"] == 0
    assert s1["protected_total_liquidation_events"] == 0
    assert s1["baseline_crises_with_liquidation"] == 7
    assert s1["baseline_total_liquidation_events"] >= 7
    assert s1["all_7_crises_survived_zero_liquidations"] is True
    assert s1["lookahead_invariance_passed"] is True
    assert Decimal(s1["total_capital_saved_across_crises_usd_exact"]) > Decimal("0.00")
    assert len(s1["venue_4layer_connectivity"]) >= 5


# ---------------------------------------------------------------------------
# 8. Audit Regression Tests (Findings #17, #18, #19)
# ---------------------------------------------------------------------------


def test_finding17_bare_pending_usd_ignored_and_verified_in_flight_required() -> None:
    """Finding #17: bare pending_inflows_by_venue USD MUST get 0.00 credit so emergency
    deleveraging fires fail-closed; ONLY verified records (transfer_id, CONFIRMED_IN_FLIGHT/SETTLING,
    finite eta_s < 0.35 * ttl_s) may defer reductions."""
    # Warning-zone snapshot (h = 0.375) with ALL donor withdrawals paused so no new transfer can help.
    venues = _make_4venue_book(
        hl_eq=Decimal("14000.00"),
        bin_eq=Decimal("76000.00"),
        okx_eq=Decimal("44000.00"),
        byb_eq=Decimal("66000.00"),
        vol=Decimal("0.006"),
        bin_wd_paused=True,
        byb_wd_paused=True,
        okx_wd_paused=True,
    )

    # 1. Bare unverified pending USD MUST be ignored (0.00 credit) -> emergency deleverage fires!
    plan_bare = plan_margin_rebalance_causal(
        venues,
        pending_inflows_by_venue={"hyperliquid": Decimal("50000.00")},
    )
    assert plan_bare["verified_pending_inflows_usd_by_venue"] == {}
    assert any(
        x["reason"] == "UNVERIFIED_BARE_PENDING_USD_IGNORED"
        for x in plan_bare["ignored_unverified_pending_inflows"]
    )
    assert plan_bare["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    assert plan_bare["deleverage_order_count"] >= 2

    # 2. Unverified status ("SUBMITTED"), empty transfer_id, or slow ETA (>= 0.35 * TTL) -> 0.00 credit!
    hl_ttl = Decimal(str(plan_bare["health_assessment"]["venues_by_id"]["hyperliquid"]["ttl_seconds"]))
    bad_records = [
        VerifiedInFlightTransfer(
            transfer_id="tx-unconfirmed-1",
            dest_venue="hyperliquid",
            amount_usd=Decimal("30000.00"),
            status="SUBMITTED",
            eta_s=Decimal("60.00"),
        ),
        VerifiedInFlightTransfer(
            transfer_id="",
            dest_venue="hyperliquid",
            amount_usd=Decimal("30000.00"),
            status="CONFIRMED_IN_FLIGHT",
            eta_s=Decimal("60.00"),
        ),
        VerifiedInFlightTransfer(
            transfer_id="tx-too-slow-1",
            dest_venue="hyperliquid",
            amount_usd=Decimal("30000.00"),
            status="SETTLING",
            eta_s=hl_ttl * Decimal("0.50"),  # Exceeds 0.35 * TTL safety budget!
        ),
    ]
    plan_bad = plan_margin_rebalance_causal(venues, verified_in_flight_transfers=bad_records)
    assert plan_bad["verified_pending_inflows_usd_by_venue"] == {}
    assert plan_bad["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    assert plan_bad["deleverage_order_count"] >= 2

    # 3. Verified CONFIRMED_IN_FLIGHT record with finite eta_s < 0.35 * TTL IS credited!
    good_record = VerifiedInFlightTransfer(
        transfer_id="tx-verified-fast-001",
        dest_venue="hyperliquid",
        amount_usd=Decimal("25000.00"),
        status="CONFIRMED_IN_FLIGHT",
        eta_s=Decimal("120.00"),
    )
    plan_good = plan_margin_rebalance_causal(venues, verified_in_flight_transfers=[good_record])
    assert plan_good["verified_pending_inflows_usd_by_venue"]["hyperliquid"] == pytest.approx(25_000.0)
    assert plan_good["action_mode"] == MODE_HEALTHY
    assert plan_good["deleverage_order_count"] == 0


def test_finding18_deleverage_matches_strictly_by_canonical_instrument_never_pairs_btc_with_eth() -> None:
    """Finding #18: paired counter-leg reductions MUST match strictly by canonical instrument
    (NEVER pairing a BTC long with an ETH short) and report unmatched_residual_by_instrument."""
    ts = 1_760_000_000_000
    # Hyperliquid holds distressed Long BTC-PERP; Binance & Bybit hold healthy Short ETH-PERP!
    cross_asset_venues = [
        VenueMarginSnapshot(
            venue="hyperliquid",
            equity_usd=Decimal("11000.00"),
            maintenance_margin_usd=Decimal("8750.00"),
            initial_margin_usd=Decimal("17500.00"),
            net_notional_usd=Decimal("175000.00"),
            symbol="BTC-PERP",
            intraday_vol_hourly=Decimal("0.03"),
            event_ts_ms=ts,
            arrival_ts_ms=ts + 100,
            funding_interval_h=1,
        ),
        VenueMarginSnapshot(
            venue="binance",
            equity_usd=Decimal("79000.00"),
            maintenance_margin_usd=Decimal("8750.00"),
            initial_margin_usd=Decimal("17500.00"),
            net_notional_usd=Decimal("-175000.00"),
            symbol="ETH-PERP",
            intraday_vol_hourly=Decimal("0.03"),
            event_ts_ms=ts,
            arrival_ts_ms=ts + 100,
            funding_interval_h=8,
        ),
        VenueMarginSnapshot(
            venue="bybit",
            equity_usd=Decimal("60000.00"),
            maintenance_margin_usd=Decimal("8750.00"),
            initial_margin_usd=Decimal("17500.00"),
            net_notional_usd=Decimal("-175000.00"),
            symbol="ETHUSDT",
            intraday_vol_hourly=Decimal("0.03"),
            event_ts_ms=ts,
            arrival_ts_ms=ts + 100,
            funding_interval_h=8,
        ),
        VenueMarginSnapshot(
            venue="okx",
            equity_usd=Decimal("50000.00"),
            maintenance_margin_usd=Decimal("0.00"),
            initial_margin_usd=Decimal("0.00"),
            net_notional_usd=Decimal("0.00"),
            symbol="SOL-PERP",
            intraday_vol_hourly=Decimal("0.03"),
            event_ts_ms=ts,
            arrival_ts_ms=ts + 100,
            funding_interval_h=8,
        ),
    ]

    plan = plan_margin_rebalance_causal(cross_asset_venues, decision_ts_ms=ts + 200)
    assert plan["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    distressed = [o for o in plan["deleverage_orders"] if o["role"] == "DISTRESSED_LEG"]
    counters = [o for o in plan["deleverage_orders"] if o["role"] == "PAIRED_HEDGE_COUNTER_LEG"]
    assert len(distressed) == 1
    assert distressed[0]["venue"] == "hyperliquid"
    assert distressed[0]["instrument"] == "BTC"
    # ETH shorts MUST NEVER be paired against a BTC long!
    assert counters == []
    assert "BTC" in plan["unmatched_residual_by_instrument"]
    assert Decimal(plan["unmatched_residual_by_instrument_exact"]["BTC"]) < Decimal("0.00")
    assert plan["delta_neutrality"]["delta_preserved"] is False
    assert "BTC" in plan["delta_neutrality"]["unmatched_residual_by_instrument"]

    # Now replace binance's ETH-PERP with BTCUSDT (same canonical instrument "BTC"!), keeping bybit ETHUSDT:
    # BTC-PERP MUST pair strictly with BTCUSDT while ETHUSDT remains completely untouched!
    mixed_venues = [
        cross_asset_venues[0],
        VenueMarginSnapshot(**{**cross_asset_venues[1].__dict__, "symbol": "BTCUSDT"}),
        cross_asset_venues[2],
        cross_asset_venues[3],
    ]
    plan_mixed = plan_margin_rebalance_causal(mixed_venues, decision_ts_ms=ts + 200)
    mixed_counters = [o for o in plan_mixed["deleverage_orders"] if o["role"] == "PAIRED_HEDGE_COUNTER_LEG"]
    assert len(mixed_counters) == 1
    assert mixed_counters[0]["venue"] == "binance"
    assert mixed_counters[0]["instrument"] == "BTC"
    assert plan_mixed["unmatched_residual_by_instrument"] == {}
    assert plan_mixed["delta_neutrality"]["delta_preserved"] is True


def test_finding19_crisis_replay_never_fills_reductions_on_halted_or_zero_depth_venues() -> None:
    """Finding #19: crisis replay MUST check trading_halted & executable depth BEFORE applying
    reduction fills, retain exposure on halted/zero-depth venues, and size offsetting counter-legs
    strictly from confirmed executed fills on the distressed leg."""
    base_ts = 1_760_000_000_000
    bar_ms = 1_800_000

    # Price drops moderately then sharply enough at bar 4 to push hyperliquid (Long) into critical
    # buffer (< 25%) WITHOUT liquidating it yet (at 0.855, HL eq = 50k - 225k*0.145 = 17.375k,
    # MM = 0.05*225k*0.855 = 9.618k -> h=0.446; at 0.83, HL eq=11.75k, MM=9.3375k -> h=0.205 < 0.25!).
    prices = [
        Decimal("50000.00"),
        Decimal("49500.00"),
        Decimal("48500.00"),
        Decimal("45000.00"),
        Decimal("41500.00"),  # Bar 4: HL & OKX hit critical buffer (< 25%), still above MM!
        Decimal("41500.00"),  # Bar 5: flat follow-up bar (still halted)
    ]

    # Case A: Hyperliquid is trading_halted on bars 4..5 (OKX open so only HL is halted!)
    halted_bars = [
        CrisisBar(
            bar_index=i,
            bar_open_ms=base_ts + i * bar_ms,
            bar_close_ms=base_ts + (i + 1) * bar_ms,
            event_ts_ms=base_ts + (i + 1) * bar_ms,
            arrival_ts_ms=base_ts + (i + 1) * bar_ms + 250,
            btc_price=px,
            slippage_mult=Decimal("4.0") if i >= 3 else Decimal("1.0"),
            congestion_mult=Decimal("5.0") if i >= 3 else Decimal("1.0"),
            withdrawals_paused_venues=("binance", "bybit") if i >= 3 else (),
            trading_halted_venues=("hyperliquid",) if i >= 4 else (),
            prior_vol_hourly=Decimal("0.02"),
        )
        for i, px in enumerate(prices)
    ]
    rep_halted = simulate_cross_venue_crisis_rebalancing(
        "custom_halted_venue_test",
        starting_capital_usd=Decimal("200000.00"),
        venue_leverage=Decimal("4.5"),
        bars=halted_bars,
    )
    prot = rep_halted["protected"]
    # Initial qty per venue = (50000 * 4.5) / 50000 = 4.5 BTC
    assert prot["final_positions_by_venue"]["hyperliquid"] == pytest.approx(4.5, abs=1e-6)
    assert prot["total_deleverage_orders_pending_or_rejected"] >= 1
    assert any(
        ev["venue"] == "hyperliquid" and ev["status"] == "PENDING_VENUE_TRADING_HALTED"
        for ev in prot["pending_or_rejected_deleverage_events"]
    )
    # Because OKX filled its distressed reduction and counter-legs sized strictly to OKX's confirmed fill
    # (NOT halted Hyperliquid's unexecuted order!), net delta stays neutral!
    assert abs(prot["bar_trace"][4]["net_delta_usd"]) < 5.0
    assert abs(prot["bar_trace"][5]["net_delta_usd"]) < 5.0

    # Case B: Zero executable depth on Hyperliquid (open venue, depth == 0.00) -> REJECTED_ZERO_DEPTH!
    zero_depth_bars = [
        CrisisBar(
            **{
                **b.__dict__,
                "trading_halted_venues": (),
                "available_depth_usd_by_venue": {"hyperliquid": Decimal("0.00")} if b.bar_index >= 4 else {},
            }
        )
        for b in halted_bars
    ]
    rep_zero = simulate_cross_venue_crisis_rebalancing(
        "custom_zero_depth_test",
        starting_capital_usd=Decimal("200000.00"),
        venue_leverage=Decimal("4.5"),
        bars=zero_depth_bars,
    )
    prot_z = rep_zero["protected"]
    assert prot_z["final_positions_by_venue"]["hyperliquid"] == pytest.approx(4.5, abs=1e-6)
    assert any(
        ev["venue"] == "hyperliquid" and ev["status"] == "REJECTED_ZERO_DEPTH"
        for ev in prot_z["pending_or_rejected_deleverage_events"]
    )
    assert abs(prot_z["bar_trace"][4]["net_delta_usd"]) < 5.0

    # Case C: Partial executable depth ($25,000) on BOTH distressed longs (hyperliquid & okx) on bar 4
    # -> Each fills at most $25k, and offsetting shorts fill strictly $50k total (preserving neutrality)!
    partial_depth_bars = [
        CrisisBar(
            **{
                **b.__dict__,
                "trading_halted_venues": (),
                "available_depth_usd_by_venue": (
                    {"hyperliquid": Decimal("25000.00"), "okx": Decimal("25000.00")}
                    if b.bar_index == 4
                    else {}
                ),
            }
        )
        for b in halted_bars[:5]
    ]
    rep_part = simulate_cross_venue_crisis_rebalancing(
        "custom_partial_depth_test",
        starting_capital_usd=Decimal("200000.00"),
        venue_leverage=Decimal("4.5"),
        bars=partial_depth_bars,
    )
    prot_p = rep_part["protected"]
    # $25k / $41.5k ~= 0.6024 BTC cut from 4.5 BTC -> ~3.8976 BTC retained on each distressed leg
    assert 3.85 < prot_p["final_positions_by_venue"]["hyperliquid"] < 3.95
    assert 3.85 < prot_p["final_positions_by_venue"]["okx"] < 3.95
    assert abs(prot_p["bar_trace"][4]["net_delta_usd"]) < 5.0


@pytest.mark.parametrize(
    "sentinel_symbol",
    ["UNKNOWN", "", "N/A", "N/A-PERP", "NONE", "NULL", "UNRESOLVED", "unknown-perp"],
)
def test_audit_h10_unknown_and_placeholder_sentinels_never_pair_as_counter_legs(
    sentinel_symbol: str,
) -> None:
    """Audit A Finding H10: unknown/placeholder instrument sentinels MUST NEVER pair as
    verified counter-legs.

    Reproduces the four-venue distress fixture with `symbol="UNKNOWN"` (and all other
    non-matchable sentinels) -> zero counter-cuts paired, distressed leg still reduced
    and flagged cleanly (`$70,437.50`), and unresolved exposure explicitly reported in
    `unmatched_unresolved_exposure` & `unresolved_instrument_warnings`.
    """
    ts = 1_760_000_000_000
    base_venues = _make_4venue_book(
        hl_eq=Decimal("14000.00"),
        bin_eq=Decimal("76000.00"),
        okx_eq=Decimal("44000.00"),
        byb_eq=Decimal("66000.00"),
        vol=Decimal("0.006"),
        ts_ms=ts,
        bin_wd_paused=True,
        byb_wd_paused=True,
        okx_wd_paused=True,
    )
    unresolved_venues = [
        VenueMarginSnapshot(**{**v.__dict__, "symbol": sentinel_symbol})
        for v in base_venues
    ]

    plan = plan_margin_rebalance_causal(unresolved_venues, decision_ts_ms=ts + 500)
    raw = json.dumps(plan, allow_nan=False)
    assert "NaN" not in raw and "Infinity" not in raw

    assert plan["action_mode"] == MODE_EMERGENCY_CROSS_VENUE_DELEVERAGE
    distressed = [o for o in plan["deleverage_orders"] if o["role"] == "DISTRESSED_LEG"]
    counters = [o for o in plan["deleverage_orders"] if o["role"] == "PAIRED_HEDGE_COUNTER_LEG"]

    # 1. Distressed leg on Hyperliquid STILL reduces cleanly ($70,437.50) and is flagged!
    assert len(distressed) == 1
    assert distressed[0]["venue"] == "hyperliquid"
    assert distressed[0]["instrument"] == "UNKNOWN"
    assert distressed[0]["notional_reduction_usd_exact"] == "70437.50"
    assert distressed[0]["reduce_only"] is True
    assert distressed[0]["executable_now"] is True
    assert cvmr.FLAG_UNRESOLVED_INSTRUMENT in plan["triggered_flags"]
    assert cvmr.FLAG_UNRESOLVED_INSTRUMENT in plan["health_assessment"]["venues_by_id"]["hyperliquid"]["flags"]

    # 2. ZERO synthetic counter-cuts paired on UNKNOWN / placeholder sentinel!
    assert counters == []

    # 3. Unresolved exposure & warnings explicitly reported; delta_preserved is False!
    unresolved_list = plan["unmatched_unresolved_exposure"]
    assert len(unresolved_list) >= 1
    hl_entry = next(e for e in unresolved_list if e["venue"] == "hyperliquid")
    assert hl_entry["role"] == "DISTRESSED_LEG"
    assert hl_entry["instrument"] == "UNKNOWN"
    assert hl_entry["distressed_cut_usd_exact"] == "70437.50"
    assert hl_entry["signed_delta_change_usd_exact"] == "-70437.50"
    assert hl_entry["reason"] == "UNRESOLVED_INSTRUMENT_CANNOT_PAIR_COUNTER_LEG"
    assert plan["unresolved_instrument_warnings"]
    assert plan["delta_neutrality"]["delta_preserved"] is False
    assert plan["delta_neutrality"]["unmatched_unresolved_exposure"] == unresolved_list
    assert plan["unmatched_residual_by_instrument_exact"]["UNKNOWN"] == "-70437.50"
