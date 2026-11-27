"""Comprehensive unit, property, security, causality, and CLI tests for apex.live_edge_validator."""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import math
import re
import subprocess
import sys
from decimal import Context, Decimal, localcontext
from pathlib import Path
from statistics import NormalDist

import pytest

from apex import live_edge_validator as lev
from apex import replay_harness as replay
from apex.trials import REGISTRY_TRIALS

ROOT = Path(__file__).resolve().parents[1]
D = Decimal
NOW_MS = 1_767_355_200_000
FRESH_TS = NOW_MS - 60_000


def _make_record(
    sleeve_id: str = "hl_core_carry",
    *,
    active_days: int = 120,
    total_days: int | None = None,
    observed_sharpe: object = D("3.50"),
    annualized_vol: object = D("0.15"),
    skewness: object = D("0.00"),
    excess_kurtosis: object = D("0.00"),
    max_drawdown_pct: object = D("0.05"),
    realized_slippage_bps: object = D("2.0"),
    model_slippage_bps: object = D("2.0"),
    funding_drag_apr_pct: object = D("0.00"),
    daily_turnover: object = D("0.20"),
    num_trials: int = 320,
    timestamp_ms: int | None = FRESH_TS,
) -> lev.SleeveTrackRecord:
    return lev.SleeveTrackRecord(
        sleeve_id=sleeve_id,
        active_days=active_days,
        total_days=active_days if total_days is None else total_days,
        observed_sharpe=observed_sharpe,
        annualized_vol=annualized_vol,
        skewness=skewness,
        excess_kurtosis=excess_kurtosis,
        max_drawdown_pct=max_drawdown_pct,
        realized_slippage_bps=realized_slippage_bps,
        model_slippage_bps=model_slippage_bps,
        funding_drag_apr_pct=funding_drag_apr_pct,
        daily_turnover=daily_turnover,
        num_trials=num_trials,
        timestamp_ms=timestamp_ms,
    )


# --------------------------------------------------------------------------- 1. Lane A invariants & hygiene


def test_lane_a_constants_and_registry_trials_parity():
    assert lev.PAPER_SHADOW_ONLY is True
    assert lev.LIVE_ORDER_CAPABLE is False
    assert lev.THREE_PLANE_ISOLATED is True
    assert lev.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert lev.SCHEMA == "apex.live_edge_validator.v1"
    assert lev.DEFAULT_REGISTRY_TRIALS == 320
    assert lev.DEFAULT_REGISTRY_TRIALS == REGISTRY_TRIALS


def test_pure_stdlib_zero_live_or_network_or_clock_imports():
    source = (ROOT / "apex" / "live_edge_validator.py").read_text(encoding="utf-8")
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
        "ccxt", "time", "datetime", "subprocess",
    }
    for mod in imported:
        top = mod.split(".")[0]
        assert mod not in forbidden and top not in forbidden, f"forbidden import: {mod}"


def test_caller_decimal_context_does_not_affect_precision():
    rec = _make_record(observed_sharpe=D("3.65"), active_days=150)
    baseline = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    with localcontext(Context(prec=6)):
        low_prec = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert low_prec == baseline


def test_positional_record_construction_matches_spec_order():
    rec = lev.SleeveTrackRecord(
        "pos_sleeve", 90, 100, D("3.4"), D("0.15"), D("-0.1"), D("0.5"),
        D("0.04"), D("2.0"), D("2.0"), D("0.00"), D("0.2"), 320, FRESH_TS,
    )
    ev = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert ev.sleeve_id == "pos_sleeve"
    assert ev.status == lev.STATUS_CERTIFIED_LIVE


# --------------------------------------------------------------------------- 2. Exact Decimal normal distribution


def test_normal_cdf_and_ppf_symmetry_and_midpoint():
    assert lev.normal_cdf(0) == D("0.5")
    assert lev.normal_ppf("0.5") == D(0)
    for x in (D("0.1"), D("1.25"), D("3.7"), D("4.999"), D("5.0"), D("5.001"), D("8.5")):
        assert lev.normal_cdf(x) + lev.normal_cdf(-x) == D(1)
    for p in (D("0.001"), D("0.05"), D("0.25"), D("0.49")):
        assert abs(lev.normal_ppf(p) + lev.normal_ppf(D(1) - p)) < D("1e-50")


@pytest.mark.parametrize("x_str", ["-8.0", "-5.0", "-4.99", "-2.5", "-1.0", "0", "1.0", "1.96", "4.99", "5.0", "5.01", "8.0"])
def test_normal_cdf_matches_stdlib_reference(x_str):
    ref = NormalDist().cdf(float(x_str))
    got = float(lev.normal_cdf(x_str))
    assert math.isclose(got, ref, rel_tol=1e-13, abs_tol=1e-15)


@pytest.mark.parametrize("p_str", ["1e-10", "1e-6", "0.001", "0.025", "0.1", "0.3", "0.7", "0.975", "0.996875", "0.999999"])
def test_normal_ppf_matches_stdlib_reference_and_roundtrips(p_str):
    p = D(p_str)
    z = lev.normal_ppf(p)
    ref = NormalDist().inv_cdf(float(p_str))
    # stdlib float NormalDist.inv_cdf loses ~1e-11 precision near 1 - 1e-6; verify both ref agreement and 50-digit roundtrip.
    assert math.isclose(float(z), ref, rel_tol=1e-10, abs_tol=1e-10)
    roundtrip = lev.normal_cdf(z)
    assert abs(roundtrip - p) < D("1e-50")


def test_normal_extreme_clamping_and_density():
    assert lev.normal_cdf(60) == D(1)
    assert lev.normal_cdf(-60) == D(0)
    assert lev.normal_pdf(60) == D(0)
    assert lev.normal_pdf(-60) == D(0)
    with localcontext(Context(prec=60)):
        expected_zero = D(1) / (D(2) * lev._PI).sqrt()
    assert abs(lev.normal_pdf(0) - expected_zero) < D("1e-55")


def test_normal_cdf_and_ppf_strict_monotonicity():
    xs = [D(i) / D(2) for i in range(-16, 17)]
    cdfs = [lev.normal_cdf(x) for x in xs]
    assert all(a < b for a, b in zip(cdfs, cdfs[1:]))
    ps = [D("0.0001"), D("0.01"), D("0.1"), D("0.5"), D("0.9"), D("0.99"), D("0.9999")]
    ppfs = [lev.normal_ppf(p) for p in ps]
    assert all(a < b for a, b in zip(ppfs, ppfs[1:]))


@pytest.mark.parametrize("bad_p", [0, 1, -0.1, 1.5, float("nan"), float("inf"), True, False, "bad"])
def test_normal_ppf_rejects_invalid_probabilities(bad_p):
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.normal_ppf(bad_p)


# --------------------------------------------------------------------------- 3. DSR / PSR exactness & monotonicity


def test_single_trial_sr0_is_zero_and_dsr_equals_psr():
    assert lev.expected_max_sharpe(1) == D(0)
    assert lev.expected_max_sharpe_daily(1) == D(0)
    res = lev.compute_psr_dsr(
        observed_sharpe=D("2.25"),
        active_days=100,
        skewness=D("-0.25"),
        excess_kurtosis=D("1.5"),
        num_trials=1,
    )
    assert res["expected_max_sharpe_ann"] == D(0)
    assert res["dsr"] == res["psr"]
    assert res["dsr"] > D("0.5")


