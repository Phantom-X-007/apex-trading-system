"""Comprehensive unit & adversarial tests for Wave 33-D (Pure Lane A):
Direct Native Infrastructure Upgrade Sweep Across 16 Legacy `apex/strategies/*` Engines.

Verifies across all 16 upgraded strategy modules:
  1. Module markers (`WAVE33_INFRA_UPGRADED`, `PAPER_SHADOW_ONLY`, `LIVE_ORDER_CAPABLE=False`)
     and zero `apex.live.*` AST imports.
  2. Strict JSON safety (`allow_nan=False`), fail-closed rejection of `live=True`, `NaN`,
     `Inf`, `bool`-as-number, stale/future/incomplete telemetry clocks.
  3. Unconditional risk-reduction immunity (`reduce_only=True`, `HALT`, `FLATTEN`).
  4. Exact `Decimal` / arbitrary-precision rational boundary tests & every domain-specific
     Wave 26-32 infrastructure gate across all 16 strategies.
"""
from __future__ import annotations

import ast
from decimal import Decimal
import importlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Dict, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]

TARGET_16_MODULES: Tuple[str, ...] = (
    "basis_term_structure",
    "carry_maker_bounded",
    "cross_chain_bridge_arb",
    "cross_venue_arb",
    "crypto_factor_model",
    "defi_liquidation_keeper",
    "event_structural_alpha",
    "funding_dispersion_carry",
    "funding_persistence",
    "hyperevm_arb",
    "lead_lag_micro_alpha",
    "liquidation_cascade",
    "peg_and_yield_arb",
    "rough_vol_variance_arb",
    "stat_arb_pca",
    "vol_dispersion_rv",
)

# Canonical valid baseline kwargs for each of the 16 overlays + primary numeric arg name for bad-input fuzzing
BASELINE_KWARGS: Dict[str, Tuple[Dict[str, Any], str]] = {
    "basis_term_structure": (
        {
            "gross_carry_apr_bps": Decimal("950"),
            "box_financing_apr_bps": Decimal("450"),
            "box_spread_over_tbill_bp": Decimal("35"),
        },
        "gross_carry_apr_bps",
    ),
    "carry_maker_bounded": (
        {
            "coin": "BTC",
            "side": -1,
            "target_qty": Decimal("2"),
            "bid": Decimal("60000"),
            "ask": Decimal("60010"),
            "btc_close": Decimal("65000"),
            "btc_ma200": Decimal("58000"),
            "atr20": Decimal("1800"),
            "box_spread_over_tbill_bp": Decimal("30"),
            "binance_rank_score": Decimal("-0.6"),
        },
        "target_qty",
    ),
    "cross_chain_bridge_arb": (
        {
            "gross_gap_bps": Decimal("45"),
            "flash_provider": "kamino",
            "flash_fee_bps": Decimal("1.5"),
        },
        "gross_gap_bps",
    ),
    "cross_venue_arb": (
        {
            "long_venue": "hyperliquid",
            "short_venue": "binance",
            "gross_spread_bps": Decimal("20"),
        },
        "gross_spread_bps",
    ),
    "crypto_factor_model": (
        {
            "base_gross_scale": Decimal("1.0"),
            "base_notional_usd": Decimal("10000"),
            "eigenvalues": [Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1")],
        },
        "base_notional_usd",
    ),
    "defi_liquidation_keeper": (
        {
            "repay_notional_usd": Decimal("50000"),
            "gross_liq_profit_usd": Decimal("150"),
            "flash_provider": "kamino",
            "jito_tip_usd": Decimal("10"),
        },
        "repay_notional_usd",
    ),
    "event_structural_alpha": (
        {
            "event_type": "G2_UNLOCK",
            "expected_edge_bps": Decimal("45"),
            "round_trip_cost_bps": Decimal("15"),
        },
        "expected_edge_bps",
    ),
    "funding_dispersion_carry": (
        {
            "coin": "ETH",
            "side": -1,
            "entry_px": Decimal("3200"),
            "atr20": Decimal("96"),
            "box_spread_over_tbill_bp": Decimal("30"),
            "binance_rank_score": Decimal("-0.75"),
        },
        "entry_px",
    ),
    "funding_persistence": (
        {
            "coin": "SOL",
            "side": -1,
            "hl_funding_1h_bps": Decimal("2.0"),
            "cex_funding_interval_bps": Decimal("12.0"),
        },
        "hl_funding_1h_bps",
    ),
    "hyperevm_arb": (
        {
            "gross_spread_bps": Decimal("35"),
            "corewriter_delay_ms": 2_000,
        },
        "gross_spread_bps",
    ),
    "lead_lag_micro_alpha": (
        {
            "gross_dislocation_bps": Decimal("4.5"),
            "is_hip3_market": True,
            "hip3_growth_mode_enabled": True,
        },
        "gross_dislocation_bps",
    ),
    "liquidation_cascade": (
        {
            "coin": "BTC",
            "proposed_direction": -1,
            "mark_px": Decimal("59700"),
            "prev_mark_px": Decimal("60000"),
            "dense_cluster_side": "LONG",
            "cluster_distance_pct": Decimal("0.015"),
        },
        "mark_px",
    ),
    "peg_and_yield_arb": (
        {
            "asset": "jitoSOL",
            "protocol": "sanctum",
            "flash_provider": "kamino",
            "depeg_sigma": Decimal("0.004"),
            "liquidation_buffer": Decimal("0.05"),
            "onchain_nav": Decimal("1.1200"),
            "quoted_nav": Decimal("1.1190"),
        },
        "depeg_sigma",
    ),
    "rough_vol_variance_arb": (
        {
            "exposure_mode": "SHORT_VARIANCE",
            "has_long_wing_hedge": True,
            "box_spread_over_tbill_bp": Decimal("30"),
            "macro_event_entropy": Decimal("0.20"),
            "weather_ensemble_entropy": Decimal("0.15"),
        },
        "base_notional_usd",
    ),
    "stat_arb_pca": (
        {
            "pair_id": "ETH-BTC",
            "side": 1,
            "z_score": Decimal("2.5"),
            "desired_qty": Decimal("10"),
            "internal_cross_offset_qty": Decimal("4"),
        },
        "z_score",
    ),
    "vol_dispersion_rv": (
        {
            "exposure_mode": "SHORT_DISPERSION_VRP",
            "exercise_style": "EUROPEAN",
            "box_spread_over_tbill_bp": Decimal("30"),
            "hours_to_friday_0800_utc": Decimal("24"),
        },
        "hours_to_friday_0800_utc",
    ),
}


def _load_mod(name: str):
    return importlib.import_module(f"apex.strategies.{name}")


# ---------------------------------------------------------------------------
# 1. Universal Registry, AST Boundary & Cross-Module Safety Invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mod_name", TARGET_16_MODULES)
def test_module_markers_exports_and_zero_live_imports(mod_name: str) -> None:
    mod = _load_mod(mod_name)
    assert getattr(mod, "WAVE33_INFRA_UPGRADED", False) is True
    assert getattr(mod, "PAPER_SHADOW_ONLY", False) is True
    assert getattr(mod, "LIVE_ORDER_CAPABLE", True) is False
    assert getattr(mod, "live_order_capable", True) is False
    assert getattr(mod, "EXECUTION_MODE", "") == "PAPER_SHADOW_ONLY"
    assert callable(getattr(mod, "apply_wave33_infra_overlay", None))

    if hasattr(mod, "__all__"):
        assert "WAVE33_INFRA_UPGRADED" in mod.__all__
        assert "apply_wave33_infra_overlay" in mod.__all__

    # Verify zero apex.live imports in AST
    src_path = ROOT / "apex" / "strategies" / f"{mod_name}.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), f"Forbidden live import in {mod_name}: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), f"Forbidden live from-import in {mod_name}: {node.module}"


