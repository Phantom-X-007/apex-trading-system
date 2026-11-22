"""Offline tests for Commercial Terminal institutional analytics, white-label licensing, and LP tear sheet."""
from __future__ import annotations

import json
import math
import re
from html.parser import HTMLParser

import numpy as np
import pandas as pd
import pytest

from apex.app import analytics_pro as AP
from apex.app import licensing as LIC


# --------------------------------------------------------------------------- 1. Portfolio metrics math verification
def test_portfolio_metrics_exact_sharpe_sortino_calmar_omega_and_moments():
    """Verify Sharpe, Sortino, Calmar, Omega, profit factor, skew, and kurtosis against exact closed-form values."""
    vals = [0.02, -0.01, 0.015, -0.025, 0.03, 0.005, -0.015, 0.01, 0.02, -0.005]
    idx = pd.date_range("2026-01-01", periods=len(vals), freq="D")
    s = pd.Series(vals, index=idx, dtype="float64")
    ppy = 365

    m = AP.portfolio_metrics(s, rf_annual=0.0, periods_per_year=ppy)
    assert set(m.keys()) == set(AP.METRIC_KEYS)
    assert m["days"] == len(vals)

    arr = np.array(vals, dtype="float64")
    expected_cagr = float(np.prod(1.0 + arr) ** (ppy / len(arr)) - 1.0)
    expected_vol = float(np.std(arr, ddof=1) * math.sqrt(ppy))
    expected_sharpe = float((np.mean(arr) / np.std(arr, ddof=1)) * math.sqrt(ppy))
    downside_dev = math.sqrt(float(np.mean(np.minimum(arr, 0.0) ** 2)))
    expected_sortino = float((np.mean(arr) / downside_dev) * math.sqrt(ppy))

    eq = np.cumprod(1.0 + arr)
    peak = np.maximum.accumulate(np.maximum(eq, 1.0))
    dd = eq / peak - 1.0
    expected_max_dd = float(np.min(dd))
    expected_curr_dd = float(dd[-1])
    expected_calmar = expected_cagr / abs(expected_max_dd)

    gross_gain = float(np.sum(arr[arr > 0]))
    gross_loss = float(np.abs(np.sum(arr[arr < 0])))
    expected_pf = gross_gain / gross_loss

    assert m["cagr"] == pytest.approx(expected_cagr, rel=1e-10)
    assert m["ann_vol"] == pytest.approx(expected_vol, rel=1e-10)
    assert m["sharpe"] == pytest.approx(expected_sharpe, rel=1e-10)
    assert m["sortino"] == pytest.approx(expected_sortino, rel=1e-10)
    assert m["max_dd"] == pytest.approx(expected_max_dd, rel=1e-10)
    assert m["current_dd"] == pytest.approx(expected_curr_dd, rel=1e-10)
    assert m["calmar"] == pytest.approx(expected_calmar, rel=1e-10)
    assert m["profit_factor"] == pytest.approx(expected_pf, rel=1e-10)
    assert m["omega"] == pytest.approx(expected_pf, rel=1e-10)  # rf=0 => Omega == Profit Factor
    assert m["win_rate"] == pytest.approx(6.0 / 10.0, rel=1e-12)
    assert m["best_day"] == pytest.approx(0.03, rel=1e-12)
    assert m["worst_day"] == pytest.approx(-0.025, rel=1e-12)
    assert m["skew"] == pytest.approx(float(s.skew()), rel=1e-10)
    assert m["kurtosis"] == pytest.approx(float(s.kurt()), rel=1e-10)
    assert m["benchmark_beta"] is None
    assert m["benchmark_corr"] is None
    assert m["information_ratio"] is None

    # Non-zero risk-free rate lowers Sharpe, Sortino, and Omega predictably
    rf = 0.05
    m_rf = AP.portfolio_metrics(s, rf_annual=rf, periods_per_year=ppy)
    rf_p = rf / ppy
    exp_sharpe_rf = float(((np.mean(arr) - rf_p) / np.std(arr, ddof=1)) * math.sqrt(ppy))
    exp_dd_rf = math.sqrt(float(np.mean(np.minimum(arr - rf_p, 0.0) ** 2)))
    exp_sortino_rf = float(((np.mean(arr) - rf_p) / exp_dd_rf) * math.sqrt(ppy))
    exp_omega_rf = float(np.sum(np.maximum(arr - rf_p, 0.0)) / np.sum(np.maximum(rf_p - arr, 0.0)))
    assert m_rf["sharpe"] == pytest.approx(exp_sharpe_rf, rel=1e-10)
    assert m_rf["sortino"] == pytest.approx(exp_sortino_rf, rel=1e-10)
    assert m_rf["omega"] == pytest.approx(exp_omega_rf, rel=1e-10)
    assert m_rf["sharpe"] < m["sharpe"]