def test_dsr_matches_bailey_lopez_de_prado_independent_reference():
    sr_ann = 3.4
    t_days = 150
    skew = -0.3
    ex_kurt = 2.0
    m = 320
    sigma_ann = 0.91
    ppy = 365
    nd = NormalDist()
    gamma = 0.5772156649015329
    sr0_ann_ref = sigma_ann * (
        (1.0 - gamma) * nd.inv_cdf(1.0 - 1.0 / m)
        + gamma * nd.inv_cdf(1.0 - 1.0 / (m * math.e))
    )
    sr_d = sr_ann / math.sqrt(ppy)
    sr0_d = sr0_ann_ref / math.sqrt(ppy)
    denom = math.sqrt(1.0 - skew * sr_d + ((ex_kurt + 2.0) / 4.0) * (sr_d ** 2))
    psr_ref = nd.cdf(sr_d * math.sqrt(t_days - 1) / denom)
    dsr_ref = nd.cdf((sr_d - sr0_d) * math.sqrt(t_days - 1) / denom)

    got = lev.compute_psr_dsr(
        observed_sharpe=D("3.4"),
        active_days=t_days,
        skewness=D("-0.3"),
        excess_kurtosis=D("2.0"),
        num_trials=m,
    )
    assert math.isclose(float(got["expected_max_sharpe_ann"]), sr0_ann_ref, rel_tol=1e-12)
    assert math.isclose(float(got["psr"]), psr_ref, rel_tol=1e-12)
    assert math.isclose(float(got["dsr"]), dsr_ref, rel_tol=1e-12)


def test_dsr_strictly_decreases_as_trials_m_increases():
    trials_seq = [1, 2, 5, 20, 100, 320, 1000, 10_000]
    sr0s = [lev.expected_max_sharpe(m) for m in trials_seq]
    dsrs = [
        lev.compute_psr_dsr(observed_sharpe=D("3.2"), active_days=120, num_trials=m)["dsr"]
        for m in trials_seq
    ]
    assert all(a < b for a, b in zip(sr0s, sr0s[1:]))
    assert all(a > b for a, b in zip(dsrs, dsrs[1:]))


def test_dsr_strictly_increases_as_active_days_t_increases_above_sr0():
    sr0 = lev.expected_max_sharpe(320)
    obs_sr = sr0 + D("0.80")
    days_seq = [5, 14, 28, 60, 120, 250, 500, 1000]
    dsrs = [
        lev.compute_psr_dsr(observed_sharpe=obs_sr, active_days=t, num_trials=320)["dsr"]
        for t in days_seq
    ]
    assert all(d > D("0.5") for d in dsrs)
    assert all(a < b for a, b in zip(dsrs, dsrs[1:]))


def test_dsr_strictly_decreases_with_t_when_observed_sharpe_below_sr0():
    sr0 = lev.expected_max_sharpe(320)
    obs_sr = sr0 - D("0.60")
    days_seq = [5, 20, 60, 180, 400]
    dsrs = [
        lev.compute_psr_dsr(observed_sharpe=obs_sr, active_days=t, num_trials=320)["dsr"]
        for t in days_seq
    ]
    assert all(d < D("0.5") for d in dsrs)
    assert all(a > b for a, b in zip(dsrs, dsrs[1:]))


def test_dsr_equals_exact_half_when_sharpe_equals_sr0():
    sr0 = lev.expected_max_sharpe(320)
    res = lev.compute_psr_dsr(
        observed_sharpe=sr0,
        active_days=180,
        skewness=D("-0.4"),
        excess_kurtosis=D("3.0"),
        num_trials=320,
    )
    assert abs(res["dsr"] - D("0.5")) < D("1e-50")


def test_higher_moments_negative_skew_and_fat_tails_reduce_dsr_confidence():
    base = lev.compute_psr_dsr(observed_sharpe=D("3.8"), active_days=180, skewness=0, excess_kurtosis=0)
    neg_skew = lev.compute_psr_dsr(observed_sharpe=D("3.8"), active_days=180, skewness=D("-2.0"), excess_kurtosis=0)
    fat_tail = lev.compute_psr_dsr(observed_sharpe=D("3.8"), active_days=180, skewness=0, excess_kurtosis=D("15.0"))
    assert neg_skew["sharpe_variance_denom"] > base["sharpe_variance_denom"]
    assert neg_skew["dsr"] < base["dsr"]
    assert fat_tail["sharpe_variance_denom"] > base["sharpe_variance_denom"]
    assert fat_tail["dsr"] < base["dsr"]


def test_impossible_moments_non_positive_variance_denom_fails_closed():
    # Pearson's inequality violated: skew=15 with excess_kurtosis=-1.5 and high Sharpe makes var_denom <= 0.
    rec = _make_record(
        observed_sharpe=D("6.0"),
        active_days=120,
        skewness=D("15.0"),
        excess_kurtosis=D("-1.5"),
    )
    ev = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert ev.sharpe_variance_denom <= D(0)
    assert ev.psr == D(0)
    assert ev.dsr == D(0)
    assert ev.status == lev.STATUS_REJECTED_FOR_LIVE
    assert ev.recommended_weight == D(0)
    assert lev.FLAG_NON_POSITIVE_SHARPE_VARIANCE in ev.rejection_reasons


@pytest.mark.parametrize("days", [0, 1])
def test_insufficient_active_days_fails_closed(days):
    rec = _make_record(active_days=days, total_days=5, observed_sharpe=D("3.5"))
    ev = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert ev.psr == D(0)
    assert ev.dsr == D(0)
    assert ev.status == lev.STATUS_REJECTED_FOR_LIVE
    assert ev.recommended_weight == D(0)
    assert lev.FLAG_INSUFFICIENT_ACTIVE_DAYS in ev.rejection_reasons


def test_default_num_trials_equals_320():
    rec_default = lev.SleeveTrackRecord(
        sleeve_id="def_m",
        active_days=120,
        total_days=120,
        observed_sharpe=D("3.4"),
        annualized_vol=D("0.15"),
        skewness=0,
        excess_kurtosis=0,
        max_drawdown_pct=D("0.04"),
        realized_slippage_bps=D("2"),
        model_slippage_bps=D("2"),
        funding_drag_apr_pct=0,
        daily_turnover=D("0.2"),
        timestamp_ms=FRESH_TS,
    )
    ev_def = lev.evaluate_sleeve_evidence(rec_default, now_ms=NOW_MS)
    ev_exp = lev.evaluate_sleeve_evidence(_make_record("def_m", num_trials=320, observed_sharpe=D("3.4"), max_drawdown_pct=D("0.04")), now_ms=NOW_MS)
    assert ev_def.num_trials == 320
    assert ev_def.dsr == ev_exp.dsr


# --------------------------------------------------------------------------- 4. Shrinkage, audit, slippage, rejections