@pytest.mark.parametrize("mod_name", TARGET_16_MODULES)
def test_baseline_happy_path_is_allowed_and_strict_json_safe(mod_name: str) -> None:
    mod = _load_mod(mod_name)
    kwargs, _ = BASELINE_KWARGS[mod_name]
    res = mod.apply_wave33_infra_overlay(
        **kwargs,
        telemetry_ts_ms=1_796_000_000_000,
        now_ms=1_796_000_001_000,
    )
    assert res["strategy"] == mod_name
    assert res["wave33_infra_upgraded"] is True
    assert res["paper_shadow_only"] is True
    assert res["live_order_capable"] is False
    assert res["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert res["allowed"] is True
    assert res["veto_reasons"] == []
    assert res["telemetry_fresh"] is True
    # Strict JSON serializability (no NaN / Inf / Decimal objects leaking)
    dumped = json.dumps(res, allow_nan=False)
    assert isinstance(dumped, str) and len(dumped) > 50


@pytest.mark.parametrize("mod_name", TARGET_16_MODULES)
def test_live_true_always_rejected_even_on_reduce_only(mod_name: str) -> None:
    mod = _load_mod(mod_name)
    kwargs, _ = BASELINE_KWARGS[mod_name]
    with pytest.raises(PermissionError):
        mod.apply_wave33_infra_overlay(**kwargs, live=True)
    with pytest.raises(PermissionError):
        mod.apply_wave33_infra_overlay(**kwargs, reduce_only=True, order_intent="FLATTEN", live=True)


@pytest.mark.parametrize("mod_name", TARGET_16_MODULES)
def test_stale_future_and_incomplete_telemetry_fail_closed_but_risk_reductions_immune(mod_name: str) -> None:
    mod = _load_mod(mod_name)
    kwargs, _ = BASELINE_KWARGS[mod_name]

    # Stale telemetry blocks new entries
    stale = mod.apply_wave33_infra_overlay(
        **kwargs,
        telemetry_ts_ms=1_000_000,
        now_ms=9_999_999,
        max_age_ms=5_000,
    )
    assert stale["allowed"] is False
    assert stale["effective_size_mult"] == "0"
    assert "STALE_TELEMETRY_FAIL_CLOSED" in stale["veto_reasons"]

    # Future timestamp blocks new entries
    future = mod.apply_wave33_infra_overlay(
        **kwargs,
        telemetry_ts_ms=2_000_000,
        now_ms=1_000_000,
        max_age_ms=5_000,
    )
    assert future["allowed"] is False
    assert "FUTURE_TELEMETRY_FAIL_CLOSED" in future["veto_reasons"]

    # Incomplete clock blocks new entries
    incomplete = mod.apply_wave33_infra_overlay(**kwargs, telemetry_ts_ms=1_000_000, now_ms=None)
    assert incomplete["allowed"] is False
    assert "INCOMPLETE_TELEMETRY_CLOCK" in incomplete["veto_reasons"]

    # Risk reductions (`reduce_only=True`, `HALT`, `FLATTEN`) are NEVER blocked even under stale telemetry
    for ro_kwargs in (
        {"reduce_only": True, "order_intent": "REDUCE_ONLY"},
        {"reduce_only": False, "order_intent": "HALT"},
        {"reduce_only": False, "order_intent": "FLATTEN"},
    ):
        rr = mod.apply_wave33_infra_overlay(
            **kwargs,
            telemetry_ts_ms=1_000_000,
            now_ms=9_999_999,
            max_age_ms=5_000,
            **ro_kwargs,
        )
        assert rr["allowed"] is True
        assert rr["risk_reduction_bypass"] is True
        assert rr["reduce_only"] is True
        assert rr["effective_size_mult"] == "1"
        assert rr["veto_reasons"] == []
        assert "STALE_TELEMETRY_FAIL_CLOSED" in rr["bypassed_vetoes"]


@pytest.mark.parametrize("mod_name", TARGET_16_MODULES)
@pytest.mark.parametrize(
    "bad_val",
    [float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), True, False, "NaN", ""],
)
def test_nan_inf_and_bool_fail_closed(mod_name: str, bad_val: Any) -> None:
    mod = _load_mod(mod_name)
    base_kw, field_name = BASELINE_KWARGS[mod_name]
    kw = dict(base_kw)
    kw[field_name] = bad_val
    with pytest.raises(ValueError):
        mod.apply_wave33_infra_overlay(**kw)