def test_portfolio_metrics_exact_var_cvar_95_and_99_and_tail_ratio():
    """Verify exact historical 95% and 99% VaR, CVaR (Expected Shortfall), and Tail Ratio."""
    # Construct 101 evenly spaced returns from -0.050 to +0.050 in steps of 0.001:
    # quantile(0.01) = -0.049, quantile(0.05) = -0.045, quantile(0.95) = +0.045.
    arr = np.round(np.linspace(-0.050, 0.050, 101), 6)
    m = AP.portfolio_metrics(arr, periods_per_year=252)

    assert m["var_95"] == pytest.approx(-0.045, abs=1e-9)
    # Tail <= -0.045: {-0.050, -0.049, -0.048, -0.047, -0.046, -0.045}, mean = -0.0475
    assert m["cvar_95"] == pytest.approx(-0.0475, abs=1e-9)

    assert m["var_99"] == pytest.approx(-0.049, abs=1e-9)
    # Tail <= -0.049: {-0.050, -0.049}, mean = -0.0495
    assert m["cvar_99"] == pytest.approx(-0.0495, abs=1e-9)

    assert m["cvar_99"] <= m["var_99"] <= m["var_95"]
    assert m["cvar_95"] <= m["var_95"]
    assert m["tail_ratio"] == pytest.approx(1.0, abs=1e-9)


def test_portfolio_metrics_benchmark_attribution():
    """Verify exact beta, correlation, and information ratio with date alignment."""
    idx = pd.date_range("2026-01-01", periods=20, freq="D")
    rng = np.random.default_rng(42)
    bench = pd.Series(rng.normal(0.001, 0.01, len(idx)), index=idx)
    # Portfolio = 1.5 * benchmark + constant daily alpha (+0.0005)
    port = 1.5 * bench + 0.0005
    # Add an extra non-overlapping date to benchmark to verify inner date alignment
    bench_ext = pd.concat([bench, pd.Series([0.25], index=pd.DatetimeIndex(["2026-02-15"]))])

    m = AP.portfolio_metrics(port, benchmark_returns=bench_ext, periods_per_year=365)
    assert m["benchmark_beta"] == pytest.approx(1.5, rel=1e-10)
    assert m["benchmark_corr"] == pytest.approx(1.0, rel=1e-10)

    active = (port - bench).to_numpy(dtype="float64")
    expected_ir = float((np.mean(active) / np.std(active, ddof=1)) * math.sqrt(365))
    assert m["information_ratio"] == pytest.approx(expected_ir, rel=1e-10)


# --------------------------------------------------------------------------- 2. Monthly matrix, underwater, correlations
def test_monthly_return_matrix_exact_compounding_and_partial_years():
    """Verify Bloomberg monthly heatmap exact compounding and YTD reconciliation."""
    data = {
        "2025-11-10": 0.01,
        "2025-11-20": 0.02,       # Nov 2025: 1.01 * 1.02 - 1 = 0.0302
        "2025-12-05": -0.01,      # Dec 2025: -0.01
        "2026-01-02": 0.05,       # Jan 2026: 0.05
        "2026-01-15": -0.02,      # Jan 2026: 1.05 * 0.98 - 1 = 0.029
        "2026-03-01": 0.00,       # Mar 2026: 0.0 (Feb 2026 missing -> None)
    }
    mat = AP.monthly_return_matrix(data)
    assert [r["year"] for r in mat] == [2025, 2026]

    y25 = mat[0]
    assert set(y25["months"].keys()) == set(range(1, 13))
    for m_num in range(1, 11):
        assert y25["months"][m_num] is None
    assert y25["months"][11] == pytest.approx(1.01 * 1.02 - 1.0, rel=1e-12)
    assert y25["months"][12] == pytest.approx(-0.01, rel=1e-12)
    assert y25["ytd"] == pytest.approx(1.01 * 1.02 * 0.99 - 1.0, rel=1e-12)

    y26 = mat[1]
    assert y26["months"][1] == pytest.approx(1.05 * 0.98 - 1.0, rel=1e-12)
    assert y26["months"][2] is None
    assert y26["months"][3] == pytest.approx(0.0, abs=1e-12)
    assert y26["ytd"] == pytest.approx(1.05 * 0.98 * 1.0 - 1.0, rel=1e-12)
    assert AP.monthly_return_matrix([]) == []


