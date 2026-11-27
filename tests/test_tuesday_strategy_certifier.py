"""Comprehensive unit, property, statistical, causality, security & CLI tests for
`apex.tuesday_strategy_certifier` (Wave 13-E, pure Lane A).
"""
from __future__ import annotations

import ast
import copy
from decimal import Context, Decimal, localcontext
import hashlib
import json
from pathlib import Path
from statistics import NormalDist
import subprocess
import sys

import pytest

from apex import tuesday_strategy_certifier as tsc
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]
D = Decimal
NOW_MS = tsc.OFFLINE_SAMPLE_NOW_MS
FRESH_TS = NOW_MS - 60_000


def _good_returns(length: int = 180, *, drift_bps: Decimal = D("18"), amp_bps: Decimal = D("74"), phase: int = 2) -> tuple[Decimal, ...]:
    return tsc._synthetic_daily_returns(
        length=length,
        drift_bps=drift_bps,
        amp_bps=amp_bps,
        phase=phase,
        skew_boost_bps=D("10"),
    )


def _make_sleeve(
    sleeve_id: str = "asia_breakout",
    *,
    daily_returns: tuple[Decimal, ...] | list[object] | None = None,
    live_testnet_days: int = 45,
    daily_turnover: object = D("0.20"),
    stacks: tuple[str, ...] = ("stack_core", "stack_combo", "stack_omni"),
    taker_fee_bps: object = tsc.HL_PERP_TAKER_FEE_BPS,
    maker_fee_bps: object = tsc.HL_PERP_MAKER_FEE_BPS,
    slippage_bps: object = tsc.DEFAULT_SLIPPAGE_BPS,
    maker_share: object = D("0"),
    coins_in_sleeve: int = 4,
    num_trials: int = tsc.REGISTRY_TRIALS_REF,
    timestamp_ms: int | None = FRESH_TS,
) -> tsc.SleeveCertificationInput:
    return tsc.SleeveCertificationInput(
        sleeve_id=sleeve_id,
        daily_returns=_good_returns() if daily_returns is None else daily_returns,
        live_testnet_days=live_testnet_days,
        daily_turnover=daily_turnover,
        stacks=stacks,
        taker_fee_bps=taker_fee_bps,
        maker_fee_bps=maker_fee_bps,
        slippage_bps=slippage_bps,
        maker_share=maker_share,
        coins_in_sleeve=coins_in_sleeve,
        num_trials=num_trials,
        timestamp_ms=timestamp_ms,
    )


def _make_all_four_sleeves(*, fast_hull_days: int = 14) -> tuple[tsc.SleeveCertificationInput, ...]:
    return (
        _make_sleeve("asia_breakout", live_testnet_days=42, daily_turnover=D("0.22"), stacks=("stack_core", "stack_combo", "stack_omni")),
        _make_sleeve("trend_vt", daily_returns=_good_returns(drift_bps=D("17.5"), amp_bps=D("68"), phase=4), live_testnet_days=64, daily_turnover=D("0.14"), stacks=("stack_core", "stack_combo", "stack_omni")),
        _make_sleeve("frama_regime", daily_returns=_good_returns(drift_bps=D("18.0"), amp_bps=D("72"), phase=7), live_testnet_days=35, daily_turnover=D("0.18"), stacks=("stack_combo", "stack_omni")),
        _make_sleeve("fast_hull", daily_returns=_good_returns(drift_bps=D("19.5"), amp_bps=D("78"), phase=10), live_testnet_days=fast_hull_days, daily_turnover=D("0.28"), stacks=("stack_omni",)),
    )


def _make_soak(
    *,
    clean_soak_hours: object = D("96"),
    flatten_events: int = 0,
    handover_events: int = 0,
    red_health_flags: int = 0,
    failed_orders: int = 0,
    account_mode: str = "unifiedAccount",
    pr241_daily_cadence_verified: bool = True,
    timestamp_ms: int = FRESH_TS,
) -> tsc.TestnetSoakStatus:
    return tsc.TestnetSoakStatus(
        clean_soak_hours=clean_soak_hours,
        flatten_events=flatten_events,
        handover_events=handover_events,
        red_health_flags=red_health_flags,
        failed_orders=failed_orders,
        account_mode=account_mode,
        pr241_daily_cadence_verified=pr241_daily_cadence_verified,
        timestamp_ms=timestamp_ms,
    )


# ---------------------------------------------------------------------------
# 1. Lane A, Security & Three-Plane Isolation Invariants
# ---------------------------------------------------------------------------


def test_lane_a_module_constants_and_registry_trials_parity():
    assert tsc.PAPER_SHADOW_ONLY is True
    assert tsc.LIVE_ORDER_CAPABLE is False
    assert tsc.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert tsc.THREE_PLANE_ISOLATED is True
    assert tsc.REGISTRY_TRIALS_REF == 320
    assert tsc.REGISTRY_TRIALS_REF == REGISTRY_TRIALS
    assert tsc.MAINNET_ARMED_DEFAULT is False
    assert tsc.MAINNET_ARMED_NOTICE == "DISARMED until explicit owner capital-deposit confirmation"
    assert tsc.DECIMAL_PRECISION >= 50
    assert tsc.PRODUCTION_SLEEVES == ("asia_breakout", "trend_vt", "frama_regime", "fast_hull")
    assert tsc.PRODUCTION_STACKS == ("stack_core", "stack_combo", "stack_omni")
    assert tsc.CAPITAL_TIERS_USD == (D("5000"), D("10000"), D("30000"), D("100000"), D("250000"))


def test_pure_stdlib_zero_live_trials_network_or_clock_imports():
    source = (ROOT / "apex" / "tuesday_strategy_certifier.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    forbidden = {
        "apex", "apex.live", "apex.trials", "apex.ratelimit", "apex.risk_guardrails",
        "apex.desk", "apex.fund", "urllib", "http", "socket", "requests", "httpx",
        "ccxt", "time", "datetime", "subprocess", "numpy", "pandas",
    }
    for mod in imported:
        top = mod.split(".")[0]
        assert mod not in forbidden and top not in forbidden, f"forbidden import detected: {mod}"


def test_caller_decimal_context_cannot_degrade_internal_precision():
    inp = _make_sleeve()
    baseline = tsc.certify_sleeve(inp, now_ms=NOW_MS)
    with localcontext(Context(prec=6)):
        low_prec = tsc.certify_sleeve(inp, now_ms=NOW_MS)
    assert low_prec == baseline


def test_mask_eth_addresses_masks_40hex_and_rejects_secrets():
    addr = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
    assert tsc.mask_eth_addresses(f"wallet {addr} ok") == "wallet 0xabcd...ef01 ok"
    with pytest.raises(tsc.ThreePlaneIsolationError):
        tsc.mask_eth_addresses("0x" + "a1" * 32)
    with pytest.raises(tsc.ThreePlaneIsolationError):
        tsc.mask_eth_addresses("Bearer " + "x" * 24)
    with pytest.raises(tsc.ThreePlaneIsolationError):
        tsc.mask_eth_addresses("sk-live-" + "z" * 24)


