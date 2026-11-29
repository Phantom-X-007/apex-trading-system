"""Comprehensive pytest suite for Wave 28-A (Pure Lane A):
Cross-Engine Signal Fusion Brain & R1 Rate-Map Capital Router.

Covers:
  1. Constitutional Lane-A & AST isolation invariants (zero apex.live, zero keys/network/clock).
  2. All 10 desks ingestion & weighted cross-desk fusion matrix.
  3. All 15 Master Strategy couplings & hard vetoes (O4, O2, R2 >=100/>=130 bp, G2 x M5,
     BTC-MA200, S3/S1 sessions, C01-C15, H1 wash radar, wing-hedged options).
  4. Constitutional risk-reduction exemption (`REDUCE_ONLY`, `reduce_only`, `HALT`, `FLATTEN`).
  5. Drift hard-block & Kamino 0-bp flash-fee refusal (and verified 0-bp MarginFi/Morpho).
  6. R1 Rate-Map Capital Router (SPX box, Deribit box, T-bills, Aave/Morpho/Kamino/HyperLend,
     European-only box check, R2 > 200 bp exact boundary, R3 caps, idle-cash stasis routing).
  7. Strict prefix_sha256 causality proof + leaky negative control + future-timestamp fail-closed.
  8. Fail-closed validation on missing, stale, float, bool, NaN, sNaN, and Inf telemetry.
  9. Viewer-safe canonical JSON snapshot (zero URLs, zero secrets, zero raw 0x/base58 wallets,
     SHA-256 tamper detection, atomic CLI output).
"""
from __future__ import annotations

import ast
import copy
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import apex.cross_engine_signal_fusion as csf
from apex.cross_engine_signal_fusion import (
    DRIFT_PROGRAM_ID,
    EXECUTION_MODE,
    FIFTEEN_COUPLINGS,
    LIVE_ORDER_CAPABLE,
    PAPER_SHADOW_ONLY,
    PROHIBITS_PRICE_PUSHING,
    SAMPLE_NOW_MS,
    SCHEMA,
    TEN_DESKS,
    AmericanOptionRejectedError,
    BoxStressTelemetry,
    BtcRegimeTelemetry,
    CapitalRouterConfig,
    CausalityViolationError,
    CrossDeskTelemetry,
    CrossEngineSignalFusionBrain,
    DeskSignal,
    DistressDepegState,
    DriftBlockedError,
    FusionTimelineFrame,
    G2OnChainThermal,
    KaminoZeroFeeError,
    MemeCollapseLendingState,
    O2LiquidationCluster,
    O4ManipulationAlert,
    ProvenSleeveSpec,
    RateMapCapitalRouter,
    RateVenueQuote,
    SessionTelemetry,
    SignalFusionConfig,
    SignalFusionValidationError,
    TwapWorkingOrder,
    ViewerSafetyError,
    WeatherEnergyTelemetry,
    WhaleConfluenceState,
    assert_not_drift,
    assert_viewer_safe_payload,
    build_cross_engine_fusion_snapshot,
    build_offline_sample_bundle,
    is_drift_blocked,
    is_kamino_venue,
    prove_signal_fusion_causality,
    validate_kamino_flash_fee,
    verify_cross_engine_fusion_snapshot,
)

D = Decimal
T0 = SAMPLE_NOW_MS


# ---------------------------------------------------------------------------
# Helpers for concise, readable deterministic fixtures
# ---------------------------------------------------------------------------


def _calm_telemetry(
    now_ms: int = T0,
    *,
    box_rate: str = "4.85",
    tbill_rate: str = "4.50",
    btc_close: str = "96000",
    btc_ma200: str = "78000",
    btc_slope: str = "0.04",
    vol30: str = "0.40",
    med365: str = "0.50",
    session: str = "US_CLOSE_FUNDING",
    sess_drift_bp: str = "6.0",
    sess_t_stat: str = "2.20",
    sess_ctrl_bp: str = "1.0",
    is_overnight: bool = True,
    overnight_drag_bp: str = "3.0",
    **extra: Any,
) -> CrossDeskTelemetry:
    return CrossDeskTelemetry(
        box_stress=BoxStressTelemetry(
            box_rate_ann_pct=D(box_rate),
            tbill_rate_ann_pct=D(tbill_rate),
            ts_ms=now_ms - 10_000,
        ),
        btc_regime=BtcRegimeTelemetry(
            btc_close_usd=D(btc_close),
            btc_ma200_usd=D(btc_ma200),
            btc_ma200_slope=D(btc_slope),
            realized_vol_30d_ann=D(vol30),
            median_vol_365d_ann=D(med365),
            ts_ms=now_ms - 10_000,
        ),
        session=SessionTelemetry(
            current_session=session,
            session_net_drift_bp=D(sess_drift_bp),
            session_t_stat=D(sess_t_stat),
            random_session_control_bp=D(sess_ctrl_bp),
            is_us_equity_overnight=is_overnight,
            overnight_funding_drag_bp=D(overnight_drag_bp),
            ts_ms=now_ms - 10_000,
        ),
        **extra,
    )


def _base_rate_quotes(now_ms: int = T0) -> tuple[RateVenueQuote, ...]:
    t = now_ms - 15_000
    return (
        RateVenueQuote("ibkr_spx_box", "SPX_BOX", t, borrow_rate_ann_pct=D("4.85"), supply_rate_ann_pct=D("4.70"), execution_cost_ann_bp=D("10"), available_borrow_usd=D("250000"), available_supply_usd=D("500000")),
        RateVenueQuote("deribit_box", "DERIBIT_BOX", t, borrow_rate_ann_pct=D("5.40"), supply_rate_ann_pct=D("5.15"), execution_cost_ann_bp=D("15"), available_borrow_usd=D("150000"), available_supply_usd=D("200000"), is_offshore=True),
        RateVenueQuote("us_tbill_3m", "TBILL", t, borrow_rate_ann_pct=None, supply_rate_ann_pct=D("4.50"), execution_cost_ann_bp=D("2"), available_supply_usd=D("1000000")),
        RateVenueQuote("aave_v3_usdc", "DEFI_LENDING", t, borrow_rate_ann_pct=D("6.10"), supply_rate_ann_pct=D("5.20"), execution_cost_ann_bp=D("5"), available_borrow_usd=D("300000"), available_supply_usd=D("400000")),
        RateVenueQuote("morpho_blue_usdc", "DEFI_LENDING", t, borrow_rate_ann_pct=D("5.95"), supply_rate_ann_pct=D("5.45"), execution_cost_ann_bp=D("5"), available_borrow_usd=D("200000"), available_supply_usd=D("300000"), flash_fee_bp=D("0"), is_flash_loan_capable=True),
        RateVenueQuote("kamino_usdc", "DEFI_LENDING", t, borrow_rate_ann_pct=D("6.25"), supply_rate_ann_pct=D("5.60"), execution_cost_ann_bp=D("6"), available_borrow_usd=D("150000"), available_supply_usd=D("250000"), flash_fee_bp=D("1"), is_flash_loan_capable=True),
        RateVenueQuote("hyperlend_usdc", "DEFI_LENDING", t, borrow_rate_ann_pct=D("6.40"), supply_rate_ann_pct=D("5.35"), execution_cost_ann_bp=D("5"), available_borrow_usd=D("120000"), available_supply_usd=D("200000")),
    )


def _signal_by_key(res: dict[str, Any], desk_id: str, symbol: str) -> dict[str, Any]:
    matches = [r for r in res["signal_decisions"] if r["desk_id"] == desk_id and r["symbol"] == symbol]
    assert len(matches) == 1, f"Expected 1 signal for ({desk_id}, {symbol}), got {len(matches)}"
    return matches[0]


