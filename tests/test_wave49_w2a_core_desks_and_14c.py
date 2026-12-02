"""Wave 49 (Squad S3, Wave 2A) Comprehensive Test Suite — Core Profit Desks & Section 14C Closure.

Covers:
  1. Section 14C Top-10 Complete Closure (`apex.strategies.w49_14c_closure_suite`):
     - `buy_the_breakers` (inv-141, unopened holdout 2024-01..2026-10 + forward recorder, ZERO dev peeking)
     - `absorb_gate` (Cluster 209 fresh-data causal absorption ratio)
     - `stop_throttle_regime_study` (4x ATR(20) + BTC-MA200 / Box-rate stress throttle vs 645/649 always-on)
     - `vol_premium_deribit` (half vol target, long-tail wing hedge, Deribit fee cap, calm-uptrend gate)
     - Maker-only post-only re-evaluators (`hour_season` #241, `lead_lag` C243, cost-rejected families)
     - `rotation_calm` spot-market identity guard (catches symbol/index swaps & price discontinuities)
     - `statarb_s20` holdout-control evaluator (fails closed if holdout controls omitted)
     - `holiday_fade` expanded 5-region calendar (US, HK, Korea, India, Middle East + provisional lunar guard)
     - VENUE 9-family re-triage on real `docs/idea_triage.csv`
     - Mandatory `prefix_sha256` causality proofs (prefix invariance + suffix mutation + leaky control catch)
  2. Core Profit Desks (`O1`–`O4`, `V1`, `R1–R3`, `S1–S3`, `G1–G3`):
     - `O1` standalone Solana (Kamino/MarginFi/Save/Drift) + EVM (Aave/Morpho/Euler/Spark) flash-loan shadow EV
     - `O2` two registered trials (`o2_front_run_magnet`, `o2_ride_chain`) + `O4` immediate self-defence veto
     - `O3` standalone Pyth/Chainlink deviation-threshold & heartbeat lag distribution + no-mid-fill net fill edge
     - `V1 roc_reset` all 3 universes (Binance crypto, HL xyz cluster-80 stand-in, IC Markets MT5 demo) + correlation check
     - `R1–R3` Rate Desk USD rate map, 4-leg rate arb, R3 <=50% equity cap, <2% auto-cut & box-spike gate
     - `S1–S3` Session Desk & `G1–G3` Ground-Truth Desk (24-site Landsat/ECOSTRESS/Sentinel-2 STAC, G2 on-chain, G3 queues)
  3. Public Historical Archive Fetcher (`apex.data.public_archive_fetcher`):
     - Bybit, OKX, Deribit, NOAA, STAC fetch & exact Decimal-string normalization, strict URL allowlist,
       timeout bounds, atomic writes, path traversal rejection, offline/unreachable `AWAITING_EXTERNAL_VENUE_DATA`.
  4. Cross-cutting Zero-Trust & Quant Invariants:
     - Zero raw Python floats in money/metric fields of every sealed `content_sha256` snapshot
     - Fail-closed validation on NaN / Inf / bool / float / missing / stale / future data
     - Pure Lane A flags (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`), zero `apex.live` imports.
"""
from __future__ import annotations

import ast
import json
import urllib.error
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import roc_reset as rr
from apex.data import public_archive_fetcher as fetcher
from apex.ground_truth import g1_g3_public_recorders as g1g3
from apex.ground_truth import thermal_and_onchain as gto
from apex.liq_desk import (
    APEX_SELF_DEFENCE_NO_HOLD,
    EVM_PROTOCOLS,
    O2_REGISTERED_TRIAL_IDS,
    SOLANA_PROTOCOLS,
    SUPPORTED_PROTOCOLS,
    O1LiquidatorValidationError,
    O1ShadowConfig,
    O2ControlEpisode,
    O3AnalyzerConfig,
    O3OracleLagValidationError,
    OracleLagObservation,
    UnderwaterLoanCandidate,
    build_offline_o1_sample_timeline,
    build_offline_o3_sample_timeline,
    build_offline_sample_timeline,
    compute_landing_win_probability,
    evaluate_liq_desk_snapshot,
    evaluate_o1_liquidator_shadow_snapshot,
    evaluate_o2_o4_sealed_snapshot,
    evaluate_o2_registered_trials,
    evaluate_o3_oracle_lag_snapshot,
    measure_oracle_lag_observation,
    prove_causality as prove_o2_o4_causality,
    prove_o1_causality,
    prove_o3_causality,
    score_liquidation_candidate,
    verify_liq_desk_snapshot,
    verify_o1_liquidator_shadow_snapshot,
    verify_o2_o4_sealed_snapshot,
    verify_o3_oracle_lag_snapshot,
)
from apex.rates import (
    AUTO_CUT_SPREAD_MIN_PCT,
    MAX_BORROW_TO_EQUITY_RATIO,
    AmericanOptionRejectedError,
    BoxSpreadQuote,
    OptionLegQuote,
    SleeveFinancingRequest,
    allocate_sleeve_financing,
    build_offline_sample_snapshot as build_rates_sample,
    build_rate_desk_full_sealed_snapshot,
    price_european_box_spread,
    verify_usd_rate_map_snapshot,
)
from apex.sessions import (
    build_session_desk_sealed_snapshot,
    run_s3_crypto_decomposition,
    verify_s2_prefix_causality,
    verify_session_desk_snapshot,
)
from apex.strategies import w49_14c_closure_suite as w49

D = Decimal
ROOT = Path(__file__).resolve().parents[1]
NOW_MS = 1_796_169_600_000  # 2026-12-02T00:00:00Z


def _assert_zero_floats(obj, path: str = "root") -> None:
    assert not isinstance(obj, float), f"raw float leaked at {path}: {obj!r}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            _assert_zero_floats(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_zero_floats(item, f"{path}[{idx}]")


# ===========================================================================
# Fixtures for Section 14C Closure Engines
# ===========================================================================


def _make_breaker_events() -> list[w49.BreakerShockEvent]:
    dates = [
        # 2 dev events (MUST be excluded — zero dev peeking!)
        "2023-06-15",
        "2023-11-20",
        # 12 unopened holdout events (2024-01-01..2026-10-31)
        "2024-02-10",
        "2024-04-14",
        "2024-06-18",
        "2024-08-05",
        "2024-10-01",
        "2025-01-20",
        "2025-03-04",
        "2025-05-12",
        "2025-08-19",
        "2025-11-02",
        "2026-02-15",
        "2026-07-08",
    ]
    out = []
    for idx, dt in enumerate(dates):
        out.append(
            w49.BreakerShockEvent(
                event_id=f"brk_{idx:02d}",
                event_date_iso=dt,
                btc_1h_ret=D("-0.032") - D(idx % 3) * D("0.005"),
                alt_shock_returns={
                    "SOL": D("-0.085") - D(idx % 2) * D("0.01"),
                    "AVAX": D("-0.072"),
                    "DOGE": D("-0.068"),
                    "ETH": D("-0.029"),
                    "BNB": D("-0.018"),
                    "TRX": D("-0.009"),
                },
                alt_trailing_vol_30d={
                    "SOL": D("0.055"),
                    "AVAX": D("0.060"),
                    "DOGE": D("0.075"),
                    "ETH": D("0.035"),
                    "BNB": D("0.032"),
                    "TRX": D("0.025"),
                },
                alt_forward_12h_ret={
                    "SOL": D("0.042"),
                    "AVAX": D("0.036"),
                    "DOGE": D("0.030"),
                    "ETH": D("0.008"),
                    "BNB": D("0.004"),
                    "TRX": D("-0.002"),
                },
                alt_funding_12h={c: D("0.0001") for c in ("SOL", "AVAX", "DOGE", "ETH", "BNB", "TRX")},
            )
        )
    return out


