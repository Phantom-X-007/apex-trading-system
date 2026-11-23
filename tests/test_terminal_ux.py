"""Offline Python + Node verification suite for APEX Terminal UX Layouts & Pro Widgets.

Covers:
  - Pure stdlib-only Python invariant for ``apex/app/terminal_layouts.py``.
  - All 5 institutional workspace presets (executive, pro_trader, mm_arb_desk, risk_officer, family_office_lp).
  - Plain-English financial glossary completeness across all 11 institutional concepts.
  - Pure deterministic Smart Alert Rule Evaluator across all 8 alert types, hysteresis deadband,
    cooldown suppression, malformed/invalid rule safety, read-only guarantee, and JSON safety.
  - ``node --check apex/app/static/v2/pro_widgets.js`` syntax check.
  - Zero external URLs, zero ``fetch``, zero inline scripts/handlers, strict CSP compliance,
    and exact APEX design token parity on ``pro_widgets.js``.
  - Node VM rendering & XSS-escaping verification for ``renderMonthlyHeatmap``,
    ``renderPortMetricsGrid``, ``renderThemePicker``, ``renderWorkspaceBar``, and
    headless HiDPI Canvas verification for ``renderMultiChartCompare``.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from apex.app import analytics_pro as AP
from apex.app import licensing as LIC
from apex.app import terminal_layouts as TL

ROOT = Path(__file__).resolve().parents[1]
LAYOUTS_PY = ROOT / "apex" / "app" / "terminal_layouts.py"
WIDGETS_JS = ROOT / "apex" / "app" / "static" / "v2" / "pro_widgets.js"


# --------------------------------------------------------------------------- 1. Stdlib-only invariant
def test_terminal_layouts_uses_python_stdlib_only():
    tree = ast.parse(LAYOUTS_PY.read_text(encoding="utf-8"))
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in allowed, f"non-stdlib import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0 and node.module is not None
            top = node.module.split(".")[0]
            assert top in allowed, f"non-stdlib from-import: {node.module}"


# --------------------------------------------------------------------------- 2. Workspace presets & glossary
def test_all_five_workspace_presets_are_complete_and_json_safe():
    expected_ids = ("executive", "pro_trader", "mm_arb_desk", "risk_officer", "family_office_lp")
    assert TL.WORKSPACE_PRESET_IDS == expected_ids
    assert set(TL.WORKSPACE_PRESETS.keys()) == set(expected_ids)

    route_re = re.compile(r"^#/[a-z0-9/_-]+$")
    for pid in expected_ids:
        preset = TL.get_workspace_preset(pid)
        assert preset["id"] == pid
        assert isinstance(preset["label"], str) and len(preset["label"]) >= 8
        assert isinstance(preset["short_label"], str) and preset["short_label"]
        assert isinstance(preset["summary"], str) and len(preset["summary"]) >= 30
        assert isinstance(preset["audience"], str) and preset["audience"]
        assert route_re.fullmatch(preset["default_route"]), f"{pid}: bad route {preset['default_route']}"
        assert preset["default_theme"] in LIC.THEME_PRESETS
        assert isinstance(preset["panes"], list) and len(preset["panes"]) >= 4
        for pane in preset["panes"]:
            assert {"id", "title", "widget", "route", "span", "plain_help"} <= set(pane.keys())
            assert route_re.fullmatch(pane["route"])
        for sc in preset["shortcuts"]:
            assert route_re.fullmatch(sc)

    # Family office / LP preset MUST strictly enforce read-only mode
    assert TL.get_workspace_preset("family_office_lp")["force_read_only"] is True
    assert TL.get_workspace_preset("family_office_lp")["read_only_friendly"] is True

    # Defensive copy check: mutating returned preset must not affect module global
    copy_exec = TL.get_workspace_preset("executive")
    copy_exec["label"] = "MUTATED"
    copy_exec["panes"].clear()
    assert TL.WORKSPACE_PRESETS["executive"]["label"] == "Executive Brief"
    assert len(TL.WORKSPACE_PRESETS["executive"]["panes"]) >= 4

    # Role-annotated listing & payload builder
    lp_list = TL.list_workspace_presets(role="lp_viewer")
    assert len(lp_list) == 5
    assert all(item["can_control"] is False for item in lp_list)
    assert [item["id"] for item in lp_list if item["recommended"]] == ["family_office_lp"]

    owner_payload = TL.build_terminal_ux_payload(role="owner")
    assert owner_payload["default_workspace"] == "executive"
    assert owner_payload["read_only"] is False
    json.dumps(owner_payload, allow_nan=False)

    with pytest.raises(ValueError):
        TL.get_workspace_preset("nonexistent_workspace")


def test_glossary_completeness_and_plain_english_one_sentence_explanations():
    expected_terms = {
        "Funding Carry",
        "Annualised Spread",
        "Order-Book Imbalance",
        "Micro-Price",
        "ADL Priority",
        "DSR",
        "Calmar Ratio",
        "VaR / CVaR",
        "Avellaneda-Stoikov Skew",
        "Flash Accounting",
        "Kill Switch HALT vs FLATTEN",
    }
    assert set(TL.REQUIRED_GLOSSARY_IDS) <= set(TL.GLOSSARY.keys())
    found_terms = {entry["term"] for entry in TL.GLOSSARY.values()}
    assert expected_terms <= found_terms

    for gid in TL.REQUIRED_GLOSSARY_IDS:
        entry = TL.GLOSSARY[gid]
        summary = entry["summary"].strip()
        assert len(summary) >= 40, f"{gid} explanation too brief"
        assert summary.endswith("."), f"{gid} explanation must end cleanly with a period"
        # Crisp 1-sentence check: no multi-sentence period+space breaks
        assert ". " not in summary, f"{gid} should be a single crisp sentence: {summary!r}"
        assert TL.get_glossary_entry(gid)["term"] == entry["term"]
        assert TL.get_glossary_entry(entry["term"].lower())["id"] == gid

    # Alias lookup works cleanly and unknown term returns None
    assert TL.get_glossary_entry("OBI")["id"] == "order_book_imbalance"
    assert TL.get_glossary_entry("Deflated Sharpe Ratio")["id"] == "dsr"
    assert TL.get_glossary_entry("Expected Shortfall")["id"] == "var_cvar"
    assert TL.get_glossary_entry("HALT vs FLATTEN")["id"] == "kill_switch_halt_vs_flatten"
    assert TL.get_glossary_entry("unknown-metric-xyz") is None

    json.dumps(TL.list_glossary(), allow_nan=False)


# --------------------------------------------------------------------------- 3. Smart Alert Rule Evaluator
def test_smart_alert_evaluator_covers_all_eight_rule_types_read_only():
    snapshot = {
        "ts": 1_700_000_000.0,
        "portfolio": {
            "current_dd": -0.082,     # 8.2% drawdown (signed negative convention from analytics_pro)
            "adl_quantile": 4.0,
        },
        "symbols": {
            "BTC": {
                "price": 104_500.0,
                "funding_ann": 0.42,
                "spread_bp": 18.5,
                "obi": 0.84,
                "adl_quantile": 5.0,
            },
            "ETH": {
                "price": 2_450.0,
                "funding_ann": -0.18,
                "spread_bp": 4.2,
                "obi": -0.78,
                "adl_quantile": 1.0,
            },
        },
    }

    rules = [
        {"id": "r_px_hi", "type": "price_above", "symbol": "BTC", "threshold": 100_000.0},
        {"id": "r_px_lo", "type": "price_below", "symbol": "ETH", "threshold": 2_500.0},
        {"id": "r_fund_hi", "type": "funding_ann_above", "symbol": "BTC", "threshold": 0.30},
        {"id": "r_fund_lo", "type": "funding_ann_below", "symbol": "ETH", "threshold": -0.10},
        {"id": "r_spread", "type": "spread_bp_above", "symbol": "BTC", "threshold": 15.0},
        {"id": "r_dd", "type": "drawdown_above", "threshold": 0.05},
        {"id": "r_obi_pos", "type": "obi_extreme", "symbol": "BTC", "threshold": 0.75},
        {"id": "r_obi_neg", "type": "obi_extreme", "symbol": "ETH", "threshold": 0.75},
        {"id": "r_adl_port", "type": "adl_high", "threshold": 4.0},
        {"id": "r_adl_sym", "type": "adl_high", "symbol": "BTC", "threshold": 4.0},
        # Non-triggering control rules
        {"id": "ok_px", "type": "price_above", "symbol": "ETH", "threshold": 5_000.0},
        {"id": "ok_spread", "type": "spread_bp_above", "symbol": "ETH", "threshold": 15.0},
        {"id": "ok_adl", "type": "adl_high", "symbol": "ETH", "threshold": 4.0},
    ]

    rep = TL.evaluate_alert_rules(rules, snapshot)
    assert rep["read_only"] is True
    assert rep["total_rules"] == len(rules)
    assert rep["invalid_count"] == 0
    assert rep["triggered_count"] == 10
    assert rep["active_count"] == 10

    by_id = {r["rule_id"]: r for r in rep["results"]}
    for rid in ("r_px_hi", "r_px_lo", "r_fund_hi", "r_fund_lo", "r_spread", "r_dd", "r_obi_pos", "r_obi_neg", "r_adl_port", "r_adl_sym"):
        rec = by_id[rid]
        assert rec["triggered"] is True
        assert rec["active"] is True
        assert rec["status"] == "triggered"
        assert rec["action_taken"] == "none_read_only"
        assert "read-only alert; no order sent" in rec["explanation"]

    assert "bid-heavy" in by_id["r_obi_pos"]["explanation"]
    assert "ask-heavy" in by_id["r_obi_neg"]["explanation"]

    for rid in ("ok_px", "ok_spread", "ok_adl"):
        rec = by_id[rid]
        assert rec["triggered"] is False
        assert rec["active"] is False
        assert rec["status"] == "ok"

    # Strict JSON safety
    serialized = json.dumps(rep, allow_nan=False)
    assert "NaN" not in serialized and "Infinity" not in serialized


def test_smart_alert_evaluator_cooldown_and_hysteresis_behavior():
    # 1. Cooldown suppression & re-trigger once cooldown expires
    cd_rule = [{"id": "btc_cd", "type": "price_above", "symbol": "BTC", "threshold": 100.0, "cooldown_s": 300.0}]
    snap_hi = {"symbols": {"BTC": {"price": 105.0}}}

    r1 = TL.evaluate_alert_rules(cd_rule, snap_hi, now_ts=1000.0)
    assert r1["results"][0]["triggered"] is True
    assert r1["state"]["btc_cd"]["last_triggered_ts"] == pytest.approx(1000.0)

    r2 = TL.evaluate_alert_rules(cd_rule, snap_hi, now_ts=1120.0, prior_state=r1["state"])
    rec2 = r2["results"][0]
    assert rec2["triggered"] is False
    assert rec2["active"] is True
    assert rec2["suppressed_by_cooldown"] is True
    assert rec2["status"] == "cooldown"
    assert rec2["cooldown_remaining_s"] == pytest.approx(180.0)
    assert r2["suppressed_count"] == 1

    r3 = TL.evaluate_alert_rules(cd_rule, snap_hi, now_ts=1305.0, prior_state=r2["state"])
    rec3 = r3["results"][0]
    assert rec3["triggered"] is True
    assert rec3["suppressed_by_cooldown"] is False
    assert rec3["status"] == "triggered"
    assert r3["state"]["btc_cd"]["last_triggered_ts"] == pytest.approx(1305.0)

    # 2. Hysteresis deadband prevents flapping around threshold
    hyst_rule = [{"id": "btc_hyst", "type": "price_above", "symbol": "BTC", "threshold": 100.0, "hysteresis": 5.0}]

    # Breach -> triggers
    h1 = TL.evaluate_alert_rules(hyst_rule, {"symbols": {"BTC": {"price": 102.0}}}, now_ts=10.0)
    assert h1["results"][0]["triggered"] is True and h1["results"][0]["active"] is True

    # Slight pullback into deadband [95, 100] -> stays latched, does not clear
    h2 = TL.evaluate_alert_rules(hyst_rule, {"symbols": {"BTC": {"price": 98.0}}}, now_ts=20.0, prior_state=h1["state"])
    assert h2["results"][0]["triggered"] is False
    assert h2["results"][0]["active"] is True
    assert h2["results"][0]["status"] == "hysteresis_hold"
    assert h2["results"][0]["suppressed_by_hysteresis"] is True

    # Bounce back above 100 WITHOUT clearing 95 -> still suppressed by hysteresis
    h3 = TL.evaluate_alert_rules(hyst_rule, {"symbols": {"BTC": {"price": 103.0}}}, now_ts=30.0, prior_state=h2["state"])
    assert h3["results"][0]["triggered"] is False
    assert h3["results"][0]["active"] is True
    assert h3["results"][0]["status"] == "hysteresis_hold"

    # Drop cleanly below reset band (<= 95) -> re-arms to ok/inactive
    h4 = TL.evaluate_alert_rules(hyst_rule, {"symbols": {"BTC": {"price": 94.0}}}, now_ts=40.0, prior_state=h3["state"])
    assert h4["results"][0]["triggered"] is False
    assert h4["results"][0]["active"] is False
    assert h4["results"][0]["status"] == "ok"

    # Fresh breach after clean re-arm -> triggers again!
    h5 = TL.evaluate_alert_rules(hyst_rule, {"symbols": {"BTC": {"price": 101.0}}}, now_ts=50.0, prior_state=h4["state"])
    assert h5["results"][0]["triggered"] is True
    assert h5["results"][0]["status"] == "triggered"

    # 3. Combined hysteresis + cooldown: clears hysteresis, re-breaches during cooldown, then triggers after cooldown
    combo = [{
        "id": "eth_combo",
        "type": "price_below",
        "symbol": "ETH",
        "threshold": 2500.0,
        "hysteresis": 50.0,
        "cooldown_s": 120.0,
    }]
    c1 = TL.evaluate_alert_rules(combo, {"symbols": {"ETH": {"price": 2480.0}}}, now_ts=1000.0)
    assert c1["results"][0]["triggered"] is True
    # Clears above 2500 + 50 = 2550
    c2 = TL.evaluate_alert_rules(combo, {"symbols": {"ETH": {"price": 2560.0}}}, now_ts=1020.0, prior_state=c1["state"])
    assert c2["results"][0]["active"] is False and c2["results"][0]["status"] == "ok"
    # Re-breaches while cooldown still active (elapsed 40s < 120s)
    c3 = TL.evaluate_alert_rules(combo, {"symbols": {"ETH": {"price": 2470.0}}}, now_ts=1040.0, prior_state=c2["state"])
    assert c3["results"][0]["triggered"] is False and c3["results"][0]["status"] == "cooldown"
    # After cooldown expires (elapsed 150s >= 120s) while still breached -> fires cleanly
    c4 = TL.evaluate_alert_rules(combo, {"symbols": {"ETH": {"price": 2470.0}}}, now_ts=1150.0, prior_state=c3["state"])
    assert c4["results"][0]["triggered"] is True and c4["results"][0]["status"] == "triggered"


def test_smart_alert_evaluator_handles_malformed_and_invalid_rules_safely():
    snapshot = {
        "ts": 500.0,
        "price": 99_999.0,  # top-level price must NOT leak into a missing symbol rule!
        "symbols": {
            "BTC": {"price": float("nan"), "spread_bp": float("inf")},
        },
    }
    bad_rules = [
        None,
        "not-a-dict",
        123,
        {"id": "unknown_type", "type": "launch_nukes", "threshold": 1.0},
        {"id": "missing_thr", "type": "price_above", "symbol": "BTC"},
        {"id": "nan_thr", "type": "price_above", "symbol": "BTC", "threshold": float("nan")},
        {"id": "bool_thr", "type": "price_above", "symbol": "BTC", "threshold": True},
        {"id": "neg_px", "type": "price_below", "symbol": "BTC", "threshold": -10.0},
        {"id": "bad_obi", "type": "obi_extreme", "symbol": "BTC", "threshold": 1.5},
        {"id": "neg_hyst", "type": "spread_bp_above", "symbol": "BTC", "threshold": 5.0, "hysteresis": -1.0},
        {"id": "neg_cd", "type": "adl_high", "threshold": 3.0, "cooldown_s": -60.0},
        {"id": "bad_enabled", "type": "adl_high", "threshold": 3.0, "enabled": "yes"},
        {"id": "paused_rule", "type": "adl_high", "threshold": 3.0, "enabled": False},
        {"id": "missing_sym", "type": "price_above", "symbol": "DOGE", "threshold": 0.1},
        {"id": "nan_obs", "type": "price_above", "symbol": "BTC", "threshold": 100.0},
    ]

    rep = TL.evaluate_alert_rules(bad_rules, snapshot)
    assert rep["read_only"] is True
    assert rep["triggered_count"] == 0
    assert rep["alerts"] == []
    assert rep["invalid_count"] == 12

    by_id = {r["rule_id"]: r for r in rep["results"]}
    assert by_id["paused_rule"]["status"] == "disabled" and by_id["paused_rule"]["valid"] is True
    assert by_id["missing_sym"]["status"] == "missing_data" and by_id["missing_sym"]["observed"] is None
    assert by_id["nan_obs"]["status"] == "missing_data" and by_id["nan_obs"]["observed"] is None

    # Non-sequence rules and None snapshot must not crash
    rep_none = TL.evaluate_alert_rules(None, None)
    assert rep_none["total_rules"] == 0 and rep_none["triggered_count"] == 0
    rep_str = TL.evaluate_alert_rules("bad", None)
    assert rep_str["invalid_count"] == 1

    json.dumps(rep, allow_nan=False)
    json.dumps(rep_none, allow_nan=False)
    json.dumps(rep_str, allow_nan=False)


# --------------------------------------------------------------------------- 4. JS CSP, Tokens & Syntax Checks
def test_pro_widgets_js_csp_compliance_zero_external_urls_and_design_tokens():
    text = WIDGETS_JS.read_text(encoding="utf-8")

    # Zero external URLs / protocol-relative URLs
    assert not re.search(r"https?://", text, re.I), "external http(s) URL found in pro_widgets.js"
    assert not re.search(r"(?:^|[\s'\"(=])//[A-Za-z0-9.\-]+", text), "protocol-relative URL found in pro_widgets.js"

    # Zero network / CSP-unsafe / order-submitting constructs
    for forbidden in (
        "fetch(",
        "XMLHttpRequest",
        "WebSocket",
        "EventSource",
        "@import",
        "<script",
        "eval(",
        "new Function",
        "onclick=",
        "onerror=",
        "onload=",
        "onmouseover=",
        "javascript:",
        "/exchange",
        "placeOrder",
    ):
        assert forbidden.lower() not in text.lower(), f"CSP/safety violation in pro_widgets.js: {forbidden}"

    # Exact APEX Terminal design tokens & bundled font families present
    for token in ("#060706", "#0d0f0d", "#d6fb3e", "#ff8a94", "#ffcf70", "#9cc3ff", "Inter", "Archivo", "JetBrains Mono"):
        assert token in text, f"missing APEX design token {token!r} in pro_widgets.js"


def test_pro_widgets_js_passes_node_syntax_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "--check", str(WIDGETS_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr


# --------------------------------------------------------------------------- 5. Node VM Widget Rendering, XSS & Canvas
def test_pro_widgets_node_vm_rendering_xss_escaping_and_headless_canvas():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    # Generate real analytics_pro outputs to guarantee full Python <-> JS integration parity
    idx = pd.date_range("2025-11-01", periods=90, freq="D")
    rets = pd.Series([0.004 if i % 3 != 0 else -0.003 for i in range(90)], index=idx)
    bench = pd.Series([0.008 if i % 2 == 0 else -0.007 for i in range(90)], index=idx)
    port_metrics = AP.portfolio_metrics(rets, benchmark_returns=bench)
    monthly_matrix = AP.monthly_return_matrix(rets)

    payload = {
        "metrics": port_metrics,
        "matrix": monthly_matrix,
        "themes": LIC.THEME_PRESETS,
        "workspaces": TL.WORKSPACE_PRESETS,
    }

    runner = r"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");
const data = JSON.parse(process.argv[2]);

// Isolated headless Node VM (no DOM) to verify pure JS portability
const sandbox = {
  Math, Number, Array, Object, Map, Set, WeakMap, String, Boolean, Date, RegExp, isFinite, isNaN,
  devicePixelRatio: 2,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(code, sandbox, { filename: "pro_widgets.js" });

const AW = sandbox.window.ApexWidgets;
if (!AW) throw new Error("window.ApexWidgets not exported");

for (const fn of [
  "renderMonthlyHeatmap",
  "renderPortMetricsGrid",
  "renderMultiChartCompare",
  "renderThemePicker",
  "renderWorkspaceBar",
]) {
  if (typeof AW[fn] !== "function") throw new Error("missing function: " + fn);
}

// 1. Monthly Heatmap (real analytics_pro matrix + empty + XSS payload)
const heatmapHtml = AW.renderMonthlyHeatmap(data.matrix);
const heatmapEmptyHtml = AW.renderMonthlyHeatmap([]);
const xssStr = '<img src=x onerror=alert(1)><script>evil()</script>"\'';
const heatmapXssHtml = AW.renderMonthlyHeatmap(
  [{ year: xssStr, months: { "1": 0.055, "2": -0.06, "3": 0.0 }, ytd: 0.01 }],
  { caption: xssStr }
);

// 2. PORT Metrics Grid (real analytics_pro metrics + empty + XSS tooltip)
const portHtml = AW.renderPortMetricsGrid(data.metrics);
const portEmptyHtml = AW.renderPortMetricsGrid({});
const portXssHtml = AW.renderPortMetricsGrid(data.metrics, {
  label: xssStr,
  tooltips: { sharpe: xssStr },
});

// 3. Theme Picker (licensing.THEME_PRESETS + XSS / CSS injection attempt)
const themeHtml = AW.renderThemePicker(data.themes, "bloomberg-amber");
const themeXssHtml = AW.renderThemePicker([
  {
    id: 'bad" onclick="alert(1)',
    label: xssStr,
    description: xssStr,
    css_vars: {
      "--bg": "#000;background:url(https://evil.example/x)",
      "--acid": "expression(alert(1))",
    },
  },
], "bad");

// 4. Workspace Bar (terminal_layouts.WORKSPACE_PRESETS + XSS / javascript: route attempt)
const wsHtml = AW.renderWorkspaceBar(data.workspaces, "family_office_lp");
const wsXssHtml = AW.renderWorkspaceBar([
  {
    id: xssStr,
    label: xssStr,
    short_label: xssStr,
    summary: xssStr,
    default_route: "javascript:alert(1)",
    force_read_only: true,
  },
], xssStr);

// 5. Headless HiDPI Canvas check on renderMultiChartCompare (5 inputs -> capped at 4)
const t0 = Date.UTC(2026, 0, 1);
const dayMs = 86400000;
const seriesMap = {
  BTC: [[t0, 100000], [t0 + dayMs, 105000], [t0 + 2 * dayMs, 110000]],   // 0%, +5%, +10%
  ETH: [[t0, 4000],   [t0 + dayMs, 3800],   [t0 + 2 * dayMs, 4200]],     // 0%, -5%, +5%
  SOL: [[t0, 200],    [t0 + dayMs, 220],    [t0 + 2 * dayMs, 240]],      // 0%, +10%, +20%
  HYPE: [[t0, 20],    [t0 + dayMs, 21],     [t0 + 2 * dayMs, 19]],       // 0%, +5%, -5%
  DOGE: [[t0, 0.2],   [t0 + dayMs, 0.3],    [t0 + 2 * dayMs, 0.4]],      // should be excluded (max 4)
};

const calls = [];
let transformArgs = null;
const mockCtx = {
  save() {},
  restore() {},
  setTransform(...args) { transformArgs = args; },
  clearRect() {},
  fillRect() {},
  strokeRect() {},
  beginPath() {},
  moveTo() {},
  lineTo() {},
  arc() {},
  fill() { calls.push("fill"); },
  stroke() { calls.push("stroke"); },
  setLineDash() { calls.push("dash"); },
  fillText(t) { calls.push("text:" + t); },
  measureText(t) { return { width: String(t).length * 7 }; },
};
const listeners = {};
const mockCanvas = {
  width: 680,
  height: 300,
  style: {},
  getContext(kind) { return kind === "2d" ? mockCtx : null; },
  getBoundingClientRect() { return { left: 0, top: 0, width: 680, height: 300 }; },
  addEventListener(ev, fn) { listeners[ev] = fn; },
  removeEventListener(ev) { delete listeners[ev]; },
};

const ctrl = AW.renderMultiChartCompare(mockCanvas, seriesMap, { width: 680, height: 300 });
const initialState = ctrl.getState();

// Simulate interactive crosshair hover in the middle of the plot
ctrl.setHover(320);
const hoverTexts = calls.filter((c) => c.startsWith("text:"));

// Empty state canvas render
const emptyCalls = [];
const emptyCtx = Object.assign({}, mockCtx, {
  fillText(t) { emptyCalls.push(String(t)); },
});
const emptyCanvas = Object.assign({}, mockCanvas, {
  getContext() { return emptyCtx; },
});
AW.renderMultiChartCompare(emptyCanvas, {}, { width: 480, height: 220 });

// Destroy removes listeners cleanly
ctrl.destroy();

process.stdout.write(JSON.stringify({
  heatmapHtml,
  heatmapEmptyHtml,
  heatmapXssHtml,
  portHtml,
  portEmptyHtml,
  portXssHtml,
  themeHtml,
  themeXssHtml,
  wsHtml,
  wsXssHtml,
  canvasWidth: mockCanvas.width,
  canvasHeight: mockCanvas.height,
  transformArgs,
  initialState,
  strokeCount: calls.filter((c) => c === "stroke").length,
  dashCount: calls.filter((c) => c === "dash").length,
  hoverTexts,
  emptyCalls,
  remainingListeners: Object.keys(listeners),
}));
"""

    proc = subprocess.run(
        [node, "-e", runner, str(WIDGETS_JS), json.dumps(payload, allow_nan=False)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    # 1. Monthly heatmap assertions
    hm = out["heatmapHtml"]
    assert "<table" in hm and "tabular-nums" in hm
    for mon in ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec", "YTD"):
        assert f">{mon}<" in hm
    assert "2025" in hm and "2026" in hm
    assert 'tabindex="0"' in hm and "aria-label=" in hm
    assert "NaN" not in hm and "Infinity" not in hm
    assert "No monthly return history" in out["heatmapEmptyHtml"]
    assert "<script>" not in out["heatmapXssHtml"] and "<img" not in out["heatmapXssHtml"]
    assert "&lt;script&gt;evil()&lt;/script&gt;" in out["heatmapXssHtml"]

    # 2. PORT metrics grid assertions (all 10 KPIs + tooltips)
    pg = out["portHtml"]
    for label in ("CAGR", "Sharpe", "Sortino", "Calmar", "Max DD", "VaR 95%", "CVaR 95%", "Profit Factor", "Win Rate", "Beta"):
        assert f">{label}</abbr>" in pg
    assert pg.count('class="pw-port-kpi card"') == 10
    assert pg.count('data-tip="') == 10
    assert "NaN" not in pg and "Infinity" not in pg
    assert "NaN" not in out["portEmptyHtml"] and "–" in out["portEmptyHtml"]
    assert "<script>" not in out["portXssHtml"] and "<img" not in out["portXssHtml"]

    # 3. Theme picker assertions
    th = out["themeHtml"]
    for name in ("Obsidian Acid", "Bloomberg Amber", "Institutional Slate", "Midnight Cyan"):
        assert name in th
    assert 'data-theme-id="bloomberg-amber" aria-checked="true"' in th
    assert 'data-theme-id="obsidian-acid" aria-checked="false"' in th
    assert "<script>" not in out["themeXssHtml"] and "<img" not in out["themeXssHtml"]
    assert "url(" not in out["themeXssHtml"].lower() and "expression(" not in out["themeXssHtml"].lower()
    assert 'onclick="' not in out["themeXssHtml"].lower()

    # 4. Workspace bar assertions
    ws = out["wsHtml"]
    for short in ("Executive", "Pro Trader", "MM &amp; Arb", "Risk", "LP"):
        assert f"<span>{short}</span>" in ws
    assert 'data-workspace-id="family_office_lp" data-route="#/treasury/licensing" aria-selected="true"' in ws
    assert "Read-Only" in ws
    assert "<script>" not in out["wsXssHtml"] and "<img" not in out["wsXssHtml"]
    assert "javascript:" not in out["wsXssHtml"].lower()
    assert 'data-route="#/home/overview"' in out["wsXssHtml"]
    assert "&amp;amp;" not in ws and "&amp;amp;" not in out["heatmapXssHtml"]

    # 5. Multi-asset normalized compare Canvas assertions
    assert out["canvasWidth"] == 1360 and out["canvasHeight"] == 600  # HiDPI 2x backing store
    assert out["transformArgs"] == [2, 0, 0, 2, 0, 0]
    assert out["initialState"]["symbols"] == ["BTC", "ETH", "SOL", "HYPE"]  # capped at 4 (DOGE excluded)

    series_by_sym = {s["symbol"]: s for s in out["initialState"]["model"]["series"]}
    assert series_by_sym["BTC"]["points"][0]["pct"] == pytest.approx(0.0)
    assert series_by_sym["BTC"]["lastPct"] == pytest.approx(10.0)
    assert series_by_sym["ETH"]["points"][1]["pct"] == pytest.approx(-5.0)
    assert series_by_sym["SOL"]["lastPct"] == pytest.approx(20.0)
    assert series_by_sym["HYPE"]["lastPct"] == pytest.approx(-5.0)

    assert out["strokeCount"] >= 8
    assert out["dashCount"] >= 2  # 0% baseline + interactive crosshair
    assert any("BTC" in t for t in out["hoverTexts"])
    assert any("ETH" in t for t in out["hoverTexts"])
    assert any("SOL" in t for t in out["hoverTexts"])
    assert any("HYPE" in t for t in out["hoverTexts"])
    assert any("No multi-asset series available" in t for t in out["emptyCalls"])
    assert out["remainingListeners"] == []
