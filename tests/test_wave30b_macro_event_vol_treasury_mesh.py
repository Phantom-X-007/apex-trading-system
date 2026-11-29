"""Comprehensive offline tests for Wave 30-B Cross-Asset Macro x Prediction x Weather x Options x Treasury-Box Mesh."""
from __future__ import annotations

import ast
import json
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import macro_event_vol_treasury_mesh as mesh
from apex import options_hedger_engine as opt_eng
from apex import prediction_arb_engine as pred_eng
from apex import treasury_yield_engine as treas_eng
from apex.rates.usd_rate_map import BoxSpreadQuote, OptionLegQuote as RateLegQuote, RateQuote
from apex.replay_harness import prove_causality as harness_prove_causality
from apex.strategies import macro_cross_asset_alpha as mca
from apex.strategies import mt5_macro_fx_commodities_engine as mt5_eng
from apex.weather_markets import EnsembleModelForecast, WeatherBucketQuote, WeatherMarketSpec

NOW = mesh.SAMPLE_NOW_MS
HOUR = 3_600_000
DAY = 24 * HOUR


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pred_quote(
    *,
    market_id: str = "fomc-rate-1",
    event_group: str = "fomc-rate-decision",
    outcome_label: str = "fed 25bp hike",
    yes_bid: str = "0.08",
    yes_ask: str = "0.10",
    ts_ms: int = NOW - 1_000,
    resolution_ts_ms: int = NOW + 2 * DAY,
) -> pred_eng.BinaryOutcomeQuote:
    yb, ya = D(yes_bid), D(yes_ask)
    nb = max(D("0.01"), D("1") - ya - D("0.02"))
    na = min(D("0.99"), D("1") - yb)
    return pred_eng.BinaryOutcomeQuote(
        market_id=market_id,
        event_group=event_group,
        outcome_label=outcome_label,
        venue="polymarket",
        yes_bid=yb,
        yes_ask=ya,
        no_bid=nb,
        no_ask=na,
        depth_usd=D("50000"),
        resolution_ts_ms=resolution_ts_ms,
        ts_ms=ts_ms,
        resolution_source="federal-reserve-release",
    )


def _weather_market_and_forecasts(
    *,
    extreme_hot: bool = False,
    now_ms: int = NOW,
) -> tuple[WeatherMarketSpec, tuple[EnsembleModelForecast, ...]]:
    buckets = (
        WeatherBucketQuote(
            bucket_id="lt_65",
            venue="polymarket",
            lower_bound=None,
            upper_bound=D("65"),
            yes_ask=D("0.10"),
            no_ask=D("0.92"),
            yes_liquidity_usd=D("500"),
            no_liquidity_usd=D("500"),
            yes_fee=D("0.01"),
            no_fee=D("0.01"),
            quote_ts_ms=now_ms - 5_000,
        ),
        WeatherBucketQuote(
            bucket_id="65_to_80",
            venue="polymarket",
            lower_bound=D("65"),
            upper_bound=D("80"),
            yes_ask=D("0.75"),
            no_ask=D("0.27"),
            yes_liquidity_usd=D("1000"),
            no_liquidity_usd=D("1000"),
            yes_fee=D("0.01"),
            no_fee=D("0.01"),
            quote_ts_ms=now_ms - 5_000,
        ),
        WeatherBucketQuote(
            bucket_id="ge_80",
            venue="polymarket",
            lower_bound=D("80"),
            upper_bound=None,
            yes_ask=D("0.15"),
            no_ask=D("0.87"),
            yes_liquidity_usd=D("700"),
            no_liquidity_usd=D("700"),
            yes_fee=D("0.01"),
            no_fee=D("0.01"),
            quote_ts_ms=now_ms - 5_000,
        ),
    )
    mkt = WeatherMarketSpec(
        market_id="KNYC_TMAX_W30B",
        station_id="KNYC",
        metric="TMAX_F",
        venue="polymarket",
        target_date_utc="2026-11-29",
        settlement_ts_ms=now_ms + 12 * HOUR,
        buckets=buckets,
    )
    if extreme_hot:
        # 50% of ensemble members exceed 80F extreme tail bucket
        members = tuple(D("83") if i < 10 else D("73") for i in range(20))
    else:
        # 90% centered in mild 65-80F bucket, 5% in each tail
        members = (D("62"),) + tuple(D("72") for _ in range(18)) + (D("82"),)
    fc = EnsembleModelForecast(
        model_name="NOAA_GFS",
        station_id="KNYC",
        metric="TMAX_F",
        forecast_run_utc="2026-11-29T06:00:00Z",
        target_date_utc="2026-11-29",
        member_values=members,
        weight=D("1"),
        forecast_available_ts_ms=now_ms - HOUR,
    )
    return mkt, (fc,)