def test_underwater_series_day1_loss_and_recovery():
    """Verify underwater drawdown starts from unit equity 1.0, captures day-1 loss, and returns to 0 on new highs."""
    idx = pd.date_range("2026-05-01", periods=5, freq="D")
    s = pd.Series([-0.10, 0.05, 0.10, -0.20, 0.25], index=idx)
    uw = AP.underwater_series(s)

    assert len(uw) == 5
    assert [row[0] for row in uw] == ["2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05"]
    # Day 1: eq=0.90, peak=1.0 -> -0.10
    assert uw[0][1] == pytest.approx(-0.10, rel=1e-12)
    # Day 2: eq=0.945, peak=1.0 -> -0.055
    assert uw[1][1] == pytest.approx(-0.055, rel=1e-12)
    # Day 3: eq=1.0395, new peak=1.0395 -> 0.0
    assert uw[2][1] == pytest.approx(0.0, abs=1e-12)
    # Day 4: eq=0.8316, peak=1.0395 -> -0.20
    assert uw[3][1] == pytest.approx(-0.20, rel=1e-12)
    # Day 5: eq=1.0395, peak=1.0395 -> 0.0
    assert uw[4][1] == pytest.approx(0.0, abs=1e-12)

    m = AP.portfolio_metrics(s)
    assert m["max_dd"] == pytest.approx(min(r[1] for r in uw), rel=1e-12)
    assert m["current_dd"] == pytest.approx(uw[-1][1], rel=1e-12)


def test_correlation_matrix_pairwise_alignment_and_constants():
    """Verify pairwise correlation symmetry, exact +1/-1, constant sleeve handling, and JSON safety."""
    idx = pd.date_range("2026-01-01", periods=10, freq="D")
    a = pd.Series([0.01, -0.02, 0.03, -0.01, 0.02, -0.03, 0.01, 0.02, -0.01, 0.015], index=idx)
    b = -2.0 * a
    c = pd.Series([0.001] * 10, index=idx)  # constant sleeve -> zero std -> None correlations
    res = AP.correlation_matrix({"carry": a, "hedge": b, "flat": c})

    assert res["names"] == ["carry", "hedge", "flat"]
    assert res["pairs"]["carry"]["carry"] == pytest.approx(1.0, abs=1e-12)
    assert res["pairs"]["carry"]["hedge"] == pytest.approx(-1.0, abs=1e-12)
    assert res["pairs"]["hedge"]["carry"] == pytest.approx(-1.0, abs=1e-12)
    assert res["pairs"]["carry"]["flat"] is None
    assert res["pairs"]["flat"]["flat"] is None
    assert res["overlap_days"][0][1] == 10
    json.dumps(res, allow_nan=False)


# --------------------------------------------------------------------------- 3. Edge cases & strict JSON safety
@pytest.mark.parametrize(
    "bad_input",
    [
        None,
        [],
        pd.Series(dtype="float64"),
        [0.01],                                    # short (<2)
        [-0.05],                                   # short (<2) negative
        [0.0, 0.0, 0.0, 0.0, 0.0],                 # constant zero
        [0.002, 0.002, 0.002, 0.002],              # constant positive
        [-0.002, -0.002, -0.002, -0.002],          # constant negative
        [0.01, 0.02, 0.015, 0.03],                 # strictly positive (no losses, zero dd)
        [float("nan"), float("inf"), float("-inf")],
        [0.01, float("nan"), -0.02, float("inf"), 0.03, float("-inf")],
        [0.05, -1.0, 0.10],                        # total wipeout (-100% day)
    ],
)
def test_analytics_json_safe_on_empty_short_constant_and_nan_inputs(bad_input):
    """Ensure portfolio_metrics, underwater_series, and monthly_return_matrix never raise or emit NaN/Inf."""
    m = AP.portfolio_metrics(bad_input, benchmark_returns=bad_input)
    uw = AP.underwater_series(bad_input)
    mm = AP.monthly_return_matrix(bad_input)
    cm = AP.correlation_matrix({"s1": bad_input, "s2": bad_input})

    # Strict JSON serialization with allow_nan=False guarantees zero NaN / +/-Inf anywhere
    for payload in (m, uw, mm, cm):
        serialized = json.dumps(payload, allow_nan=False)
        assert "NaN" not in serialized and "Infinity" not in serialized