def test_certified_live_sleeve_passes_all_gates():
    rec = _make_record(active_days=120, observed_sharpe=D("3.6"), max_drawdown_pct=D("0.05"))
    ev = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert ev.status == lev.STATUS_CERTIFIED_LIVE
    assert ev.eligible_for_live is True
    assert ev.audit_required is False
    assert ev.shrinkage_factor == D(1)
    assert ev.slippage_haircut_factor == D(1)
    assert ev.dsr > D("0.50")
    assert D(0) < ev.recommended_weight <= lev.DEFAULT_MAX_SLEEVE_WEIGHT
    assert ev.flags == ()
    assert ev.rejection_reasons == ()


@pytest.mark.parametrize("days", [3, 7, 14, 21, 27])
def test_short_sample_below_28_days_probation_shrinkage_and_5pct_cap(days):
    rec = _make_record(
        sleeve_id=f"pilot_{days}d",
        active_days=days,
        total_days=days,
        observed_sharpe=D("3.60"),
        annualized_vol=D("0.15"),
        max_drawdown_pct=D("0.03"),
    )
    ev = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert ev.status == lev.STATUS_PROBATION_SHORT_SAMPLE
    assert ev.eligible_for_live is True
    assert ev.audit_required is False
    with localcontext(Context(prec=60)):
        assert ev.shrinkage_factor == D(days) / D(28)
    assert lev.FLAG_PROBATION_SHORT_SAMPLE in ev.flags
    assert ev.max_allowed_weight == D("0.05")
    assert D(0) < ev.recommended_weight <= D("0.05")


def test_short_sample_shrinkage_monotonically_reduces_uncapped_kelly_weight():
    # High vol keeps quarter-Kelly strictly below the 0.05 pilot cap so shrinkage is directly visible on recommended_weight.
    ev7 = lev.evaluate_sleeve_evidence(_make_record(active_days=7, observed_sharpe=D("3.5"), annualized_vol=D("12.0")), now_ms=NOW_MS)
    ev14 = lev.evaluate_sleeve_evidence(_make_record(active_days=14, observed_sharpe=D("3.5"), annualized_vol=D("12.0")), now_ms=NOW_MS)
    ev27 = lev.evaluate_sleeve_evidence(_make_record(active_days=27, observed_sharpe=D("3.5"), annualized_vol=D("12.0")), now_ms=NOW_MS)
    assert ev7.shrinkage_factor < ev14.shrinkage_factor < ev27.shrinkage_factor < D(1)
    assert ev7.recommended_weight < ev14.recommended_weight < ev27.recommended_weight < D("0.05")


def test_exact_28_active_days_graduates_to_certified_live():
    rec = _make_record(active_days=28, observed_sharpe=D("3.6"), max_drawdown_pct=D("0.04"))
    ev = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert ev.status == lev.STATUS_CERTIFIED_LIVE
    assert ev.shrinkage_factor == D(1)
    assert lev.FLAG_PROBATION_SHORT_SAMPLE not in ev.flags
    assert ev.max_allowed_weight == lev.DEFAULT_MAX_SLEEVE_WEIGHT


def test_suspicious_high_sharpe_short_sample_track2_forensics_flag_and_zero_weight():
    # Track 2 Forensics pattern: 3-17 active days with Sharpe > 5.0 -> probation + suspicious audit -> 0 live capital.
    rec = _make_record(sleeve_id="burst_11d", active_days=11, observed_sharpe=D("5.80"), max_drawdown_pct=D("0.02"))
    ev = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert ev.status == lev.STATUS_PROBATION_SHORT_SAMPLE
    assert ev.audit_required is True
    assert ev.eligible_for_live is False
    with localcontext(Context(prec=60)):
        assert ev.shrinkage_factor == D(11) / D(28)
    assert lev.FLAG_PROBATION_SHORT_SAMPLE in ev.flags
    assert lev.FLAG_SUSPICIOUS_SHARPE_AUDIT_REQUIRED in ev.flags
    assert ev.recommended_weight == D(0)


def test_suspicious_high_sharpe_between_28_and_59_days_triggers_audit_required():
    rec = _make_record(sleeve_id="audit_45d", active_days=45, observed_sharpe=D("4.01"), max_drawdown_pct=D("0.04"))
    ev = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    assert ev.status == lev.STATUS_AUDIT_REQUIRED
    assert ev.audit_required is True
    assert ev.eligible_for_live is False
    assert lev.FLAG_SUSPICIOUS_SHARPE_AUDIT_REQUIRED in ev.flags
    assert ev.recommended_weight == D(0)


def test_suspicious_sharpe_exact_boundaries_not_flagged():
    # Exact boundary: observed_sharpe == 4.0 (< 60 days) OR active_days == 60 (> 4.0 Sharpe).
    ev_sr4 = lev.evaluate_sleeve_evidence(_make_record(active_days=45, observed_sharpe=D("4.0")), now_ms=NOW_MS)
    ev_60d = lev.evaluate_sleeve_evidence(_make_record(active_days=60, observed_sharpe=D("5.2")), now_ms=NOW_MS)
    assert ev_sr4.audit_required is False
    assert ev_sr4.status == lev.STATUS_CERTIFIED_LIVE
    assert lev.FLAG_SUSPICIOUS_SHARPE_AUDIT_REQUIRED not in ev_sr4.flags
    assert ev_60d.audit_required is False
    assert ev_60d.status == lev.STATUS_CERTIFIED_LIVE
    assert lev.FLAG_SUSPICIOUS_SHARPE_AUDIT_REQUIRED not in ev_60d.flags


@pytest.mark.parametrize("bad_sr", [D("-1.5"), D("-0.01"), D("0")])
def test_non_positive_sharpe_hard_rejected_zero_weight(bad_sr):
    ev = lev.evaluate_sleeve_evidence(_make_record(observed_sharpe=bad_sr), now_ms=NOW_MS)
    assert ev.status == lev.STATUS_REJECTED_FOR_LIVE
    assert ev.eligible_for_live is False
    assert ev.recommended_weight == D(0)
    assert lev.FLAG_NON_POSITIVE_SHARPE in ev.rejection_reasons


def test_dsr_below_half_hard_rejected_zero_weight():
    # Positive Sharpe 2.0 cannot beat M=320 hurdle SR_0 ~ 2.653 -> DSR < 0.50 -> REJECTED_FOR_LIVE.
    ev = lev.evaluate_sleeve_evidence(_make_record(observed_sharpe=D("2.0"), active_days=180, num_trials=320), now_ms=NOW_MS)
    assert ev.dsr < D("0.50")
    assert ev.status == lev.STATUS_REJECTED_FOR_LIVE
    assert ev.recommended_weight == D(0)
    assert lev.FLAG_DSR_BELOW_THRESHOLD in ev.rejection_reasons


def test_excess_drawdown_hard_rejected_and_exact_10pct_boundary_passes():
    ev_reject = lev.evaluate_sleeve_evidence(_make_record(max_drawdown_pct=D("0.100001")), now_ms=NOW_MS)
    ev_ok = lev.evaluate_sleeve_evidence(_make_record(max_drawdown_pct=D("0.10")), now_ms=NOW_MS)
    assert ev_reject.status == lev.STATUS_REJECTED_FOR_LIVE
    assert ev_reject.recommended_weight == D(0)
    assert lev.FLAG_MAX_DRAWDOWN_EXCEEDED in ev_reject.rejection_reasons
    assert ev_ok.status == lev.STATUS_CERTIFIED_LIVE
    assert ev_ok.recommended_weight > D(0)