def _treasury_venues(now_ms: int = NOW) -> tuple[treas_eng.YieldVenue, ...]:
    return (
        treas_eng.YieldVenue(
            "cash_t0", "Custody cash", "USDC", treas_eng.T0,
            D("600000.00"), D("0.00"), D("0"), D("0"), D("100"), 0, D("0"), ts_ms=now_ms - 1_000,
        ),
        treas_eng.YieldVenue(
            "tbill_24h", "Tokenized T-Bills", "USYC", "T24_DAY",
            D("400000.00"), D("4.20"), D("0"), D("20"), D("60"), 86_400, D("1"), ts_ms=now_ms - 1_000,
        ),
    )


def _options_book_inputs(now_ms: int = NOW):
    legs = (
        opt_eng.OptionPositionLeg(
            leg_id="btc-short-c100k",
            underlying="BTC",
            option_type="CALL",
            strike=D("100000"),
            expiry_ms=now_ms + 7 * DAY,
            contracts=D("-8"),
            contract_multiplier=D("1"),
            iv=D("0.60"),
            underlying_spot=D("100000"),
            rate=D("0.04"),
            carry_yield=D("0.01"),
            mark_price_usd=D("3200"),
            timestamp_ms=now_ms - 1_000,
        ),
        opt_eng.OptionPositionLeg(
            leg_id="btc-short-p100k",
            underlying="BTC",
            option_type="PUT",
            strike=D("100000"),
            expiry_ms=now_ms + 7 * DAY,
            contracts=D("-8"),
            contract_multiplier=D("1"),
            iv=D("0.60"),
            underlying_spot=D("100000"),
            rate=D("0.04"),
            carry_yield=D("0.01"),
            mark_price_usd=D("3100"),
            timestamp_ms=now_ms - 1_000,
        ),
    )
    perps = (
        opt_eng.PerpDeltaLeg(
            leg_id="btc-perp",
            underlying="BTC",
            quantity=D("1.2"),
            mark_price=D("100000"),
            timestamp_ms=now_ms - 1_000,
        ),
    )
    instruments = (
        opt_eng.HedgeInstrument(
            underlying="BTC",
            lot_size=D("0.001"),
            taker_fee_bps=D("4.5"),
            slippage_bps=D("2"),
            mark_price=D("100000"),
            timestamp_ms=now_ms - 1_000,
        ),
    )
    return legs, perps, instruments


def _sample_macro_regime_df() -> pd.DataFrame:
    idx = pd.date_range("2026-11-28 00:00:00", periods=12, freq="h")
    return pd.DataFrame(
        {
            "macro_score": np.linspace(0.2, 0.5, 12),
            "regime": [mca.REGIME_RISK_ON] * 12,
            "risk_scale": np.full(12, 0.80),
        },
        index=idx,
    )


def _spx_box_quote(*, box_price_target: str, exercise_style: str = "EUROPEAN", now_ms: int = NOW) -> BoxSpreadQuote:
    # K1=5500, K2=6000 -> width=500. Mid = C1 - P1 - C2 + P2.
    # Choose C1=500, P1=100, C2=100, P2 = box_price_target - 300 so mid == box_price_target!
    p2_mid = D(box_price_target) - D("300")
    spread = D("0.05")
    return BoxSpreadQuote(
        quote_id="spx_box_3m",
        venue="cboe_spx",
        underlying="SPX",
        tenor_label="3m",
        dte_days=D("90"),
        k1=D("5500"),
        k2=D("6000"),
        call_k1=RateLegQuote(strike=D("5500"), option_type="CALL", bid=D("500") - spread, ask=D("500") + spread, exercise_style=exercise_style, fee_per_unit=D("0.01"), ts_ms=now_ms - 2_000),
        put_k1=RateLegQuote(strike=D("5500"), option_type="PUT", bid=D("100") - spread, ask=D("100") + spread, exercise_style=exercise_style, fee_per_unit=D("0.01"), ts_ms=now_ms - 2_000),
        call_k2=RateLegQuote(strike=D("6000"), option_type="CALL", bid=D("100") - spread, ask=D("100") + spread, exercise_style=exercise_style, fee_per_unit=D("0.01"), ts_ms=now_ms - 2_000),
        put_k2=RateLegQuote(strike=D("6000"), option_type="PUT", bid=p2_mid - spread, ask=p2_mid + spread, exercise_style=exercise_style, fee_per_unit=D("0.01"), ts_ms=now_ms - 2_000),
        exercise_style=exercise_style,
        settlement_type="CASH",
        settlement_currency="USD",
        is_linear=True,
        contract_multiplier=D("100"),
        available_notional_usd=D("5000000"),
        ts_ms=now_ms - 2_000,
    )


# ---------------------------------------------------------------------------
# 1. Constitutional Lane A & AST Purity Audit
# ---------------------------------------------------------------------------