def _make_absorb_inputs(n: int = 50):
    d0 = date(2024, 12, 10)
    dates = [(d0 + timedelta(days=i)).isoformat() for i in range(n)]
    asset_rets = []
    short_w = []
    long_w = []
    fwd_s = []
    fwd_l = []
    for i in range(n):
        if i < 32:
            # Diverse / idiosyncratic regime
            r = [
                D("0.010") if i % 2 == 0 else D("-0.008"),
                D("-0.009") if i % 3 == 0 else D("0.011"),
                D("0.007") if i % 5 == 0 else D("-0.006"),
                D("-0.004") if i % 2 == 1 else D("0.008"),
            ]
        else:
            # High-absorption selloff regime: all 4 assets move identically together downward
            step = D("-0.025") if i % 2 == 0 else D("-0.012")
            r = [step, step * D("1.01"), step * D("0.99"), step * D("1.02")]
        asset_rets.append(r)
        short_w.append(D("-0.50"))
        long_w.append(D("0.50"))
        # Rebound squeezes shorts during high-absorption window
        fwd_s.append(D("0.045") if i >= 35 else D("-0.006"))
        fwd_l.append(D("0.005"))
    return dates, asset_rets, short_w, long_w, fwd_s, fwd_l


def _make_regime_bars(n: int = 60) -> list[w49.RegimeBar]:
    d0 = date(2025, 1, 1)
    bars: list[w49.RegimeBar] = []
    px = D("100")
    btc = D("90000")
    for i in range(n):
        if i < 40:
            # Calm uptrend with minor pullbacks (8% wobble that hits 10% fixed stop rarely or moderately)
            delta = D("1.012") if i % 4 != 3 else D("0.955")
            btc_delta = D("1.005")
            box_bp = D("38")
        elif i < 50:
            # Stress window: BTC drops below MA & box spikes >= 110 bp
            delta = D("0.985")
            btc_delta = D("0.960")
            box_bp = D("115") if i < 46 else D("140")
        else:
            delta = D("1.015")
            btc_delta = D("1.018")
            box_bp = D("42")
        new_px = (px * delta).quantize(D("0.01"))
        hi = max(px, new_px) * D("1.015")
        lo = min(px, new_px) * D("0.985")
        btc = (btc * btc_delta).quantize(D("0.01"))
        bars.append(
            w49.RegimeBar(
                date_iso=(d0 + timedelta(days=i)).isoformat(),
                open=px,
                high=hi.quantize(D("0.01")),
                low=lo.quantize(D("0.01")),
                close=new_px,
                btc_close=btc,
                box_spread_vs_tbill_bp=box_bp,
                raw_signal_weight=D("1.0"),
            )
        )
        px = new_px
    return bars


def _make_deribit_cycles() -> list[w49.DeribitOptionCycle]:
    d0 = date(2025, 1, 3)
    cycles = []
    # 7 calm cycles + 1 black-swan crash cycle (index 4) where wing hedge saves tail DD
    for i in range(8):
        entry = (d0 + timedelta(days=7 * i)).isoformat()
        expiry = (d0 + timedelta(days=7 * i + 7)).isoformat()
        crash = i == 4
        stress_gated = i == 5
        cycles.append(
            w49.DeribitOptionCycle(
                cycle_id=f"deribit_w{i:02d}",
                entry_date_iso=entry,
                expiry_date_iso=expiry,
                underlying_entry_px=D("90000"),
                underlying_expiry_px=D("68000") if crash else D("90800"),
                short_put_strike=D("84000"),
                short_put_bid=D("1250"),
                short_call_strike=D("96000"),
                short_call_bid=D("1150"),
                wing_put_strike=D("79000"),
                wing_put_ask=D("310"),
                wing_call_strike=D("101000"),
                wing_call_ask=D("260"),
                implied_vol_annual=D("0.55"),
                btc_above_ma200=not stress_gated,
                roc_reset_calm_ok=True,
                box_spread_vs_tbill_bp=D("125") if stress_gated else D("40"),
            )
        )
    return cycles


def _make_hourly_maker_bars(n: int = 72) -> list[w49.HourlyMakerBar]:
    bars = []
    px = D("100.00")
    for i in range(n):
        hr = i % 24
        btc_prev = D("0.012") if i % 9 == 0 else (D("-0.011") if i % 11 == 0 else D("0.001"))
        # Construct realistic bar drift + wick so post-only limit fills occur on realistic touches
        if hr in (21, 22):
            op = px
            lo = (op * D("0.9994")).quantize(D("0.0001"))  # touches -1 bp maker bid
            cl = (op * D("1.0007")).quantize(D("0.0001"))  # +7 bp drift (loses to 13 bp taker RT, wins on 3 bp maker RT)
            hi = (cl * D("1.0004")).quantize(D("0.0001"))
        elif btc_prev >= D("0.006"):
            op = px
            lo = (op * D("0.9993")).quantize(D("0.0001"))
            cl = (op * D("1.0008")).quantize(D("0.0001"))
            hi = (cl * D("1.0003")).quantize(D("0.0001"))
        elif btc_prev <= D("-0.006"):
            op = px
            hi = (op * D("1.0007")).quantize(D("0.0001"))
            cl = (op * D("0.9992")).quantize(D("0.0001"))
            lo = (cl * D("0.9997")).quantize(D("0.0001"))
        else:
            op = px
            hi = (op * D("1.0010")).quantize(D("0.0001"))
            lo = (op * D("0.9990")).quantize(D("0.0001"))
            cl = op
        bars.append(
            w49.HourlyMakerBar(
                ts_iso=f"2026-05-{1 + i // 24:02d}T{hr:02d}:00:00Z",
                hour_utc=hr,
                open=op,
                high=hi,
                low=lo,
                close=cl,
                btc_prev_1h_ret=btc_prev,
            )
        )
        px = cl
    return bars


# ===========================================================================
# 1. Section 14C Closure Suite Tests + Prefix Causality Proofs
# ===========================================================================