def test_slippage_gap_above_1_5x_model_applies_haircut_and_warns():
    clean = lev.evaluate_sleeve_evidence(
        _make_record(observed_sharpe=D("3.4"), annualized_vol=D("2.5"), realized_slippage_bps=D("2.0"), model_slippage_bps=D("2.0"), daily_turnover=D("0.2")),
        now_ms=NOW_MS,
    )
    gapped = lev.evaluate_sleeve_evidence(
        _make_record(observed_sharpe=D("3.4"), annualized_vol=D("2.5"), realized_slippage_bps=D("6.0"), model_slippage_bps=D("2.0"), daily_turnover=D("0.2")),
        now_ms=NOW_MS,
    )
    assert lev.FLAG_EXECUTION_GAP_WARN not in clean.flags
    assert clean.slippage_haircut_factor == D(1)
    assert lev.FLAG_EXECUTION_GAP_WARN in gapped.flags
    assert gapped.slippage_ratio == D(3)
    assert gapped.slippage_haircut_factor == D("0.5")
    assert gapped.excess_slippage_apr > D(0)
    assert gapped.dsr_shrunk_kelly_weight < clean.dsr_shrunk_kelly_weight
    assert gapped.recommended_weight < clean.recommended_weight


def test_slippage_exact_1_5x_boundary_does_not_warn():
    ev = lev.evaluate_sleeve_evidence(
        _make_record(realized_slippage_bps=D("3.0"), model_slippage_bps=D("2.0")),
        now_ms=NOW_MS,
    )
    assert lev.FLAG_EXECUTION_GAP_WARN not in ev.flags
    assert ev.slippage_haircut_factor == D(1)


def test_zero_model_slippage_with_positive_realized_slippage_warns_and_haircuts():
    ev = lev.evaluate_sleeve_evidence(
        _make_record(realized_slippage_bps=D("10.0"), model_slippage_bps=D("0.0")),
        now_ms=NOW_MS,
    )
    assert lev.FLAG_EXECUTION_GAP_WARN in ev.flags
    assert ev.slippage_ratio is None
    assert ev.slippage_haircut_factor == D("0.5")


def test_funding_drag_eroding_edge_rejects_and_negative_drag_never_inflates():
    eroded = lev.evaluate_sleeve_evidence(
        _make_record(observed_sharpe=D("3.4"), annualized_vol=D("0.10"), funding_drag_apr_pct=D("0.40")),
        now_ms=NOW_MS,
    )
    assert eroded.net_expected_return_apr <= D(0)
    assert eroded.status == lev.STATUS_REJECTED_FOR_LIVE
    assert eroded.recommended_weight == D(0)
    assert lev.FLAG_NET_EDGE_NON_POSITIVE in eroded.rejection_reasons

    neutral = lev.evaluate_sleeve_evidence(
        _make_record(observed_sharpe=D("3.4"), annualized_vol=D("2.0"), funding_drag_apr_pct=D("0.0")),
        now_ms=NOW_MS,
    )
    tailwind = lev.evaluate_sleeve_evidence(
        _make_record(observed_sharpe=D("3.4"), annualized_vol=D("2.0"), funding_drag_apr_pct=D("-0.10")),
        now_ms=NOW_MS,
    )
    assert tailwind.net_expected_return_apr == neutral.net_expected_return_apr
    assert tailwind.recommended_weight == neutral.recommended_weight


# --------------------------------------------------------------------------- 5. Kelly Allocator, Caps & DEFCON


def test_allocator_exact_quarter_kelly_formula_when_uncapped():
    rec = _make_record(
        sleeve_id="uncapped",
        active_days=120,
        observed_sharpe=D("3.20"),
        annualized_vol=D("5.00"),
        realized_slippage_bps=D("2.0"),
        model_slippage_bps=D("2.0"),
        funding_drag_apr_pct=D("0.0"),
    )
    alloc = lev.allocate_certified_sleeves([rec], now_ms=NOW_MS, max_sleeve_weight=D("0.50"))
    ev = alloc.evaluations[0]
    expected_full = (D("3.20") * D("5.00")) / (D("5.00") ** 2)
    expected_q = D("0.25") * expected_full * ev.dsr
    assert ev.full_kelly_weight == expected_full
    assert alloc.weights["uncapped"] == expected_q.quantize(D("0.000001"), rounding="ROUND_DOWN")
    assert alloc.total_allocated_weight + alloc.cash_reserve_weight == D(1)


def test_allocator_enforces_max_sleeve_weight_and_hard_probation_cap():
    certified = _make_record("cert_a", active_days=180, observed_sharpe=D("3.8"), annualized_vol=D("0.12"))
    pilot = _make_record("pilot_b", active_days=20, observed_sharpe=D("3.8"), annualized_vol=D("0.12"))
    alloc = lev.allocate_certified_sleeves(
        [certified, pilot],
        now_ms=NOW_MS,
        max_sleeve_weight=D("0.20"),
        max_probation_weight=D("0.05"),
        allow_probation=True,
    )
    assert alloc.weights["cert_a"] == D("0.200000")
    assert alloc.weights["pilot_b"] == D("0.050000")
    assert alloc.total_allocated_weight == D("0.250000")
    assert alloc.cash_reserve_weight == D("0.750000")

    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.allocate_certified_sleeves([certified], now_ms=NOW_MS, max_probation_weight=D("0.06"))


def test_allocator_allow_probation_false_zeros_pilot_sleeves():
    certified = _make_record("cert_a", active_days=180, observed_sharpe=D("3.8"), annualized_vol=D("0.15"))
    pilot = _make_record("pilot_b", active_days=18, observed_sharpe=D("3.8"), annualized_vol=D("0.15"))
    alloc = lev.allocate_certified_sleeves([certified, pilot], now_ms=NOW_MS, allow_probation=False)
    assert alloc.weights["cert_a"] > D(0)
    assert alloc.weights["pilot_b"] == D(0)
    assert alloc.total_allocated_weight + alloc.cash_reserve_weight == D(1)


def test_allocator_exact_decimal_simplex_conservation_when_total_cap_binds():
    sleeves = [
        _make_record(f"s_{i}", active_days=180, observed_sharpe=D("3.7"), annualized_vol=D("0.12"))
        for i in range(6)
    ]
    alloc = lev.allocate_certified_sleeves(
        sleeves,
        now_ms=NOW_MS,
        max_sleeve_weight=D("0.25"),
        max_total_weight=D("1.00"),
    )
    assert all(w <= D("0.25") for w in alloc.weights.values())
    assert sum(alloc.weights.values(), D(0)) == D("1.000000")
    assert alloc.total_allocated_weight == D("1.000000")
    assert alloc.cash_reserve_weight == D("0.000000")
    assert alloc.total_allocated_weight + alloc.cash_reserve_weight == D(1)