def test_mesh_constitutional_flags_and_zero_live_imports() -> None:
    assert mesh.PAPER_SHADOW_ONLY is True
    assert mesh.LIVE_ORDER_CAPABLE is False
    assert mesh.MT5_DEMO_ONLY is True
    assert mesh.LIVE_MT5_FORBIDDEN is True
    assert mesh.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mesh.SCHEMA == "apex.macro_event_vol_treasury_mesh.v1"

    src = Path(mesh.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for mod in imported:
        assert not mod.startswith("apex.live"), f"Forbidden apex.live import: {mod}"
        assert mod.split(".")[0] not in {
            "MetaTrader5", "ccxt", "web3", "eth_account", "requests", "urllib",
            "httpx", "aiohttp", "socket", "subprocess", "time", "datetime",
        }, f"Forbidden runtime/network/wallclock import: {mod}"


# ---------------------------------------------------------------------------
# 2. Pre-Event High-Entropy Tail-Hedge Lock + Short-Vol Pause + MT5 De-Risking
# ---------------------------------------------------------------------------


def test_pre_event_high_entropy_activates_tail_hedge_pauses_vrp_and_derisks_mt5() -> None:
    fomc_50_50 = _pred_quote(yes_bid="0.48", yes_ask="0.52")
    wx_pair = _weather_market_and_forecasts(extreme_hot=True)
    legs, perps, instruments = _options_book_inputs()
    macro_df = _sample_macro_regime_df()
    vc = mesh.VolRegimeContext(
        prior_iv_pct=D("65"),
        current_iv_pct=D("72"),
        realized_vol_pct=D("45"),
        btc_above_ma200=True,
        ma200_rising=True,
        ts_ms=NOW - 1_000,
    )
    snap = mesh.build_macro_event_vol_treasury_mesh_snapshot(
        now_ms=NOW,
        prediction_quotes=(fomc_50_50,),
        weather_markets_with_forecasts=(wx_pair,),
        treasury_venues=_treasury_venues(),
        box_mid_apr_pct=D("4.55"),
        box_lend_apr_pct=D("4.48"),
        tbill_benchmark_apr_pct=D("4.20"),
        sofr_apr_pct=D("4.30"),
        option_legs=legs,
        perp_legs=perps,
        hedge_instruments=instruments,
        vol_context=vc,
        macro_regime_df=macro_df,
        yield_diff_bp=D("80"),
        weekday_utc=mt5_eng.TRIPLE_SWAP_WEEKDAY,
    )
    assert mesh.verify_macro_event_vol_treasury_mesh_snapshot(snap)
    s = snap["summary"]
    assert s["telemetry_valid"] is True
    assert D(s["event_entropy_score"]) >= D("0.75")
    assert s["pre_event_tail_alert"] is True
    assert s["central_bank_shock_active"] is True
    assert D(s["weather_extreme_tail_prob"]) == D("0.5")

    # Options hedger locks OTM tail hedges, tightens band to 0.5x, pauses short-vol VRP
    assert s["otm_tail_hedge_locked"] is True
    assert s["short_vol_vrp_paused"] is True
    assert s["vrp_wing_hedged_reenabled"] is False
    assert s["vrp_status"] == "PAUSED_PRE_EVENT_TAIL_ALERT"
    assert snap["options_vrp"]["effective_defcon"] == opt_eng.DEFCON_2_SEVERE
    assert snap["options_vrp"]["new_short_gamma_allowed"] is False
    assert D(snap["options_vrp"]["options_book_overlay"]["band_multiplier"]) == D("0.5")
    assert D(snap["options_vrp"]["otm_tail_hedge_budget_usd"]) > D("0")

    # Macro & MT5 demo sessions and triple-swap scale down ahead of central-bank shock
    assert D(s["macro_mesh_multiplier"]) <= D("0.5")
    assert D(snap["macro_mt5"]["macro_regime_df_summary"]["latest_conditioned_risk_scale"]) <= D("0.41")
    assert D(s["mt5_s1_session_scale"]) == D("0.25")
    assert D(s["mt5_s2_session_scale"]) == D("0.25")
    assert D(s["mt5_cfd_triple_swap_scale"]) == D("0")
    assert s["mt5_regime_tag"] == "PRE_EVENT_CENTRAL_BANK_DERISK"

    # Gate blocks new short-vol VRP & MT5 triple-swap entries
    assert mesh.evaluate_mesh_action_gate(snap, intent="OPEN_SHORT_VOL_VRP")["allowed"] is False
    assert mesh.evaluate_mesh_action_gate(snap, intent="OPEN_MT5_TRIPLE_SWAP", venue="mt5")["allowed"] is False


# ---------------------------------------------------------------------------
# 3. Post-Event Vol Collapse VRP Re-Enable & Calm High-Carry MT5 Scale-Up
# ---------------------------------------------------------------------------


def test_post_event_vol_collapse_reenables_wing_hedged_vrp_and_calm_carry_scales_up() -> None:
    settled_calm = _pred_quote(yes_bid="0.03", yes_ask="0.05")
    wx_calm = _weather_market_and_forecasts(extreme_hot=False)
    legs, perps, instruments = _options_book_inputs()
    vc_collapse = mesh.VolRegimeContext(
        prior_iv_pct=D("76"),
        current_iv_pct=D("54"),
        realized_vol_pct=D("40"),
        btc_above_ma200=True,
        ma200_rising=True,
        ts_ms=NOW - 1_000,
    )
    snap = mesh.build_macro_event_vol_treasury_mesh_snapshot(
        now_ms=NOW,
        prediction_quotes=(settled_calm,),
        weather_markets_with_forecasts=(wx_calm,),
        treasury_venues=_treasury_venues(),
        box_mid_apr_pct=D("4.50"),
        box_lend_apr_pct=D("4.44"),
        tbill_benchmark_apr_pct=D("4.20"),
        sofr_apr_pct=D("4.30"),
        option_legs=legs,
        perp_legs=perps,
        hedge_instruments=instruments,
        vol_context=vc_collapse,
        macro_regime_df=_sample_macro_regime_df(),
        yield_diff_bp=D("120"),
        weekday_utc=mt5_eng.TRIPLE_SWAP_WEEKDAY,
    )
    assert mesh.verify_macro_event_vol_treasury_mesh_snapshot(snap)
    s = snap["summary"]
    assert s["telemetry_valid"] is True
    assert s["pre_event_tail_alert"] is False
    assert s["otm_tail_hedge_locked"] is False
    assert s["short_vol_vrp_paused"] is False
    assert s["vrp_wing_hedged_reenabled"] is True
    assert s["vrp_status"] == "REENABLED_POST_EVENT_VOL_COLLAPSE_WING_HEDGED"
    assert snap["options_vrp"]["vol_regime"]["vol_collapse_detected"] is True
    assert D(snap["options_vrp"]["vrp_catbond_vol_target_scale"]) == D("0.5")
    assert D(snap["options_vrp"]["otm_tail_hedge_target_wing_delta"]) == D("0.12")

    # Calm high-carry regime scales UP MT5 demo S1/S2 & Wednesday triple-swap
    assert D(s["mt5_s1_session_scale"]) > D("1.0")
    assert D(s["mt5_s2_session_scale"]) > D("1.0")
    assert D(s["mt5_cfd_triple_swap_scale"]) > D(s["mt5_s1_session_scale"])
    assert s["mt5_regime_tag"] == "CALM_HIGH_CARRY_SCALE_UP"
    assert snap["macro_mt5"]["mt5_demo_conditioning"]["swap_nights"] == 3

    # Gate permits wing-hedged VRP and MT5 demo entries
    assert mesh.evaluate_mesh_action_gate(snap, intent="OPEN_SHORT_VOL_VRP")["allowed"] is True
    assert mesh.evaluate_mesh_action_gate(snap, intent="OPEN_MT5_S1_S2", venue="mt5")["allowed"] is True
    assert mesh.evaluate_mesh_action_gate(snap, intent="OPEN_MT5_TRIPLE_SWAP", venue="mt5")["allowed"] is True


# ---------------------------------------------------------------------------
# 4. Treasury <-> R1 Box Spread Yield Arbitrage Link & Stress (>= 100 bp)
# ---------------------------------------------------------------------------


def test_treasury_vs_r1_box_spread_exact_pickup_and_100bp_stress_deleveraging() -> None:
    # Build real European SPX box quotes with box mid ~5.38% vs 4.20% T-bill -> ~118 bp >= 100 bp stress!
    # 500 / box_price - 1 = 0.0538 * (90/365) = 0.01326575 -> box_price = 500 / 1.01326575 = 493.4540
    stressed_box = _spx_box_quote(box_price_target="493.45")
    tbill_quote = RateQuote(
        quote_id="tbill_3m",
        category="TRADFI_BENCHMARK",
        venue="us_treasury",
        instrument="TBILL_3M",
        tenor_label="3m",
        lend_apr_pct=D("4.20"),
        is_tbill_benchmark=True,
        available_liquidity_usd=D("50000000"),
        ts_ms=NOW - 5_000,
    )
    sofr_quote = RateQuote(
        quote_id="sofr_on",
        category="TRADFI_BENCHMARK",
        venue="ny_fed",
        instrument="SOFR",
        tenor_label="overnight",
        lend_apr_pct=D("4.30"),
        available_liquidity_usd=D("50000000"),
        ts_ms=NOW - 5_000,
    )
    calm_pred = _pred_quote(yes_bid="0.05", yes_ask="0.07")
    vc = mesh.VolRegimeContext(
        prior_iv_pct=D("60"), current_iv_pct=D("50"), realized_vol_pct=D("40"),
        btc_above_ma200=True, ma200_rising=True, ts_ms=NOW - 1_000,
    )
    snap_stress = mesh.build_macro_event_vol_treasury_mesh_snapshot(
        now_ms=NOW,
        prediction_quotes=(calm_pred,),
        treasury_venues=_treasury_venues(),
        box_quotes=(stressed_box,),
        rate_quotes=(tbill_quote, sofr_quote),
        vol_context=vc,
    )
    assert mesh.verify_macro_event_vol_treasury_mesh_snapshot(snap_stress)
    s = snap_stress["summary"]
    tr = snap_stress["treasury_box"]
    assert s["telemetry_valid"] is True
    assert D(s["box_over_tbill_bp"]) >= D("100")
    assert s["r1_box_stress_regime"] == "STRESS"
    assert s["r1_box_stress_triggered"] is True
    assert D(s["r1_deleverage_multiplier"]) == D("0.5")
    assert D(s["net_treasury_vs_box_bp"]) > D("0")
    assert tr["lend_into_box_spike"] is True
    assert tr["allow_new_borrowing"] is False
    assert D(tr["min_t0_reserve_pct"]) == D("80")
    assert D(tr["max_t7_pct"]) == D("0")
    assert s["short_vol_vrp_paused"] is True
    assert s["vrp_status"] == "PAUSED_R1_BOX_STRESS"
    assert mesh.evaluate_mesh_action_gate(snap_stress, intent="BORROW_R1_BOX")["allowed"] is False

    # Crisis level (>= 130 bp) escalates to DEFCON_1_EMERGENCY, 0.25x mult, 100% T0 floor, unwind flags!
    legs, perps, instruments = _options_book_inputs()
    snap_crisis = mesh.build_macro_event_vol_treasury_mesh_snapshot(
        now_ms=NOW,
        prediction_quotes=(calm_pred,),
        treasury_venues=_treasury_venues(),
        box_mid_apr_pct=D("5.65"),
        box_lend_apr_pct=D("5.55"),
        tbill_benchmark_apr_pct=D("4.20"),
        option_legs=legs,
        perp_legs=perps,
        hedge_instruments=instruments,
        vol_context=vc,
    )
    assert snap_crisis["summary"]["r1_box_stress_regime"] == "CRISIS"
    assert D(snap_crisis["summary"]["box_over_tbill_bp"]) == D("145")
    assert D(snap_crisis["summary"]["net_treasury_vs_box_bp"]) == D("135")
    assert D(snap_crisis["summary"]["r1_deleverage_multiplier"]) == D("0.25")
    assert D(snap_crisis["treasury_box"]["min_t0_reserve_pct"]) == D("100")
    assert snap_crisis["options_vrp"]["effective_defcon"] == opt_eng.DEFCON_1_EMERGENCY
    assert snap_crisis["options_vrp"]["options_book_overlay"]["unwind_flag_count"] == 2

    # American-style option box is rejected fail-closed!
    american_box = _spx_box_quote(box_price_target="494.50", exercise_style="AMERICAN")
    snap_am = mesh.build_macro_event_vol_treasury_mesh_snapshot(
        now_ms=NOW,
        prediction_quotes=(calm_pred,),
        treasury_venues=_treasury_venues(),
        box_quotes=(american_box,),
        rate_quotes=(tbill_quote,),
    )
    assert snap_am["summary"]["telemetry_valid"] is False
    assert snap_am["summary"]["r1_box_stress_triggered"] is True
    assert any("AMERICAN_OPTION_ASSIGNMENT_RISK" in r for r in snap_am["summary"]["fail_closed_reasons"])


# ---------------------------------------------------------------------------
# 5. MT5 Live-Account Hard-Block Governance
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "server", "live"),
    [
        ("REAL", "ICMarketsSC-Demo01", False),
        ("LIVE", "ICMarketsSC-Demo01", False),
        ("CONTEST", "ICMarketsSC-Demo01", False),
        (2, "ICMarketsSC-Demo01", False),
        (1, "ICMarketsSC-Demo01", False),
        (True, "ICMarketsSC-Demo01", False),
        ("DEMO", "ICMarketsSC-Live01", False),
        ("DEMO", "ICMarkets-Real01", False),
        ("DEMO", "SomeBroker-Demo01", False),
        ("DEMO", "ICMarketsSC-Demo01", True),
    ],
)
def test_mt5_live_account_hard_blocked_everywhere(mode, server, live) -> None:
    frame = mesh.build_offline_sample_mesh_timeline()[0]
    with pytest.raises((mesh.MeshLiveMt5BlockedError, PermissionError)):
        mesh.build_macro_event_vol_treasury_mesh_snapshot(
            **frame, mt5_account_mode=mode, mt5_server=server, live=live,
        )
    with pytest.raises(PermissionError):
        mt5_eng.condition_mt5_demo_sessions_and_triple_swap(
            event_entropy_score=D("0.20"),
            account_mode=mode,
            server=server,
            live=live,
        )
    calm_snap = mesh.build_offline_sample_snapshot()
    with pytest.raises((mesh.MeshLiveMt5BlockedError, PermissionError)):
        mesh.evaluate_mesh_action_gate(
            calm_snap, intent="OPEN_MT5_S1_S2", venue="mt5",
            mt5_account_mode=mode, mt5_server=server, live=live,
        )