def test_w49_14c_buy_the_breakers_zero_dev_peeking_and_causality():
    events = _make_breaker_events()
    fwd_event = w49.BreakerShockEvent(
        event_id="brk_fwd_01",
        event_date_iso="2026-11-29",
        btc_1h_ret=D("-0.038"),
        alt_shock_returns=events[-1].alt_shock_returns,
        alt_trailing_vol_30d=events[-1].alt_trailing_vol_30d,
        alt_forward_12h_ret=events[-1].alt_forward_12h_ret,
        alt_funding_12h=events[-1].alt_funding_12h,
    )
    res = w49.evaluate_buy_the_breakers_holdout_and_forward(events, is_real_venue_data=False, forward_events=[fwd_event])
    _assert_zero_floats(res)
    assert res["dev_peeking_blocked"] is True
    assert res["dev_events_excluded_zero_peeking"] == 2
    assert res["holdout_event_count"] == 12
    assert res["forward_event_count"] == 1
    assert res["judged_event_count"] == 13
    # Synthetic fixture MUST NEVER be labeled REAL_DATA_VERIFIED
    assert res["verdict"] == w49.VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    # Verify dollar-neutral inverse weights: long bottom-third breakers (+0.50), short top-third holders (-0.50)
    w = w49.buy_the_breakers_weights(events[0].alt_shock_returns, events[0].alt_trailing_vol_30d)
    assert w["SOL"] > 0 and w["AVAX"] > 0
    assert w["BNB"] < 0 and w["TRX"] < 0
    assert abs(sum(w.values(), D("0"))) <= D("0.000005")
    # Real-data flag triggers honest VERIFIED / RECORDED_FAILURE classification
    res_real = w49.evaluate_buy_the_breakers_holdout_and_forward(events, is_real_venue_data=True)
    assert res_real["verdict"] in {w49.VERDICT_REAL_DATA_VERIFIED, w49.VERDICT_REAL_DATA_RECORDED_FAILURE}
    # Causality proof: prefix invariant + suffix changed + leaky negative control caught
    proof = w49.prove_buy_the_breakers_causality(events)
    assert proof["passed"] is True
    assert proof["prefix_equal"] is True
    assert proof["suffix_changed"] is True
    assert proof["leaky_control_caught"] is True


def test_w49_14c_absorb_gate_209_fresh_data_and_causality():
    dates, asset_rets, sw, lw, fwd_s, fwd_l = _make_absorb_inputs()
    res = w49.evaluate_absorb_gate_fresh_trial(
        dates, asset_rets, sw, lw, fwd_s, fwd_l,
        fresh_start_iso="2025-01-01",
        window=8,
        history_window=20,
        min_history=6,
        is_real_venue_data=True,
    )
    _assert_zero_floats(res)
    assert res["pre_fresh_bars_excluded"] == 22  # Dec 10..Dec 31 = 22 days excluded
    assert res["fresh_bars_evaluated"] == 28
    assert res["gated_days"] > 0
    assert res["gate_improved_book"] is True
    assert res["verdict"] == w49.VERDICT_REAL_DATA_VERIFIED
    # Exact Decimal absorption ratio: co-moving returns > diverse returns
    co_moving = [[D("-0.02"), D("-0.02"), D("-0.02")], [D("0.03"), D("0.03"), D("0.03")], [D("-0.01"), D("-0.01"), D("-0.01")]]
    assert w49.compute_absorption_ratio_decimal(co_moving) > D("0.99")
    proof = w49.prove_absorb_gate_causality(dates, asset_rets, sw, lw, window=8, history_window=20, min_history=6)
    assert proof["passed"] is True and proof["prefix_equal"] is True and proof["suffix_changed"] is True and proof["leaky_control_caught"] is True


def test_w49_14c_stop_throttle_regime_4x_atr_and_causality():
    bars = _make_regime_bars(60)
    res = w49.evaluate_stop_throttle_regime_study(bars, atr_window=5, btc_ma_window=10, is_real_venue_data=True)
    _assert_zero_floats(res)
    assert res["atr_stop_rule"] == "4.00x_ATR(5)"
    assert res["legacy_reference_binding_days"] == [645, 649]
    assert res["freed_from_always_on_throttle"] is True
    assert res["regime_throttle_binding_days"] > 0  # stress window DID engage throttle
    assert D(res["regime_throttle_binding_pct"]) < D("0.50")
    proof = w49.prove_stop_throttle_causality(bars, atr_window=5, btc_ma_window=10)
    assert proof["passed"] is True and proof["prefix_equal"] is True and proof["suffix_changed"] is True and proof["leaky_control_caught"] is True


def test_w49_14c_vol_premium_deribit_wing_hedge_and_causality():
    cycles = _make_deribit_cycles()
    res_offline = w49.evaluate_vol_premium_deribit(cycles, is_real_deribit_archive=False)
    _assert_zero_floats(res_offline)
    assert res_offline["verdict"] == w49.VERDICT_AWAITING_EXTERNAL_VENUE_DATA
    assert res_offline["cycles_gated_flat"] == 1  # stress cycle gated flat!
    assert res_offline["tail_dd_reduced"] is True
    assert D(res_offline["wing_hedged_max_dd"]) < D(res_offline["legacy_unhedged_max_dd"])
    assert res_offline["risk_reductions_always_allowed"] is True
    proof = w49.prove_vol_premium_causality(cycles)
    assert proof["passed"] is True and proof["prefix_equal"] is True and proof["suffix_changed"] is True and proof["leaky_control_caught"] is True


def test_w49_14c_maker_only_cost_revival_and_cost_rejected_families():
    bars = _make_hourly_maker_bars(72)
    res = w49.evaluate_hour_season_and_lead_lag_maker(bars, is_real_venue_data=True)
    _assert_zero_floats(res)
    hs = res["hour_season_241"]
    ll = res["lead_lag_c243"]
    assert hs["maker_entries_filled"] > 0 and ll["maker_entries_filled"] > 0
    assert D(hs["maker_mean_ret_bp"]) > D(hs["taker_mean_ret_bp"])
    assert D(ll["maker_mean_ret_bp"]) > D(ll["taker_mean_ret_bp"])
    # Forced taker exit verification when exit bar never touches exit limit
    tight_bar = w49.HourlyMakerBar("2026-05-01T21:00:00Z", 21, D("100"), D("100.00"), D("99.90"), D("100.00"))
    forced = w49.simulate_maker_only_trades([tight_bar], [1], queue_buffer_bp=D("5.0"))
    assert forced["maker_entries_filled"] == 1 and forced["forced_taker_exits"] == 1
    # Real docs/idea_triage.csv cost-rejected revival scan
    cost_rej = w49.retriage_cost_rejected_idea_families(ROOT / "docs" / "idea_triage.csv")
    assert cost_rej["source_found"] is True and cost_rej["cost_rejected_count"] >= 1
    proof = w49.prove_maker_only_causality(bars)
    assert proof["passed"] is True and proof["prefix_equal"] is True and proof["suffix_changed"] is True and proof["leaky_control_caught"] is True


def test_w49_14c_rotation_calm_identity_validator_blocks_swaps_never_risk_reductions():
    meta_prev = [
        {"universe_index": 107, "pair_name": "@107", "base_token_index": 150, "base_token_id": "tok_HYPE", "base_token_name": "HYPE", "quote_token_name": "USDC", "sz_decimals": 2},
        {"universe_index": 108, "pair_name": "@108", "base_token_index": 151, "base_token_id": "tok_PURR", "base_token_name": "PURR", "quote_token_name": "USDC", "sz_decimals": 0},
    ]
    clean = w49.validate_spot_market_identity(meta_prev, deepcopy(meta_prev), observed_daily_returns={"@107": D("-0.04")})
    assert clean["identity_valid"] is True and clean["allow_new_rebalance"] is True and clean["risk_reductions_blocked"] is False

    swapped = deepcopy(meta_prev)
    swapped[0]["base_token_id"] = "tok_WRONG"
    swapped[1]["universe_index"] = 208
    bad = w49.validate_spot_market_identity(meta_prev, swapped, observed_daily_returns={"@107": D("-0.65")})
    assert bad["identity_valid"] is False and bad["allow_new_rebalance"] is False
    assert bad["risk_reductions_blocked"] is False  # HALT/FLATTEN NEVER blocked!
    codes = {v["code"] for v in bad["violations"]}
    assert {"BASE_TOKEN_ID_MISMATCH", "SPOT_INDEX_REMAPPED", "PRICE_DISCONTINUITY_HALT"} <= codes