def test_allocator_non_divisible_dust_conservation_preserves_exact_cap():
    sleeves = [
        _make_record(f"tri_{i}", active_days=180, observed_sharpe=D("3.8"), annualized_vol=D("0.10"))
        for i in range(3)
    ]
    alloc = lev.allocate_certified_sleeves(
        sleeves,
        now_ms=NOW_MS,
        max_sleeve_weight=D("0.40"),
        max_total_weight=D("1.00"),
    )
    assert sum(alloc.weights.values(), D(0)) == D("1.000000")
    assert alloc.total_allocated_weight == D("1.000000")
    assert alloc.cash_reserve_weight == D("0.000000")
    assert all(w <= D("0.40") for w in alloc.weights.values())


def test_allocator_defcon_5_4_3_budget_scaling_is_monotone():
    sleeves = [
        _make_record("a", active_days=180, observed_sharpe=D("3.6"), annualized_vol=D("0.15")),
        _make_record("b", active_days=180, observed_sharpe=D("3.5"), annualized_vol=D("0.15")),
    ]
    a5 = lev.allocate_certified_sleeves(sleeves, now_ms=NOW_MS, defcon=lev.DEFCON_5_CALM)
    a4 = lev.allocate_certified_sleeves(sleeves, now_ms=NOW_MS, defcon=lev.DEFCON_4_GUARDED)
    a3 = lev.allocate_certified_sleeves(sleeves, now_ms=NOW_MS, defcon=lev.DEFCON_3_ELEVATED)
    assert a5.total_allocated_weight > a4.total_allocated_weight > a3.total_allocated_weight > D(0)
    assert a4.weights["a"] == (a5.weights["a"] * D("0.75")).quantize(D("0.000001"))
    assert a3.weights["a"] == (a5.weights["a"] * D("0.50")).quantize(D("0.000001"))


def test_defcon_2_blocks_all_new_promotions_when_no_current_weights():
    sleeves = [_make_record("new_alpha", active_days=180, observed_sharpe=D("3.7"))]
    alloc = lev.allocate_certified_sleeves(sleeves, now_ms=NOW_MS, defcon=lev.DEFCON_2_SEVERE)
    assert alloc.new_promotions_allowed is False
    assert alloc.reduce_only is True
    assert alloc.weights["new_alpha"] == D(0)
    assert alloc.total_allocated_weight == D(0)
    assert alloc.cash_reserve_weight == D("1.000000")
    assert lev.FLAG_DEFCON_REDUCE_ONLY in alloc.warnings
    assert lev.FLAG_BLOCKED_DEFCON_NO_NEW_PROMOTION in alloc.warnings


def test_defcon_2_strictly_reduce_only_for_existing_sleeves():
    sleeves = [
        _make_record("existing_small", active_days=180, observed_sharpe=D("3.8"), annualized_vol=D("0.12")),
        _make_record("existing_large", active_days=180, observed_sharpe=D("3.8"), annualized_vol=D("0.12")),
        _make_record("existing_bad", active_days=180, observed_sharpe=D("-0.5"), annualized_vol=D("0.15")),
        _make_record("brand_new", active_days=180, observed_sharpe=D("3.8"), annualized_vol=D("0.12")),
    ]
    curr = {
        "existing_small": D("0.03"),
        "existing_large": D("0.20"),
        "existing_bad": D("0.15"),
    }
    alloc = lev.allocate_certified_sleeves(
        sleeves,
        now_ms=NOW_MS,
        defcon=lev.DEFCON_2_SEVERE,
        current_weights=curr,
        max_sleeve_weight=D("0.25"),
    )
    assert alloc.weights["brand_new"] == D(0)  # zero new promotions
    assert alloc.weights["existing_bad"] == D(0)  # risk reduction never blocked
    assert alloc.weights["existing_small"] <= D("0.03")  # never increases above curr_w
    assert alloc.weights["existing_large"] <= D("0.0625")  # 0.25 * 0.25 DEFCON cap
    assert all(alloc.weight_deltas[k] <= D(0) for k in alloc.weight_deltas)
    assert alloc.total_allocated_weight + alloc.cash_reserve_weight == D(1)


def test_defcon_1_emergency_flattens_all_sleeves_to_zero():
    sleeves = [_make_record("held_alpha", active_days=180, observed_sharpe=D("3.8"))]
    alloc = lev.allocate_certified_sleeves(
        sleeves,
        now_ms=NOW_MS,
        defcon=lev.DEFCON_1_EMERGENCY,
        current_weights={"held_alpha": D("0.20")},
    )
    assert alloc.new_promotions_allowed is False
    assert alloc.reduce_only is True
    assert alloc.weights["held_alpha"] == D(0)
    assert alloc.weight_deltas["held_alpha"] == D("-0.20")
    assert alloc.total_allocated_weight == D(0)
    assert alloc.cash_reserve_weight == D("1.000000")
    assert lev.FLAG_DEFCON_EMERGENCY_FLATTEN in alloc.warnings


def test_missing_telemetry_for_currently_held_sleeve_flattens_fail_closed():
    sleeves = [_make_record("live_a", active_days=180, observed_sharpe=D("3.6"))]
    alloc = lev.allocate_certified_sleeves(
        sleeves,
        now_ms=NOW_MS,
        current_weights={"live_a": D("0.10"), "vanished_sleeve": D("0.12")},
    )
    assert alloc.weights["vanished_sleeve"] == D(0)
    assert alloc.weight_deltas["vanished_sleeve"] == D("-0.12")
    assert lev.FLAG_MISSING_SLEEVE_TELEMETRY in alloc.warnings
    assert alloc.total_allocated_weight + alloc.cash_reserve_weight == D(1)


def test_empty_records_allocates_zero_and_conserves_cash():
    alloc = lev.allocate_certified_sleeves([], now_ms=NOW_MS)
    assert alloc.weights == {}
    assert alloc.total_allocated_weight == D(0)
    assert alloc.cash_reserve_weight == D("1.000000")


# --------------------------------------------------------------------------- 6. Fail-closed validation & security


def test_stale_telemetry_fails_closed_and_exact_boundary_is_fresh():
    stale_ts = NOW_MS - lev.DEFAULT_MAX_AGE_MS - 1
    edge_ts = NOW_MS - lev.DEFAULT_MAX_AGE_MS
    ev_stale = lev.evaluate_sleeve_evidence(_make_record(timestamp_ms=stale_ts), now_ms=NOW_MS)
    ev_edge = lev.evaluate_sleeve_evidence(_make_record(timestamp_ms=edge_ts), now_ms=NOW_MS)
    assert ev_stale.is_stale is True
    assert ev_stale.status == lev.STATUS_REJECTED_FOR_LIVE
    assert ev_stale.psr == D(0)
    assert ev_stale.dsr == D(0)
    assert ev_stale.recommended_weight == D(0)
    assert lev.FLAG_STALE_TELEMETRY in ev_stale.rejection_reasons
    assert ev_edge.is_stale is False
    assert ev_edge.status == lev.STATUS_CERTIFIED_LIVE


def test_future_timestamp_raises_and_degrades_snapshot_fail_closed():
    rec = _make_record(timestamp_ms=NOW_MS + 1)
    with pytest.raises(lev.LiveEdgeTelemetryError, match="future"):
        lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    snap = lev.build_live_edge_snapshot([rec], now_ms=NOW_MS)
    assert lev.verify_live_edge_snapshot(snap) is True
    assert snap["summary"]["telemetry_valid"] is False
    assert snap["summary"]["total_allocated_weight"] == "0"
    assert snap["summary"]["cash_reserve_weight"] == "1"
    assert lev.FLAG_INVALID_TELEMETRY in snap["warnings"]