def test_mt5_demo_integer_mode_zero_accepted() -> None:
    frame = mesh.build_offline_sample_mesh_timeline()[0]
    snap = mesh.build_macro_event_vol_treasury_mesh_snapshot(
        **frame, mt5_account_mode=0, mt5_server="ICMarketsEU-Demo02", live=False,
    )
    assert mesh.verify_macro_event_vol_treasury_mesh_snapshot(snap)
    assert snap["macro_mt5"]["mt5_demo_governance"]["demo_verified"] is True


# ---------------------------------------------------------------------------
# 6. reduce_only / HALT / FLATTEN Exemption (NEVER Blocked!)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action_mode", ["REDUCE_ONLY", "HALT", "FLATTEN"])
def test_reduce_only_halt_flatten_never_blocked_even_under_crisis_and_fail_closed(action_mode: str) -> None:
    # Construct worst-case: NaN quote (fail-closed) + crisis box spread + HALT/FLATTEN/REDUCE_ONLY
    bad_quote = replace(_pred_quote(), yes_ask=D("NaN"))
    snap = mesh.build_macro_event_vol_treasury_mesh_snapshot(
        now_ms=NOW,
        prediction_quotes=(bad_quote,),
        treasury_venues=_treasury_venues(),
        box_mid_apr_pct=D("5.80"),
        tbill_benchmark_apr_pct=D("4.20"),
        action_mode=action_mode,
    )
    assert snap["summary"]["telemetry_valid"] is False
    assert snap["summary"]["reduce_only_exempt"] is True
    assert snap["summary"]["halt_flatten_never_blocked"] is True
    assert snap["options_vrp"]["risk_reduction_verified_unblocked"] is True

    # ALL risk reductions MUST be allowed
    for red_intent in ("REDUCE_ONLY", "HALT", "FLATTEN", "CLOSE_SHORT_VOL", "LOCK_OTM_TAIL_HEDGE"):
        gate = mesh.evaluate_mesh_action_gate(snap, intent=red_intent)
        assert gate["allowed"] is True
        assert gate["risk_reduction_exempt"] is True

    # ALL new risk additions MUST be blocked
    for add_intent in ("OPEN_SHORT_VOL_VRP", "OPEN_MACRO_RISK", "OPEN_MT5_S1_S2", "OPEN_MT5_TRIPLE_SWAP", "BORROW_R1_BOX"):
        gate = mesh.evaluate_mesh_action_gate(snap, intent=add_intent)
        assert gate["allowed"] is False

    # Options hedger opt-in screen: closing a short is NEVER blocked, opening new short IS blocked
    close_res = opt_eng.screen_event_conditioned_option_trade(
        existing_contracts=D("-10"), trade_contracts=D("4"),
        defcon=opt_eng.DEFCON_1_EMERGENCY, pre_event_tail_alert=True,
        box_stress_regime="CRISIS", action_mode=action_mode,
    )
    assert close_res.allowed is True
    open_res = opt_eng.screen_event_conditioned_option_trade(
        existing_contracts=D("-10"), trade_contracts=D("-4"),
        defcon=opt_eng.DEFCON_5_CALM, pre_event_tail_alert=True,
        box_stress_regime="CRISIS", action_mode=action_mode,
    )
    assert open_res.allowed is False

    # Macro weights helper: reductions toward 0 allowed, additions blocked, flatten -> 0
    idx = pd.date_range("2026-11-28 00:00:00", periods=4, freq="h")
    cur_w = pd.DataFrame({"BTC": [0.04, 0.04, 0.04, 0.04], "ETH": [-0.04, -0.04, -0.04, -0.04]}, index=idx)
    tgt_reduce = pd.DataFrame({"BTC": [0.02, 0.02, 0.02, 0.02], "ETH": [-0.02, -0.02, -0.02, -0.02]}, index=idx)
    out_w = mca.apply_mesh_conditioning_to_weights(
        tgt_reduce, 1.0, current_weights=cur_w, action_mode=action_mode,
    )
    if action_mode == "FLATTEN":
        assert float(out_w.abs().max().max()) == 0.0
    else:
        assert float(out_w["BTC"].iloc[-1]) == pytest.approx(0.02)
        assert float(out_w["ETH"].iloc[-1]) == pytest.approx(-0.02)