# ---------------------------------------------------------------------------
# 2. Dedicated Domain Tests for ALL 16 Upgraded Legacy Strategy Engines
# ---------------------------------------------------------------------------


def test_01_basis_term_structure_r1_r2_200bp_h5_h6_o4_drift() -> None:
    mod = _load_mod("basis_term_structure")

    # Exact 200 bp boundary: <= 200 bp MUST be vetoed; 200.0001 bp MUST pass!
    at_200 = mod.apply_wave33_infra_overlay(
        gross_carry_apr_bps=Decimal("700"),
        box_financing_apr_bps=Decimal("450"),
        four_leg_cross_bps=Decimal("25"),
        commission_bps=Decimal("10"),
        haircut_drag_bps=Decimal("15"),
    )
    assert at_200["net_box_carry_spread_bps"] == "200"
    assert at_200["r2_gate_passed"] is False
    assert at_200["allowed"] is False
    assert "R2_NET_SPREAD_AT_OR_BELOW_200BP_GATE" in at_200["veto_reasons"]

    above_200 = mod.apply_wave33_infra_overlay(
        gross_carry_apr_bps=Decimal("700.0001"),
        box_financing_apr_bps=Decimal("450"),
        four_leg_cross_bps=Decimal("25"),
        commission_bps=Decimal("10"),
        haircut_drag_bps=Decimal("15"),
        minutes_to_cex_settlement=30,
        long_clock_hours=1,
        short_clock_hours=8,
    )
    assert above_200["net_box_carry_spread_bps"] == "200.0001"
    assert above_200["r2_gate_passed"] is True
    assert above_200["allowed"] is True
    assert above_200["settlement_clock_ratio"] == "8"
    assert above_200["h5_settlement_window_active"] is True
    assert above_200["h6_schedule_mismatch_active"] is True

    # Drift & O4 & American & R3 borrow cap vetoes
    blocked = mod.apply_wave33_infra_overlay(
        gross_carry_apr_bps=Decimal("1200"),
        long_venue="drift_v2",
        exercise_style="AMERICAN",
        borrow_to_equity_ratio=Decimal("0.60"),
        o4_manipulation_score=Decimal("0.75"),
    )
    assert blocked["allowed"] is False
    assert "DRIFT_PROTOCOL_BLOCKED" in blocked["veto_reasons"]
    assert "O4_MANIPULATION_SELF_DEFENCE" in blocked["veto_reasons"]
    assert "AMERICAN_OPTION_ASSIGNMENT_RISK" in blocked["veto_reasons"]
    assert "R3_BORROW_TO_EQUITY_CAP_EXCEEDED" in blocked["veto_reasons"]