def test_w49_14c_statarb_s20_enforces_holdout_controls_and_causality():
    rng = np.random.default_rng(49)
    # Mean-reverting OU spread
    s = [D("0")]
    for _ in range(90):
        nxt = s[-1] * D("0.75") + D(str(round(float(rng.normal(0, 0.02)), 5)))
        s.append(nxt)
    dev_s, hold_s = s[:45], s[45:]
    # Fails closed if holdout control draws are omitted / below minimum!
    with pytest.raises(w49.W49ClosureValidationError, match="MISSING_HOLDOUT_CONTROL"):
        w49.evaluate_statarb_s20_holdout_control(dev_s, hold_s, lookback=10, dev_control_draws=30, holdout_control_draws=0)
    res = w49.evaluate_statarb_s20_holdout_control(dev_s, hold_s, lookback=10, dev_control_draws=25, holdout_control_draws=25, is_real_venue_data=True)
    _assert_zero_floats(res)
    assert res["s20_controls_enforced_both_windows"] is True
    assert res["development"]["control_draws"] == 25 and res["holdout"]["control_draws"] == 25
    assert res["verdict"] in {w49.VERDICT_REAL_DATA_VERIFIED, w49.VERDICT_REAL_DATA_RECORDED_FAILURE}
    proof = w49.prove_statarb_s20_causality(s, lookback=10)
    assert proof["passed"] is True and proof["prefix_equal"] is True and proof["suffix_changed"] is True and proof["leaky_control_caught"] is True


def test_w49_14c_holiday_fade_expanded_5regions_and_venue_retriage():
    regions = ("US_NYSE", "HK_HKEX", "KR_KRX", "IN_NSE", "ME_TADAWUL_UAE")
    evs = []
    for i in range(18):
        reg = regions[i % len(regions)]
        dt = w49.EXPANDED_HOLIDAY_CALENDARS_2026[reg][i % len(w49.EXPANDED_HOLIDAY_CALENDARS_2026[reg])]
        evs.append(
            w49.HolidayClosureEvent(
                event_id=f"hol_{i:02d}",
                region=reg,
                holiday_date_iso=dt,
                closed_session_drift=D("0.015") if i % 2 == 0 else D("-0.014"),
                reopen_return=D("-0.009") if i % 2 == 0 else D("0.009"),
                lunar_moon_confirmed=(dt not in w49.PROVISIONAL_ISLAMIC_LUNAR_DATES),
            )
        )
    res = w49.evaluate_holiday_fade_expanded(evs, is_real_venue_data=True)
    _assert_zero_floats(res)
    assert set(res["regions_supported"]) == set(regions)
    assert res["expanded_unique_annual_closures"] > res["us_only_annual_closures"]
    assert res["reaches_15_events_within_1_year"] is True
    # Provisional Islamic-lunar date blocked when unconfirmed
    lunar_sig = w49.compute_holiday_fade_signals([
        w49.HolidayClosureEvent("eid1", "ME_TADAWUL_UAE", "2026-03-20", D("0.02"), D("-0.01"), lunar_moon_confirmed=False)
    ])
    assert lunar_sig[0]["provisional_lunar"] is True and lunar_sig[0]["blocked_unconfirmed_lunar"] is True and lunar_sig[0]["fade_direction"] == 0
    proof = w49.prove_holiday_fade_causality(evs)
    assert proof["passed"] is True and proof["prefix_equal"] is True and proof["suffix_changed"] is True and proof["leaky_control_caught"] is True

    # Real docs/idea_triage.csv VENUE re-triage
    vt = w49.retriage_venue_idea_families(ROOT / "docs" / "idea_triage.csv")
    _assert_zero_floats(vt)
    assert vt["source_found"] is True
    assert vt["venue_family_count"] == 9
    assert vt["all_known_families_routed"] is True
    fams = {r["family"] for r in vt["routed"]}
    assert {"kimchi_arb_upbit", "product_yield_hedged", "stable_peg", "staked_discount", "cfd_triple_swap"} <= fams


def test_w49_14c_consolidated_snapshot_sealing_and_tamper_rejection():
    events = _make_breaker_events()
    brk = w49.evaluate_buy_the_breakers_holdout_and_forward(events)
    proof = w49.prove_buy_the_breakers_causality(events)
    snap = w49.build_w49_14c_closure_snapshot(
        as_of_ms=NOW_MS,
        section_results={"buy_the_breakers": brk},
        causality_proofs={"buy_the_breakers": proof},
    )
    _assert_zero_floats(snap)
    assert snap["paper_shadow_only"] is True and snap["live_order_capable"] is False
    assert snap["content_sha256"] == snap["snapshot_sha256"]
    assert w49.verify_w49_14c_closure_snapshot(snap) is True

    tampered = deepcopy(snap)
    tampered["all_causality_proofs_passed"] = False
    assert w49.verify_w49_14c_closure_snapshot(tampered) is False


# ===========================================================================
# 2. Core Desks Completion Tests (O1–O4, V1, R1–R3, S1–S3, G1–G3)
# ===========================================================================