@pytest.mark.parametrize("bad_val", [
    float("nan"), float("inf"), float("-inf"),
    D("NaN"), D("sNaN"), D("Infinity"), D("-Infinity"),
    "NaN", "Inf", "-Inf", "", None, True, False,
])
@pytest.mark.parametrize("field_name", [
    "observed_sharpe", "annualized_vol", "skewness", "excess_kurtosis",
    "max_drawdown_pct", "realized_slippage_bps", "model_slippage_bps",
    "funding_drag_apr_pct", "daily_turnover",
])
def test_non_finite_and_bool_numeric_fields_fail_closed(field_name, bad_val):
    rec = _make_record(**{field_name: bad_val})
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)


@pytest.mark.parametrize("bad_int", [True, False, -1, 1.5, "10", None])
def test_bool_and_invalid_integer_fields_rejected(bad_int):
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(active_days=bad_int, total_days=100), now_ms=NOW_MS)
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(num_trials=bad_int), now_ms=NOW_MS)
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(), now_ms=bad_int)


def test_domain_invariant_rejections():
    # active_days > total_days
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(active_days=50, total_days=40), now_ms=NOW_MS)
    # annualized_vol <= 0
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(annualized_vol=0), now_ms=NOW_MS)
    # excess_kurtosis < -2
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(excess_kurtosis=D("-2.01")), now_ms=NOW_MS)
    # max_drawdown_pct > 1 or < 0
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(max_drawdown_pct=D("1.01")), now_ms=NOW_MS)
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(max_drawdown_pct=D("-0.01")), now_ms=NOW_MS)
    # missing timestamp_ms
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.evaluate_sleeve_evidence(_make_record(timestamp_ms=None), now_ms=NOW_MS)
    # max_total_weight > 1
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.allocate_certified_sleeves([_make_record()], now_ms=NOW_MS, max_total_weight=D("1.01"))
    # unknown DEFCON
    with pytest.raises(lev.LiveEdgeTelemetryError):
        lev.allocate_certified_sleeves([_make_record()], now_ms=NOW_MS, defcon="DEFCON_9_FAKE")


@pytest.mark.parametrize("secret_key", [
    "api_key", "private_key", "mnemonic", "customer_id", "client_order_id", "email", "authorization",
])
def test_three_plane_isolation_refuses_secret_and_customer_fields(secret_key):
    payload = {
        "sleeve_id": "clean",
        "active_days": 120,
        "total_days": 120,
        "observed_sharpe": D("3.5"),
        "annualized_vol": D("0.15"),
        "skewness": 0,
        "excess_kurtosis": 0,
        "max_drawdown_pct": D("0.04"),
        "realized_slippage_bps": D("2"),
        "model_slippage_bps": D("2"),
        "funding_drag_apr_pct": 0,
        "daily_turnover": D("0.2"),
        "timestamp_ms": FRESH_TS,
        secret_key: "redacted_value",
    }
    with pytest.raises(lev.ThreePlaneIsolationError):
        lev.evaluate_sleeve_evidence(payload, now_ms=NOW_MS)
    # Must never be swallowed by snapshot fail-closed degradation.
    with pytest.raises(lev.ThreePlaneIsolationError):
        lev.build_live_edge_snapshot([payload], now_ms=NOW_MS)


def test_evm_address_masking_in_sleeve_id_and_snapshot():
    raw_addr = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf12"
    rec = _make_record(sleeve_id=f"vault_{raw_addr}_carry")
    snap = lev.build_live_edge_snapshot([rec], now_ms=NOW_MS)
    assert lev.verify_live_edge_snapshot(snap) is True
    serialized = json.dumps(snap, sort_keys=True)
    assert raw_addr not in serialized
    assert raw_addr.lower() not in serialized
    assert re.search(r"0[xX][0-9a-fA-F]{40}", serialized) is None
    assert snap["sleeves"][0]["sleeve_id"] == "vault_0xabcd...ef12_carry"


def test_long_64hex_key_material_in_sleeve_id_is_refused():
    fake_key = "0x" + ("ab" * 32)
    rec = _make_record(sleeve_id=f"bad_{fake_key}")
    with pytest.raises(lev.ThreePlaneIsolationError):
        lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS)
    with pytest.raises(lev.ThreePlaneIsolationError):
        lev.build_live_edge_snapshot([rec], now_ms=NOW_MS)


def test_duplicate_sleeve_id_after_address_masking_rejected():
    addr_upper = "0xABCDEF0123456789ABCDEF0123456789ABCDEF12"
    addr_lower = addr_upper.lower()
    with pytest.raises(lev.LiveEdgeTelemetryError, match="duplicate"):
        lev.allocate_certified_sleeves(
            [_make_record(addr_upper), _make_record(addr_lower)],
            now_ms=NOW_MS,
        )