def test_02_carry_maker_bounded_binance_rank_4x_atr_regime_alo_o4() -> None:
    mod = _load_mod("carry_maker_bounded")

    # Happy path with Binance funding map & exact 4x ATR stop
    res = mod.apply_wave33_infra_overlay(
        coin="SOL",
        side=-1,
        target_qty=Decimal("100"),
        bid=Decimal("199.90"),
        ask=Decimal("200.10"),
        btc_close=Decimal("70000"),
        btc_ma200=Decimal("60000"),
        atr20=Decimal("5.0"),
        box_spread_over_tbill_bp=Decimal("105"),
        binance_funding_rates={"BTC": Decimal("0.0001"), "ETH": Decimal("0.0002"), "SOL": Decimal("0.0008")},
        tokyo_rtt_ms=Decimal("12"),
    )
    assert res["allowed"] is True
    assert res["regime"] == "STRESS"
    assert res["effective_size_mult"] == "0.5"
    assert res["effective_qty"] == "50"
    assert res["stop_width_pct"] == "0.1"
    assert res["stop_px"] == "220"  # short stop = 200 * (1 + 4*5/200)
    assert res["binance_rank_aligned"] is True
    assert res["cancel_priority_active"] is True
    assert res["tif"] == "Alo"

    # Crisis throttle (BTC < MA200 + box >= 100 bp) + RTT > 40ms + O4 + rank disagreement
    vetoed = mod.apply_wave33_infra_overlay(
        coin="SOL",
        side=1,
        target_qty=Decimal("100"),
        bid=Decimal("199.90"),
        ask=Decimal("200.10"),
        btc_close=Decimal("55000"),
        btc_ma200=Decimal("60000"),
        box_spread_over_tbill_bp=Decimal("110"),
        binance_rank_score=Decimal("-0.8"),
        tokyo_rtt_ms=Decimal("55"),
        post_only_alo=False,
        o4_manipulation_veto=True,
    )
    assert vetoed["allowed"] is False
    assert vetoed["regime"] == "CRISIS"
    assert "BINANCE_FUNDING_RANK_DISAGREES" in vetoed["veto_reasons"]
    assert "HL_ALO_POST_ONLY_REQUIRED" in vetoed["veto_reasons"]
    assert "CANCEL_PRIORITY_RTT_EXCEEDED" in vetoed["veto_reasons"]
    assert "O4_MANIPULATION_SELF_DEFENCE" in vetoed["veto_reasons"]


def test_03_cross_chain_bridge_arb_h15_drift_kamino_0bp_u64max_decay() -> None:
    mod = _load_mod("cross_chain_bridge_arb")

    # Kamino explicit 0-bp unverified MUST be refused
    k0 = mod.apply_wave33_infra_overlay(
        gross_gap_bps=Decimal("50"),
        flash_provider="kamino",
        flash_fee_bps=Decimal("0"),
        kamino_reserve_decoded=False,
    )
    assert k0["allowed"] is False
    assert "KAMINO_ZERO_BP_UNVERIFIED" in k0["veto_reasons"]
    assert k0["resolved_flash_fee_bps"] == "1"

    # Kamino u64::MAX disabled reserve guard
    ku = mod.apply_wave33_infra_overlay(
        gross_gap_bps=Decimal("50"),
        flash_provider="kamino",
        kamino_flash_loan_fee_sf=(1 << 64) - 1,
    )
    assert ku["allowed"] is False
    assert "KAMINO_FLASH_LOAN_DISABLED_U64_MAX" in ku["veto_reasons"]

    # Drift hard-block + bridge paused + excessive latency decay
    bad = mod.apply_wave33_infra_overlay(
        gross_gap_bps=Decimal("50"),
        chain_a_venue="dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH",
        bridge_paused=True,
        dual_inventory_available=False,
        alpha_half_life_s=Decimal("10"),
        execution_latency_s=Decimal("30"),
    )
    assert bad["allowed"] is False
    assert "DRIFT_PROTOCOL_BLOCKED" in bad["veto_reasons"]
    assert "BRIDGE_PAUSED_FAIL_CLOSED" in bad["veto_reasons"]
    assert "H15_DUAL_INVENTORY_REQUIRED" in bad["veto_reasons"]
    assert "LATENCY_DECAY_EXCEEDS_CAP" in bad["veto_reasons"]


def test_04_cross_venue_arb_15_venues_h7_maker_only_cancel_priority_drift_o4() -> None:
    mod = _load_mod("cross_venue_arb")
    assert len(mod.WAVE33_15_VENUE_FEE_TIERS_BP) == 15

    # H7 ALO maker-only cap snapback passes when ALO & pinned >= 45 bp/h & residual >= 25 bp
    ok_h7 = mod.apply_wave33_infra_overlay(
        mode="H7_CAP_SNAPBACK",
        long_venue="hyperliquid",
        short_venue="binance",
        execution_tif="Alo",
        post_only=True,
        funding_hourly_abs_bps=Decimal("50"),
        residual_premium_bps=Decimal("35"),
        tokyo_rtt_ms=Decimal("8"),
    )
    assert ok_h7["allowed"] is True
    assert ok_h7["cancel_priority_active"] is True
    assert ok_h7["effective_gross_bps"] == "21"  # 35 * 0.60

    # H7 taker execution permanently vetoed (W28-C lock) + Drift + O4
    bad_h7 = mod.apply_wave33_infra_overlay(
        mode="H7_CAP_SNAPBACK",
        long_venue="drift",
        short_venue="binance",
        execution_tif="Ioc",
        post_only=False,
        o4_manipulation_veto=True,
    )
    assert bad_h7["allowed"] is False
    assert "H7_TAKER_EXECUTION_PERMANENTLY_VETOED" in bad_h7["veto_reasons"]
    assert "DRIFT_PROTOCOL_BLOCKED" in bad_h7["veto_reasons"]
    assert "O4_MANIPULATION_SELF_DEFENCE" in bad_h7["veto_reasons"]