def test_forbidden_keys_in_mappings_raise_three_plane_isolation_error():
    bad_sleeve = {
        "sleeve_id": "asia_breakout",
        "daily_returns": _good_returns(),
        "live_testnet_days": 40,
        "daily_turnover": D("0.2"),
        "customer_orders": [{"coin": "BTC"}],
    }
    with pytest.raises(tsc.ThreePlaneIsolationError):
        tsc.certify_sleeve(bad_sleeve, now_ms=NOW_MS)

    bad_soak = {
        "clean_soak_hours": D("80"),
        "private_key": "abc",
    }
    with pytest.raises(tsc.ThreePlaneIsolationError):
        tsc.evaluate_testnet_soak(bad_soak, now_ms=NOW_MS)


def test_forbidden_identifier_in_sleeve_id_raises_three_plane_isolation_error():
    with pytest.raises(tsc.ThreePlaneIsolationError):
        tsc.certify_sleeve(_make_sleeve("customer_order_alpha"), now_ms=NOW_MS)


# ---------------------------------------------------------------------------
# 2. Exact 60-Digit Decimal Normal Distribution & Bailey-LdP DSR (M = 320)
# ---------------------------------------------------------------------------


def test_normal_cdf_pdf_ppf_symmetry_and_midpoint():
    assert tsc.normal_cdf(0) == D("0.5")
    assert tsc.normal_ppf("0.5") == D(0)
    assert tsc.normal_pdf(0) > D("0.39894228")
    for x in (D("0.1"), D("1.5"), D("4.999"), D("5.0"), D("5.001"), D("8.0")):
        assert abs(tsc.normal_cdf(x) + tsc.normal_cdf(-x) - D(1)) < D("1e-50")
        assert abs(tsc.normal_pdf(x) - tsc.normal_pdf(-x)) < D("1e-55")


def test_normal_cdf_and_ppf_roundtrip_and_stdlib_parity():
    nd = NormalDist(0.0, 1.0)
    for x in (D("-4.5"), D("-2.0"), D("-0.5"), D("0.75"), D("2.5"), D("4.2"), D("6.5")):
        p = tsc.normal_cdf(x)
        assert abs(float(p) - nd.cdf(float(x))) < 1e-14
        if D("0") < p < D("1"):
            x_back = tsc.normal_ppf(p)
            assert abs(x_back - x) < D("1e-45")


def test_normal_ppf_rejects_invalid_probabilities():
    for bad in (D("0"), D("1"), D("-0.1"), D("1.01"), float("nan"), float("inf")):
        with pytest.raises(tsc.StrategyCertifierError):
            tsc.normal_ppf(bad)


def test_expected_max_sharpe_monotonic_in_trials_and_zero_at_m1():
    assert tsc.expected_max_sharpe(1) == D(0)
    assert tsc.expected_max_sharpe(320, trial_sharpe_std_ann=D(0)) == D(0)
    vals = [tsc.expected_max_sharpe(m) for m in (1, 2, 10, 50, 100, 320, 1000, 10000)]
    for a, b in zip(vals, vals[1:]):
        assert b > a
    # M=320 with sigma=0.91 -> ~2.6533
    sr0_320 = tsc.expected_max_sharpe(320)
    assert D("2.64") < sr0_320 < D("2.67")


def test_expected_max_sharpe_scales_linearly_with_trial_sigma():
    s1 = tsc.expected_max_sharpe(320, trial_sharpe_std_ann=D("0.50"))
    s2 = tsc.expected_max_sharpe(320, trial_sharpe_std_ann=D("1.00"))
    with localcontext(Context(prec=60)):
        assert abs(s2 - D(2) * s1) < D("1e-50")


def test_dsr_strictly_decreasing_in_num_trials():
    dsrs = [
        tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=180, num_trials=m)["dsr"]
        for m in (1, 10, 50, 160, 320, 640, 2000)
    ]
    for prev, nxt in zip(dsrs, dsrs[1:]):
        assert nxt < prev


def test_dsr_strictly_increasing_in_observed_sharpe():
    dsrs = [
        tsc.compute_deflated_sharpe(annualized_sharpe=sr, sample_bars=180, num_trials=320)["dsr"]
        for sr in (D("1.0"), D("2.0"), D("2.65"), D("3.2"), D("4.0"), D("5.0"))
    ]
    for prev, nxt in zip(dsrs, dsrs[1:]):
        assert nxt > prev


def test_dsr_equals_half_when_sharpe_equals_expected_max_sharpe():
    sr0 = tsc.expected_max_sharpe(320)
    res = tsc.compute_deflated_sharpe(annualized_sharpe=sr0, sample_bars=200, num_trials=320)
    assert abs(res["dsr"] - D("0.5")) < D("1e-50")


def test_dsr_increases_with_sample_length_above_sr0_and_decreases_below_sr0():
    above_short = tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=60, num_trials=320)["dsr"]
    above_long = tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=365, num_trials=320)["dsr"]
    assert above_long > above_short

    below_short = tsc.compute_deflated_sharpe(annualized_sharpe=D("1.5"), sample_bars=60, num_trials=320)["dsr"]
    below_long = tsc.compute_deflated_sharpe(annualized_sharpe=D("1.5"), sample_bars=365, num_trials=320)["dsr"]
    assert below_long < below_short


def test_dsr_skewness_sensitivity_negative_skew_penalizes_positive_skew_helps():
    # For SR > SR_0 > 0: negative skewness raises variance denominator V, lowering DSR
    neg = tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=180, skewness=D("-1.5"), excess_kurtosis=D("1.0"), num_trials=320)
    neu = tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=180, skewness=D("0.0"), excess_kurtosis=D("1.0"), num_trials=320)
    pos = tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=180, skewness=D("1.5"), excess_kurtosis=D("1.0"), num_trials=320)
    assert neg["sharpe_variance_denom"] > neu["sharpe_variance_denom"] > pos["sharpe_variance_denom"]
    assert neg["dsr"] < neu["dsr"] < pos["dsr"]


def test_dsr_excess_kurtosis_sensitivity_fat_tails_penalize_dsr():
    # For SR > SR_0 > 0: higher excess kurtosis raises V, lowering DSR
    low_k = tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=180, skewness=D("0"), excess_kurtosis=D("0"), num_trials=320)
    mid_k = tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=180, skewness=D("0"), excess_kurtosis=D("5"), num_trials=320)
    high_k = tsc.compute_deflated_sharpe(annualized_sharpe=D("3.8"), sample_bars=180, skewness=D("0"), excess_kurtosis=D("20"), num_trials=320)
    assert low_k["sharpe_variance_denom"] < mid_k["sharpe_variance_denom"] < high_k["sharpe_variance_denom"]
    assert low_k["dsr"] > mid_k["dsr"] > high_k["dsr"]


