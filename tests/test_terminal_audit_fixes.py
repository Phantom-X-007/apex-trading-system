"""Regression tests for Pre-Go-Live & Codex cross-model audit fixes across APEX Terminal Pro modules.

Covers:
  - Finding #9  (HIGH,   analytics_pro.py): Wipeout (<= 0 equity) preservation & recapitalization break.
  - Finding M14 (MEDIUM, analytics_pro.py): Exact intraday timestamp alignment before daily fallback.
  - Finding L05 (LOW,    analytics_pro.py): Log-wealth accumulation with distinct absorbing wipeout flag.
  - Finding #11 (MEDIUM, orderbook_depth.py): Unknown taker-fee rejection & quote timestamp skew/staleness guard.
  - Finding L04 (LOW,    orderbook_depth.py): Overflow-safe scaled centered regressors in _ols_slope.
  - Finding #14 (MEDIUM, licensing.py): Strict LP-safe export field allowlist on tear-sheet summaries.
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from apex.app import analytics_pro as AP
from apex.app import licensing as LIC
from apex.app import orderbook_depth as OBD


# --------------------------------------------------------------------------- Finding #9: Wipeout preservation
def test_finding9_equity_wipeout_to_zero_never_hidden_as_positive_return():
    """[100, 0, 101] MUST emit -1.0 wipeout return and max_dd == -1.0 (NEVER +1% and 0% DD)."""
    r = AP.equity_to_returns([100.0, 0.0, 101.0])
    assert len(r) == 1
    assert r.iloc[0] == pytest.approx(-1.0, abs=1e-12)
    assert r.attrs.get("wipeout_indices") == [1]
    assert r.attrs.get("recapitalization_indices") == [2]

    m = AP.portfolio_metrics(r)
    assert m["max_dd"] == pytest.approx(-1.0, abs=1e-12)
    assert m["current_dd"] == pytest.approx(-1.0, abs=1e-12)
    assert m["worst_day"] == pytest.approx(-1.0, abs=1e-12)
    assert m["best_day"] == pytest.approx(-1.0, abs=1e-12)
    assert m["win_rate"] == pytest.approx(0.0, abs=1e-12)
    json.dumps(m, allow_nan=False)


def test_finding9_negative_equity_wipeout_and_recapitalization_break():
    """Negative equity ([100, -5, 50] and post-recap continuation) records -100% DD without bridging."""
    r_neg = AP.equity_to_returns([100.0, -5.0, 50.0])
    assert list(r_neg) == [pytest.approx(-1.0, abs=1e-12)]
    m_neg = AP.portfolio_metrics(r_neg)
    assert m_neg["max_dd"] == pytest.approx(-1.0, abs=1e-12)
    assert m_neg["current_dd"] == pytest.approx(-1.0, abs=1e-12)

    # Continuing after recapitalization emits returns on recapitalized base, NEVER bridging 100 -> 101
    idx = pd.date_range("2026-01-01", periods=5, freq="D")
    eq = pd.Series([100.0, 110.0, 0.0, 101.0, 111.1], index=idx)
    r_cont = AP.equity_to_returns(eq)
    assert list(r_cont.round(6)) == [0.1, -1.0, 0.1]
    assert list(r_cont.index) == [idx[1], idx[2], idx[4]]
    assert r_cont.attrs.get("wipeout_indices") == [idx[2]]
    assert r_cont.attrs.get("recapitalization_indices") == [idx[3]]

    m_cont = AP.portfolio_metrics(r_cont)
    assert m_cont["max_dd"] == pytest.approx(-1.0, abs=1e-12)
    assert m_cont["current_dd"] == pytest.approx(-1.0, abs=1e-12)
    assert m_cont["cagr"] == pytest.approx(-1.0, abs=1e-12)
    assert m_cont["worst_day"] == pytest.approx(-1.0, abs=1e-12)
    json.dumps(m_cont, allow_nan=False)

    # Leading zero before initial funding is NOT a wipeout
    r_init = AP.equity_to_returns([0.0, 100.0, 110.0])
    assert list(r_init.round(6)) == [0.1]
    assert "wipeout_indices" not in r_init.attrs


# --------------------------------------------------------------------------- Finding M14: Intraday alignment
def test_finding_m14_intraday_exact_timestamps_preserved_without_date_truncation():
    """Intraday series on the same calendar day align on all exact timestamps (never collapsed to 1 day)."""
    idx = pd.date_range("2026-03-10 00:00:00", periods=12, freq="h")
    bench = pd.Series([0.005, -0.004, 0.003, -0.002, 0.006, -0.005, 0.004, -0.001, 0.002, -0.003, 0.005, -0.002], index=idx)
    port = 2.0 * bench + 0.0004
    hedge = -1.5 * bench

    m = AP.portfolio_metrics(port, benchmark_returns=bench, periods_per_year=365 * 24)
    assert m["days"] == 12
    assert m["benchmark_beta"] == pytest.approx(2.0, rel=1e-10)
    assert m["benchmark_corr"] == pytest.approx(1.0, rel=1e-10)
    assert m["information_ratio"] is not None

    cm = AP.correlation_matrix({"port": port, "bench": bench, "hedge": hedge})
    assert cm["overlap_days"][0][1] == 12
    assert cm["overlap_days"][0][2] == 12
    assert cm["pairs"]["port"]["bench"] == pytest.approx(1.0, rel=1e-10)
    assert cm["pairs"]["port"]["hedge"] == pytest.approx(-1.0, rel=1e-10)
    json.dumps(cm, allow_nan=False)


def test_finding_m14_misaligned_intraday_not_falsely_paired_while_distinct_daily_still_aligns():
    """Misaligned intraday timestamps must NOT collapse to calendar date; distinct daily timestamps still align."""
    # Misaligned intraday (:00 vs :30 across 2 days) -> must NOT spuriously align via date truncation
    idx_a = pd.date_range("2026-03-10 00:00:00", periods=8, freq="6h")
    idx_b = pd.date_range("2026-03-10 00:30:00", periods=8, freq="6h")
    sa = pd.Series([0.01, -0.01, 0.02, -0.02, 0.01, -0.01, 0.02, -0.02], index=idx_a)
    sb = pd.Series([0.01, -0.01, 0.02, -0.02, 0.01, -0.01, 0.02, -0.02], index=idx_b)

    cm_misaligned = AP.correlation_matrix({"a": sa, "b": sb})
    assert cm_misaligned["overlap_days"][0][1] == 0
    assert cm_misaligned["pairs"]["a"]["b"] is None

    # Distinct daily timestamps at different UTC hours (16:00 vs 00:00) -> safe daily fallback
    daily_a = pd.Series([0.01, -0.02, 0.03, -0.01, 0.02], index=pd.date_range("2026-03-01 16:00:00", periods=5, freq="D"))
    daily_b = pd.Series([0.005, -0.01, 0.015, -0.005, 0.01], index=pd.date_range("2026-03-01 00:00:00", periods=5, freq="D"))

    m_daily = AP.portfolio_metrics(daily_a, benchmark_returns=daily_b)
    assert m_daily["benchmark_beta"] == pytest.approx(2.0, rel=1e-10)
    assert m_daily["benchmark_corr"] == pytest.approx(1.0, rel=1e-10)


# --------------------------------------------------------------------------- Finding L05: Log-wealth underwater
def test_finding_l05_log_wealth_prevents_underflow_false_wipeout_and_overflow_corruption():
    """Extreme positive-wealth sequences never underflow to false -1.0; true <= -1.0 stays absorbing."""
    # 1100 periods of -50% (2^-1100 underflows IEEE-754 float64 to 0.0 linearly!) followed by 1100 periods of +100%
    returns_underflow_recovery = [-0.5] * 1100 + [1.0] * 1100
    uw = AP.underwater_series(returns_underflow_recovery)
    assert len(uw) == 2200
    assert uw[-1][1] == pytest.approx(0.0, abs=1e-9)
    # One step before full recovery, wealth is 0.5 -> drawdown is exactly -0.5
    assert uw[-2][1] == pytest.approx(-0.5, rel=1e-9)

    m_rec = AP.portfolio_metrics(returns_underflow_recovery)
    assert m_rec["current_dd"] == pytest.approx(0.0, abs=1e-9)
    json.dumps(m_rec, allow_nan=False)

    # Extreme positive growth beyond float64 overflow (11^400 >> 1.8e308) then -20% drop then +25% recovery
    returns_overflow = [10.0] * 400 + [-0.20, 0.25]
    uw_ov = AP.underwater_series(returns_overflow)
    assert uw_ov[-2][1] == pytest.approx(-0.20, rel=1e-12)
    assert uw_ov[-1][1] == pytest.approx(0.0, abs=1e-12)
    json.dumps(uw_ov, allow_nan=False)

    # True wipeout (1 + r <= 0) MUST remain permanently absorbing at -1.0
    uw_wiped = AP.underwater_series([0.10, -1.0, 0.50, 2.0])
    assert uw_wiped[0][1] == pytest.approx(0.0, abs=1e-12)
    assert uw_wiped[1][1] == pytest.approx(-1.0, abs=1e-12)
    assert uw_wiped[2][1] == pytest.approx(-1.0, abs=1e-12)
    assert uw_wiped[3][1] == pytest.approx(-1.0, abs=1e-12)


# --------------------------------------------------------------------------- Finding #11: Unknown fees & quote skew
@pytest.mark.parametrize(
    "fee_payload_a,fee_payload_b,expected_unknown",
    [
        ({}, {}, ["venue_a", "venue_b"]),
        ({"taker_fee_bp": None}, {"taker_fee_bp": None}, ["venue_a", "venue_b"]),
        ({"taker_fee_bp": float("nan")}, {"taker_fee_bp": 5.0}, ["venue_a"]),
        ({"fee_bp": float("inf")}, {"fee_bp": 4.0}, ["venue_a"]),
        ({"fee_bp": "nan"}, {"fee_bp": 4.0}, ["venue_a"]),
        ({"taker_fee_bp": -1.0}, {"taker_fee_bp": 4.0}, ["venue_a"]),
        ({"fee_bp": 4.0}, {"fee_bp": None}, ["venue_b"]),
    ],
)
def test_finding11_unknown_taker_fees_never_default_to_zero_or_flag_arb(fee_payload_a, fee_payload_b, expected_unknown):
    """Crossed quotes (ask 100 vs bid 100.01) with missing/None/NaN/invalid fees MUST NOT detect arb."""
    book_a = {"bids": [[99.98, 10.0]], "asks": [[100.00, 10.0]], **fee_payload_a}
    book_b = {"bids": [[100.01, 10.0]], "asks": [[100.03, 10.0]], **fee_payload_b}

    res = OBD.consolidate_books({"venue_a": book_a, "venue_b": book_b})
    assert res["crossed_spread_bp"] > 0.0
    assert res["fees_known"] is False
    assert res["fee_unknown_venues"] == expected_unknown
    assert res["arb_detected"] is False
    assert res["arb_opportunity"] is None
    assert res["fee_adjusted_crossed_spread_bp"] == 0.0
    assert res["net_arb_edge_bp"] is None
    assert res["arb_suppressed_reason"] == "unknown_taker_fees"
    for v in expected_unknown:
        assert res["venue_shares"][v]["fee_bp"] is None
        assert res["venue_shares"][v]["fee_known"] is False
    json.dumps(res, allow_nan=False)


def test_finding11_explicit_taker_fee_bp_and_timestamp_skew_suppression():
    """Skewed or stale timestamps suppress false live arb; synchronized fresh quotes with known fees detect real arb."""
    base_ts = 1_700_000_000_000.0

    # Skewed timestamps (15s apart > 2s default) -> MUST suppress arb despite huge cross and known fees
    skewed = OBD.consolidate_books(
        {
            "hyperliquid": {
                "bids": [[99.95, 50.0]],
                "asks": [[100.00, 50.0]],
                "taker_fee_bp": 4.5,
                "ts_ms": base_ts,
            },
            "binance": {
                "bids": [[100.40, 50.0]],
                "asks": [[100.45, 50.0]],
                "taker_fee_bp": 5.0,
                "ts_ms": base_ts + 15_000.0,
            },
        }
    )
    assert skewed["fees_known"] is True
    assert skewed["fee_unknown_venues"] == []
    assert skewed["max_skew_ms"] == pytest.approx(15_000.0)
    assert skewed["stale_venues"] == ["hyperliquid"]
    assert skewed["quotes_synchronized"] is False
    assert skewed["arb_detected"] is False
    assert skewed["arb_opportunity"] is None
    assert skewed["fee_adjusted_crossed_spread_bp"] == 0.0
    assert skewed["net_arb_edge_bp"] is None
    assert skewed["arb_suppressed_reason"] == "stale_or_skewed_quotes"
    json.dumps(skewed, allow_nan=False)

    # Same check using timestamp_ms alias and partial missing timestamp -> fail closed
    partial_ts = OBD.consolidate_books(
        {
            "hyperliquid": {
                "bids": [[99.95, 50.0]],
                "asks": [[100.00, 50.0]],
                "taker_fee_bp": 4.5,
                "timestamp_ms": base_ts,
            },
            "binance": {
                "bids": [[100.40, 50.0]],
                "asks": [[100.45, 50.0]],
                "taker_fee_bp": 5.0,
            },
        }
    )
    assert partial_ts["stale_venues"] == ["binance"]
    assert partial_ts["quotes_synchronized"] is False
    assert partial_ts["arb_detected"] is False
    assert partial_ts["arb_opportunity"] is None

    # Synchronized timestamps (150ms apart) -> real post-fee arb IS detected
    fresh = OBD.consolidate_books(
        {
            "hyperliquid": {
                "bids": [[99.95, 50.0]],
                "asks": [[100.00, 50.0]],
                "taker_fee_bp": 4.5,
                "timestamp_ms": base_ts,
            },
            "binance": {
                "bids": [[100.40, 50.0]],
                "asks": [[100.45, 50.0]],
                "taker_fee_bp": 5.0,
                "timestamp_ms": base_ts + 150.0,
            },
        }
    )
    assert fresh["fees_known"] is True
    assert fresh["max_skew_ms"] == pytest.approx(150.0)
    assert fresh["stale_venues"] == []
    assert fresh["quotes_synchronized"] is True
    assert fresh["arb_detected"] is True
    assert fresh["arb_opportunity"] is not None
    assert fresh["arb_opportunity"]["est_profit_usd"] > 0.0

    # Absolute staleness via now_ms suppresses even mutually synchronized old quotes
    old_both = OBD.consolidate_books(
        {
            "hyperliquid": {
                "bids": [[99.95, 50.0]],
                "asks": [[100.00, 50.0]],
                "taker_fee_bp": 4.5,
                "ts_ms": base_ts,
            },
            "binance": {
                "bids": [[100.40, 50.0]],
                "asks": [[100.45, 50.0]],
                "taker_fee_bp": 5.0,
                "ts_ms": base_ts + 50.0,
            },
        },
        now_ms=base_ts + 30_000.0,
        max_age_ms=10_000.0,
    )
    assert old_both["stale_venues"] == ["binance", "hyperliquid"]
    assert old_both["arb_detected"] is False
    assert old_both["arb_opportunity"] is None


# --------------------------------------------------------------------------- Finding L04: Overflow-safe _ols_slope
def test_finding_l04_ols_slope_handles_huge_finite_regressors_without_overflow():
    """Scaling centered regressors prevents OverflowError on values like [(1e155, 0), (2e155, 1)]."""
    slope_small = OBD._ols_slope([(1e155, 0.0), (2e155, 1.0)])
    assert slope_small is not None
    assert math.isfinite(slope_small)
    assert slope_small == pytest.approx(1e-155, rel=1e-12)

    slope_two = OBD._ols_slope([(1e155, 1e155), (2e155, 3e155)])
    assert slope_two == pytest.approx(2.0, rel=1e-12)

    slope_max = OBD._ols_slope([(1e308, 0.0), (-1e308, 1.0)])
    assert slope_max is not None
    assert math.isfinite(slope_max)
    assert slope_max == pytest.approx(-5e-309, rel=1e-12)

    # Overflowing true slope returns None cleanly instead of raising OverflowError or returning Inf
    assert OBD._ols_slope([(1.0, 1e308), (2.0, -1e308)]) is None
    assert OBD._ols_slope([(1e155, 1.0), (1e155, 2.0)]) is None

    # End-to-end book_analytics on huge finite tiers stays finite & JSON-safe
    huge_book = OBD.book_analytics(
        bids=[[1e154, 1.0], [9e153, 2.0]],
        asks=[[1.1e154, 1.0], [1.2e154, 2.0]],
        sizes_usd=(1e150, 1e154),
    )
    json.dumps(huge_book, allow_nan=False)


# --------------------------------------------------------------------------- Finding #14: Strict LP tear-sheet allowlist
def test_finding14_tearsheet_allowlist_blocks_internal_fields_and_preserves_approved_metrics():
    """Arbitrary internal keys/values can NEVER leak into external LP tear-sheet HTML."""
    internal_leaks = {
        "operator_email": "ops@internal.local",
        "hostname": "prod-01",
        "private_ip": "10.0.4.12",
        "internal_notes": "do-not-share-shift-note",
        "debug_trace": "Traceback-internal-stack-99",
        "debug_dump": "secret",
    }
    ledger_summary = {
        "verified": True,
        "lines": 2048,
        "registered_books": ["hl_core", "full_stack_b"],
        "anchors": "DigiCert + Sectigo RFC 3161",
        "custody": "Self-custodied API wallets",
        # Nested mapping inside an allowlisted key must also drop non-allowlisted subkeys
        "audit_status": {
            "status": "PASS",
            "operator_email": "nested-ops@internal.local",
            "hostname": "prod-nested-02",
        },
        **internal_leaks,
    }
    governance_summary = {
        "max_dd_stop": "10% flatten & hold",
        "max_day_loss": "3% flatten & hold",
        "audit_switches_on": "24 / 24",
        "hard_cap_usd": 10000,
        **internal_leaks,
    }

    html_doc = LIC.render_tearsheet_html(
        brand_cfg={"firm_name": "APEX Institutional", "as_of": "2026-11-22 UTC"},
        metrics={"cagr": 0.18, "sharpe": 1.9, "max_dd": -0.04, "days": 90},
        monthly_matrix=[],
        ledger_summary=ledger_summary,
        governance_summary=governance_summary,
    )

    lower = html_doc.lower()
    # ZERO leakage of any disallowed key, human-formatted label, or value
    for bad_key, bad_val in internal_leaks.items():
        assert bad_key not in lower
        assert bad_key.replace("_", " ") not in lower
        assert bad_val.lower() not in lower
    assert "nested-ops@internal.local" not in lower
    assert "prod-nested-02" not in lower

    # Approved LP-safe ledger and governance fields ARE preserved
    assert "Verified" in html_doc
    assert "2,048" in html_doc
    assert "hl_core, full_stack_b" in html_doc
    assert "DigiCert + Sectigo RFC 3161" in html_doc
    assert "Self-custodied API wallets" in html_doc
    assert "status: PASS" in html_doc
    assert "10% flatten &amp; hold" in html_doc
    assert "3% flatten &amp; hold" in html_doc
    assert "24 / 24" in html_doc
    assert "10,000" in html_doc

    # Even when ONLY internal/disallowed fields are passed, zero leakage occurs
    only_internal_html = LIC.render_tearsheet_html(
        brand_cfg={},
        metrics={},
        monthly_matrix=[],
        ledger_summary=internal_leaks,
        governance_summary=internal_leaks,
    )
    only_lower = only_internal_html.lower()
    for bad_key, bad_val in internal_leaks.items():
        assert bad_key not in only_lower
        assert bad_key.replace("_", " ") not in only_lower
        assert bad_val.lower() not in only_lower
    assert "[REDACTED]" in only_internal_html

    # Exported allowlists contain zero internal/operator/infrastructure fields
    all_allowed = set(LIC.LP_SAFE_LEDGER_FIELDS) | set(LIC.LP_SAFE_GOVERNANCE_FIELDS)
    for forbidden_key in internal_leaks:
        assert forbidden_key not in all_allowed