def test_05_crypto_factor_model_bocpd_conformal_center_book_erank_o4() -> None:
    mod = _load_mod("crypto_factor_model")

    # Crowded rank-1 spectrum triggers NETTING_FRAGILITY_ALERT & BOCPD changepoint scales down
    stressed = mod.apply_wave33_infra_overlay(
        base_notional_usd=Decimal("10000"),
        bocpd_changepoint_prob=Decimal("0.60"),
        conformal_uncertainty_ratio=Decimal("2.0"),
        eigenvalues=[Decimal("9.5"), Decimal("0.2"), Decimal("0.2"), Decimal("0.1")],
    )
    assert stressed["allowed"] is True
    assert stressed["bocpd_state"] == "CHANGEPOINT_TRIGGER"
    assert stressed["conformal_size_mult"] == "0.5"
    assert stressed["center_book_pod_contract"]["netting_alert_level"] == "NETTING_FRAGILITY_ALERT"
    assert stressed["effective_size_mult"] == "0.15"  # floored at 0.15x

    # O4 veto blocks entry
    o4 = mod.apply_wave33_infra_overlay(o4_manipulation_score=Decimal("0.85"))
    assert o4["allowed"] is False
    assert "O4_MANIPULATION_SELF_DEFENCE" in o4["veto_reasons"]


def test_06_defi_liquidation_keeper_kamino_1bp_u64max_drift_jito_bam_ev() -> None:
    mod = _load_mod("defi_liquidation_keeper")

    # Kamino omitted fee defaults to conservative 1-bp ceiling floor
    default_k = mod.apply_wave33_infra_overlay(
        repay_notional_usd=Decimal("100000"),
        gross_liq_profit_usd=Decimal("80"),
        flash_provider="kamino",
        flash_fee_bps=None,
        jito_tip_usd=Decimal("10"),
        slot_elapsed_ms=98,  # offset 18 -> BAM 20ms haircut = min(350, 50*(18-13)) = 250 bp
    )
    assert default_k["allowed"] is True
    assert default_k["resolved_flash_fee_bps"] == "1"
    assert default_k["flash_fee_usd_ceil"] == "10"
    assert default_k["bam_20ms_haircut_bps"] == 250
    assert default_k["effective_p_land_bps"] == 7250

    # u64::MAX + Drift + non-Jito leader + excessive tip share + negative EV
    bad = mod.apply_wave33_infra_overlay(
        repay_notional_usd=Decimal("100000"),
        gross_liq_profit_usd=Decimal("20"),
        protocol="drift_v2",
        flash_provider="kamino",
        kamino_flash_loan_fee_sf=(1 << 64) - 1,
        jito_bam_enabled=False,
        slot_elapsed_ms=450,
        cu_units=1_500_000,
        jito_tip_usd=Decimal("15"),
    )
    assert bad["allowed"] is False
    for code in (
        "DRIFT_PROTOCOL_BLOCKED",
        "KAMINO_FLASH_LOAN_DISABLED_U64_MAX",
        "NON_JITO_LEADER",
        "SLOT_PHASE_EXPIRED",
        "SOLANA_CU_LIMIT_EXCEEDED",
        "JITO_BAM_TIP_SHARE_EXCEEDED",
        "JITO_BAM_EV_NON_POSITIVE",
    ):
        assert code in bad["veto_reasons"]


def test_07_event_structural_alpha_g2_m8_h10_public_feed_o4() -> None:
    mod = _load_mod("event_structural_alpha")

    # Non-public / insider feed refused unconditionally (Hard Line 1)
    bad_feed = mod.apply_wave33_infra_overlay(
        event_type="M8_LISTING",
        feed_source="private_insider_leak",
        public_feed_verified=True,
    )
    assert bad_feed["allowed"] is False
    assert "PUBLIC_FEED_GATE_REQUIRED" in bad_feed["veto_reasons"]

    # H10 delist crowded short-squeeze guard (< -25 bp/h)
    squeeze = mod.apply_wave33_infra_overlay(
        event_type="H10_DELIST",
        hl_funding_hourly_bps=Decimal("-30"),
    )
    assert squeeze["allowed"] is False
    assert "H10_CROWDED_SHORT_SQUEEZE_VETO" in squeeze["veto_reasons"]

    # G2 unlock timing / materiality / thermal velocity + O4
    weak_g2 = mod.apply_wave33_infra_overlay(
        event_type="G2_UNLOCK",
        unlock_pct_float=Decimal("1.0"),
        g2_thermal_velocity_z=Decimal("0.5"),
        hours_to_unlock=Decimal("400"),
        o4_manipulation_veto=True,
    )
    assert weak_g2["allowed"] is False
    assert "G2_UNLOCK_BELOW_MATERIALITY" in weak_g2["veto_reasons"]
    assert "G2_THERMAL_CONFIRMATION_MISSING" in weak_g2["veto_reasons"]
    assert "G2_UNLOCK_TIMING_OUT_OF_WINDOW" in weak_g2["veto_reasons"]
    assert "O4_MANIPULATION_SELF_DEFENCE" in weak_g2["veto_reasons"]