def test_dsr_rejects_impossible_excess_kurtosis_below_minus_two():
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.compute_deflated_sharpe(annualized_sharpe=D("3.5"), sample_bars=100, excess_kurtosis=D("-2.01"))


def test_dsr_fails_closed_on_non_positive_variance_denom():
    # Extreme positive skewness with high SR_d makes V = 1 - skew * SR_d + ((kurt+2)/4)*SR_d^2 <= 0
    res = tsc.compute_deflated_sharpe(
        annualized_sharpe=D("15.0"),
        sample_bars=120,
        skewness=D("10.0"),
        excess_kurtosis=D("0"),
        num_trials=320,
    )
    assert res["sharpe_variance_denom"] <= D(0)
    assert res["dsr"] == D(0)
    assert res["psr"] == D(0)


def test_dsr_fails_closed_when_sample_bars_less_than_two():
    for bars in (0, 1):
        res = tsc.compute_deflated_sharpe(annualized_sharpe=D("4.5"), sample_bars=bars, num_trials=320)
        assert res["dsr"] == D(0)
        assert res["psr"] == D(0)


# ---------------------------------------------------------------------------
# 3. Per-Sleeve Quantitative Certification & Probation / Kelly Rules
# ---------------------------------------------------------------------------


def test_certify_sleeve_exact_hand_verified_metrics():
    # Simple 4-bar series with 0 turnover so gross == net
    rets = (D("0.02"), D("-0.01"), D("0.03"), D("0.00"))
    res = tsc.certify_sleeve(
        _make_sleeve(daily_returns=rets, daily_turnover=D("0"), live_testnet_days=40),
        now_ms=NOW_MS,
    )
    # Mean = 0.04 / 4 = 0.01
    assert res.mean_daily_gross == D("0.01")
    assert res.mean_daily_net == D("0.01")
    # Sample var = ((0.01)^2 + (-0.02)^2 + (0.02)^2 + (-0.01)^2) / 3 = 0.0010 / 3
    with localcontext(Context(prec=60)):
        exp_vol = (D("0.0010") / D(3)).sqrt()
        exp_sr = (D("0.01") / exp_vol) * D(365).sqrt()
        # Downside sq sum = (-0.01)^2 = 0.0001; downside dev = sqrt(0.0001 / 4) = 0.005
        exp_sortino = (D("0.01") / D("0.005")) * D(365).sqrt()
        # Equity: 1.0 -> 1.02 -> 1.0098 -> 1.040094 -> 1.040094; MDD = (1.02 - 1.0098) / 1.02 = 0.01
        exp_mdd = D("0.01")
    assert abs(res.daily_vol - exp_vol) < D("1e-50")
    assert abs(res.gross_sharpe - exp_sr) < D("1e-50")
    assert abs(res.net_sharpe - exp_sr) < D("1e-50")
    assert abs(res.sortino - exp_sortino) < D("1e-50")
    assert abs(res.max_drawdown - exp_mdd) < D("1e-50")


def test_certify_all_four_production_sleeves_cleanly():
    for sleeve_inp in _make_all_four_sleeves(fast_hull_days=40):
        res = tsc.certify_sleeve(sleeve_inp, now_ms=NOW_MS)
        assert res.sleeve_id in tsc.PRODUCTION_SLEEVES
        assert res.status == tsc.STATUS_CERTIFIED
        assert res.eligible_for_rollout is True
        assert res.in_probation is False
        assert res.dsr_gate_passed is True
        assert res.calmar_dd_gate_passed is True
        assert res.mainnet_armed_default is False
        assert res.requires_owner_approval is True


def test_taker_vs_maker_fee_drag_exact_math():
    inp = _make_sleeve(
        daily_turnover=D("0.50"),
        taker_fee_bps=D("4.5"),
        slippage_bps=D("2.0"),
        maker_fee_bps=D("1.5"),
        maker_share=D("0"),
    )
    res = tsc.certify_sleeve(inp, now_ms=NOW_MS)
    # Annual turnover = 0.50 * 365 = 182.5
    # Taker + slip = 6.5 bp -> 182.5 * 6.5 = 1186.25 bps/yr
    # Maker = 1.5 bp -> 182.5 * 1.5 = 273.75 bps/yr
    # Savings = 182.5 * 5.0 = 912.5 bps/yr
    assert res.annual_turnover == D("182.5")
    assert res.taker_fee_drag_bps_yr == D("1186.25")
    assert res.maker_fee_drag_bps_yr == D("273.75")
    assert res.effective_fee_drag_bps_yr == D("1186.25")
    assert res.maker_vs_taker_savings_bps_yr == D("912.5")
    assert res.maker_net_sharpe > res.taker_net_sharpe
    assert res.net_sharpe == res.taker_net_sharpe


def test_blended_maker_share_interpolates_fee_drag_and_net_sharpe():
    r_taker = tsc.certify_sleeve(_make_sleeve(daily_turnover=D("0.40"), maker_share=D("0")), now_ms=NOW_MS)
    r_half = tsc.certify_sleeve(_make_sleeve(daily_turnover=D("0.40"), maker_share=D("0.5")), now_ms=NOW_MS)
    r_maker = tsc.certify_sleeve(_make_sleeve(daily_turnover=D("0.40"), maker_share=D("1")), now_ms=NOW_MS)
    with localcontext(Context(prec=60)):
        assert abs(r_half.effective_fee_drag_bps_yr - (r_taker.effective_fee_drag_bps_yr + r_maker.effective_fee_drag_bps_yr) / D(2)) < D("1e-50")
        assert abs(r_half.net_sharpe - (r_taker.net_sharpe + r_maker.net_sharpe) / D(2)) < D("1e-50")
    assert r_maker.net_sharpe > r_half.net_sharpe > r_taker.net_sharpe


def test_max_drawdown_gate_rejects_excessive_drawdown():
    # Inject a 15% drawdown burst (> 10% limit)
    rets = list(_good_returns(120))
    rets[40] = D("-0.08")
    rets[41] = D("-0.08")
    res = tsc.certify_sleeve(_make_sleeve(daily_returns=rets, live_testnet_days=60), now_ms=NOW_MS)
    assert res.max_drawdown > D("0.10")
    assert res.dd_gate_passed is False
    assert res.calmar_dd_gate_passed is False
    assert res.status == tsc.STATUS_REJECTED
    assert res.recommended_weight == D(0)
    assert "MAX_DRAWDOWN_EXCEEDED" in res.rejection_reasons


def test_calmar_gate_rejects_low_calmar():
    # High min_calmar threshold forces Calmar rejection even if DD <= 10%
    res = tsc.certify_sleeve(_make_sleeve(live_testnet_days=60), now_ms=NOW_MS, min_calmar=D("50"))
    assert res.calmar_gate_passed is False
    assert res.calmar_dd_gate_passed is False
    assert res.status == tsc.STATUS_REJECTED
    assert res.recommended_weight == D(0)
    assert "CALMAR_BELOW_THRESHOLD" in res.rejection_reasons