def _symbol_row(res: dict[str, Any], symbol: str) -> dict[str, Any]:
    matches = [r for r in res["fused_symbols"] if r["symbol"] == symbol]
    assert len(matches) == 1, f"Expected 1 fused symbol row for {symbol}"
    return matches[0]


# ---------------------------------------------------------------------------
# 1. Constitutional Lane-A & AST Safety Invariants
# ---------------------------------------------------------------------------


def test_constitutional_module_markers_and_catalogs() -> None:
    assert PAPER_SHADOW_ONLY is True
    assert LIVE_ORDER_CAPABLE is False
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert PROHIBITS_PRICE_PUSHING is True
    assert SCHEMA == "apex.cross_engine_signal_fusion.v1"
    assert len(TEN_DESKS) == 10
    assert len(FIFTEEN_COUPLINGS) == 15
    assert len(set(TEN_DESKS)) == 10
    assert len(set(FIFTEEN_COUPLINGS)) == 15


def test_ast_zero_live_imports_zero_keys_zero_clock_zero_dynamic_imports() -> None:
    src_path = Path(csf.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
    forbidden_roots = {
        "apex.live", "eth_account", "web3", "ccxt", "hyperliquid",
        "solana", "solders", "keyring", "urllib", "requests", "httpx",
        "socket", "subprocess", "importlib", "runpy", "time", "datetime",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live")
                assert alias.name.split(".")[0] not in forbidden_roots
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("apex.live")
            assert mod.split(".")[0] not in forbidden_roots
        elif isinstance(node, ast.Call):
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
            assert name not in {"eval", "exec", "__import__", "import_module"}


# ---------------------------------------------------------------------------
# 2. All 10 Desks Ingestion & Signal Fusion Matrix
# ---------------------------------------------------------------------------


def test_all_10_desks_ingested_and_fused_deterministically() -> None:
    brain = CrossEngineSignalFusionBrain()
    tel = _calm_telemetry(r2_carry_net_spread_bp=D("850"))
    signals = (
        DeskSignal("carry_basis", "CARRY_SAMEDAY", "BTC", "LONG", D("0.70"), D("0.90"), D("15.0"), T0 - 5_000, requests_box_financing=True),
        DeskSignal("trend_roc_reset", "V1_ROC_RESET", "BTC", "LONG", D("0.80"), D("0.85"), D("12.0"), T0 - 5_000),
        DeskSignal("weekend_fade", "WEEKEND_FADE", "ETH", "LONG", D("0.60"), D("0.80"), D("14.0"), T0 - 5_000),
        DeskSignal("rate_desk", "R2_BOX_ARB", "BTC", "LONG", D("0.50"), D("0.95"), D("9.0"), T0 - 5_000, venue="ibkr_spx_box"),
        DeskSignal("liq_oracle", "O2_CASCADE", "SOL", "SHORT", D("-0.65"), D("0.82"), D("19.0"), T0 - 5_000),
        DeskSignal("ground_truth", "G1_THERMAL", "xyz:NVDA", "SHORT", D("-0.75"), D("0.88"), D("28.0"), T0 - 5_000),
        DeskSignal("session_desk", "S3_SESSION_DRIFT", "BTC", "LONG", D("0.55"), D("0.80"), D("6.5"), T0 - 5_000),
        DeskSignal("meme_desk", "M4_GRAD", "BONK", "LONG", D("0.45"), D("0.75"), D("22.0"), T0 - 5_000),
        DeskSignal("detective_desk", "H7_FUNDING_CAP", "AVAX", "LONG", D("0.62"), D("0.84"), D("16.0"), T0 - 5_000),
        DeskSignal("options_vol_premium", "CATBOND_VRP", "BTC", "LONG", D("0.50"), D("0.85"), D("14.6"), T0 - 5_000, venue="deribit", is_wing_hedged=True),
    )
    res = brain.fuse(signals, tel, now_ms=T0)
    assert res["desk_count"] == 10
    assert len(res["desk_matrix"]) == 10
    for row in res["desk_matrix"]:
        assert row["signals_ingested"] == 1
        assert row["signals_approved"] == 1
        assert row["signals_vetoed"] == 0
    btc = _symbol_row(res, "BTC")
    assert btc["fused_action"] == "LONG"
    assert D(btc["fused_score"]) > D("0")
    assert len(btc["participating_desks"]) == 5
    nvda = _symbol_row(res, "xyz:NVDA")
    assert nvda["fused_action"] == "SHORT"
    assert "C15_G1_X_S1_THERMAL_OVERNIGHT" in nvda["couplings_applied"]


# ---------------------------------------------------------------------------
# 3. Hard Cross-Desk Vetoes & All 15 Couplings
# ---------------------------------------------------------------------------


def test_o4_manipulation_self_defence_blocks_open_and_allows_non_attacked_counter_short() -> None:
    brain = CrossEngineSignalFusionBrain()
    tel = _calm_telemetry(
        o4_alerts={
            "JELLY": O4ManipulationAlert(
                symbol="JELLY",
                attack_detected=True,
                oracle_push_score=D("92"),
                collateral_concentration_pct=D("75"),
                attacker_visible=True,
                bad_debt_printed=True,
                venue="hyperliquid",
                ts_ms=T0 - 1_000,
            ),
            "MNGO": O4ManipulationAlert(
                symbol="MNGO",
                attack_detected=False,
                oracle_push_score=D("74"),  # >= 70 threshold triggers attack!
                collateral_concentration_pct=D("40"),
                venue="hyperliquid",
                ts_ms=T0 - 1_000,
            ),
        },
    )
    signals = (
        DeskSignal("carry_basis", "CARRY", "JELLY", "LONG", D("0.8"), D("0.9"), D("30"), T0 - 1_000, venue="hyperliquid"),
        DeskSignal("meme_desk", "M1_SNIPER", "MNGO", "LONG", D("0.7"), D("0.8"), D("25"), T0 - 1_000, venue="hyperliquid"),
        # Clean O4 governance-token counter-short on a non-attacked venue once attacker visible & bad debt printed
        DeskSignal("liq_oracle", "O4_VICTIM_SHORT", "JELLY", "SHORT", D("-0.6"), D("0.85"), D("40"), T0 - 1_000, venue="binance"),
    )
    res = brain.fuse(signals, tel, now_ms=T0)
    assert _signal_by_key(res, "carry_basis", "JELLY")["blocked"] is True
    assert "O4_MANIPULATION_SELF_DEFENCE" in _signal_by_key(res, "carry_basis", "JELLY")["hard_vetoes"]
    assert _signal_by_key(res, "meme_desk", "MNGO")["blocked"] is True
    assert _symbol_row(res, "MNGO")["fused_action"] == "APEX_SELF_DEFENCE_NO_HOLD"
    assert _signal_by_key(res, "liq_oracle", "JELLY")["blocked"] is False


def test_o2_liquidation_cluster_vetoes_fade_both_sides_and_boosts_cascade_follow() -> None:
    brain = CrossEngineSignalFusionBrain()
    tel = _calm_telemetry(
        o2_clusters={
            "ETH": O2LiquidationCluster("ETH", "DOWN", "LONG_LIQ", D("1.20"), D("18000000"), D("300000000"), T0 - 2_000),
            "SOL": O2LiquidationCluster("SOL", "UP", "SHORT_LIQ", D("1.80"), D("12000000"), D("200000000"), T0 - 2_000),
            # Sparse/far cluster should NOT falsely veto fade
            "DOGE": O2LiquidationCluster("DOGE", "DOWN", "LONG_LIQ", D("4.50"), D("15000000"), D("200000000"), T0 - 2_000),
        },
    )
    signals = (
        DeskSignal("weekend_fade", "WEEKEND_FADE", "ETH", "LONG", D("0.70"), D("0.85"), D("15"), T0 - 2_000),
        DeskSignal("liq_oracle", "O2_CASCADE_FOLLOW", "ETH", "SHORT", D("-0.60"), D("0.80"), D("24"), T0 - 2_000),
        DeskSignal("weekend_fade", "WEEKEND_FADE", "SOL", "SHORT", D("-0.70"), D("0.85"), D("15"), T0 - 2_000),
        DeskSignal("weekend_fade", "WEEKEND_FADE", "DOGE", "LONG", D("0.60"), D("0.80"), D("12"), T0 - 2_000),
    )
    res = brain.fuse(signals, tel, now_ms=T0)
    eth_fade = _signal_by_key(res, "weekend_fade", "ETH")
    assert eth_fade["blocked"] is True
    assert "O2_LIQ_CLUSTER_FADE_VETO" in eth_fade["hard_vetoes"]
    assert "C11_O2_CASCADE_VETO_X_FADE" in eth_fade["couplings_applied"]

    sol_fade = _signal_by_key(res, "weekend_fade", "SOL")
    assert sol_fade["blocked"] is True
    assert "O2_LIQ_CLUSTER_FADE_VETO" in sol_fade["hard_vetoes"]

    eth_cascade = _signal_by_key(res, "liq_oracle", "ETH")
    assert eth_cascade["blocked"] is False
    assert D(eth_cascade["effective_multiplier"]) == D("1.25")
    assert D(eth_cascade["effective_score"]) == D("-0.6")

    doge_fade = _signal_by_key(res, "weekend_fade", "DOGE")
    assert doge_fade["blocked"] is False


@pytest.mark.parametrize(
    ("box_rate", "tbill_rate", "expected_tier", "expected_mult", "expected_fin"),
    [
        ("4.85", "4.50", "NORMAL", "1", True),       # 35 bp
        ("5.10", "4.50", "ELEVATED", "0.75", True),  # 60 bp
        ("5.50", "4.50", "STRESS", "0.5", False),    # 100 bp exact boundary
        ("5.80", "4.50", "CRISIS", "0.25", False),   # 130 bp exact boundary (Oct 2008)
        ("6.20", "4.50", "CRISIS", "0.25", False),   # 170 bp crisis
    ],
)
def test_r2_box_spread_stress_tiers_and_deleveraging_ceiling(
    box_rate: str,
    tbill_rate: str,
    expected_tier: str,
    expected_mult: str,
    expected_fin: bool,
) -> None:
    brain = CrossEngineSignalFusionBrain()
    tel = _calm_telemetry(box_rate=box_rate, tbill_rate=tbill_rate)
    sig = DeskSignal("detective_desk", "H7_CAP", "BTC", "LONG", D("1.00"), D("1.00"), D("20"), T0 - 2_000)
    res = brain.fuse((sig,), tel, now_ms=T0)
    assert res["box_stress"]["tier"] == expected_tier
    assert res["box_stress"]["leverage_multiplier"] == expected_mult
    assert res["box_stress"]["new_financing_allowed"] is expected_fin
    btc = _symbol_row(res, "BTC")
    assert abs(D(btc["fused_score"])) <= D(expected_mult)
    if expected_tier in ("STRESS", "CRISIS"):
        assert "C10_BOX_STRESS_X_ALL" in res["triggered_couplings"]


def test_g2_x_m5_high_conviction_short_and_long_veto() -> None:
    brain = CrossEngineSignalFusionBrain()
    tel = _calm_telemetry(
        g2_thermal={
            "ROTTEN": G2OnChainThermal(
                symbol="ROTTEN",
                m5_rot_score=D("76"),
                unlock_cex_inflow_usd=D("1800000"),
                circulating_mcap_usd=D("150000000"),  # 1.20% >= 0.25%
                protocol_fee_change_30d_pct=D("-45"),  # cold roof <= -25% -> 1.65x boost!
                ts_ms=T0 - 5_000,
            ),
        },
    )
    signals = (
        DeskSignal("trend_roc_reset", "V1_ROC", "ROTTEN", "LONG", D("0.80"), D("0.90"), D("10"), T0 - 5_000),
        DeskSignal("meme_desk", "M5_SHORT_ROT", "ROTTEN", "SHORT", D("-0.50"), D("0.80"), D("40"), T0 - 5_000),
        DeskSignal("ground_truth", "G2_UNLOCK_ROT", "ROTTEN", "SHORT", D("-0.50"), D("0.80"), D("35"), T0 - 5_000),
    )
    res = brain.fuse(signals, tel, now_ms=T0)
    long_sig = _signal_by_key(res, "trend_roc_reset", "ROTTEN")
    assert long_sig["blocked"] is True
    assert "G2_M5_ROT_LONG_VETO" in long_sig["hard_vetoes"]

    m5_sig = _signal_by_key(res, "meme_desk", "ROTTEN")
    assert m5_sig["blocked"] is False
    assert D(m5_sig["effective_multiplier"]) == D("1.65")
    assert D(m5_sig["effective_score"]) == D("-0.66")
    assert "C12_G2_X_M5_HIGH_CONVICTION_SHORT" in m5_sig["couplings_applied"]
    # G2 crypto unlock rot on ROTTEN must NOT falsely tag G1xS1 equity overnight coupling!
    g2_sig = _signal_by_key(res, "ground_truth", "ROTTEN")
    assert "C15_G1_X_S1_THERMAL_OVERNIGHT" not in g2_sig["couplings_applied"]


def test_btc_ma200_regime_throttle_and_s3_session_alignment() -> None:
    brain = CrossEngineSignalFusionBrain()
    # Bear volatile regime + adverse S3 session drift
    bear_tel = _calm_telemetry(
        btc_close="62000",
        btc_ma200="84000",
        btc_slope="-0.05",
        vol30="0.88",
        med365="0.45",
        sess_drift_bp="-4.5",
        sess_t_stat="-2.10",
    )
    signals = (
        DeskSignal("trend_roc_reset", "V1_ROC", "ETH", "LONG", D("0.80"), D("1.00"), D("12"), T0 - 2_000),
        DeskSignal("carry_basis", "CARRY", "ETH", "LONG", D("0.80"), D("1.00"), D("16"), T0 - 2_000),
        DeskSignal("detective_desk", "H2_BUNDLER", "ALT1", "SHORT", D("-0.80"), D("1.00"), D("25"), T0 - 2_000),
        DeskSignal("options_vol_premium", "UNHEDGED_VRP", "BTC", "LONG", D("0.60"), D("0.90"), D("15"), T0 - 2_000, is_wing_hedged=False),
    )
    res = brain.fuse(signals, bear_tel, now_ms=T0)
    assert res["btc_regime"]["regime"] == "BEAR_VOLATILE"
    assert res["session_gate"]["s3_adverse"] is True

    # Trend LONG gets BEAR_VOLATILE (0.25) * S3 adverse (0.50) = 0.125x!
    trend_sig = _signal_by_key(res, "trend_roc_reset", "ETH")
    assert D(trend_sig["effective_multiplier"]) == D("0.125")
    assert D(trend_sig["effective_score"]) == D("0.1")

    # Carry LONG gets BEAR_VOLATILE carry throttle (0.50x)
    carry_sig = _signal_by_key(res, "carry_basis", "ETH")
    assert D(carry_sig["effective_multiplier"]) == D("0.5")
    assert "C02_ROC_RESET_X_CARRY" in carry_sig["couplings_applied"]

    # SHORT signal is NOT throttled downward by BTC bear regime
    short_sig = _signal_by_key(res, "detective_desk", "ALT1")
    assert D(short_sig["effective_multiplier"]) == D("1")
    assert D(short_sig["effective_score"]) == D("-0.8")

    # Unhedged short-vol is hard-vetoed
    opt_sig = _signal_by_key(res, "options_vol_premium", "BTC")
    assert opt_sig["blocked"] is True
    assert "UNHEDGED_SHORT_VOL_REJECTED" in opt_sig["hard_vetoes"]


def test_remaining_couplings_c01_c03_c04_c05_c06_c07_c08_c09_c14_h1() -> None:
    brain = CrossEngineSignalFusionBrain()
    tel = _calm_telemetry(
        g2_thermal={
            "ROT_ONLY": G2OnChainThermal("ROT_ONLY", D("72"), D("0"), D("50000000"), D("-10"), T0 - 2_000),
            "FACTORY_COIN": G2OnChainThermal("FACTORY_COIN", D("40"), D("0"), D("10000000"), D("0"), T0 - 2_000, known_factory_blacklist=True),
            "SHIELD_EXIT": G2OnChainThermal("SHIELD_EXIT", D("30"), D("0"), D("10000000"), D("0"), T0 - 2_000, shield_exit_trigger=True),
        },
        working_twaps={
            "xyz:NVDA": TwapWorkingOrder("xyz:NVDA", True, "BUY", D("600000"), T0 - 2_000),
        },
        vetted_whales={
            "SOL": WhaleConfluenceState("SOL", 6, D("5000000"), D("8000000"), D("0.10"), T0 - 2_000),
            "CLEAN_MEME": WhaleConfluenceState("CLEAN_MEME", 4, D("300000"), D("400000"), D("0.05"), T0 - 2_000, m1_m3_same_slot_confluence=True, shield_instant_pass=True),
            "SHIELD_EXIT": WhaleConfluenceState("SHIELD_EXIT", 4, D("300000"), D("400000"), D("0.05"), T0 - 2_000, m1_m3_same_slot_confluence=True, shield_instant_pass=True),
        },
        weather_energy=WeatherEnergyTelemetry(True, D("8.0"), D("0.85"), T0 - 2_000),
        depeg_distress={
            "USDe": DistressDepegState("USDe", D("0.94"), True, D("5"), D("35.0"), T0 - 2_000),
        },
        meme_collapse_lending={
            "POPCAT": MemeCollapseLendingState("POPCAT", D("48"), D("55"), True, ("kamino", "drift_v2", "marginfi"), D("0.97"), T0 - 2_000),
        },
        detective_wash_blacklist=("WASHCOIN",),
        r2_carry_net_spread_bp=D("200"),  # Exact 200 bp must FAIL strict > 200 bp gate!
    )
    signals = (
        DeskSignal("meme_desk", "M5_SHORT", "ROT_ONLY", "SHORT", D("-0.50"), D("0.80"), D("25"), T0 - 2_000),
        DeskSignal("trend_roc_reset", "V1_ROC", "SOL", "LONG", D("0.50"), D("0.80"), D("15"), T0 - 2_000),
        DeskSignal("weekend_fade", "FADE", "xyz:NVDA", "SHORT", D("-0.60"), D("0.80"), D("12"), T0 - 2_000),
        DeskSignal("ground_truth", "G1_WEATHER", "xyz:NG", "LONG", D("0.50"), D("0.80"), D("20"), T0 - 2_000),
        DeskSignal("carry_basis", "DISTRESS_CARRY", "USDe", "LONG", D("0.50"), D("0.80"), D("35"), T0 - 2_000),
        DeskSignal("meme_desk", "M1_M3", "CLEAN_MEME", "LONG", D("0.40"), D("0.80"), D("40"), T0 - 2_000),
        DeskSignal("meme_desk", "M1_M3", "SHIELD_EXIT", "LONG", D("0.40"), D("0.80"), D("40"), T0 - 2_000),
        DeskSignal("meme_desk", "M1_SNIPER", "FACTORY_COIN", "LONG", D("0.60"), D("0.80"), D("30"), T0 - 2_000),
        DeskSignal("carry_basis", "FINANCED_CARRY", "BTC", "LONG", D("0.60"), D("0.90"), D("7"), T0 - 2_000, requests_box_financing=True),
        DeskSignal("meme_desk", "M4_GRAD", "POPCAT", "LONG", D("0.60"), D("0.80"), D("20"), T0 - 2_000),
        DeskSignal("trend_roc_reset", "V1_ROC", "WASHCOIN", "LONG", D("0.70"), D("0.80"), D("12"), T0 - 2_000),
        DeskSignal("detective_desk", "H1_WASH_SHORT", "WASHCOIN", "SHORT", D("-0.50"), D("0.80"), D("28"), T0 - 2_000),
    )
    res = brain.fuse(signals, tel, now_ms=T0)
    assert "C01_SHIELD_X_PERPS" in _signal_by_key(res, "meme_desk", "ROT_ONLY")["couplings_applied"]
    assert "C03_WHALE_X_ROC_RESET" in _signal_by_key(res, "trend_roc_reset", "SOL")["couplings_applied"]
    assert "C04_TWAP_X_FADE_VETO" in _signal_by_key(res, "weekend_fade", "xyz:NVDA")["hard_vetoes"]
    assert "C05_WEATHER_X_ENERGY_XYZ" in _signal_by_key(res, "ground_truth", "xyz:NG")["couplings_applied"]
    assert "C06_DISTRESS_X_CARRY" in _signal_by_key(res, "carry_basis", "USDe")["couplings_applied"]
    # C07: CLEAN_MEME gets 2x boost, while SHIELD_EXIT trigger overrides everything!
    assert D(_signal_by_key(res, "meme_desk", "CLEAN_MEME")["effective_multiplier"]) == D("2")
    assert "SHIELD_EXIT_OVERRIDE" in _signal_by_key(res, "meme_desk", "SHIELD_EXIT")["hard_vetoes"]
    assert "C08_M2_INVERSE_FACTORY_BLACKLIST" in _signal_by_key(res, "meme_desk", "FACTORY_COIN")["hard_vetoes"]
    assert "C09_R2_SPREAD_BELOW_200BP_GATE" in _signal_by_key(res, "carry_basis", "BTC")["hard_vetoes"]
    assert "C14_MEME_COLLAPSE_LONG_VETO" in _signal_by_key(res, "meme_desk", "POPCAT")["hard_vetoes"]
    # C14 O1 watch strips Drift and retains Kamino + MarginFi
    assert len(res["o1_liquidation_watches"]) == 1
    assert res["o1_liquidation_watches"][0]["allowed_lending_protocols"] == ["kamino", "marginfi"]
    assert res["o1_liquidation_watches"][0]["blocked_drift_protocols"] == ["drift_v2"]
    assert res["protocol_guards"]["drift_blocked_count"] == 1
    assert "H1_WASH_VOLUME_LONG_VETO" in _signal_by_key(res, "trend_roc_reset", "WASHCOIN")["hard_vetoes"]
    assert D(_signal_by_key(res, "detective_desk", "WASHCOIN")["effective_multiplier"]) == D("1.2")


# ---------------------------------------------------------------------------
# 4. Constitutional Risk-Reduction Exemption (`reduce_only`, `HALT`, `FLATTEN`)
# ---------------------------------------------------------------------------


def test_risk_reductions_never_blocked_even_under_all_simultaneous_vetoes() -> None:
    brain = CrossEngineSignalFusionBrain()
    # Worst-case apocalypse telemetry: O4 attack + O2 cascade + R2 crisis (170 bp) + BTC bear volatile + G2/M5 rot + Shield exit + factory + wash
    apocalypse_tel = _calm_telemetry(
        box_rate="6.20",
        tbill_rate="4.50",
        btc_close="50000",
        btc_ma200="90000",
        btc_slope="-0.10",
        vol30="1.10",
        med365="0.45",
        o4_alerts={"JELLY": O4ManipulationAlert("JELLY", True, D("99"), D("95"), T0 - 1_000)},
        o2_clusters={"JELLY": O2LiquidationCluster("JELLY", "DOWN", "LONG_LIQ", D("0.4"), D("25000000"), D("100000000"), T0 - 1_000)},
        g2_thermal={"JELLY": G2OnChainThermal("JELLY", D("95"), D("5000000"), D("80000000"), D("-70"), T0 - 1_000, shield_exit_trigger=True, known_factory_blacklist=True)},
        detective_wash_blacklist=("JELLY",),
    )
    signals = (
        # Risk-adding signal MUST be blocked
        DeskSignal("meme_desk", "M1_SNIPER", "JELLY", "LONG", D("0.90"), D("0.90"), D("30"), T0 - 1_000, venue="drift_v2", action_intent="OPEN_OR_ADD"),
        # Risk reductions (mixed case + uppercase) MUST NEVER be blocked!
        DeskSignal("carry_basis", "RISK_CUT", "JELLY", "SHORT", D("-0.50"), D("1.0"), D("0"), T0 - 10_000_000, venue="drift_v2", action_intent="reduce_only"),
        DeskSignal("trend_roc_reset", "EMERGENCY_HALT", "JELLY", "FLAT", D("0"), D("1.0"), D("0"), T0 - 1_000, action_intent="HALT"),
        DeskSignal("liq_oracle", "EMERGENCY_FLATTEN", "JELLY", "FLAT", D("0"), D("1.0"), D("0"), T0 - 1_000, action_intent="FLATTEN"),
    )
    res = brain.fuse(signals, apocalypse_tel, now_ms=T0)
    assert res["protocol_guards"]["risk_reductions_blocked_count"] == 0
    assert _signal_by_key(res, "meme_desk", "JELLY")["blocked"] is True
    for desk_id in ("carry_basis", "trend_roc_reset", "liq_oracle"):
        rr = _signal_by_key(res, desk_id, "JELLY")
        assert rr["blocked"] is False
        assert rr["veto_exempt"] is True
        assert rr["decision"] == "APPROVED_RISK_REDUCTION"
    assert _symbol_row(res, "JELLY")["fused_action"] == "FLATTEN"
    assert _symbol_row(res, "JELLY")["risk_reductions_all_unblocked"] is True

    # Direct evaluate_risk_reduction API never blocks any of the 3 risk-reduction intents
    for intent in ("reduce_only", "HALT", "FLATTEN"):
        out = brain.evaluate_risk_reduction(action_intent=intent, symbol="JELLY", desk_id="carry_basis", now_ms=T0)
        assert out["blocked"] is False
        assert out["veto_exempt"] is True


def test_pure_risk_reduction_batch_succeeds_even_with_missing_core_telemetry() -> None:
    brain = CrossEngineSignalFusionBrain()
    degraded_tel = CrossDeskTelemetry(box_stress=None, btc_regime=None, session=None)
    rr_signals = (
        DeskSignal("carry_basis", "EMERGENCY_FLATTEN", "BTC", "FLAT", D("0"), D("1"), D("0"), T0 - 99_000_000, action_intent="FLATTEN"),
        DeskSignal("weekend_fade", "EMERGENCY_HALT", "ETH", "FLAT", D("0"), D("1"), D("0"), T0 - 99_000_000, action_intent="HALT"),
    )
    res = brain.fuse(rr_signals, degraded_tel, now_ms=T0)
    assert res["protocol_guards"]["risk_reductions_blocked_count"] == 0
    assert all(not r["blocked"] and r["veto_exempt"] for r in res["signal_decisions"])


# ---------------------------------------------------------------------------
# 5. Drift Hard-Block & Kamino 0-bp Flash-Fee Refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_venue",
    ["drift", "drift_v2", "DRIFTV2", "drift-v2", "drift_protocol", "sol_drift_usdc", DRIFT_PROGRAM_ID],
)
def test_drift_hard_blocked_across_helpers_brain_and_router(bad_venue: str) -> None:
    assert is_drift_blocked(bad_venue) is True
    with pytest.raises(DriftBlockedError):
        assert_not_drift(bad_venue)

    # Session strategy code "S3_SESSION_DRIFT" must NOT trigger false positive on venue "hyperliquid"
    assert is_drift_blocked("hyperliquid") is False
    assert is_drift_blocked("kamino_usdc") is False

    brain = CrossEngineSignalFusionBrain()
    sig = DeskSignal("liq_oracle", "O1_LIQ", "SOL", "LONG", D("0.7"), D("0.9"), D("35"), T0 - 1_000, venue=bad_venue)
    if bad_venue == DRIFT_PROGRAM_ID:
        # Raw Drift program ID fails identifier viewer-safety check immediately (fail-closed)
        with pytest.raises(ViewerSafetyError):
            brain.fuse((sig,), _calm_telemetry(), now_ms=T0)
        return

    res = brain.fuse((sig,), _calm_telemetry(), now_ms=T0)
    dec = _signal_by_key(res, "liq_oracle", "SOL")
    assert dec["blocked"] is True
    assert "DRIFT_PROTOCOL_HARD_BLOCKED" in dec["hard_vetoes"]
    assert res["protocol_guards"]["drift_blocked_count"] == 1
    assert res["protocol_guards"]["drift_executed_count"] == 0

    strict_brain = CrossEngineSignalFusionBrain(SignalFusionConfig(strict_drift_error=True))
    with pytest.raises(DriftBlockedError):
        strict_brain.fuse((sig,), _calm_telemetry(), now_ms=T0)


def test_kamino_zero_bp_refused_while_verified_kamino_and_marginfi_zero_bp_allowed() -> None:
    assert is_kamino_venue("kamino_usdc") is True
    assert is_kamino_venue("klend") is True
    with pytest.raises(KaminoZeroFeeError):
        validate_kamino_flash_fee("kamino_usdc", D("0"))
    with pytest.raises(KaminoZeroFeeError):
        validate_kamino_flash_fee("klend", None, is_flash_loan=True)
    assert validate_kamino_flash_fee("kamino_usdc", D("1"), is_flash_loan=True) == D("1")
    assert validate_kamino_flash_fee("marginfi_v2", D("0"), is_flash_loan=True) == D("0")
    assert validate_kamino_flash_fee("morpho_blue_usdc", D("0"), is_flash_loan=True) == D("0")

    # In signal fusion brain
    brain = CrossEngineSignalFusionBrain()
    bad_sig = DeskSignal("liq_oracle", "O1_LIQ", "SOL", "LONG", D("0.8"), D("0.9"), D("30"), T0 - 1_000, venue="kamino_usdc", protocol_flash_fee_bp=D("0"), is_flash_loan=True)
    ok_sig = DeskSignal("liq_oracle", "O1_LIQ", "ETH", "LONG", D("0.8"), D("0.9"), D("30"), T0 - 1_000, venue="kamino_usdc", protocol_flash_fee_bp=D("1"), is_flash_loan=True)
    res = brain.fuse((bad_sig, ok_sig), _calm_telemetry(), now_ms=T0)
    assert _signal_by_key(res, "liq_oracle", "SOL")["blocked"] is True
    assert "KAMINO_ZERO_FLASH_FEE_UNVERIFIED" in _signal_by_key(res, "liq_oracle", "SOL")["hard_vetoes"]
    assert res["protocol_guards"]["kamino_zero_bp_refused_count"] == 1
    assert _signal_by_key(res, "liq_oracle", "ETH")["blocked"] is False

    # Strict mode raises KaminoZeroFeeError
    strict_brain = CrossEngineSignalFusionBrain(SignalFusionConfig(strict_protocol_errors=True))
    with pytest.raises(KaminoZeroFeeError):
        strict_brain.fuse((bad_sig,), _calm_telemetry(), now_ms=T0)


# ---------------------------------------------------------------------------
# 6. R1 Rate-Map Capital Router (Ranking, R2 > 200 bp Gate, Stasis Routing)
# ---------------------------------------------------------------------------


def test_rate_map_capital_router_r1_ranking_r2_200bp_boundary_and_stasis_conservation() -> None:
    router = RateMapCapitalRouter()
    box = BoxStressTelemetry(D("4.85"), D("4.50"), T0 - 10_000)
    quotes = _base_rate_quotes() + (
        # Bait Drift quote (0.50% borrow, 25% supply) MUST be hard-blocked!
        RateVenueQuote("drift_v2", "DEFI_LENDING", T0 - 10_000, borrow_rate_ann_pct=D("0.50"), supply_rate_ann_pct=D("25.00"), available_borrow_usd=D("900000"), available_supply_usd=D("900000")),
        # Kamino 0-bp flash quote MUST be refused!
        RateVenueQuote("klend_zero_bait", "DEFI_LENDING", T0 - 10_000, borrow_rate_ann_pct=D("2.00"), supply_rate_ann_pct=D("15.00"), available_borrow_usd=D("500000"), available_supply_usd=D("500000"), flash_fee_bp=D("0"), is_flash_loan_capable=True),
        # American option box MUST be refused!
        RateVenueQuote("spy_american_box", "SPX_BOX", T0 - 10_000, borrow_rate_ann_pct=D("4.20"), available_borrow_usd=D("500000"), exercise_style="AMERICAN"),
    )
    # Cheapest valid borrow is ibkr_spx_box: 4.85% + 0.10% exec cost = 4.95%
    sleeves = (
        # Exact 200.01 bp spread (6.9501% - 4.95% = 2.0001% = 200.01 bp) -> PASSES strict > 200 bp!
        ProvenSleeveSpec("carry_pass_200_01bp", "carry_basis", True, D("6.9501"), D("100000"), D("200000"), T0 - 10_000, requested_borrow_usd=D("40000")),
        # Exact 200.00 bp spread (6.95% - 4.95% = 200 bp) -> FAILS strict > 200 bp!
        ProvenSleeveSpec("carry_fail_exact_200bp", "carry_basis", True, D("6.95"), D("100000"), D("200000"), T0 - 10_000, requested_borrow_usd=D("40000"), current_borrowed_usd=D("25000")),
        # 199.00 bp spread -> FAILS!
        ProvenSleeveSpec("carry_fail_199bp", "carry_basis", True, D("6.94"), D("100000"), D("200000"), T0 - 10_000, requested_borrow_usd=D("40000")),
        # High yield but NOT proven_passed -> FAILS R3!
        ProvenSleeveSpec("unproven_high_yield", "meme_desk", False, D("30.00"), D("100000"), D("200000"), T0 - 10_000, requested_borrow_usd=D("40000")),
        # Proven high yield requesting 80k on 100k equity -> capped at R3 50% (50k)
        ProvenSleeveSpec("carry_capped_50pct", "carry_basis", True, D("16.50"), D("100000"), D("200000"), T0 - 10_000, requested_borrow_usd=D("80000")),
    )
    out = router.route(quotes, sleeves, idle_cash_usd=D("200000"), box_stress=box, now_ms=T0)

    # Protocol guards verified
    assert out["protocol_guards"]["drift_blocked_count"] == 1
    assert out["protocol_guards"]["drift_executed_count"] == 0
    assert out["protocol_guards"]["kamino_zero_bp_refused_count"] == 1
    refused_codes = {r["venue_id"]: r["reason_code"] for r in out["rate_map_summary"]["refused_venues"]}
    assert refused_codes["drift_v2"] == "DRIFT_PROTOCOL_HARD_BLOCKED"
    assert refused_codes["klend_zero_bait"] == "KAMINO_ZERO_FLASH_FEE_UNVERIFIED"
    assert refused_codes["spy_american_box"] == "AMERICAN_OPTION_ASSIGNMENT_RISK"

    # Cheapest borrow is SPX box at 4.95% (never Drift/Kamino-0bp/American)
    assert out["rate_map_summary"]["cheapest_borrow_venue"] == "ibkr_spx_box"
    assert out["rate_map_summary"]["cheapest_borrow_rate_ann_pct"] == "4.95"

    plans = {p["sleeve_id"]: p for p in out["sleeve_financing_plan"]}
    assert plans["carry_pass_200_01bp"]["financing_status"] == "FINANCED"
    assert plans["carry_pass_200_01bp"]["allocated_borrow_usd"] == "40000"
    assert plans["carry_fail_exact_200bp"]["financing_status"] == "UNFINANCED"
    assert "R2_SPREAD_BELOW_200BP_GATE" in plans["carry_fail_exact_200bp"]["block_reasons"]
    assert plans["carry_fail_199bp"]["financing_status"] == "UNFINANCED"
    assert plans["unproven_high_yield"]["financing_status"] == "UNFINANCED"
    assert "UNPROVEN_SLEEVE_NO_FINANCING" in plans["unproven_high_yield"]["block_reasons"]
    assert plans["carry_capped_50pct"]["allocated_borrow_usd"] == "50000"

    # Existing borrow on exact-200bp sleeve emits unblocked REDUCE_ONLY auto-cut to 0
    assert len(out["deleverage_instructions"]) == 1
    dlv = out["deleverage_instructions"][0]
    assert dlv["sleeve_id"] == "carry_fail_exact_200bp"
    assert dlv["action_intent"] == "REDUCE_ONLY"
    assert dlv["blocked"] is False
    assert dlv["target_borrowed_usd"] == "0"
    assert dlv["reduce_by_usd"] == "25000"

    # Idle cash stasis routing & exact conservation
    ic = out["idle_cash_routing"]
    routed = D(ic["routed_out_of_stasis_usd"])
    reserve = D(ic["liquidity_reserve_usd"])
    unrouted = D(ic["unrouted_stasis_usd"])
    assert routed + reserve + unrouted == D("200000")
    assert routed == D("180000")
    assert reserve == D("20000")
    assert unrouted == D("0")
    assert D(ic["annualized_stasis_recovery_usd"]) > D("9000")
    # Zero allocation to Drift or refused Kamino 0-bp
    routed_venues = {r["venue_id"] for r in ic["routes"]}
    assert "drift_v2" not in routed_venues
    assert "klend_zero_bait" not in routed_venues


def test_rate_map_capital_router_box_stress_and_crisis_deleverage_and_strict_errors() -> None:
    router = RateMapCapitalRouter()
    sleeves = (
        ProvenSleeveSpec("carry_live", "carry_basis", True, D("18.00"), D("100000"), D("200000"), T0 - 10_000, requested_borrow_usd=D("50000"), current_borrowed_usd=D("40000")),
    )
    # 100 bp stress -> no new borrow, cut existing borrow by 50% (40k -> 20k)
    stress_out = router.route(_base_rate_quotes(), sleeves, idle_cash_usd=D("100000"), box_stress=BoxStressTelemetry(D("5.50"), D("4.50"), T0 - 10_000), now_ms=T0)
    assert stress_out["total_financed_borrow_usd"] == "0"
    assert stress_out["deleverage_instructions"][0]["target_borrowed_usd"] == "20000"
    assert stress_out["deleverage_instructions"][0]["action_intent"] == "REDUCE_ONLY"
    assert stress_out["box_stress"]["lend_into_spike"] is True

    # 130 bp crisis -> no new borrow, cut existing borrow 100% (40k -> 0)
    crisis_out = router.route(_base_rate_quotes(), sleeves, idle_cash_usd=D("100000"), box_stress=BoxStressTelemetry(D("5.80"), D("4.50"), T0 - 10_000), now_ms=T0)
    assert crisis_out["total_financed_borrow_usd"] == "0"
    assert crisis_out["deleverage_instructions"][0]["target_borrowed_usd"] == "0"
    assert crisis_out["deleverage_instructions"][0]["reduce_by_usd"] == "40000"

    # Strict router raises DriftBlockedError / KaminoZeroFeeError / AmericanOptionRejectedError
    strict_router = RateMapCapitalRouter(CapitalRouterConfig(strict_drift_error=True, strict_protocol_errors=True))
    with pytest.raises(DriftBlockedError):
        strict_router.route((RateVenueQuote("drift_v2", "DEFI_LENDING", T0 - 1_000, borrow_rate_ann_pct=D("4")),), (), idle_cash_usd=D("0"), box_stress=BoxStressTelemetry(D("4.8"), D("4.5"), T0 - 1_000), now_ms=T0)
    with pytest.raises(KaminoZeroFeeError):
        strict_router.route((RateVenueQuote("kamino_usdc", "DEFI_LENDING", T0 - 1_000, borrow_rate_ann_pct=D("5"), flash_fee_bp=D("0")),), (), idle_cash_usd=D("0"), box_stress=BoxStressTelemetry(D("4.8"), D("4.5"), T0 - 1_000), now_ms=T0)
    with pytest.raises(AmericanOptionRejectedError):
        strict_router.route((RateVenueQuote("spy_box", "SPX_BOX", T0 - 1_000, borrow_rate_ann_pct=D("4.5"), exercise_style="AMERICAN"),), (), idle_cash_usd=D("0"), box_stress=BoxStressTelemetry(D("4.8"), D("4.5"), T0 - 1_000), now_ms=T0)


def test_rate_map_capital_router_multi_tranche_waterfall_and_offshore_cap() -> None:
    router = RateMapCapitalRouter()
    box = BoxStressTelemetry(D("4.85"), D("4.50"), T0 - 5_000)
    quotes = (
        # Limited SPX box capacity forces waterfall into Deribit box + Morpho Blue
        RateVenueQuote("ibkr_spx_box", "SPX_BOX", T0 - 5_000, borrow_rate_ann_pct=D("4.90"), execution_cost_ann_bp=D("10"), available_borrow_usd=D("30000")),
        RateVenueQuote("deribit_box", "DERIBIT_BOX", T0 - 5_000, borrow_rate_ann_pct=D("5.30"), execution_cost_ann_bp=D("10"), available_borrow_usd=D("100000"), is_offshore=True),
        RateVenueQuote("morpho_blue_usdc", "DEFI_LENDING", T0 - 5_000, borrow_rate_ann_pct=D("6.00"), execution_cost_ann_bp=D("0"), available_borrow_usd=D("100000")),
    )
    sleeves = (
        # Total equity = 100k + 100k + 0 idle = 200k -> 25% offshore cap = 50k max Deribit!
        ProvenSleeveSpec("carry_top", "carry_basis", True, D("16.00"), D("100000"), D("200000"), T0 - 5_000, requested_borrow_usd=D("50000")),
        # Marginal 7.20% yield passes ibkr_spx_box (5.00%, 220 bp > 200) but fails deribit_box (5.40%, 180 bp <= 200)
        ProvenSleeveSpec("carry_marginal", "carry_basis", True, D("7.20"), D("100000"), D("200000"), T0 - 5_000, requested_borrow_usd=D("40000")),
    )
    out = router.route(quotes, sleeves, idle_cash_usd=D("0"), box_stress=box, now_ms=T0)
    plans = {p["sleeve_id"]: p for p in out["sleeve_financing_plan"]}
    top = plans["carry_top"]
    assert top["allocated_borrow_usd"] == "50000"
    assert [t["venue_id"] for t in top["tranches"]] == ["ibkr_spx_box", "deribit_box"]
    assert [t["allocated_borrow_usd"] for t in top["tranches"]] == ["30000", "20000"]

    marg = plans["carry_marginal"]
    assert marg["allocated_borrow_usd"] == "0"
    assert marg["financing_status"] == "UNFINANCED"
    assert "R1_BORROW_CAPACITY_EXHAUSTED_ABOVE_200BP" in marg["block_reasons"]


# ---------------------------------------------------------------------------
# 7. Causality Proof (prefix_sha256) + Leaky Negative Control
# ---------------------------------------------------------------------------


def test_prefix_sha256_causality_proof_and_leaky_negative_control() -> None:
    frames = tuple(
        FusionTimelineFrame(
            now_ms=b["now_ms"],
            signals=b["signals"],
            telemetry=b["telemetry"],
            rate_quotes=b["rate_quotes"],
            sleeves=b["sleeves"],
            idle_cash_usd=b["idle_cash_usd"],
        )
        for b in (
            build_offline_sample_bundle(T0),
            build_offline_sample_bundle(T0 + 60_000),
            build_offline_sample_bundle(T0 + 120_000),
            build_offline_sample_bundle(T0 + 180_000),
        )
    )
    proof = prove_signal_fusion_causality(frames, split_index=2)
    assert proof["causal_ok"] is True
    assert proof["suffix_perturbed"] is True
    assert proof["prefix_sha256"] == proof["prefix_sha256_perturbed"]
    assert proof["suffix_sha256"] != proof["suffix_sha256_perturbed"]

    # Leaky negative control: intentionally peeks at the LAST frame's box_rate to contaminate frame 0!
    brain = CrossEngineSignalFusionBrain()
    router = RateMapCapitalRouter()

    def _leaky_evaluator(seq: tuple[FusionTimelineFrame, ...] | list[FusionTimelineFrame]) -> list[dict[str, Any]]:
        future_box_rate = seq[-1].telemetry.box_stress.box_rate_ann_pct  # type: ignore[union-attr]
        out = []
        for f in seq:
            leaked_tel = replace(
                f.telemetry,
                box_stress=replace(f.telemetry.box_stress, box_rate_ann_pct=future_box_rate),  # type: ignore[arg-type]
            )
            fusion = brain.fuse(f.signals, leaked_tel, now_ms=f.now_ms)
            routing = router.route(f.rate_quotes, f.sleeves, idle_cash_usd=f.idle_cash_usd, box_stress=leaked_tel.box_stress, now_ms=f.now_ms)  # type: ignore[arg-type]
            out.append({"now_ms": f.now_ms, "fusion": fusion, "capital_routing": routing})
        return out

    leaky_proof = prove_signal_fusion_causality(frames, split_index=2, evaluator=_leaky_evaluator)
    assert leaky_proof["causal_ok"] is False
    assert leaky_proof["prefix_sha256"] != leaky_proof["prefix_sha256_perturbed"]


def test_future_timestamps_fail_closed_with_causality_violation() -> None:
    brain = CrossEngineSignalFusionBrain()
    future_sig = DeskSignal("carry_basis", "CARRY", "BTC", "LONG", D("0.5"), D("0.8"), D("10"), T0 + 1)
    with pytest.raises(CausalityViolationError):
        brain.fuse((future_sig,), _calm_telemetry(), now_ms=T0)

    future_box_tel = replace(
        _calm_telemetry(),
        box_stress=BoxStressTelemetry(D("4.85"), D("4.50"), T0 + 5_000),
    )
    with pytest.raises(CausalityViolationError):
        brain.fuse((), future_box_tel, now_ms=T0)


# ---------------------------------------------------------------------------
# 8. Fail-Closed Handling (Missing, Stale, Float, Bool, NaN, sNaN, Inf)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_val",
    [
        0.5,             # raw Python float
        True,            # bool (subclass of int!)
        False,           # bool
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "NaN",
        "inf",
        "",
        None,
    ],
)
def test_fail_closed_on_float_bool_nan_snan_inf_and_empty(bad_val: Any) -> None:
    brain = CrossEngineSignalFusionBrain()
    sig = DeskSignal("carry_basis", "CARRY", "BTC", "LONG", bad_val, D("0.8"), D("10"), T0 - 1_000)
    with pytest.raises(SignalFusionValidationError):
        brain.fuse((sig,), _calm_telemetry(), now_ms=T0)

    router = RateMapCapitalRouter()
    with pytest.raises(SignalFusionValidationError):
        router.route(_base_rate_quotes(), (), idle_cash_usd=bad_val, box_stress=BoxStressTelemetry(D("4.85"), D("4.50"), T0 - 1_000), now_ms=T0)