# ---------------------------------------------------------------------------
# 7. NaN / Inf / Raw Float / Stale / Future Fail-Closed Across Every Pillar
# ---------------------------------------------------------------------------


def test_nan_stale_future_and_missing_telemetry_fail_closed() -> None:
    base = mesh.build_offline_sample_mesh_timeline()[0]

    cases = [
        # Stale prediction quote
        {**base, "prediction_quotes": (_pred_quote(ts_ms=NOW - 30_001),)},
        # NaN prediction quote
        {**base, "prediction_quotes": (replace(_pred_quote(), yes_ask=D("NaN")),)},
        # Future prediction quote
        {**base, "prediction_quotes": (_pred_quote(ts_ms=NOW + 1),)},
        # Stale weather observation (> 12h)
        {
            **base,
            "weather_observations": (
                mesh.WeatherTailObservation("KNYC", "TMAX_F", D("0.10"), D("0.20"), NOW - 13 * HOUR, NOW + DAY),
            ),
        },
        # NaN weather observation
        {
            **base,
            "weather_observations": (
                mesh.WeatherTailObservation("KNYC", "TMAX_F", D("NaN"), D("0.20"), NOW - HOUR, NOW + DAY),
            ),
        },
        # Raw float in box_mid_apr_pct
        {**base, "box_mid_apr_pct": 4.55},
        # Missing box_mid_apr_pct
        {**base, "box_mid_apr_pct": None, "box_lend_apr_pct": None},
        # Stale treasury venue (> 24h)
        {
            **base,
            "treasury_venues": (
                _treasury_venues()[0],
                replace(_treasury_venues()[1], ts_ms=NOW - DAY - 1),
            ),
        },
        # NaN / stale vol_context
        {
            **base,
            "vol_context": mesh.VolRegimeContext(
                prior_iv_pct=D("NaN"), current_iv_pct=D("50"), realized_vol_pct=D("40"), ts_ms=NOW - 1_000,
            ),
        },
        {
            **base,
            "vol_context": mesh.VolRegimeContext(
                prior_iv_pct=D("60"), current_iv_pct=D("50"), realized_vol_pct=D("40"), ts_ms=NOW - 400_000,
            ),
        },
        # Stale options leg
        {
            **base,
            "option_legs": (replace(_options_book_inputs()[0][0], timestamp_ms=NOW - 400_000),),
        },
    ]

    for idx, kwargs in enumerate(cases):
        snap = mesh.build_macro_event_vol_treasury_mesh_snapshot(**kwargs)
        assert mesh.verify_macro_event_vol_treasury_mesh_snapshot(snap), f"case {idx} invalid snapshot"
        assert snap["summary"]["telemetry_valid"] is False, f"case {idx} did not fail closed"
        assert snap["summary"]["mesh_status"] == "FAIL_CLOSED_DEFENSIVE"
        assert snap["summary"]["short_vol_vrp_paused"] is True, f"case {idx} failed to pause short-vol VRP"
        assert snap["summary"]["otm_tail_hedge_locked"] is True, f"case {idx} failed to lock OTM tail hedges"
        assert snap["summary"]["fail_closed_reasons"], f"case {idx} missing fail_closed_reasons"
        assert mesh.evaluate_mesh_action_gate(snap, intent="OPEN_SHORT_VOL_VRP")["allowed"] is False
        assert mesh.evaluate_mesh_action_gate(snap, intent="HALT")["allowed"] is True