def test_dsr_gate_rejects_weak_sharpe_sleeve_at_320_trials():
    # Low positive drift yields SR < SR_0 (~2.65 at M=320) -> DSR < 0.50 -> REJECTED
    weak_rets = _good_returns(180, drift_bps=D("4"), amp_bps=D("85"), phase=3)
    res = tsc.certify_sleeve(_make_sleeve(daily_returns=weak_rets, live_testnet_days=60), now_ms=NOW_MS)
    assert res.dsr < D("0.50")
    assert res.dsr_gate_passed is False
    assert res.status == tsc.STATUS_REJECTED
    assert res.recommended_weight == D(0)
    assert "DSR_BELOW_THRESHOLD" in res.rejection_reasons


def test_negative_net_sharpe_sleeve_rejected():
    neg_rets = _good_returns(120, drift_bps=D("-15"), amp_bps=D("70"), phase=1)
    res = tsc.certify_sleeve(_make_sleeve(daily_returns=neg_rets, live_testnet_days=60), now_ms=NOW_MS)
    assert res.net_sharpe < D(0)
    assert res.status == tsc.STATUS_REJECTED
    assert res.recommended_weight == D(0)
    assert "NON_POSITIVE_NET_SHARPE" in res.rejection_reasons


def test_no_downside_returns_caps_sortino_and_calmar_finitely():
    all_pos = [D("0.010"), D("0.015"), D("0.012"), D("0.018")] * 20
    res = tsc.certify_sleeve(_make_sleeve(daily_returns=all_pos, daily_turnover=D("0"), live_testnet_days=40), now_ms=NOW_MS)
    assert res.sortino.is_finite() and res.sortino == D("99.999999")
    assert res.calmar.is_finite() and res.calmar == D("99.999999")
    assert "NO_DOWNSIDE_RETURNS" in res.flags
    assert "ZERO_DRAWDOWN" in res.flags


def test_probation_under_28_days_enforces_shrinkage_and_0_25_weight_cap():
    r0 = tsc.certify_sleeve(_make_sleeve(live_testnet_days=0), now_ms=NOW_MS)
    r1 = tsc.certify_sleeve(_make_sleeve(live_testnet_days=1), now_ms=NOW_MS)
    r7 = tsc.certify_sleeve(_make_sleeve(live_testnet_days=7), now_ms=NOW_MS)
    r14 = tsc.certify_sleeve(_make_sleeve(live_testnet_days=14), now_ms=NOW_MS)
    r27 = tsc.certify_sleeve(_make_sleeve(live_testnet_days=27), now_ms=NOW_MS)
    r28 = tsc.certify_sleeve(_make_sleeve(live_testnet_days=28), now_ms=NOW_MS)

    assert r0.in_probation is True and r0.eligible_for_rollout is False and r0.recommended_weight == D(0)
    assert r1.in_probation is True and r1.status == tsc.STATUS_PROBATION
    assert D(0) < r1.recommended_weight < D("0.05")  # Day 1 strictly shrunk well below 0.25 cap
    assert r1.recommended_weight < r7.recommended_weight <= r14.recommended_weight <= r27.recommended_weight <= D("0.25")
    assert r27.in_probation is True and r27.recommended_weight <= D("0.25")
    assert r28.in_probation is False and r28.status == tsc.STATUS_CERTIFIED
    assert r28.probation_shrinkage == D(1)
    assert r28.recommended_weight > D("0.25")


def test_quarter_kelly_ceiling_bounds_sleeve_weight():
    # High-volatility positive series whose quarter-Kelly is strictly below max_sleeve_weight=1.00
    high_vol = _good_returns(240, drift_bps=D("140"), amp_bps=D("600"), phase=5)
    res = tsc.certify_sleeve(
        _make_sleeve(daily_returns=high_vol, daily_turnover=D("0"), live_testnet_days=60),
        now_ms=NOW_MS,
        max_drawdown_limit=D("0.60"),
        max_sleeve_weight=D("1.00"),
    )
    with localcontext(Context(prec=60)):
        assert abs(res.quarter_kelly_weight - D("0.25") * res.full_kelly_weight) < D("1e-50")
        assert res.recommended_weight <= res.quarter_kelly_weight
        assert res.recommended_weight <= D("0.25") * res.full_kelly_weight

    # Very high vol so quarter-Kelly itself (< 0.50) binds tightly below max_sleeve_weight=0.50
    very_high_vol = _good_returns(240, drift_bps=D("280"), amp_bps=D("1200"), phase=3)
    res_tight = tsc.certify_sleeve(
        _make_sleeve(daily_returns=very_high_vol, daily_turnover=D("0"), live_testnet_days=60),
        now_ms=NOW_MS,
        max_drawdown_limit=D("0.90"),
        max_sleeve_weight=D("0.50"),
    )
    assert res_tight.quarter_kelly_weight < D("0.50")
    assert res_tight.recommended_weight <= res_tight.quarter_kelly_weight
    assert res_tight.recommended_weight < D("0.50")


def test_kelly_fraction_above_quarter_kelly_ceiling_rejected():
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(), now_ms=NOW_MS, kelly_fraction=D("0.26"))
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(), now_ms=NOW_MS, kelly_fraction=D("0.50"))
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(), now_ms=NOW_MS, kelly_fraction=D("0"))


def test_sleeve_stale_and_future_timestamp_fail_closed():
    stale_ts = NOW_MS - tsc.DEFAULT_MAX_TELEMETRY_AGE_MS - 1
    res = tsc.certify_sleeve(_make_sleeve(timestamp_ms=stale_ts), now_ms=NOW_MS)
    assert res.is_stale is True
    assert res.status == tsc.STATUS_REJECTED
    assert res.dsr == D(0)
    assert res.recommended_weight == D(0)
    assert "STALE_TELEMETRY" in res.rejection_reasons

    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(timestamp_ms=NOW_MS + 1), now_ms=NOW_MS)


def test_probation_weight_cap_cannot_exceed_policy_ceiling():
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(live_testnet_days=10), now_ms=NOW_MS, probation_weight_cap=D("0.30"))


# ---------------------------------------------------------------------------
# 4. PR #241 Hourly Fee-Churn Fix Impact Quantifier (stack_core)
# ---------------------------------------------------------------------------