def test_equity_to_returns_helper():
    idx = pd.date_range("2026-01-01", periods=4, freq="D")
    eq = pd.Series([100.0, 110.0, 99.0, 108.9], index=idx)
    r = AP.equity_to_returns(eq)
    assert list(r.round(6)) == [0.1, -0.1, 0.1]


# --------------------------------------------------------------------------- 4. White-label themes & CSS injection defense
def test_theme_presets_valid_hex_only_and_zero_external_urls():
    """All 4 required presets exist, use strictly hex colors, and emit clean :root CSS."""
    expected_presets = {"obsidian-acid", "bloomberg-amber", "institutional-slate", "midnight-cyan"}
    assert expected_presets <= set(LIC.THEME_PRESETS.keys())

    hex_re = re.compile(r"^#(?:[0-9a-f]{3}|[0-9a-f]{6})$")
    for name in expected_presets:
        preset = LIC.get_theme_preset(name)
        assert preset["id"] == name
        assert len(preset["css_vars"]) >= 20
        for k, v in preset["css_vars"].items():
            assert k in LIC.ALLOWED_CSS_VARS
            assert hex_re.fullmatch(v), f"{name}:{k} has non-hex color {v!r}"
        css = LIC.render_theme_css(name)
        assert ":root {" in css
        assert "url(" not in css.lower()
        assert "@import" not in css.lower()
        assert "http://" not in css.lower() and "https://" not in css.lower()


@pytest.mark.parametrize(
    "malicious_vars",
    [
        {"--bg": "#000000; background: url(https://evil.test/x.png)"},
        {"--accent": "#ff0000} body { display:none } :root { --bg: #000"},
        {"--text": "expression(alert(1))"},
        {"--bg": "rgb(0, 0, 0)"},
        {"--bg": "javascript:alert(1)"},
        {"--bg": "#12345"},          # invalid hex length
        {"--bg": "#gggggg"},         # non-hex characters
        {"--evil-injection": "#ffffff"},
        {"background-image": "#ffffff"},
    ],
)
def test_theme_validator_rejects_css_injection_payloads(malicious_vars):
    with pytest.raises(ValueError):
        LIC.validate_theme_vars(malicious_vars)
    with pytest.raises(ValueError):
        LIC.get_theme_preset("obsidian-acid", overrides=malicious_vars)


# --------------------------------------------------------------------------- 5. Commercial license & LP viewer hard lock
def test_resolve_workspace_all_tiers_and_owner_capabilities():
    """All 5 tiers resolve cleanly with differentiated institutional capabilities."""
    for tier in ("proprietary_desk", "hedge_fund", "family_office"):
        ws = LIC.resolve_workspace({"tier": tier, "active": True, "theme": "institutional-slate"}, role="owner")
        assert ws["valid"] is True
        assert ws["tier"] == tier
        assert ws["can_control"] is True
        assert ws["capabilities"]["can_control"] is True
        assert ws["read_only"] is False
        assert ws["capabilities"]["can_white_label"] is True
        assert ws["capabilities"]["can_multi_account"] is True
        assert ws["capabilities"]["can_export_tearsheet"] is True

    ind = LIC.resolve_workspace({"tier": "individual_pro", "active": True}, role="owner")
    assert ind["valid"] is True
    assert ind["can_control"] is True
    assert ind["capabilities"]["can_white_label"] is False
    assert ind["capabilities"]["can_multi_account"] is False
    assert ind["capabilities"]["can_view_analytics_pro"] is True

    lp_tier_as_owner = LIC.resolve_workspace({"tier": "lp_viewer", "active": True, "can_control": True}, role="owner")
    assert lp_tier_as_owner["can_control"] is False
    assert lp_tier_as_owner["capabilities"]["can_control"] is False
    assert lp_tier_as_owner["read_only"] is True
    assert lp_tier_as_owner["capabilities"]["can_view_audit"] is False
    assert lp_tier_as_owner["capabilities"]["can_view_treasury_ledger"] is False