def test_o1_liquidator_shadow_all_8_protocols_ev_veto_and_causality():
    assert SOLANA_PROTOCOLS == frozenset({"kamino", "marginfi", "save", "drift"})
    assert EVM_PROTOCOLS == frozenset({"aave", "morpho", "euler", "spark"})
    assert len(SUPPORTED_PROTOCOLS) == 8

    # Healthy account MUST be rejected as HEALTHY_NOT_LIQUIDATABLE
    healthy = UnderwaterLoanCandidate(
        candidate_id="h1", protocol="aave", borrower_tag="b0", collateral_asset="WETH", debt_asset="USDC",
        collateral_usd=D("100000"), debt_usd=D("50000"), liquidation_threshold=D("0.82"), observed_ts_ms=NOW_MS - 200,
    )
    h_res = score_liquidation_candidate(healthy, NOW_MS)
    assert h_res["is_underwater"] is False and h_res["actionable"] is False and h_res["reason_code"] == "HEALTHY_NOT_LIQUIDATABLE"

    # Underwater Solana Kamino meme-collateral (Coupling #14) + Drift quarantine + O4 veto
    cands = [
        UnderwaterLoanCandidate(
            candidate_id="sol_kamino", protocol="kamino", borrower_tag="b1", collateral_asset="BONK", debt_asset="USDC",
            collateral_usd=D("50000"), debt_usd=D("45000"), liquidation_threshold=D("0.82"),
            gas_fee_usd=D("0.05"), priority_or_jito_tip_usd=D("2.50"), observed_ts_ms=NOW_MS - 200, is_meme_collateral=True,
        ),
        UnderwaterLoanCandidate(
            candidate_id="sol_drift", protocol="drift", borrower_tag="b2", collateral_asset="SOL", debt_asset="USDC",
            collateral_usd=D("50000"), debt_usd=D("45000"), liquidation_threshold=D("0.82"), observed_ts_ms=NOW_MS - 200,
        ),
        UnderwaterLoanCandidate(
            candidate_id="evm_morpho", protocol="morpho", borrower_tag="b3", collateral_asset="WETH", debt_asset="USDC",
            collateral_usd=D("60000"), debt_usd=D("55000"), liquidation_threshold=D("0.86"),
            gas_fee_usd=D("5.00"), priority_or_jito_tip_usd=D("3.00"), observed_ts_ms=NOW_MS - 200,
        ),
        UnderwaterLoanCandidate(
            candidate_id="evm_vetoed", protocol="aave", borrower_tag="b4", collateral_asset="WETH", debt_asset="USDC",
            collateral_usd=D("60000"), debt_usd=D("55000"), liquidation_threshold=D("0.86"),
            observed_ts_ms=NOW_MS - 200, o4_attack_flagged=True,
        ),
    ]
    snap = evaluate_o1_liquidator_shadow_snapshot(cands, NOW_MS, cfg=O1ShadowConfig())
    _assert_zero_floats(snap)
    assert snap["paper_shadow_only"] is True and snap["live_order_capable"] is False
    assert snap["content_sha256"] == snap["snapshot_sha256"]
    assert verify_o1_liquidator_shadow_snapshot(snap) is True
    by_id = {o["candidate_id"]: o for o in snap["opportunities"]}
    assert by_id["sol_kamino"]["actionable"] is True and by_id["sol_kamino"]["coupling_14_meme_cascade"] is True
    assert by_id["evm_morpho"]["actionable"] is True
    assert by_id["sol_drift"]["decision"] == "SHADOW_ONLY_QUARANTINED"
    assert by_id["evm_vetoed"]["decision"] == "VETO_O4_ATTACK"
    assert compute_landing_win_probability(40, 120) > compute_landing_win_probability(200, 120)

    # Causality proof
    proof = prove_o1_causality(build_offline_o1_sample_timeline())
    assert proof["passed"] is True and proof["prefix_equal"] is True and proof["suffix_changed"] is True and proof["leaky_control_caught"] is True

    # Fail-closed on raw float / NaN / future ts
    with pytest.raises(O1LiquidatorValidationError):
        score_liquidation_candidate(
            {"candidate_id": "bad", "protocol": "aave", "borrower_tag": "b", "collateral_asset": "ETH", "debt_asset": "USDC",
             "collateral_usd": 50000.0, "debt_usd": "45000", "liquidation_threshold": "0.85", "observed_ts_ms": NOW_MS - 100},
            NOW_MS,
        )
    with pytest.raises(O1LiquidatorValidationError):
        score_liquidation_candidate(
            {"candidate_id": "bad2", "protocol": "aave", "borrower_tag": "b", "collateral_asset": "ETH", "debt_asset": "USDC",
             "collateral_usd": "NaN", "debt_usd": "45000", "liquidation_threshold": "0.85", "observed_ts_ms": NOW_MS - 100},
            NOW_MS,
        )


def test_o2_o4_two_registered_trials_and_immediate_self_defence_veto():
    assert O2_REGISTERED_TRIAL_IDS == ("o2_front_run_magnet", "o2_ride_chain")
    tl = build_offline_sample_timeline()
    frame0 = tl[0]
    base_snap = evaluate_liq_desk_snapshot(**frame0)
    assert len(base_snap["snapshot_sha256"]) == 64 and "content_sha256" not in base_snap
    assert verify_liq_desk_snapshot(base_snap) is True

    sealed = evaluate_o2_o4_sealed_snapshot(**frame0)
    _assert_zero_floats(sealed)
    assert sealed["content_sha256"] == sealed["snapshot_sha256"]
    assert sealed["o4_self_defence_rule"] == APEX_SELF_DEFENCE_NO_HOLD
    assert sealed["risk_reductions_always_allowed"] is True
    assert verify_o2_o4_sealed_snapshot(sealed) is True

    # Two registered O2 trials evaluated with random-level controls
    mag_eps = [
        O2ControlEpisode("m1", "SOL", "SHORT", D("100"), D("0.015"), D("0.014"), True, D("0.001"), False),
        O2ControlEpisode("m2", "SOL", "SHORT", D("95"), D("0.015"), D("0.013"), True, D("-0.002"), False),
    ]
    ride_eps = [
        O2ControlEpisode("r1", "SOL", "SHORT", D("98"), D("0.020"), D("0.018"), True, D("0.000"), False),
        O2ControlEpisode("r2", "SOL", "SHORT", D("92"), D("0.020"), D("0.017"), True, D("-0.003"), False),
    ]
    trials = evaluate_o2_registered_trials(
        magnet_episodes=mag_eps, ride_chain_episodes=ride_eps, now_ms=NOW_MS, o4_vetoed_tokens=["JELLY"]
    )
    _assert_zero_floats(trials)
    assert set(trials["trials"].keys()) == set(O2_REGISTERED_TRIAL_IDS)
    assert trials["inverts_c244_cascade_fade"] is True
    assert verify_o2_o4_sealed_snapshot(trials) is True
    assert prove_o2_o4_causality()["passed"] is True


def test_o3_oracle_lag_pyth_chainlink_no_mid_fill_and_causality():
    # Oracle inside CEX bid/ask spread -> ZERO executable edge (NO mid fills!)
    inside = OracleLagObservation(
        observation_id="inside_spread", protocol="avantis", feed_kind="PYTH", asset="ETH",
        oracle_price=D("3200.50"), oracle_publish_ts_ms=NOW_MS - 1_500,
        cex_bid=D("3200.00"), cex_ask=D("3201.00"), cex_ts_ms=NOW_MS - 100,
    )
    r_in = measure_oracle_lag_observation(inside, NOW_MS)
    assert r_in["side"] == "FLAT" and r_in["actionable"] is False and r_in["reason_code"] == "ORACLE_INSIDE_CEX_SPREAD"

    # Actionable Chainlink downward-stale oracle -> BUY_PROTOCOL_SELL_CEX at cex_bid
    cl_obs = OracleLagObservation(
        observation_id="cl_stale", protocol="aave_v3", feed_kind="CHAINLINK", asset="ETH",
        oracle_price=D("3200.00"), oracle_publish_ts_ms=NOW_MS - 3_700_000,  # > 3600s heartbeat
        cex_bid=D("3224.00"), cex_ask=D("3225.00"), cex_ts_ms=NOW_MS - 100,
        deviation_threshold_bps=D("50"), heartbeat_s=3600,
    )
    pyth_veto = OracleLagObservation(
        observation_id="pyth_veto", protocol="kamino", feed_kind="PYTH", asset="SOL",
        oracle_price=D("195.00"), oracle_publish_ts_ms=NOW_MS - 1_800,
        cex_bid=D("197.00"), cex_ask=D("197.20"), cex_ts_ms=NOW_MS - 100,
        pyth_conf_bps=D("4.0"), o4_attack_veto=True,
    )
    snap = evaluate_o3_oracle_lag_snapshot([cl_obs, pyth_veto, inside], NOW_MS, cfg=O3AnalyzerConfig())
    _assert_zero_floats(snap)
    assert snap["paper_shadow_only"] is True and snap["live_order_capable"] is False
    assert snap["content_sha256"] == snap["snapshot_sha256"]
    assert verify_o3_oracle_lag_snapshot(snap) is True
    by_id = {o["observation_id"]: o for o in snap["observations"]}
    assert by_id["cl_stale"]["actionable"] is True and by_id["cl_stale"]["heartbeat_due"] is True and by_id["cl_stale"]["threshold_triggered"] is True
    assert by_id["cl_stale"]["tos_review_flag"] is True
    assert by_id["pyth_veto"]["decision"] == "VETO_O4_ATTACK"
    assert "CHAINLINK|aave_v3|ETH" in snap["lag_distribution_by_feed"]

    # Causality proof
    proof = prove_o3_causality(build_offline_o3_sample_timeline())
    assert proof["passed"] is True and proof["prefix_equal"] is True and proof["suffix_changed"] is True and proof["leaky_control_caught"] is True

    # Fail-closed on crossed CEX book & future timestamp
    with pytest.raises(O3OracleLagValidationError):
        measure_oracle_lag_observation(
            OracleLagObservation("bad", "aave_v3", "CHAINLINK", "ETH", D("3200"), NOW_MS - 1000, D("3205"), D("3200"), NOW_MS - 100),
            NOW_MS,
        )
    with pytest.raises(O3OracleLagValidationError):
        measure_oracle_lag_observation(
            OracleLagObservation("fut", "aave_v3", "CHAINLINK", "ETH", D("3200"), NOW_MS + 1000, D("3200"), D("3201"), NOW_MS - 100),
            NOW_MS,
        )