def test_08_funding_dispersion_carry_r2_100_130_4x_atr_binance_alo() -> None:
    mod = _load_mod("funding_dispersion_carry")

    # Exact R2 threshold check: 99.9999 -> ELEVATED (0.75x), 100 -> STRESS (0.50x), 130 -> CRISIS (0.25x)
    e = mod.apply_wave33_infra_overlay(
        coin="ETH", side=-1, entry_px=Decimal("3000"), atr20=Decimal("75"), box_spread_over_tbill_bp=Decimal("99.9999")
    )
    s = mod.apply_wave33_infra_overlay(
        coin="ETH", side=-1, entry_px=Decimal("3000"), atr20=Decimal("75"), box_spread_over_tbill_bp=Decimal("100")
    )
    c = mod.apply_wave33_infra_overlay(
        coin="ETH", side=-1, entry_px=Decimal("3000"), atr20=Decimal("75"), box_spread_over_tbill_bp=Decimal("130")
    )
    assert e["box_stress_regime"] == "ELEVATED" and e["effective_size_mult"] == "0.75"
    assert s["box_stress_regime"] == "STRESS" and s["effective_size_mult"] == "0.5"
    assert c["box_stress_regime"] == "CRISIS" and c["effective_size_mult"] == "0.25"
    assert s["stop_width_pct"] == "0.1"
    assert s["stop_px"] == "3300"

    # Binance re-rank disagreement + non-ALO + low dispersion yield
    bad = mod.apply_wave33_infra_overlay(
        coin="ETH",
        side=1,
        entry_px=Decimal("3000"),
        dispersion_yield_ann_bps=Decimal("400"),
        binance_funding_rates={"BTC": Decimal("0.0001"), "ETH": Decimal("0.0010")},
        post_only_alo=False,
    )
    assert bad["allowed"] is False
    assert "DISPERSION_YIELD_BELOW_FRICTION_FLOOR" in bad["veto_reasons"]
    assert "BINANCE_FUNDING_RERANK_DISAGREES" in bad["veto_reasons"]
    assert "HL_ALO_POST_ONLY_REQUIRED" in bad["veto_reasons"]


def test_09_funding_persistence_bocpd_break_h5_h6_clock_o4() -> None:
    mod = _load_mod("funding_persistence")

    # Exact H5/H6 annualization alignment: 1h * 8760 vs 8h * 1095
    ok = mod.apply_wave33_infra_overlay(
        coin="SOL",
        side=-1,
        hl_funding_1h_bps=Decimal("2.0"),
        cex_funding_interval_bps=Decimal("12.0"),
        cex_clock_hours=8,
        minutes_to_cex_settlement=20,
        bocpd_changepoint_prob=Decimal("0.25"),
    )
    assert ok["allowed"] is True
    assert ok["bocpd_state"] == "TRANSITION_WATCH"
    assert ok["effective_size_mult"] == "0.5"
    assert ok["hl_funding_ann_bps"] == "17520"
    assert ok["cex_funding_ann_bps"] == "13140"
    assert ok["clock_aligned_spread_ann_bps"] == "4380"
    assert ok["h5_settlement_window_active"] is True
    assert ok["h6_schedule_mismatch_active"] is True

    # BOCPD persistence break + O4 veto
    brk = mod.apply_wave33_infra_overlay(
        coin="SOL",
        side=-1,
        bocpd_changepoint_prob=Decimal("0.55"),
        o4_manipulation_veto=True,
    )
    assert brk["allowed"] is False
    assert brk["bocpd_state"] == "PERSISTENCE_BREAK"
    assert "BOCPD_FUNDING_PERSISTENCE_BREAK" in brk["veto_reasons"]
    assert "O4_MANIPULATION_SELF_DEFENCE" in brk["veto_reasons"]


def test_10_hyperevm_arb_precompile_corewriter_delay_buffer_drift() -> None:
    mod = _load_mod("hyperevm_arb")

    # Thin arb clears swap+gas (12 bp) but is absorbed by CoreWriter 5s delay volatility buffer!
    thin = mod.apply_wave33_infra_overlay(
        gross_spread_bps=Decimal("15.0"),
        corewriter_delay_ms=5_000,
        ann_vol_frac=Decimal("1.20"),
        z_adverse=Decimal("2.0"),
    )
    assert thin["allowed"] is False
    assert Decimal(thin["pre_delay_net_bps"]) > Decimal("0")
    assert Decimal(thin["corewriter_delay_buffer_bps"]) > Decimal("3.0")
    assert "THIN_ARB_ABSORBED_BY_COREWRITER_DELAY" in thin["veto_reasons"]

    # Bad precompile + bad CoreWriter + unrealistic 0ms delay + gas > 2.7M + Drift
    bad = mod.apply_wave33_infra_overlay(
        gross_spread_bps=Decimal("50"),
        read_precompile_addr="0x000000000000000000000000000000000000dead",
        corewriter_addr="0x1111111111111111111111111111111111111111",
        corewriter_delay_ms=10,
        tx_gas_units=3_000_000,
        flash_provider="drift_v2",
    )
    assert bad["allowed"] is False
    for code in (
        "DRIFT_PROTOCOL_BLOCKED",
        "INVALID_HYPEREVM_READ_PRECOMPILE",
        "INVALID_HYPEREVM_COREWRITER_ADDR",
        "COREWRITER_ZERO_DELAY_UNREALISTIC",
        "HYPEREVM_SMALL_BLOCK_GAS_EXCEEDED",
    ):
        assert code in bad["veto_reasons"]