def test_verifier_rejects_unmasked_address_even_with_recomputed_sha256():
    snap = lev.build_live_edge_snapshot([_make_record("ok_sleeve")], now_ms=NOW_MS)
    tampered = copy.deepcopy(snap)
    raw_addr = "0x111122223333444455556666777788889999aaaa"
    tampered["sleeves"][0]["sleeve_id"] = raw_addr
    body = {k: v for k, v in tampered.items() if k != "content_sha256"}
    canonical = json.dumps(body, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("ascii")
    tampered["content_sha256"] = hashlib.sha256(canonical).hexdigest()
    assert lev.verify_live_edge_snapshot(tampered) is False


# --------------------------------------------------------------------------- 7. Tamper detection, causality & CLI


def test_snapshot_seal_verification_and_tamper_detection():
    snap = lev.build_offline_sample_snapshot(now_ms=NOW_MS)
    assert lev.verify_live_edge_snapshot(snap) is True
    assert snap == lev.build_offline_sample_snapshot(now_ms=NOW_MS)

    # Tamper weight
    t1 = copy.deepcopy(snap)
    t1["allocation"]["weights"]["ml"] = "0.25"
    assert lev.verify_live_edge_snapshot(t1) is False

    # Tamper Lane A safety flag (even if hash recomputed!)
    t2 = copy.deepcopy(snap)
    t2["live_order_capable"] = True
    body = {k: v for k, v in t2.items() if k != "content_sha256"}
    t2["content_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    assert lev.verify_live_edge_snapshot(t2) is False

    # Tamper dry_run_only flag (even if hash recomputed!)
    t3 = copy.deepcopy(snap)
    t3["allocation"]["dry_run_only"] = False
    body3 = {k: v for k, v in t3.items() if k != "content_sha256"}
    t3["content_sha256"] = hashlib.sha256(
        json.dumps(body3, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    assert lev.verify_live_edge_snapshot(t3) is False

    # Tamper digest hex / extra key / wrong type
    t4 = copy.deepcopy(snap)
    t4["content_sha256"] = "0" * 64
    assert lev.verify_live_edge_snapshot(t4) is False

    t5 = copy.deepcopy(snap)
    t5["extra"] = 1
    assert lev.verify_live_edge_snapshot(t5) is False

    assert lev.verify_live_edge_snapshot("not-a-dict") is False
    assert lev.verify_live_edge_snapshot({}) is False


def test_snapshot_verifier_rejects_raw_float_in_payload():
    snap = lev.build_live_edge_snapshot([_make_record()], now_ms=NOW_MS)
    t = copy.deepcopy(snap)
    t["summary"]["total_allocated_weight"] = 0.25
    body = {k: v for k, v in t.items() if k != "content_sha256"}
    t["content_sha256"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    assert lev.verify_live_edge_snapshot(t) is False


def _build_replay_frames() -> list[dict]:
    day_ms = 86_400_000
    frames = []
    # 7 daily frames showing sleeve graduation from probation -> certified, slippage shock, and DEFCON transitions.
    schedule = [
        (14, "3.40", "2.0", lev.DEFCON_5_CALM),
        (21, "3.55", "2.1", lev.DEFCON_5_CALM),
        (28, "3.60", "2.0", lev.DEFCON_4_GUARDED),
        (35, "3.50", "5.5", lev.DEFCON_3_ELEVATED),
        (42, "3.65", "2.2", lev.DEFCON_2_SEVERE),
        (50, "3.70", "2.0", lev.DEFCON_5_CALM),
        (65, "4.20", "2.0", lev.DEFCON_5_CALM),
    ]
    for idx, (active_d, sr, slip, defcon) in enumerate(schedule):
        t_now = NOW_MS + idx * day_ms
        frames.append({
            "now_ms": t_now,
            "defcon": defcon,
            "records": [
                {
                    "sleeve_id": "core_carry",
                    "active_days": active_d,
                    "total_days": active_d + 5,
                    "observed_sharpe": D(sr),
                    "annualized_vol": D("0.15"),
                    "skewness": D("-0.10"),
                    "excess_kurtosis": D("1.00"),
                    "max_drawdown_pct": D("0.04"),
                    "realized_slippage_bps": D(slip),
                    "model_slippage_bps": D("2.0"),
                    "funding_drag_apr_pct": D("0.00"),
                    "daily_turnover": D("0.20"),
                    "num_trials": 320,
                    "timestamp_ms": t_now - 30_000,
                },
                {
                    "sleeve_id": "ml",
                    "active_days": 90 + idx,
                    "total_days": 100 + idx,
                    "observed_sharpe": D("-0.60"),
                    "annualized_vol": D("0.20"),
                    "skewness": D("-0.30"),
                    "excess_kurtosis": D("2.00"),
                    "max_drawdown_pct": D("0.07"),
                    "realized_slippage_bps": D("3.0"),
                    "model_slippage_bps": D("2.0"),
                    "funding_drag_apr_pct": D("0.01"),
                    "daily_turnover": D("0.30"),
                    "num_trials": 320,
                    "timestamp_ms": t_now - 30_000,
                },
            ],
        })
    return frames


def test_prove_causality_passes_on_live_edge_digest_series():
    frames = _build_replay_frames()
    proof = replay.prove_causality(lev.live_edge_digest_series, frames, cuts=[1, 2, 4, 6], seed=42)
    assert proof["passed"] is True
    assert proof["offending_index"] is None
    assert set(proof["prefix_sha256"]) == {1, 2, 4, 6}
    assert all(len(digest) == 64 for digest in proof["prefix_sha256"].values())
    assert proof == replay.prove_causality(lev.live_edge_digest_series, frames, cuts=[1, 2, 4, 6], seed=42)


def test_prove_causality_negative_control_catches_future_return_lookahead():
    frames = _build_replay_frames()

    def leaky_digest_series(rows):
        # Deliberate future-return lookahead bug: blend frame i's Sharpe with frame i+1's future Sharpe.
        mutated = copy.deepcopy(list(rows))
        for i in range(len(mutated) - 1):
            cur_recs = mutated[i].get("records", [])
            nxt_recs = mutated[i + 1].get("records", [])
            if cur_recs and nxt_recs:
                cur_sr = cur_recs[0].get("observed_sharpe")
                nxt_sr = nxt_recs[0].get("observed_sharpe")
                if isinstance(cur_sr, (int, float, Decimal)) and isinstance(nxt_sr, (int, float, Decimal)):
                    cur_recs[0]["observed_sharpe"] = (D(str(cur_sr)) + D(str(nxt_sr))) / D(2)
        return lev.live_edge_digest_series(mutated)

    proof = replay.prove_causality(leaky_digest_series, frames, cuts=[3], seed=7)
    assert proof["passed"] is False
    assert proof["offending_index"] == 2
    assert proof["actual_sha256"] != proof["prefix_sha256"][3]


def test_digest_series_handles_bad_frames_without_breaking_chain_and_rejects_secrets():
    frames = _build_replay_frames()[:3]
    bad_frame = {"now_ms": frames[0]["now_ms"], "records": frames[0]["records"]}  # non-advancing clock
    out = lev.live_edge_digest_series([frames[0], bad_frame, frames[1]])
    assert len(out) == 3
    assert out[0] != out[1]
    assert out[2] != out[1]
    # Skipping bad_frame must produce the exact same chained digest for frames[1] as [frames[0], frames[1]]!
    clean = lev.live_edge_digest_series([frames[0], frames[1]])
    assert out[0] == clean[0]
    assert out[2] == clean[1]

    secret_frame = copy.deepcopy(frames[0])
    secret_frame["records"][0]["private_key"] = "forbidden"
    with pytest.raises(lev.ThreePlaneIsolationError):
        lev.live_edge_digest_series([secret_frame])


def test_offline_sample_reflects_track2_forensics_regimes():
    snap = lev.build_offline_sample_snapshot(now_ms=NOW_MS)
    assert lev.verify_live_edge_snapshot(snap) is True
    by_id = {s["sleeve_id"]: s for s in snap["sleeves"]}
    weights = snap["allocation"]["weights"]

    assert by_id["hl_core_carry"]["status"] == lev.STATUS_CERTIFIED_LIVE
    assert D(weights["hl_core_carry"]) > D(0)

    assert by_id["trend_vt_exec"]["status"] == lev.STATUS_CERTIFIED_LIVE
    assert lev.FLAG_EXECUTION_GAP_WARN in by_id["trend_vt_exec"]["flags"]
    assert D(by_id["trend_vt_exec"]["slippage_haircut_factor"]) == D("0.5")

    assert by_id["basis_pilot_short"]["status"] == lev.STATUS_PROBATION_SHORT_SAMPLE
    assert D(0) < D(weights["basis_pilot_short"]) <= D("0.05")

    assert by_id["short_burst_5x"]["audit_required"] is True
    assert lev.FLAG_SUSPICIOUS_SHARPE_AUDIT_REQUIRED in by_id["short_burst_5x"]["flags"]
    assert D(weights["short_burst_5x"]) == D(0)

    for bad in ("ml", "macro", "superatr_breadth"):
        assert by_id[bad]["status"] == lev.STATUS_REJECTED_FOR_LIVE
        assert D(weights[bad]) == D(0)

    total = D(snap["allocation"]["total_allocated_weight"])
    cash = D(snap["allocation"]["cash_reserve_weight"])
    assert total + cash == D(1)


def test_atomic_cli_writes_verified_snapshot_with_no_temp_leftovers(tmp_path):
    out_file = tmp_path / "nested" / "live_edge_validator.json"
    proc = subprocess.run(
        [
            sys.executable, "-X", "specialize=0", "-m", "apex.live_edge_validator",
            "--offline-sample", "--out", str(out_file),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    assert out_file.is_file()
    leftovers = list(out_file.parent.glob("*.tmp"))
    assert leftovers == []
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert lev.verify_live_edge_snapshot(loaded) is True
    assert loaded == lev.build_offline_sample_snapshot()


def test_write_snapshot_atomic_refuses_unverified_payload(tmp_path):
    out_file = tmp_path / "snap.json"
    good = lev.build_offline_sample_snapshot(now_ms=NOW_MS)
    lev.write_snapshot_atomic(out_file, good)
    before = out_file.read_bytes()

    tampered = copy.deepcopy(good)
    tampered["allocation"]["weights"]["ml"] = "0.99"
    with pytest.raises(ValueError, match="unverified"):
        lev.write_snapshot_atomic(out_file, tampered)
    assert out_file.read_bytes() == before


# --------------------------------------------------------------------------- 8. Additional edge cases & policy controls


def test_activity_ratio_exact_decimal_and_zero_total_days():
    ev = lev.evaluate_sleeve_evidence(_make_record(active_days=45, total_days=90), now_ms=NOW_MS)
    assert ev.activity_ratio == D("0.5")
    ev_zero = lev.evaluate_sleeve_evidence(_make_record(active_days=0, total_days=0), now_ms=NOW_MS)
    assert ev_zero.activity_ratio == D(0)
    assert ev_zero.status == lev.STATUS_REJECTED_FOR_LIVE


def test_custom_policy_thresholds_min_dsr_drawdown_and_kelly_fraction():
    rec = _make_record(active_days=120, observed_sharpe=D("3.1"), annualized_vol=D("4.0"), max_drawdown_pct=D("0.07"))
    strict = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS, min_dsr=D("0.90"))
    assert strict.status == lev.STATUS_REJECTED_FOR_LIVE
    assert lev.FLAG_DSR_BELOW_THRESHOLD in strict.rejection_reasons

    tight_dd = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS, max_drawdown_limit=D("0.05"))
    assert tight_dd.status == lev.STATUS_REJECTED_FOR_LIVE
    assert lev.FLAG_MAX_DRAWDOWN_EXCEEDED in tight_dd.rejection_reasons

    q_half = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS, kelly_fraction=D("0.50"))
    q_quarter = lev.evaluate_sleeve_evidence(rec, now_ms=NOW_MS, kelly_fraction=D("0.25"))
    assert q_half.quarter_kelly_weight == q_quarter.quarter_kelly_weight * D(2)


def test_zero_trial_sharpe_std_reduces_sr0_to_zero():
    assert lev.expected_max_sharpe(320, trial_sharpe_std_ann=0) == D(0)
    res = lev.compute_psr_dsr(observed_sharpe=D("1.5"), active_days=100, num_trials=320, trial_sharpe_std_ann=0)
    assert res["dsr"] == res["psr"]


def test_mapping_record_coercion_and_unexpected_field_rejection():
    as_dict = {
        "sleeve_id": "dict_sleeve",
        "active_days": 100,
        "total_days": 100,
        "observed_sharpe": "3.6",
        "annualized_vol": "0.15",
        "skewness": "0",
        "excess_kurtosis": "0.5",
        "max_drawdown_pct": "0.04",
        "realized_slippage_bps": "2.0",
        "model_slippage_bps": "2.0",
        "funding_drag_apr_pct": "0",
        "daily_turnover": "0.2",
        "timestamp_ms": FRESH_TS,
    }
    ev = lev.evaluate_sleeve_evidence(as_dict, now_ms=NOW_MS)
    assert ev.status == lev.STATUS_CERTIFIED_LIVE
    assert ev.num_trials == 320

    bad = {**as_dict, "unknown_column": 123}
    with pytest.raises(lev.LiveEdgeTelemetryError, match="unexpected"):
        lev.evaluate_sleeve_evidence(bad, now_ms=NOW_MS)


def test_current_weights_validation_rejects_bad_values_and_masks_addresses():
    raw_addr = "0x1234567890abcdef1234567890abcdef12345678"
    rec = _make_record(sleeve_id=raw_addr, active_days=120, observed_sharpe=D("3.8"))
    alloc = lev.allocate_certified_sleeves(
        [rec],
        now_ms=NOW_MS,
        defcon=lev.DEFCON_2_SEVERE,
        current_weights={raw_addr.upper(): D("0.10")},
    )
    masked_id = "0x1234...5678"
    assert masked_id in alloc.weights
    assert D(0) < alloc.weights[masked_id] <= D("0.10")

    for bad_curr in ({"a": D("-0.01")}, {"a": D("1.01")}, {"a": True}, {"a": float("nan")}):
        with pytest.raises(lev.LiveEdgeTelemetryError):
            lev.allocate_certified_sleeves([_make_record("a")], now_ms=NOW_MS, current_weights=bad_curr)


def test_defcon_2_total_budget_binding_across_many_existing_sleeves():
    sleeves = [
        _make_record(f"held_{i}", active_days=180, observed_sharpe=D("3.8"), annualized_vol=D("0.12"))
        for i in range(8)
    ]
    curr = {f"held_{i}": D("0.10") for i in range(8)}
    alloc = lev.allocate_certified_sleeves(
        sleeves,
        now_ms=NOW_MS,
        defcon=lev.DEFCON_2_SEVERE,
        current_weights=curr,
        max_sleeve_weight=D("0.25"),
        max_total_weight=D("1.00"),
    )
    assert alloc.effective_max_total_weight == D("0.250000")
    assert alloc.total_allocated_weight == D("0.250000")
    assert alloc.cash_reserve_weight == D("0.750000")
    assert all(alloc.weights[k] <= curr[k] for k in curr)


def test_snapshot_fails_closed_cleanly_on_nan_input():
    bad = _make_record(observed_sharpe=float("nan"))
    snap = lev.build_live_edge_snapshot([bad], now_ms=NOW_MS)
    assert lev.verify_live_edge_snapshot(snap) is True
    assert snap["summary"]["telemetry_valid"] is False
    assert snap["sleeves"] == []
    assert snap["allocation"]["weights"] == {}
    assert snap["allocation"]["total_allocated_weight"] == "0"
    assert snap["allocation"]["cash_reserve_weight"] == "1"
    assert lev.FLAG_INVALID_TELEMETRY in snap["warnings"]
    assert lev.FLAG_MANUAL_RISK_REVIEW_REQUIRED in snap["warnings"]


def test_digest_series_carries_causal_weights_into_defcon_2_frame():
    frames = _build_replay_frames()
    # Frame 4 is DEFCON_2_SEVERE; running from frame 0 carries prior allocated weights, whereas
    # starting cold at frame 4 has empty prior weights -> different valid digest!
    full = lev.live_edge_digest_series(frames[:5])
    cold_f4 = lev.live_edge_digest_series([frames[4]])
    assert len(full) == 5
    assert full[4] != cold_f4[0]