def test_v1_roc_reset_all_3_universes_mt5_demo_correlations_and_sealed_snapshot(tmp_path):
    assert set(rr.MARKETS.keys()) == {"crypto", "etf", "mt5"}
    assert rr.MT5_EXECUTION_MODE == "DEMO_ONLY_READ_ONLY_LIVE"

    # Build deterministic IC Markets MT5 demo history CSVs and load read-only
    idx = pd.date_range("2014-01-01", periods=950, freq="B")
    rng = np.random.default_rng(49)
    frames = {}
    for sym in ("US500", "XAUUSD", "EURUSD"):
        cl = 100.0 * np.exp(0.0012 * np.arange(len(idx)) + np.cumsum(rng.normal(0, 0.011, len(idx))))
        df = pd.DataFrame({
            "time": idx,
            "open": np.r_[cl[0], cl[:-1]],
            "high": cl * 1.008,
            "low": cl * 0.992,
            "close": cl,
            "volume": np.full(len(idx), 5000.0),
        })
        df.to_csv(tmp_path / f"{sym}_D1.csv", index=False)
        frames[sym] = df.set_index("time")

    p_mt5 = rr.load_mt5_demo(tmp_path, names=("US500", "XAUUSD", "EURUSD"))
    assert p_mt5.market == rr.MT5 and p_mt5.fund_doubles is True
    assert p_mt5.extra["source"]["mt5_execution_mode"] == rr.MT5_EXECUTION_MODE
    # Wednesday triple swap > non-Wednesday swap
    wed_rows = np.flatnonzero(p_mt5.index.weekday == rr.MT5_TRIPLE_SWAP_WEEKDAY)
    tue_rows = np.flatnonzero(p_mt5.index.weekday == 1)
    assert p_mt5.fund[wed_rows[0], 0] == pytest.approx(3.0 * p_mt5.fund[tue_rows[0], 0])

    # Run MT5 universe through run_market with reference returns (ma50_trend & bayes_band correlation check)
    ref_s = pd.Series(rng.normal(0, 0.01, len(idx)), index=idx)
    res_mt5 = rr.run_market(
        "mt5",
        open_holdout=False,
        reports=tmp_path,
        draws=4,
        panel=p_mt5,
        reference_returns={"ma50_trend": ref_s, "bayes_band": ref_s * 0.5},
    )
    assert res_mt5["causality_proof"]["prefix_equal"] is True
    assert res_mt5["control_scheme"] == "mt5_demo_spell_matched"
    assert res_mt5["mt5_execution_mode"] == rr.MT5_EXECUTION_MODE
    assert "ma50_trend" in res_mt5["development"]["correlation"]
    assert "bayes_band" in res_mt5["development"]["correlation"]

    # Seal into zero-float canonical content_sha256 snapshot
    sealed = rr.build_roc_reset_sealed_snapshot({"mt5": res_mt5}, as_of_iso="2026-12-02T00:00:00Z")
    _assert_zero_floats(sealed)
    assert sealed["content_sha256"] == sealed["snapshot_sha256"]
    assert rr.verify_roc_reset_sealed_snapshot(sealed) is True


def test_r1_r3_rate_desk_full_sealed_snapshot_and_invariants():
    rm = build_rates_sample()
    _assert_zero_floats(rm)
    assert len(rm["snapshot_sha256"]) == 64 and "content_sha256" not in rm
    assert verify_usd_rate_map_snapshot(rm) is True
    # Must cover SPX box, Deribit linear USDC box, Aave/Morpho/Kamino, sUSDe/T-Bill, HL/Binance/Bybit/OKX
    venues = {q["venue"] for q in rm["rate_quotes"]} | {b["venue"] for b in rm["box_spreads"]}
    assert {"cboe_spx", "deribit", "us_treasury", "aave_v3", "morpho", "kamino", "ethena", "hyperliquid", "binance", "bybit", "okx"} <= venues

    full = build_rate_desk_full_sealed_snapshot(rate_map=rm)
    _assert_zero_floats(full)
    assert full["paper_shadow_only"] is True and full["live_order_capable"] is False
    assert full["content_sha256"] == full["snapshot_sha256"]
    assert full["r2_deribit_box_vs_hl_funding"] is not None
    # R3: <= 50% equity cap + < 2% spread auto-cut
    assert MAX_BORROW_TO_EQUITY_RATIO == D("0.50") and AUTO_CUT_SPREAD_MIN_PCT == D("2.00")
    low_spread_plan = allocate_sleeve_financing(
        sleeves=[
            SleeveFinancingRequest(
                sleeve_id="carry_low_spread",
                equity_usd=D("100000"),
                expected_carry_apr_pct=D("5.50"),  # < box (4.50%) + 2% -> auto-cut to 0!
                requested_borrow_usd=D("40000"),
                is_proven=True,
            )
        ],
        box_borrow_apr_pct=D("4.50"),
        total_collateral_usd=D("100000"),
    )
    assert low_spread_plan.allocations[0].target_borrow_usd == D("0.00")

    # American-style option rejected fail-closed!
    with pytest.raises(AmericanOptionRejectedError):
        price_european_box_spread(
            BoxSpreadQuote(
                quote_id="bad_amer", venue="cboe", underlying="SPY", tenor_label="3m", dte_days=D("90"),
                k1=D("500"), k2=D("550"),
                call_k1=OptionLegQuote(D("500"), "CALL", D("55"), D("56"), ts_ms=NOW_MS - 1000),
                put_k1=OptionLegQuote(D("500"), "PUT", D("10"), D("11"), ts_ms=NOW_MS - 1000),
                call_k2=OptionLegQuote(D("550"), "CALL", D("15"), D("16"), ts_ms=NOW_MS - 1000),
                put_k2=OptionLegQuote(D("550"), "PUT", D("20"), D("21"), ts_ms=NOW_MS - 1000),
                exercise_style="AMERICAN", settlement_type="CASH", settlement_currency="USD", is_linear=True,
                ts_ms=NOW_MS - 1000,
            ),
            now_ms=NOW_MS,
        )