def test_11_lead_lag_micro_alpha_cancel_priority_hip3_90pct_flip_vpin() -> None:
    mod = _load_mod("lead_lag_micro_alpha")

    # Exact HIP-3 Growth Mode 90% fee-cut net breakeven flip!
    # Standard HIP-3 maker RT = 6.0 bp; Growth Mode maker RT = 0.6 bp (savings = 5.4 bp).
    # Gross = 3.5 + 1.5 = 5.0 bp; residual adverse = 5.5*(1-0.75) = 1.375 bp; inv = 1.0 bp.
    # Standard net = 5.0 - (6.0 + 1.375 + 1.0) = -3.375 bp (< 0)
    # Growth net   = 5.0 - (0.6 + 1.375 + 1.0) = +2.025 bp (> 0) -> FLIPPED!
    flipped = mod.apply_wave33_infra_overlay(
        gross_dislocation_bps=Decimal("3.5"),
        quoted_half_spread_bps=Decimal("1.5"),
        is_hip3_market=True,
        hip3_growth_mode_enabled=True,
        use_maker=True,
        tokyo_rtt_ms=Decimal("8.0"),
        vpin_score=Decimal("0.40"),
    )
    assert flipped["allowed"] is True
    assert flipped["cancel_priority_active"] is True
    assert flipped["standard_rt_fee_bps"] == "6"
    assert flipped["effective_rt_fee_bps"] == "0.6"
    assert flipped["fee_cut_savings_rt_bps"] == "5.4"
    assert Decimal(flipped["standard_net_edge_bps"]) < Decimal("0")
    assert Decimal(flipped["effective_net_edge_bps"]) > Decimal("0")
    assert flipped["growth_mode_breakeven_flipped"] is True

    # VPIN toxicity halt + RTT > 40ms
    toxic = mod.apply_wave33_infra_overlay(
        gross_dislocation_bps=Decimal("10"),
        tokyo_rtt_ms=Decimal("65"),
        vpin_score=Decimal("0.85"),
    )
    assert toxic["allowed"] is False
    assert toxic["quote_pull_recommended"] is True
    assert "VPIN_TOXICITY_HARD_VETO" in toxic["veto_reasons"]
    assert "CANCEL_PRIORITY_RTT_EXCEEDED" in toxic["veto_reasons"]


def test_12_liquidation_cascade_o2_inverse_c244_weekend_fade_veto_o4() -> None:
    mod = _load_mod("liquidation_cascade")

    # Following downward cascade into dense LONG cluster confirms O2 & exports Weekend-Fade veto
    follow = mod.apply_wave33_infra_overlay(
        coin="BTC",
        proposed_direction=-1,
        mark_px=Decimal("59700"),
        prev_mark_px=Decimal("60000"),
        dense_cluster_side="LONG",
        cluster_distance_pct=Decimal("0.015"),
        cluster_notional_usd=Decimal("3000000"),
    )
    assert follow["allowed"] is True
    assert follow["o2_cascade_follow_confirmed"] is True
    assert follow["weekend_fade_veto"]["veto_weekend_fade"] is True
    assert follow["weekend_fade_veto"]["blocked_fade_direction"] == 1

    # Trying to FADE (+1 long) against the active downward cascade triggers inverse C244 hard veto!
    fade = mod.apply_wave33_infra_overlay(
        coin="BTC",
        proposed_direction=1,
        mark_px=Decimal("59700"),
        prev_mark_px=Decimal("60000"),
        dense_cluster_side="LONG",
        cluster_distance_pct=Decimal("0.015"),
        cluster_notional_usd=Decimal("3000000"),
        o4_manipulation_veto=True,
    )
    assert fade["allowed"] is False
    assert fade["c244_fade_blocked"] is True
    assert "C244_CASCADE_FADE_PROHIBITED" in fade["veto_reasons"]
    assert "O4_MANIPULATION_SELF_DEFENCE" in fade["veto_reasons"]


def test_13_peg_and_yield_arb_5sigma_sanctum_nav_kamino_drift() -> None:
    mod = _load_mod("peg_and_yield_arb")

    # 5-sigma depeg buffer breach + Sanctum stale NAV + Kamino 0-bp unverified + Drift
    bad = mod.apply_wave33_infra_overlay(
        asset="jitoSOL",
        protocol="drift",
        flash_provider="kamino",
        flash_fee_bps=Decimal("0"),
        depeg_sigma=Decimal("0.025"),       # 5-sigma = 0.125 > buffer 0.05 & cap 0.10
        liquidation_buffer=Decimal("0.05"),
        onchain_nav=Decimal("1.1200"),
        quoted_nav=Decimal("1.0900"),       # > 150 bp divergence
        nav_ts_ms=1_000_000,
        now_ms=1_060_000,                   # 60s > 30s Sanctum NAV max age
    )
    assert bad["allowed"] is False
    assert bad["five_sigma_depeg_shock"] == "0.125"
    assert bad["sanctum_nav_status"] == "UNPRICED_STALE_NAV"
    for code in (
        "DRIFT_PROTOCOL_BLOCKED",
        "FIVE_SIGMA_DEPEG_BUFFER_BREACH",
        "FIVE_SIGMA_DEPEG_SHOCK_EXCEEDS_CAP",
        "UNPRICED_STALE_NAV",
        "SANCTUM_NAV_DIVERGENCE_BREACH",
        "KAMINO_ZERO_BP_UNVERIFIED",
    ):
        assert code in bad["veto_reasons"]