def test_fail_closed_on_missing_or_stale_telemetry_and_bool_timestamps() -> None:
    brain = CrossEngineSignalFusionBrain()
    sig = DeskSignal("carry_basis", "CARRY", "BTC", "LONG", D("0.5"), D("0.8"), D("10"), T0 - 1_000)

    # Missing required telemetry sections
    with pytest.raises(SignalFusionValidationError):
        brain.fuse((sig,), CrossDeskTelemetry(box_stress=None, btc_regime=_calm_telemetry().btc_regime, session=_calm_telemetry().session), now_ms=T0)
    with pytest.raises(SignalFusionValidationError):
        brain.fuse((sig,), CrossDeskTelemetry(box_stress=_calm_telemetry().box_stress, btc_regime=None, session=_calm_telemetry().session), now_ms=T0)
    with pytest.raises(SignalFusionValidationError):
        brain.fuse((sig,), CrossDeskTelemetry(box_stress=_calm_telemetry().box_stress, btc_regime=_calm_telemetry().btc_regime, session=None), now_ms=T0)

    # Stale telemetry (> 1h default)
    stale_tel = replace(_calm_telemetry(), box_stress=BoxStressTelemetry(D("4.85"), D("4.50"), T0 - 4_000_000))
    with pytest.raises(SignalFusionValidationError) as exc_info:
        brain.fuse((sig,), stale_tel, now_ms=T0)
    assert exc_info.value.code == "STALE_TELEMETRY"

    # Stale signal
    stale_sig = DeskSignal("carry_basis", "CARRY", "BTC", "LONG", D("0.5"), D("0.8"), D("10"), T0 - 4_000_000)
    with pytest.raises(SignalFusionValidationError) as exc_info2:
        brain.fuse((stale_sig,), _calm_telemetry(), now_ms=T0)
    assert exc_info2.value.code == "STALE_TELEMETRY"

    # Bool timestamps rejected
    with pytest.raises(SignalFusionValidationError):
        brain.fuse((sig,), _calm_telemetry(), now_ms=True)  # type: ignore[arg-type]

    # Direction/score sign mismatch rejected
    mismatch_sig = DeskSignal("carry_basis", "CARRY", "BTC", "LONG", D("-0.5"), D("0.8"), D("10"), T0 - 1_000)
    with pytest.raises(SignalFusionValidationError) as exc_info3:
        brain.fuse((mismatch_sig,), _calm_telemetry(), now_ms=T0)
    assert exc_info3.value.code == "DIRECTION_SCORE_MISMATCH"