def test_s1_s3_session_desk_and_g1_g3_ground_truth_sealed_content_sha256():
    # S1-S3 Session Desk sealed snapshot
    idx = pd.date_range("2025-01-01", periods=120 * 24, freq="h")
    rng = np.random.default_rng(7)
    prices = pd.Series(50000.0 * np.exp(np.cumsum(rng.normal(0.00005, 0.004, len(idx)))), index=idx)
    btc_df = pd.DataFrame({"close": prices}, index=idx)
    s3 = run_s3_crypto_decomposition({"BTC": btc_df}, control_draws=5)
    sess_snap = build_session_desk_sealed_snapshot(as_of_ms=NOW_MS, s3_crypto_decomposition=s3)
    _assert_zero_floats(sess_snap)
    assert sess_snap["paper_shadow_only"] is True and sess_snap["live_order_capable"] is False
    assert sess_snap["content_sha256"] == sess_snap["snapshot_sha256"]
    assert verify_session_desk_snapshot(sess_snap) is True
    # S2 causality proof
    days = pd.date_range("2024-01-01", periods=90, freq="B")
    on_df = pd.DataFrame({f"S{i}": rng.normal(0.001, 0.01, len(days)) for i in range(6)}, index=days)
    s2_proof = verify_s2_prefix_causality(on_df, cutoff=days[55], lookback_days=30, min_obs=15)
    assert s2_proof["prefix_sha256_original"] == s2_proof["prefix_sha256_mutated_future"]

    # G1-G3 Ground-Truth: 24-site catalog + ECOSTRESS/Sentinel-2 STAC parsing + sealed content_sha256
    assert len(g1g3.G1_AI_DATACENTER_SITES) >= 24
    assert "ecostress" in g1g3.G1_STAC_PLATFORMS and "sentinel-2a" in g1g3.G1_STAC_PLATFORMS
    assert len(g1g3.G1_MULTI_SENSOR_STAC_COLLECTIONS) == 3

    site = g1g3.G1_AI_DATACENTER_SITES[0]
    multi_fc = {
        "type": "FeatureCollection",
        "features": [
            {
                "id": "ECOSTRESS_L2_LSTE_001",
                "properties": {
                    "datetime": "2026-11-28T10:00:00Z",
                    "created": "2026-11-28T14:00:00Z",
                    "platform": "ecostress",
                    "eo:cloud_cover": "4.5",
                    "apex:roof_delta_t_c": "9.1",
                    "apex:heat_footprint_pct": "0.88",
                    "apex:sentinel2_construction_score": "0.92",
                },
                "assets": {"lwir11": {"href": "https://planetarycomputer.microsoft.com/x"}},
            },
            {
                "id": "S2A_MSIL2A_001",
                "properties": {
                    "datetime": "2026-11-27T16:00:00Z",
                    "created": "2026-11-27T18:00:00Z",
                    "platform": "sentinel-2a",
                    "eo:cloud_cover": "2.0",
                },
                "assets": {},
            },
        ],
    }
    parsed = g1g3.parse_stac_thermal_feature_collection(multi_fc, site=site, decision_ts_ms=NOW_MS)
    sensors = {sc["sensor"] for sc in parsed["scenes"]}
    assert sensors == {"ECOSTRESS", "SENTINEL_2"}

    gt_doc = g1g3.record_g1_g3_ground_truth(clock=lambda: NOW_MS, dry_run=True, offline_only=True)
    _assert_zero_floats(gt_doc)
    assert gt_doc["content_sha256"] == gt_doc["snapshot_sha256"]
    assert gt_doc["paper_shadow_only"] is True and gt_doc["live_order_capable"] is False
    assert g1g3.verify_g1_g3_snapshot(gt_doc) is True

    g2_frame = gto.build_offline_sample_timeline()[0]
    g2_snap = gto.evaluate_ground_truth_snapshot(**g2_frame)
    _assert_zero_floats(g2_snap)
    assert len(g2_snap["snapshot_sha256"]) == 64 and "content_sha256" not in g2_snap
    assert gto.verify_ground_truth_snapshot(g2_snap) is True


# ===========================================================================
# 3. Public Historical Archive Fetcher Tests
# ===========================================================================


def test_public_archive_fetcher_allowlist_timeouts_and_path_traversal(tmp_path):
    # Reject non-HTTPS, credentials, non-443 ports, IP literals, unapproved hosts, POST on GET-only URLs
    bad_urls = [
        ("http://api.bybit.com/v5/market/kline", "GET"),
        ("https://user:pass@api.bybit.com/v5/market/kline", "GET"),
        ("https://api.bybit.com:8443/v5/market/kline", "GET"),
        ("https://127.0.0.1/v5/market/kline", "GET"),
        ("https://169.254.169.254/latest/meta-data", "GET"),
        ("https://evil.example.com/steal", "GET"),
        ("https://api.bybit.com/v5/market/kline", "POST"),
    ]
    for url, method in bad_urls:
        with pytest.raises(fetcher.ArchiveFetchError):
            fetcher.validate_public_archive_url(url, method=method)

    # Timeout bounds
    for bad_t in (True, "0.5", "31.0", "NaN", "Inf", "-1"):
        with pytest.raises(fetcher.ArchiveFetchError):
            fetcher.validate_timeout_s(bad_t)
    assert fetcher.validate_timeout_s("8.0") == 8.0

    # Path traversal blocked
    with pytest.raises(fetcher.ArchiveFetchError):
        fetcher._safe_archive_path(tmp_path, "..", "escape.json")