def test_pr241_24x_trade_count_reduction_and_exact_bps_savings():
    rep = tsc.quantify_pr241_fee_churn_impact(hedge_sleeve=False)
    assert rep.stack_id == "stack_core"
    assert rep.hedge_sleeve is False
    assert rep.pr241_bug_applicable is True
    assert rep.rebalances_per_day_buggy == 24
    assert rep.rebalances_per_day_fixed == 1
    assert rep.trade_count_reduction_factor == D(24)
    assert len(rep.tiers) == 5

    t5k = rep.tiers[0]
    assert t5k.tier_usd == D("5000")
    assert t5k.annual_rebalances_buggy == 8760
    assert t5k.annual_rebalances_fixed == 365
    assert t5k.annual_rebalances_saved == 8395
    # 5% cap * 24/day * 365 = 438x/yr; fixed = 18.25x/yr; delta = 419.75x/yr
    # Fee-only @ 4.5 bp: 419.75 * 4.5 = 1888.875 bps/yr
    # All-in @ 6.5 bp: 419.75 * 6.5 = 2728.375 bps/yr
    assert t5k.buggy_fee_only_bps_yr == D("1971")
    assert t5k.fixed_fee_only_bps_yr == D("82.125")
    assert t5k.fee_only_savings_bps_yr == D("1888.875")
    assert t5k.buggy_all_in_bps_yr == D("2847")
    assert t5k.fixed_all_in_bps_yr == D("118.625")
    assert t5k.all_in_savings_bps_yr == D("2728.375")


def test_pr241_exact_usd_savings_across_all_five_tiers():
    rep = tsc.quantify_pr241_fee_churn_impact(hedge_sleeve=False)
    expected_all_in_usd = {
        D("5000"): D("1364.1875"),
        D("10000"): D("2728.375"),
        D("30000"): D("8185.125"),
        D("100000"): D("27283.75"),
        D("250000"): D("68209.375"),
    }
    expected_fee_only_usd = {
        D("5000"): D("944.4375"),
        D("10000"): D("1888.875"),
        D("30000"): D("5666.625"),
        D("100000"): D("18888.75"),
        D("250000"): D("47221.875"),
    }
    for t in rep.tiers:
        assert t.all_in_savings_usd_yr == expected_all_in_usd[t.tier_usd]
        assert t.fee_only_savings_usd_yr == expected_fee_only_usd[t.tier_usd]
        assert t.clears_min_order_10_usd is True
    # Exact 50x scaling from $5k to $250k
    assert rep.tiers[-1].all_in_savings_usd_yr == D(50) * rep.tiers[0].all_in_savings_usd_yr


def test_pr241_net_sharpe_lift_exact_identity():
    rep = tsc.quantify_pr241_fee_churn_impact(
        hedge_sleeve=False,
        annualized_vol=D("0.15"),
        gross_sharpe=D("3.00"),
    )
    t = rep.tiers[0]
    # Fee-only lift: 0.1888875 / 0.15 = 1.25925
    assert t.net_sharpe_lift_fee_only == D("1.25925")
    # All-in lift: 0.2728375 / 0.15 = 1.8189166666...
    with localcontext(Context(prec=60)):
        exp_lift = (D("2728.375") / D(10000)) / D("0.15")
        assert abs(t.net_sharpe_lift_all_in - exp_lift) < D("1e-50")
        assert abs((t.net_sharpe_fixed - t.net_sharpe_buggy) - t.net_sharpe_lift_all_in) < D("1e-50")
    assert t.net_sharpe_fixed > t.net_sharpe_buggy


def test_pr241_maker_extra_savings_on_fixed_daily_cadence():
    rep = tsc.quantify_pr241_fee_churn_impact(hedge_sleeve=False)
    t100k = rep.tiers[3]
    # Fixed turnover = 18.25x/yr; taker+slip = 6.5 bp, maker = 1.5 bp -> 5.0 bp delta = 91.25 bps/yr = $912.50/yr
    assert t100k.fixed_maker_bps_yr == D("27.375")
    assert t100k.fixed_maker_vs_taker_extra_savings_bps_yr == D("91.25")
    assert t100k.fixed_maker_vs_taker_extra_savings_usd_yr == D("912.5")


def test_pr241_hedge_sleeve_true_has_zero_bug_churn_savings():
    rep = tsc.quantify_pr241_fee_churn_impact(hedge_sleeve=True)
    assert rep.hedge_sleeve is True
    assert rep.pr241_bug_applicable is False
    assert rep.trade_count_reduction_factor == D(1)
    for t in rep.tiers:
        assert t.annual_rebalances_saved == 0
        assert t.fee_only_savings_bps_yr == D(0)
        assert t.all_in_savings_bps_yr == D(0)
        assert t.all_in_savings_usd_yr == D(0)
        assert t.net_sharpe_lift_all_in == D(0)
        assert t.net_sharpe_fixed == t.net_sharpe_buggy


def test_pr241_tiny_tier_flags_sub_10_usd_min_order():
    rep = tsc.quantify_pr241_fee_churn_impact(capital_tiers_usd=(D("100"), D("200"), D("5000")))
    assert rep.tiers[0].rebalance_notional_per_pass_usd == D("5")
    assert rep.tiers[0].clears_min_order_10_usd is False
    assert rep.tiers[1].rebalance_notional_per_pass_usd == D("10")
    assert rep.tiers[1].clears_min_order_10_usd is True
    assert rep.tiers[2].clears_min_order_10_usd is True


def test_pr241_invalid_parameters_fail_closed():
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.quantify_pr241_fee_churn_impact(capital_tiers_usd=())
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.quantify_pr241_fee_churn_impact(annualized_vol=D("0"))
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.quantify_pr241_fee_churn_impact(rebalances_per_day_buggy=1, rebalances_per_day_fixed=2)
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.quantify_pr241_fee_churn_impact(hedge_sleeve="false")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 5. Staged Funded-Capital Rollout & Readiness Matrix ($5k -> $250k)
# ---------------------------------------------------------------------------


def test_rollout_mainnet_armed_default_always_false_and_exact_usd_conservation():
    report = tsc.certify_tuesday_readiness(_make_all_four_sleeves(fast_hull_days=14), _make_soak(), now_ms=NOW_MS)
    assert report["mainnet_armed_default"] is False
    assert report["mainnet_armed_notice"] == "DISARMED until explicit owner capital-deposit confirmation"
    assert len(report["rollout_schedule"]) == 5
    for st in report["rollout_schedule"]:
        assert st["mainnet_armed_default"] is False
        assert st["mainnet_armed_notice"] == "DISARMED until explicit owner capital-deposit confirmation"
        assert st["requires_owner_approval"] is True
        tier = D(st["tier_usd"])
        deployed = D(st["deployed_capital_usd"])
        cash = D(st["cash_reserve_usd"])
        assert deployed + cash == tier
        assert D(st["total_deployed_weight"]) <= D(1)


def test_rollout_10k_portfolio_margin_boundary_exact():
    sleeves = [tsc.certify_sleeve(s, now_ms=NOW_MS) for s in _make_all_four_sleeves(fast_hull_days=40)]
    soak_ev = tsc.evaluate_testnet_soak(_make_soak(), now_ms=NOW_MS)
    pr_rep = tsc.quantify_pr241_fee_churn_impact()
    stages = tsc.build_rollout_schedule(
        sleeves,
        soak_ev,
        pr_rep,
        capital_tiers_usd=(D("5000"), D("9999.99"), D("10000"), D("30000")),
    )
    assert stages[0].portfolio_margin_eligible is False
    assert stages[0].margin_regime == "STANDARD_UNIFIED_5PCT_CAP"
    assert stages[1].portfolio_margin_eligible is False
    assert stages[2].portfolio_margin_eligible is True
    assert stages[2].margin_regime == "PORTFOLIO_MARGIN_THRESHOLD_MET"
    assert stages[3].portfolio_margin_eligible is True