@pytest.mark.parametrize("tier", LIC.TIERS)
@pytest.mark.parametrize(
    "viewer_role",
    ["viewer", "lp", "lp_viewer", "LP_VIEWER", "Viewer", "team_viewer", "lp_admin", "investor", "auditor", "readonly", "", None, "unknown"],
)
def test_resolve_workspace_hard_locks_can_control_false_for_any_viewer_or_lp(tier, viewer_role):
    """ABSOLUTE INVARIANT: can_control MUST be False for any viewer/LP/non-operator role regardless of tier or overrides."""
    malicious_cfg = {
        "tier": tier,
        "active": True,
        "can_control": True,
        "overrides": {"can_control": True},
    }
    ws = LIC.resolve_workspace(malicious_cfg, role=viewer_role)
    assert ws["can_control"] is False
    assert ws["capabilities"]["can_control"] is False
    assert ws["read_only"] is True


def test_resolve_workspace_fails_closed_on_inactive_expired_or_unknown_tier():
    inactive = LIC.resolve_workspace({"tier": "hedge_fund", "active": False}, role="owner")
    assert inactive["valid"] is False
    assert inactive["can_control"] is False

    expired = LIC.resolve_workspace({"tier": "proprietary_desk", "active": True, "expires_at": "2020-01-01T00:00:00Z"}, role="owner")
    assert expired["valid"] is False
    assert expired["can_control"] is False

    unknown = LIC.resolve_workspace({"tier": "enterprise_godmode"}, role="owner")
    assert unknown["valid"] is False
    assert unknown["tier"] == "lp_viewer"
    assert unknown["can_control"] is False