def test_public_archive_fetcher_all_5_sources_atomic_writes_and_offline_fallback(tmp_path):
    def mock_transport(url: str, method: str, params, timeout_s: float) -> bytes:
        if "bybit.com" in url and "funding" in url:
            return json.dumps({"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "fundingRate": "0.0001", "fundingRateTimestamp": "1796140800000"}]}}).encode()
        if "bybit.com" in url and "kline" in url:
            return json.dumps({"retCode": 0, "result": {"list": [["1796140800000", "91000.5", "91500.0", "90800.0", "91250.25", "1234.5"]]}}).encode()
        if "okx.com" in url:
            raise urllib.error.URLError("DNS blocked locally (expected on local PC)")
        if "get_instruments" in url:
            return json.dumps({"result": [{"instrument_name": "BTC-26DEC26-90000-C", "kind": "option", "settlement_currency": "USDC", "expiration_timestamp": 1798272000000, "strike": 90000, "option_type": "call", "is_active": True}]}).encode()
        if "get_book_summary" in url:
            return json.dumps({"result": [{"instrument_name": "BTC-26DEC26-90000-C", "bid_price": 0.041, "ask_price": 0.043, "mark_iv": 58.25, "open_interest": 120.5, "underlying_price": 91250.0}]}).encode()
        if "get_historical_volatility" in url:
            return json.dumps({"result": [[1796140800000, 54.12]]}).encode()
        if "api.weather.gov" in url:
            return json.dumps({"features": [{"properties": {"timestamp": "2026-12-01T18:00:00Z", "station": "https://api.weather.gov/stations/KJFK", "temperature": {"value": 8.3}}}]}).encode()
        if "planetarycomputer.microsoft.com" in url:
            return json.dumps({"type": "FeatureCollection", "features": [{"id": "LC09_TEST", "properties": {"platform": "landsat-9", "datetime": "2026-11-28T16:00:00Z", "eo:cloud_cover": 4.2}}]}).encode()
        raise AssertionError(f"unexpected URL {url}")

    manifest = fetcher.fetch_public_archives(
        data_dir=tmp_path,
        as_of_ms=NOW_MS,
        transport=mock_transport,
        timeout_s="8.0",
        offline_only=False,
        write_files=True,
    )
    _assert_zero_floats(manifest)
    assert manifest["paper_shadow_only"] is True and manifest["live_order_capable"] is False
    assert manifest["content_sha256"] == manifest["snapshot_sha256"]
    assert fetcher.verify_archive_manifest(manifest) is True
    assert manifest["overall_status"] == "PARTIAL_ARCHIVE"
    assert manifest["datasets_fetched"] == 7
    assert manifest["datasets_awaiting_external"] == 2  # OKX funding + klines gracefully fell back!
    assert manifest["datasets"]["okx_funding"]["status"] == fetcher.STATUS_AWAITING_EXTERNAL_VENUE_DATA
    assert manifest["datasets"]["bybit_funding"]["status"] == fetcher.STATUS_FETCHED
    assert (tmp_path / "venues" / "public_archive_manifest.json").is_file()
    saved_deribit = json.loads((tmp_path / "venues" / "deribit" / "BTC_options_book_summary.json").read_text(encoding="utf-8"))
    _assert_zero_floats(saved_deribit)

    # Pure offline_only mode makes ZERO network calls and returns AWAITING_EXTERNAL_VENUE_DATA
    def forbidden_transport(*_a, **_kw):
        raise AssertionError("offline_only must never invoke transport")

    off = fetcher.fetch_public_archives(
        data_dir=tmp_path / "off",
        as_of_ms=NOW_MS,
        transport=forbidden_transport,
        offline_only=True,
        write_files=False,
    )
    assert off["overall_status"] == fetcher.STATUS_AWAITING_EXTERNAL_VENUE_DATA
    assert off["datasets_fetched"] == 0 and off["datasets_awaiting_external"] == 9
    assert fetcher.verify_archive_manifest(off) is True


# ===========================================================================
# 4. Lane A Static Purity & Zero Live Imports Across All New Modules
# ===========================================================================


@pytest.mark.parametrize(
    "rel_path",
    [
        "apex/liq_desk/o1_liquidator_shadow.py",
        "apex/liq_desk/o3_oracle_lag_analyzer.py",
        "apex/liq_desk/o2_o4_cascade_and_radar.py",
        "apex/strategies/w49_14c_closure_suite.py",
        "apex/data/public_archive_fetcher.py",
    ],
)
def test_new_wave49_modules_lane_a_flags_and_zero_live_imports(rel_path: str):
    src = (ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(src, filename=rel_path)
    assert "PAPER_SHADOW_ONLY" in src and "LIVE_ORDER_CAPABLE" in src
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("apex.live"), f"forbidden apex.live import in {rel_path}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("apex.live"), f"forbidden apex.live import in {rel_path}"


def test_w49_fail_closed_on_nan_inf_float_and_missing_data():
    # Raw float / NaN / Inf rejected fail-closed in 14C suite
    with pytest.raises(w49.W49ClosureValidationError):
        w49.buy_the_breakers_weights({"A": 0.01, "B": D("-0.02"), "C": D("-0.05")}, {"A": D("0.1"), "B": D("0.1"), "C": D("0.1")})
    with pytest.raises(w49.W49ClosureValidationError):
        w49.buy_the_breakers_weights({"A": D("NaN"), "B": D("-0.02"), "C": D("-0.05")}, {"A": D("0.1"), "B": D("0.1"), "C": D("0.1")})
    with pytest.raises(w49.W49ClosureValidationError):
        w49.buy_the_breakers_weights({"A": D("Inf"), "B": D("-0.02"), "C": D("-0.05")}, {"A": D("0.1"), "B": D("0.1"), "C": D("0.1")})
    with pytest.raises(w49.W49ClosureValidationError):
        w49.compute_stop_throttle_regime_decisions([])
    with pytest.raises(w49.W49ClosureValidationError):
        w49.validate_spot_market_identity([{"universe_index": 1}], [{"universe_index": 1}])  # missing required keys

    # Public archive fetcher rejects NaN/Infinity JSON constants fail-closed (falls back to AWAITING_EXTERNAL_VENUE_DATA)
    with pytest.raises(fetcher.ArchiveFetchError):
        fetcher.parse_bybit_funding(b'{"retCode": 0, "result": {"list": [{"symbol": "BTCUSDT", "fundingRate": NaN, "fundingRateTimestamp": "1"}]}}')
    with pytest.raises(fetcher.ArchiveFetchError):
        fetcher.parse_deribit_result(b'{"result": [[1796140800000, Infinity]]}', dataset="deribit_historical_vol")


def test_r3_box_spike_global_deleveraging_gate_and_v1_etf_cluster80_declaration(tmp_path):
    from apex.rates import evaluate_box_stress_gate
    crisis_gate = evaluate_box_stress_gate(box_mid_apr_pct=D("5.60"), tbill_apr_pct=D("4.20"))
    assert crisis_gate.regime == "CRISIS" and crisis_gate.allow_new_borrowing is False
    plan = allocate_sleeve_financing(
        sleeves=[
            SleeveFinancingRequest(
                sleeve_id="carry_sameday",
                equity_usd=D("100000"),
                expected_carry_apr_pct=D("18.00"),
                requested_borrow_usd=D("50000"),
                current_borrow_usd=D("40000"),
                is_proven=True,
            )
        ],
        box_borrow_apr_pct=D("5.60"),
        stress_gate=crisis_gate,
        total_collateral_usd=D("100000"),
    )
    # Crisis box spike forces global deleveraging (target borrow == 0 even on high-carry sleeve!)
    assert plan.allocations[0].target_borrow_usd == D("0.00")

    # V1 HL xyz (etf) universe declares cluster-80 stand-in dates & spell-matched control
    idx = pd.date_range("2006-01-03", periods=3500, freq="B")
    rng = np.random.default_rng(80)
    cols = {}
    for sym in ("SPY", "QQQ", "GLD"):
        cols[sym] = 100.0 * np.exp(0.0005 * np.arange(len(idx)) + np.cumsum(rng.normal(0, 0.01, len(idx))))
    C = pd.DataFrame(cols, index=idx)
    O = C.shift(1).fillna(C)
    p_etf = rr.make_panel(O, np.maximum(C, O) * 1.005, np.minimum(C, O) * 0.995, C, C.notna(),
                          pd.DataFrame(rr.ETF_SIDE_BP, index=idx, columns=C.columns),
                          pd.DataFrame(rr.ETF_FUNDING / 365.0, index=idx, columns=C.columns),
                          rr.ETF, fund_doubles=True)
    res_etf = rr.run_market("etf", open_holdout=False, reports=tmp_path, draws=4, panel=p_etf)
    assert res_etf["cluster_80_standin_declared"] is True
    assert res_etf["control_scheme"] == "cluster_80_spell_matched"
    assert res_etf["causality_proof"]["prefix_equal"] is True