# ---------------------------------------------------------------------------
# 8. Mandatory prefix_sha256 Causality Invariance & Negative Leaky Control
# ---------------------------------------------------------------------------


def test_prefix_sha256_causality_invariance_and_leaky_detection() -> None:
    timeline = mesh.build_offline_sample_mesh_timeline()
    digests = mesh.mesh_digest_series(timeline)
    assert len(digests) == 5
    assert len(set(digests)) == 5  # Each frame carries distinct regime state

    proof = mesh.prove_causality_prefix_sha256(timeline, seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert proof["cuts_checked"] == 4
    assert set(proof["prefix_sha256"].keys()) == {1, 2, 3, 4}

    # Verify negative control: a future-peeking function MUST fail immediately
    def leaky_signal(rows):
        base = mesh.mesh_digest_series(rows)
        return [base[-1]] * len(rows)

    leaky_proof = mesh.prove_causality_prefix_sha256(timeline, fn=leaky_signal, seed=42)
    assert leaky_proof["passed"] is False
    assert leaky_proof["offending_index"] == 0

    # Also prove compatibility with repo-wide apex.replay_harness.prove_causality
    harness_proof = harness_prove_causality(mesh.mesh_digest_series, timeline, cuts=[1, 2, 3])
    assert harness_proof["passed"] is True


# ---------------------------------------------------------------------------
# 9. Viewer Safety, Address Masking, Privacy Isolation & Tamper Detection
# ---------------------------------------------------------------------------


def test_viewer_safety_address_masking_privacy_isolation_and_tamper_detection() -> None:
    addr = "0x1234567890abcdef1234567890abcdef12345678"
    frame = mesh.build_offline_sample_mesh_timeline()[0]
    wx_with_addr = mesh.WeatherTailObservation(
        station_id="KNYC",
        metric="TMAX_F",
        extreme_tail_prob=D("0.08"),
        ensemble_entropy=D("0.20"),
        forecast_ts_ms=NOW - HOUR,
        settlement_ts_ms=NOW + DAY,
        label=f"oracle-{addr}",
    )
    snap = mesh.build_macro_event_vol_treasury_mesh_snapshot(
        **{**frame, "weather_observations": (wx_with_addr,)},
    )
    raw_json = json.dumps(snap, sort_keys=True, allow_nan=False)
    assert addr not in raw_json
    assert "0x1234...5678" in raw_json
    assert mesh.verify_macro_event_vol_treasury_mesh_snapshot(snap)

    # Tamper detection
    tampered = json.loads(raw_json)
    tampered["summary"]["pre_event_tail_alert"] = True
    assert mesh.verify_macro_event_vol_treasury_mesh_snapshot(tampered) is False

    # Forbidden secret / customer PII keys MUST raise without echoing
    secret_val = "TOP_SECRET_PRIVATE_VALUE_999"
    with pytest.raises(mesh.MeshPrivacyIsolationError) as exc_info:
        mesh.build_macro_event_vol_treasury_mesh_snapshot(
            **{**frame, "weather_observations": ({"station_id": "KNYC", "private_key": secret_val},)},
        )
    assert secret_val not in str(exc_info.value)

    with pytest.raises(mesh.MeshPrivacyIsolationError) as exc_info2:
        mesh.build_macro_event_vol_treasury_mesh_snapshot(
            **{**frame, "depeg_haircuts_pct_by_asset": {"customer_email": "alice@example.com"}},
        )
    assert "alice@example.com" not in str(exc_info2.value)


# ---------------------------------------------------------------------------
# 10. Direct Unit Tests of All 5 Opt-In Engine Cross-Hooks
# ---------------------------------------------------------------------------


def test_direct_opt_in_cross_hooks_on_all_five_engines() -> None:
    # 1. prediction_arb_engine hook
    q_fomc = _pred_quote(yes_bid="0.48", yes_ask="0.52")
    q_calm = _pred_quote(market_id="other-1", event_group="other-event", outcome_label="minor", yes_bid="0.02", yes_ask="0.04")
    ent_fomc = pred_eng.compute_prediction_event_entropy([q_fomc], now_ms=NOW)
    ent_calm = pred_eng.compute_prediction_event_entropy([q_calm], now_ms=NOW)
    assert ent_fomc["central_bank_shock_active"] is True
    assert ent_fomc["weighted_event_entropy"] > ent_calm["weighted_event_entropy"]
    assert ent_calm["central_bank_shock_active"] is False

    # 2. options_hedger_engine hook
    legs, perps, instruments = _options_book_inputs()
    book = opt_eng.aggregate_options_book(legs, perps, now_ms=NOW)
    ov_alert = opt_eng.apply_event_risk_overlay_to_hedge_plan(
        book, now_ms=NOW, instruments=instruments,
        event_entropy_score=D("0.85"), pre_event_tail_alert=True,
    )
    assert ov_alert["otm_tail_hedge_lock"] is True
    assert ov_alert["pause_short_vol_vrp"] is True
    assert ov_alert["effective_defcon"] == opt_eng.DEFCON_2_SEVERE

    ov_collapse = opt_eng.apply_event_risk_overlay_to_hedge_plan(
        book, now_ms=NOW, instruments=instruments,
        event_entropy_score=D("0.20"), pre_event_tail_alert=False,
        vol_collapse_detected=True, box_stress_regime="NORMAL",
    )
    assert ov_collapse["otm_tail_hedge_lock"] is False
    assert ov_collapse["vrp_reenable_wing_hedged"] is True

    # 3. treasury_yield_engine hook
    tr_norm = treas_eng.evaluate_treasury_vs_box_spread(
        _treasury_venues(), NOW, box_mid_apr_pct=D("4.55"), box_lend_apr_pct=D("4.50"),
        tbill_benchmark_apr_pct=D("4.20"), sofr_apr_pct=D("4.30"),
    )
    assert tr_norm["box_over_tbill_bp"] == D("35")
    assert tr_norm["net_treasury_vs_box_bp"] == D("30")
    assert tr_norm["box_stress_triggered"] is False
    tr_stress = treas_eng.evaluate_treasury_vs_box_spread(
        _treasury_venues(), NOW, box_mid_apr_pct=D("5.25"), box_lend_apr_pct=D("5.15"),
        tbill_benchmark_apr_pct=D("4.20"),
    )
    assert tr_stress["box_over_tbill_bp"] == D("105")
    assert tr_stress["box_stress_triggered"] is True
    assert tr_stress["deleverage_multiplier"] == D("0.50")

    # 4. macro_cross_asset_alpha hook
    mdf = _sample_macro_regime_df()
    c_alert = mca.condition_macro_risk_scale_with_mesh(
        mdf, event_entropy_score=0.85, pre_event_tail_alert=True, yield_diff_bp=40.0,
    )
    c_calm = mca.condition_macro_risk_scale_with_mesh(
        mdf, event_entropy_score=0.15, pre_event_tail_alert=False, yield_diff_bp=120.0,
    )
    assert float(c_alert["conditioned_risk_scale"].iloc[-1]) < float(c_calm["conditioned_risk_scale"].iloc[-1])
    assert bool(c_alert["reduce_only_exempt"].all())

    # 5. mt5_macro_fx_commodities_engine hook
    mt5_shock = mt5_eng.condition_mt5_demo_sessions_and_triple_swap(
        event_entropy_score=D("0.88"), central_bank_shock_active=True,
        pre_event_tail_alert=True, yield_diff_bp=D("40"), weekday_utc=2,
    )
    mt5_calm = mt5_eng.condition_mt5_demo_sessions_and_triple_swap(
        event_entropy_score=D("0.15"), central_bank_shock_active=False,
        pre_event_tail_alert=False, yield_diff_bp=D("120"), weekday_utc=2,
    )
    assert D(mt5_shock["s1_session_scale"]) < D("0.50")
    assert D(mt5_shock["cfd_triple_swap_scale"]) == D("0")
    assert D(mt5_calm["s1_session_scale"]) > D("1.0")
    assert D(mt5_calm["cfd_triple_swap_scale"]) > D(mt5_calm["s1_session_scale"])
    assert mt5_shock["mt5_demo_only"] is True and mt5_shock["live_mt5_forbidden"] is True