def test_rollout_hl_10_usd_min_order_gate_blocks_dust_tiers_and_legs():
    sleeves = [tsc.certify_sleeve(s, now_ms=NOW_MS) for s in _make_all_four_sleeves(fast_hull_days=40)]
    soak_ev = tsc.evaluate_testnet_soak(_make_soak(), now_ms=NOW_MS)
    pr_rep = tsc.quantify_pr241_fee_churn_impact(capital_tiers_usd=(D("100"), D("199"), D("5000")))
    stages = tsc.build_rollout_schedule(
        sleeves,
        soak_ev,
        pr_rep,
        capital_tiers_usd=(D("100"), D("199"), D("5000")),
    )
    # $100 * 5% = $5 < $10 -> blocked
    assert stages[0].min_order_gate_ok is False
    assert stages[0].status == tsc.VERDICT_BLOCKED
    assert "MAX_COIN_CAP_BELOW_HL_10_USD_MIN_ORDER" in stages[0].blocking_reasons
    # $199 * 5% = $9.95 < $10 -> blocked
    assert stages[1].min_order_gate_ok is False
    assert stages[1].status == tsc.VERDICT_BLOCKED
    # $5000 clears $10 min order
    assert stages[2].min_order_gate_ok is True
    assert stages[2].status == tsc.VERDICT_READY_FOR_OWNER_APPROVAL


def test_rollout_blocks_active_leg_below_10_usd():
    # Huge coin count (100 coins per sleeve) on $500 tier makes per-coin leg < $10 even though 5% cap is $25
    sleeves = [
        tsc.certify_sleeve(_make_sleeve(sid, coins_in_sleeve=100, live_testnet_days=40), now_ms=NOW_MS)
        for sid in tsc.PRODUCTION_SLEEVES
    ]
    soak_ev = tsc.evaluate_testnet_soak(_make_soak(), now_ms=NOW_MS)
    pr_rep = tsc.quantify_pr241_fee_churn_impact(capital_tiers_usd=(D("500"),))
    stages = tsc.build_rollout_schedule(sleeves, soak_ev, pr_rep, capital_tiers_usd=(D("500"),))
    assert stages[0].max_single_coin_usd == D("25")
    assert stages[0].min_active_leg_usd < D("10")
    assert stages[0].min_order_gate_ok is False
    assert stages[0].status == tsc.VERDICT_BLOCKED
    assert "ACTIVE_LEG_BELOW_HL_10_USD_MIN_ORDER" in stages[0].blocking_reasons


def test_rollout_blocks_above_250k_hard_cap_and_flags_153k_stress_advisory():
    sleeves = [tsc.certify_sleeve(s, now_ms=NOW_MS) for s in _make_all_four_sleeves(fast_hull_days=40)]
    soak_ev = tsc.evaluate_testnet_soak(_make_soak(), now_ms=NOW_MS)
    pr_rep = tsc.quantify_pr241_fee_churn_impact(capital_tiers_usd=(D("100000"), D("250000"), D("300000")))
    stages = tsc.build_rollout_schedule(
        sleeves, soak_ev, pr_rep, capital_tiers_usd=(D("100000"), D("250000"), D("300000"))
    )
    assert stages[0].stress_liquidity_advisory is False and stages[0].hard_cap_gate_ok is True
    assert stages[1].stress_liquidity_advisory is True and stages[1].hard_cap_gate_ok is True
    assert stages[1].status == tsc.VERDICT_READY_FOR_OWNER_APPROVAL
    assert stages[2].hard_cap_gate_ok is False
    assert stages[2].status == tsc.VERDICT_BLOCKED
    assert "EXCEEDS_MAINNET_HARD_CAP_250K" in stages[2].blocking_reasons


def test_soak_flatten_event_disqualifies_all_tiers():
    report = tsc.certify_tuesday_readiness(
        _make_all_four_sleeves(fast_hull_days=40),
        _make_soak(flatten_events=1),
        now_ms=NOW_MS,
    )
    assert report["testnet_soak"]["soak_clean"] is False
    assert "SOAK_FLATTEN_DISQUALIFIER" in report["testnet_soak"]["disqualifiers"]
    assert report["overall_verdict"] == tsc.VERDICT_BLOCKED
    assert all(st["status"] == tsc.VERDICT_BLOCKED for st in report["rollout_schedule"])


def test_soak_handover_and_red_health_flags_disqualify_all_tiers():
    r_handover = tsc.certify_tuesday_readiness(
        _make_all_four_sleeves(fast_hull_days=40),
        _make_soak(handover_events=1),
        now_ms=NOW_MS,
    )
    assert "SOAK_HANDOVER_DISQUALIFIER" in r_handover["testnet_soak"]["disqualifiers"]
    assert all(st["status"] == tsc.VERDICT_BLOCKED for st in r_handover["rollout_schedule"])

    r_red = tsc.certify_tuesday_readiness(
        _make_all_four_sleeves(fast_hull_days=40),
        _make_soak(red_health_flags=2),
        now_ms=NOW_MS,
    )
    assert "SOAK_RED_HEALTH_DISQUALIFIER" in r_red["testnet_soak"]["disqualifiers"]
    assert all(st["status"] == tsc.VERDICT_BLOCKED for st in r_red["rollout_schedule"])


def test_soak_below_72h_and_exact_72h_boundary():
    r_71 = tsc.evaluate_testnet_soak(_make_soak(clean_soak_hours=D("71.99")), now_ms=NOW_MS)
    assert r_71["soak_clean"] is False
    assert "SOAK_BELOW_72H" in r_71["disqualifiers"]

    r_72 = tsc.evaluate_testnet_soak(_make_soak(clean_soak_hours=D("72")), now_ms=NOW_MS)
    assert r_72["soak_clean"] is True
    assert r_72["disqualifiers"] == ()


def test_soak_failed_orders_pr241_unverified_and_unverified_account_mode_disqualify():
    assert "SOAK_FAILED_ORDERS_DISQUALIFIER" in tsc.evaluate_testnet_soak(_make_soak(failed_orders=1), now_ms=NOW_MS)["disqualifiers"]
    assert "PR241_CADENCE_UNVERIFIED" in tsc.evaluate_testnet_soak(_make_soak(pr241_daily_cadence_verified=False), now_ms=NOW_MS)["disqualifiers"]
    assert "UNVERIFIED_MAINNET_ACCOUNT_MODE" in tsc.evaluate_testnet_soak(_make_soak(account_mode="portfolioMargin"), now_ms=NOW_MS)["disqualifiers"]