# --------------------------------------------------------------------------- 6. Tear sheet HTML XSS, 0x-scrub & zero-URL guarantees
def test_tearsheet_html_xss_escaping_zero_0x_addresses_and_zero_external_urls():
    """Verify full XSS escaping, complete 0x address scrubbing, zero external URLs, and print readiness."""
    idx = pd.date_range("2026-01-01", periods=45, freq="D")
    rng = np.random.default_rng(7)
    r = pd.Series(rng.normal(0.0012, 0.006, len(idx)), index=idx)
    metrics = AP.portfolio_metrics(r, periods_per_year=365)
    monthly = AP.monthly_return_matrix(r)

    wallet_a = "0xAbCdEf0123456789aBcDeF0123456789AbCdEf01"
    wallet_b = "0xdeadbeefdeadbeefdeadbeefdeadbeefdeadbeef"
    brand_cfg = {
        "firm_name": '<script>alert("xss-firm")</script> Helios Capital',
        "strategy_name": '"><img src=x onerror=alert(1)> Market-Neutral Carry',
        "classification": f"CONFIDENTIAL {wallet_a}",
        "as_of": "2026-02-14 UTC",
        "theme": "bloomberg-amber",
        "logo_url": "https://cdn.evil.example/logo.png",
        "css_vars": {
            "--bg": "#000000; background: url(https://evil.example/leak.css)",
            "--accent": "#ffb000",  # valid hex override kept
        },
        "disclaimer": f"See https://evil.example/track and http://insecure.example/x and //cdn.evil.example/f.js wallet {wallet_b}",
    }
    ledger_summary = {
        "verified": True,
        "lines": 1080,
        "registered_books": ["hl_core", "full_stack_b"],
        "wallet_note": f"Mainnet observer {wallet_a}",
        "malicious": "<svg onload=alert('ledger')>",
        "secret_token": "should-never-appear-9999",
    }
    governance_summary = {
        "max_dd_stop": "10% flatten & hold",
        "max_day_loss": "3% flatten & hold",
        "operator_note": f"Owner wallet {wallet_b} <iframe src='https://evil.example'></iframe>",
        "audit_switches_on": "19 / 19",
    }

    html_doc = LIC.render_tearsheet_html(brand_cfg, metrics, monthly, ledger_summary, governance_summary)

    # Structural & print-readiness checks
    assert html_doc.startswith("<!DOCTYPE html>")
    assert "@media print" in html_doc
    assert "@page" in html_doc
    assert "Helios Capital" in html_doc
    assert "Monthly Returns Matrix" in html_doc
    assert "#ffb000" in html_doc  # valid hex override applied

    # Parse actual HTML DOM to guarantee zero executable tags, event handlers, or external resources
    class _AuditParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.tags: list[str] = []
            self.attrs: list[tuple[str, str, str | None]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            self.tags.append(tag.lower())
            for k, v in attrs:
                self.attrs.append((tag.lower(), k.lower(), v))

    parser = _AuditParser()
    parser.feed(html_doc)

    forbidden_tags = {"script", "iframe", "img", "svg", "link", "object", "embed", "base", "form"}
    assert forbidden_tags.isdisjoint(set(parser.tags)), f"Forbidden HTML tags found: {forbidden_tags & set(parser.tags)}"
    for tag, attr_name, attr_val in parser.attrs:
        assert not attr_name.startswith("on"), f"Event handler attribute found: <{tag} {attr_name}=...>"
        assert attr_name not in {"src", "href", "action", "formaction"}, f"Resource attribute found: <{tag} {attr_name}={attr_val!r}>"

    # Raw text checks: zero unescaped executable tags, escaped payload preserved safely as text
    lower = html_doc.lower()
    assert "<script" not in lower
    assert "<iframe" not in lower
    assert "<img" not in lower
    assert "<svg" not in lower
    assert "&lt;script&gt;" in html_doc
    assert "&lt;img src=x onerror=alert(1)&gt;" in html_doc

    # Strict 0x address scrubbing
    assert not re.search(r"0[xX][0-9a-fA-F]{40}", html_doc)
    assert wallet_a.lower() not in lower
    assert wallet_b.lower() not in lower
    assert "[REDACTED]" in html_doc
    assert "should-never-appear-9999" not in html_doc

    # Strict zero external URL / font / script / stylesheet guarantee
    assert "http://" not in lower
    assert "https://" not in lower
    assert "ftp://" not in lower
    assert "javascript:" not in lower
    assert "cdn.evil.example" not in lower
    assert "evil.example" not in lower
    assert "<link" not in lower
    assert "@import" not in lower
    assert "url(" not in lower


def test_tearsheet_html_handles_empty_and_nan_inputs_gracefully():
    """Empty dicts, None values, malicious theme names, and NaN/Inf floats render cleanly."""
    html_doc = LIC.render_tearsheet_html(
        brand_cfg={"theme": "obsidian-acid; } body { background: url(https://evil.example/a) }"},
        metrics={"cagr": float("nan"), "sharpe": float("inf"), "max_dd": float("-inf"), "days": 0},
        monthly_matrix=[],
        ledger_summary={"nested": {"addr": "0x1111111111111111111111111111111111111111"}},
        governance_summary={},
    )
    assert html_doc.startswith("<!DOCTYPE html>")
    assert "No monthly return history available." in html_doc
    assert ">nan<" not in html_doc.lower()
    assert ">inf<" not in html_doc.lower()
    assert ">-inf<" not in html_doc.lower()
    assert "evil.example" not in html_doc.lower()
    assert not re.search(r"0[xX][0-9a-fA-F]{40}", html_doc)
    assert "[REDACTED]" in html_doc


def test_analytics_determinism_and_misaligned_nan_benchmark():
    """Repeated calls with identical inputs are bit-identical; misaligned NaNs align cleanly."""
    p = [0.01, -0.02, float("nan"), 0.03, -0.01, 0.02]
    b = [0.005, -0.01, 0.99, 0.015, -0.005, 0.01]  # index 2 is 0.99 but ignored because portfolio is NaN there
    m1 = AP.portfolio_metrics(p, benchmark_returns=b, periods_per_year=365)
    m2 = AP.portfolio_metrics(p, benchmark_returns=b, periods_per_year=365)
    assert m1 == m2
    assert m1["days"] == 5
    # On valid indices [0, 1, 3, 4, 5], portfolio == 2.0 * benchmark exactly
    assert m1["benchmark_beta"] == pytest.approx(2.0, rel=1e-10)
    assert m1["benchmark_corr"] == pytest.approx(1.0, rel=1e-10)