def test_14_rough_vol_variance_arb_wing_hedge_r2_box_macro_weather_entropy() -> None:
    mod = _load_mod("rough_vol_variance_arb")

    # Naked short variance + American + R2 crisis + high weather entropy pause
    bad = mod.apply_wave33_infra_overlay(
        exposure_mode="SHORT_VARIANCE",
        has_long_wing_hedge=False,
        exercise_style="AMERICAN",
        box_spread_over_tbill_bp=Decimal("135"),
        weather_ensemble_entropy=Decimal("0.72"),
    )
    assert bad["allowed"] is False
    assert bad["box_stress_regime"] == "CRISIS"
    assert bad["entropy_pause_active"] is True
    for code in (
        "AMERICAN_OPTION_ASSIGNMENT_RISK",
        "NAKED_SHORT_VARIANCE_PROHIBITED",
        "R2_CRISIS_SHORT_VOL_BLOCKED",
        "MACRO_WEATHER_EVENT_ENTROPY_PAUSE",
    ):
        assert code in bad["veto_reasons"]

    # Defensive LONG_VARIANCE survives entropy & R2 crisis at 0.25x scale!
    long_var = mod.apply_wave33_infra_overlay(
        exposure_mode="LONG_VARIANCE",
        box_spread_over_tbill_bp=Decimal("135"),
        macro_event_entropy=Decimal("0.80"),
    )
    assert long_var["allowed"] is True
    assert long_var["effective_size_mult"] == "0.25"


def test_15_stat_arb_pca_bocpd_coint_conformal_center_book_conservation_o4() -> None:
    mod = _load_mod("stat_arb_pca")

    # Happy path verifies exact Center Book conservation: internal_qty + external_qty == desired_qty
    ok = mod.apply_wave33_infra_overlay(
        pair_id="ETH-BTC",
        side=1,
        z_score=Decimal("3.2"),
        base_entry_band=Decimal("2.0"),
        desired_qty=Decimal("12.34567890"),
        internal_cross_offset_qty=Decimal("4.11111111"),
        conformal_interval_width=Decimal("1.5"),
        baseline_interval_width=Decimal("1.0"),
        center_book_effective_rank=Decimal("3.5"),
    )
    assert ok["allowed"] is True
    cb = ok["center_book_pod_contract"]
    assert cb["exact_conservation_ok"] is True
    assert Decimal(cb["internal_qty"]) + Decimal(cb["external_qty"]) == Decimal(cb["desired_qty"])
    assert ok["conformal_entry_band"] == "3"

    # BOCPD cointegration break + Engle-Granger loss + z inside conformal band + O4
    bad = mod.apply_wave33_infra_overlay(
        z_score=Decimal("2.2"),
        base_entry_band=Decimal("2.0"),
        conformal_interval_width=Decimal("1.5"),
        baseline_interval_width=Decimal("1.0"),
        bocpd_changepoint_prob=Decimal("0.60"),
        coint_p_value=Decimal("0.12"),
        o4_manipulation_veto=True,
    )
    assert bad["allowed"] is False
    for code in (
        "BOCPD_COINTEGRATION_BREAK_DETECTED",
        "ENGLE_GRANGER_COINTEGRATION_LOST",
        "Z_SCORE_INSIDE_CONFORMAL_BAND",
        "O4_MANIPULATION_SELF_DEFENCE",
    ):
        assert code in bad["veto_reasons"]


def test_16_vol_dispersion_rv_r2_box_deribit_friday_pin_european_o4() -> None:
    mod = _load_mod("vol_dispersion_rv")

    # Active gamma pin within 4h throttles to 0.35x; within <= 2h hard-blocks short VRP!
    pin_4h = mod.apply_wave33_infra_overlay(
        exposure_mode="SHORT_DISPERSION_VRP",
        exercise_style="EUROPEAN",
        box_spread_over_tbill_bp=Decimal("30"),
        hours_to_friday_0800_utc=Decimal("4.0"),
        distance_to_max_pain_pct=Decimal("0.008"),
    )
    assert pin_4h["allowed"] is True
    assert pin_4h["gamma_pin_active"] is True
    assert pin_4h["gamma_pin_imminent"] is False
    assert pin_4h["effective_size_mult"] == "0.35"

    pin_1h_bad = mod.apply_wave33_infra_overlay(
        exposure_mode="SHORT_DISPERSION_VRP",
        exercise_style="AMERICAN",
        offshore_equity_share=Decimal("0.35"),
        box_spread_over_tbill_bp=Decimal("105"),
        hours_to_friday_0800_utc=Decimal("1.5"),
        distance_to_max_pain_pct=Decimal("0.005"),
        o4_manipulation_veto=True,
    )
    assert pin_1h_bad["allowed"] is False
    for code in (
        "AMERICAN_OPTION_ASSIGNMENT_RISK",
        "DERIBIT_OFFSHORE_EQUITY_CAP_EXCEEDED",
        "R2_STRESS_SHORT_VOL_BLOCKED",
        "DERIBIT_FRIDAY_0800_GAMMA_PIN_BLOCK",
        "O4_MANIPULATION_SELF_DEFENCE",
    ):
        assert code in pin_1h_bad["veto_reasons"]