def test_soak_stale_and_future_timestamps_fail_closed():
    stale_ev = tsc.evaluate_testnet_soak(
        _make_soak(timestamp_ms=NOW_MS - tsc.DEFAULT_MAX_TELEMETRY_AGE_MS - 1),
        now_ms=NOW_MS,
    )
    assert stale_ev["soak_clean"] is False
    assert "SOAK_TELEMETRY_STALE" in stale_ev["disqualifiers"]

    with pytest.raises(tsc.StrategyCertifierError):
        tsc.evaluate_testnet_soak(_make_soak(timestamp_ms=NOW_MS + 1), now_ms=NOW_MS)


def test_rollout_probation_holds_250k_omni_until_all_4_sleeves_soaked_28d():
    r_prob = tsc.certify_tuesday_readiness(_make_all_four_sleeves(fast_hull_days=14), _make_soak(), now_ms=NOW_MS)
    assert r_prob["rollout_schedule"][0]["status"] == tsc.VERDICT_READY_FOR_OWNER_APPROVAL  # $5k
    assert r_prob["rollout_schedule"][1]["status"] == tsc.VERDICT_READY_FOR_OWNER_APPROVAL  # $10k
    assert r_prob["rollout_schedule"][2]["status"] == tsc.VERDICT_READY_FOR_OWNER_APPROVAL  # $30k
    assert r_prob["rollout_schedule"][3]["status"] == tsc.VERDICT_READY_FOR_OWNER_APPROVAL  # $100k
    assert r_prob["rollout_schedule"][4]["status"] == tsc.VERDICT_HOLD_PROBATION           # $250k
    assert r_prob["stacks"]["stack_omni"]["status"] == tsc.VERDICT_HOLD_PROBATION

    r_soaked = tsc.certify_tuesday_readiness(_make_all_four_sleeves(fast_hull_days=28), _make_soak(), now_ms=NOW_MS)
    assert all(st["status"] == tsc.VERDICT_READY_FOR_OWNER_APPROVAL for st in r_soaked["rollout_schedule"])
    assert r_soaked["stacks"]["stack_omni"]["status"] == tsc.VERDICT_READY_FOR_OWNER_APPROVAL
    assert r_soaked["mainnet_armed_default"] is False


def test_missing_required_production_sleeve_raises_by_default():
    subset = _make_all_four_sleeves()[:3]  # omits fast_hull
    with pytest.raises(tsc.StrategyCertifierError, match="missing required production sleeve"):
        tsc.certify_tuesday_readiness(subset, _make_soak(), now_ms=NOW_MS)
    # Allowed when explicitly opting out
    partial = tsc.certify_tuesday_readiness(subset, _make_soak(), now_ms=NOW_MS, require_all_production_sleeves=False)
    assert tsc.verify_certification_report(partial) is True


# ---------------------------------------------------------------------------
# 6. `prove_causality()` (`prefix_sha256` Lookahead Proof)
# ---------------------------------------------------------------------------


def test_prove_causality_passes_for_causal_sleeve_weight_series():
    bars = [{"return": r, "live_days": i + 1} for i, r in enumerate(_good_returns(48))]
    proof = tsc.prove_causality(tsc.causal_sleeve_weight_series, bars, cuts=[2, 5, 10, 20, 35, 47], seed=7)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert set(proof["prefix_sha256"].keys()) == {"2", "5", "10", "20", "35", "47"}
    assert proof["perturbations_tested"] == ["truncate", "shuffle", "reverse", "negate", "perturb"]
    for h in proof["prefix_sha256"].values():
        assert len(h) == 64


def test_prove_causality_default_fn_and_determinism():
    bars = list(_good_returns(24))
    p1 = tsc.prove_causality(bars=bars, cuts=[3, 8, 16], seed=42)
    p2 = tsc.prove_causality(bars=bars, cuts=[3, 8, 16], seed=42)
    assert p1["passed"] is True
    assert p1 == p2


def test_causal_online_pebay_moments_match_two_pass_certify_sleeve():
    rets = _good_returns(90)
    offline = tsc.certify_sleeve(_make_sleeve(daily_returns=rets, live_testnet_days=90), now_ms=NOW_MS)
    series = tsc.causal_sleeve_weight_series(rets, daily_turnover=D("0.20"))
    last = series[-1]
    assert abs(last["dsr"] - offline.dsr) < D("1e-40")
    assert last["weight"] == offline.recommended_weight


def test_prove_causality_catches_full_series_mean_lookahead_leak():
    bars = list(_good_returns(20))

    def leaky_mean(rows):
        total = sum(rows, D(0)) / D(len(rows))
        return [r - total for r in rows]

    proof = tsc.prove_causality(leaky_mean, bars, cuts=[5, 10], seed=0)
    assert proof["passed"] is False
    assert proof["cut"] == 5
    assert proof["offending_index"] == 0
    assert proof["actual_sha256"] != proof["expected_sha256"]


def test_prove_causality_catches_single_bar_next_return_peek():
    bars = list(_good_returns(20))

    def next_bar_peek(rows):
        out = []
        for i in range(len(rows)):
            nxt = rows[i + 1] if i + 1 < len(rows) else D(0)
            out.append(rows[i] + nxt)
        return out

    proof = tsc.prove_causality(next_bar_peek, bars, cuts=[6, 12], seed=3)
    assert proof["passed"] is False
    assert proof["cut"] == 6
    assert proof["offending_index"] == 5  # last index of prefix [0..5] peeked at bar 6!


def test_prove_causality_catches_global_max_scaling_leak():
    bars = list(_good_returns(16))

    def global_max_norm(rows):
        m = max(abs(r) for r in rows) or D(1)
        return [r / m for r in rows]

    proof = tsc.prove_causality(global_max_norm, bars, cuts=[8], seed=1)
    assert proof["passed"] is False
    assert proof["offending_index"] is not None


def test_prove_causality_invalid_inputs_raise():
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.prove_causality(bars=[D("0.01")])
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.prove_causality(bars=[D("0.01"), D("0.02")], cuts=[2])
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.prove_causality(bars=[D("0.01"), D("0.02")], cuts=[])


# ---------------------------------------------------------------------------
# 7. Fail-Closed Validation (NaN, Inf, Empty, Zero Variance, Bad Types)
# ---------------------------------------------------------------------------


def test_fail_closed_empty_and_single_return_series():
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(daily_returns=[]), now_ms=NOW_MS)
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(daily_returns=[D("0.01")]), now_ms=NOW_MS)


@pytest.mark.parametrize(
    "bad_val",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "NaN",
        "Infinity",
        "",
        None,
        True,
        False,
    ],
)
def test_fail_closed_non_finite_and_invalid_return_values(bad_val):
    rets = [D("0.01"), bad_val, D("0.02")]
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(daily_returns=rets), now_ms=NOW_MS)


def test_fail_closed_zero_variance_return_series():
    with pytest.raises(tsc.StrategyCertifierError, match="zero-variance"):
        tsc.certify_sleeve(_make_sleeve(daily_returns=[D("0.002")] * 30), now_ms=NOW_MS)
    with pytest.raises(tsc.StrategyCertifierError, match="zero-variance"):
        tsc.certify_sleeve(_make_sleeve(daily_returns=[D("0")] * 20), now_ms=NOW_MS)