# ---------------------------------------------------------------------------
# 9. Viewer-Safe Zero-Secret Snapshot, Tamper Detection & Atomic CLI
# ---------------------------------------------------------------------------


def test_viewer_safe_snapshot_integrity_zero_floats_zero_secrets_and_tamper_detection() -> None:
    bundle = build_offline_sample_bundle(T0)
    frames = tuple(
        FusionTimelineFrame(
            now_ms=b["now_ms"],
            signals=b["signals"],
            telemetry=b["telemetry"],
            rate_quotes=b["rate_quotes"],
            sleeves=b["sleeves"],
            idle_cash_usd=b["idle_cash_usd"],
        )
        for b in (build_offline_sample_bundle(T0), build_offline_sample_bundle(T0 + 60_000))
    )
    proof = prove_signal_fusion_causality(frames, split_index=1)
    snap = build_cross_engine_fusion_snapshot(
        signals=bundle["signals"],
        telemetry=bundle["telemetry"],
        rate_quotes=bundle["rate_quotes"],
        sleeves=bundle["sleeves"],
        idle_cash_usd=bundle["idle_cash_usd"],
        now_ms=T0,
        causality_proof=proof,
    )
    assert snap["schema"] == "apex.cross_engine_signal_fusion.v1"
    assert snap["target_terminal_version"] == "v21.12.0"
    assert snap["viewer_safe"] is True
    assert verify_cross_engine_fusion_snapshot(snap) is True

    # Round-trip JSON contains ZERO Python floats anywhere
    roundtrip = json.loads(json.dumps(snap))
    assert_viewer_safe_payload(roundtrip)

    # Tampering invalidates SHA-256 verification
    tampered = copy.deepcopy(snap)
    tampered["summary"]["total_financed_borrow_usd"] = "999999"
    assert verify_cross_engine_fusion_snapshot(tampered) is False

    # Viewer-safety scanner blocks URLs, raw 0x addresses, secret keys, Bearer tokens, raw floats, base58 wallets
    bad_payloads = [
        {"note": "https://rpc.example.com/v2/secret"},
        {"note": "wss://stream.example.com/ws"},
        {"wallet": "0x1234567890abcdef1234567890abcdef12345678"},
        {"api_key": "abc"},
        {"note": "Bearer supersecrettoken123456"},
        {"note": "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"},
        {"val": 1.25},
    ]
    for bad in bad_payloads:
        with pytest.raises(ViewerSafetyError):
            assert_viewer_safe_payload(bad)


def test_cli_offline_sample_writes_verified_atomic_snapshot(tmp_path: Path) -> None:
    out_file = tmp_path / "fusion_snapshot.json"
    rc = csf.main(["--offline-sample", "--prove-causality", "--out", str(out_file)])
    assert rc == 0
    assert out_file.is_file()
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert verify_cross_engine_fusion_snapshot(loaded) is True
    assert loaded["causality_proof"]["causal_ok"] is True
    assert loaded["summary"]["drift_executed_count"] == 0
    assert loaded["summary"]["risk_reductions_blocked_count"] == 0