def test_fail_closed_return_at_or_below_minus_100_percent():
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(daily_returns=[D("0.01"), D("-1.0"), D("0.02")]), now_ms=NOW_MS)
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(daily_returns=[D("0.01"), D("-1.5"), D("0.02")]), now_ms=NOW_MS)


def test_fail_closed_invalid_sleeve_params_and_duplicates():
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(live_testnet_days=-1), now_ms=NOW_MS)
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(daily_turnover=D("-0.01")), now_ms=NOW_MS)
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(maker_share=D("1.1")), now_ms=NOW_MS)
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(stacks=("unknown_stack",)), now_ms=NOW_MS)
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(num_trials=0), now_ms=NOW_MS)
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.certify_sleeve(_make_sleeve(live_testnet_days=True), now_ms=NOW_MS)  # type: ignore[arg-type]

    dup = (_make_sleeve("asia_breakout"), _make_sleeve("asia_breakout"))
    with pytest.raises(tsc.StrategyCertifierError, match="duplicate sleeve_id"):
        tsc.certify_tuesday_readiness(dup, _make_soak(), now_ms=NOW_MS, require_all_production_sleeves=False)


# ---------------------------------------------------------------------------
# 8. Tamper-Evident `cert_sha256` & CLI JSON Integrity
# ---------------------------------------------------------------------------


def test_offline_sample_report_deterministic_and_verified():
    r1 = tsc.build_offline_sample_report(now_ms=NOW_MS)
    r2 = tsc.build_offline_sample_report(now_ms=NOW_MS)
    assert r1 == r2
    assert tsc.verify_certification_report(r1) is True
    assert r1["cert_sha256"] == r2["cert_sha256"]
    assert len(r1["cert_sha256"]) == 64
    assert r1["mainnet_armed_default"] is False
    assert r1["causality_proof"]["passed"] is True
    assert set(s["sleeve_id"] for s in r1["sleeves"]) == set(tsc.PRODUCTION_SLEEVES)
    assert set(r1["stacks"].keys()) == set(tsc.PRODUCTION_STACKS)


def test_verify_certification_report_rejects_any_tampering():
    base = tsc.build_offline_sample_report(now_ms=NOW_MS)

    # 1. Tamper a numeric metric without updating cert_sha256
    t1 = copy.deepcopy(base)
    t1["sleeves"][0]["dsr"] = "0.999999"
    assert tsc.verify_certification_report(t1) is False

    # 2. Tamper mainnet_armed_default=True even if cert_sha256 is recomputed!
    t2 = copy.deepcopy(base)
    t2["mainnet_armed_default"] = True
    body2 = {k: v for k, v in t2.items() if k != "cert_sha256"}
    t2["cert_sha256"] = hashlib.sha256(tsc._canonical_bytes(body2)).hexdigest()
    assert tsc.verify_certification_report(t2) is False

    # 3. Tamper paper_shadow_only=False / live_order_capable=True even with recomputed hash
    t3 = copy.deepcopy(base)
    t3["live_order_capable"] = True
    body3 = {k: v for k, v in t3.items() if k != "cert_sha256"}
    t3["cert_sha256"] = hashlib.sha256(tsc._canonical_bytes(body3)).hexdigest()
    assert tsc.verify_certification_report(t3) is False

    # 4. Tamper rollout stage armed flag even with recomputed hash
    t4 = copy.deepcopy(base)
    t4["rollout_schedule"][0]["mainnet_armed_default"] = True
    body4 = {k: v for k, v in t4.items() if k != "cert_sha256"}
    t4["cert_sha256"] = hashlib.sha256(tsc._canonical_bytes(body4)).hexdigest()
    assert tsc.verify_certification_report(t4) is False

    # 5. Tamper registry_trials_ref
    t5 = copy.deepcopy(base)
    t5["registry_trials_ref"] = 1
    body5 = {k: v for k, v in t5.items() if k != "cert_sha256"}
    t5["cert_sha256"] = hashlib.sha256(tsc._canonical_bytes(body5)).hexdigest()
    assert tsc.verify_certification_report(t5) is False

    # 6. Inject raw unmasked 40-hex EVM address even with recomputed hash
    t6 = copy.deepcopy(base)
    t6["sleeves"][0]["sleeve_id"] = "0x1111111111111111111111111111111111111111"
    body6 = {k: v for k, v in t6.items() if k != "cert_sha256"}
    t6["cert_sha256"] = hashlib.sha256(tsc._canonical_bytes(body6)).hexdigest()
    assert tsc.verify_certification_report(t6) is False


def test_write_report_atomic_refuses_unverified_and_cleans_up(tmp_path: Path):
    out_path = tmp_path / "cert.json"
    bad = tsc.build_offline_sample_report(now_ms=NOW_MS)
    bad["overall_verdict"] = "TAMPERED"
    with pytest.raises(tsc.StrategyCertifierError):
        tsc.write_report_atomic(out_path, bad)
    assert not out_path.exists()

    good = tsc.build_offline_sample_report(now_ms=NOW_MS)
    written = tsc.write_report_atomic(out_path, good)
    assert written == out_path
    assert [p.name for p in tmp_path.iterdir()] == ["cert.json"]
    parsed = json.loads(out_path.read_text(encoding="utf-8"))
    assert tsc.verify_certification_report(parsed) is True


def test_cli_offline_sample_writes_verified_json(tmp_path: Path):
    out_file = tmp_path / "state" / "tuesday_strategy_certifier.json"
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.tuesday_strategy_certifier",
            "--offline-sample",
            "--out",
            str(out_file),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "[TUESDAY_STRATEGY_CERTIFIER]" in proc.stdout
    assert out_file.is_file()

    def _reject_const(tok: str):
        raise AssertionError(f"non-finite JSON constant emitted: {tok}")

    loaded = json.loads(out_file.read_text(encoding="utf-8"), parse_constant=_reject_const)
    assert tsc.verify_certification_report(loaded) is True
    assert loaded["schema"] == tsc.SCHEMA
    assert loaded["paper_shadow_only"] is True
    assert loaded["live_order_capable"] is False
    assert loaded["registry_trials_ref"] == 320
    assert loaded["mainnet_armed_default"] is False
    assert loaded["pr241_fee_churn_proof"]["trade_count_reduction_factor"] == "24"
    assert len(loaded["rollout_schedule"]) == 5
    assert loaded["causality_proof"]["passed"] is True
    assert len(loaded["causality_proof"]["prefix_sha256"]) >= 10


def test_cli_json_stdout_emits_verified_canonical_payload():
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "specialize=0",
            "-m",
            "apex.tuesday_strategy_certifier",
            "--offline-sample",
            "--json",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    loaded = json.loads(proc.stdout)
    assert tsc.verify_certification_report(loaded) is True
    assert loaded == tsc.build_offline_sample_report()
