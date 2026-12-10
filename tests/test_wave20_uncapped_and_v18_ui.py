"""Wave 20 Profit-Uncapping, Pure-HL PAXG Gold Awakening & APEX Terminal v18.0.0 UI Tests.

Offline, deterministic test suite covering:
  1. Wave 20 engine config defaults (pure causal risk parity, symmetric 1d/5% rebal,
     unstranded 0.5%..75% collateral, tight 14%/28%/38% multi-venue caps preserved,
     ENGINE_VERSION == "20.0.0").
  2. Exact Fraction standalone venue margin <= 80%, Decimal $0.00 conservation,
     bit-for-bit prefix_sha256 lookahead invariance, wave20_profit_uncapping_ablation,
     and sleeve_hygiene_summary classification.
  3. Pure HL-Only single-venue 20%/35%/50% cap profile & native HL PAXG gold trend
     sleeve closed-bar parsing + unclosed-bar fail-closed rejection.
  4. APEX Terminal v18.0.0 UI/UX & RBAC:
     - Version 18.0.0 & apex-shell-v18-0 service worker shell
     - Top-bar Go-Live / New Account Setup pill (owner visible, viewer hidden, zero .mainnet/.live)
     - 5-step New Account Launch Checklist wizard on #/treasury/golive (promoted to tab #1)
     - Decluttered primary navigation tabs with SECONDARY_TABS preserving 100% of pages
     - Multi-token fuzzy Ctrl+K smart navigation ranking
     - Arsenal Section B0 Wave 20 Uncapped card & interactive Active Real-PC Only toggle
     - Predictions Wave 20 Uncapping Lift, Pure HL-Only, and Sleeve Hygiene telemetry
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess

import pandas as pd
import pytest

from apex.app import arsenal_data as AD
from apex.app import predictions_data as PD
from apex.app import server as S
from apex.app import version as V
from apex.fund import apex_grand_combined_main_stack as GM

ROOT = Path(__file__).resolve().parents[1]
V2_DIR = ROOT / "apex" / "app" / "static" / "v2"
APP_JS = V2_DIR / "app.js"
ARSENAL_JS = V2_DIR / "arsenal_viz.js"
PREDICTIONS_JS = V2_DIR / "predictions_viz.js"
SW_JS = ROOT / "apex" / "app" / "static" / "sw.js"


def _run_node(script: str, tmp_path: Path, payload: dict | None = None) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    harness = tmp_path / "run_w20_vm.js"
    harness.write_text(script, encoding="utf-8")
    args = [node, str(harness)]
    if payload is not None:
        pf = tmp_path / "payload.json"
        pf.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        args.append(str(pf))
    res = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout)


# ---------------------------------------------------------------------------
# 1. Wave 20 Engine Defaults, Uncapping Ablation & Causal Proofs
# ---------------------------------------------------------------------------
def test_wave20_engine_defaults_and_safety_boundaries():
    cfg = GM.GrandMainStackConfig()
    assert GM.ENGINE_VERSION == "21.0.0"
    assert GM.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert GM.LIVE_ORDER_CAPABLE is False
    assert GM.FEE_SCHEDULE_VERIFIED is False
    assert GM.ADVISORY_ONLY is True

    # Wave 21 profit-uncapping + hysteresis anti-whipsaw defaults
    assert cfg.use_bandit_router is False
    assert cfg.use_hysteresis_gate is True
    assert cfg.rebal_cadence_days == 5
    assert cfg.rebal_deadband == pytest.approx(0.08)
    assert cfg.max_analytical_l2mm_vol_scale == pytest.approx(1.5)
    assert cfg.max_analytical_l2mm_weight == pytest.approx(0.08)
    assert cfg.collateral_min_idle_floor == pytest.approx(0.005)
    assert cfg.collateral_max_venue_share == pytest.approx(0.75)

    # Tight multi-venue institutional concentration & put-budget caps strictly preserved
    assert cfg.max_single_sleeve_weight == pytest.approx(0.14)
    assert cfg.max_cluster_weight == pytest.approx(0.28)
    assert cfg.max_pillar_weight == pytest.approx(0.38)
    assert cfg.put_surplus_budget_cap <= 0.25


def test_wave20_study_ablation_hygiene_conservation_and_lookahead():
    panel = GM.build_grand_fixture_panel(n_days=260)
    summary = GM.run_complete_grand_main_study(
        panel,
        starting_capital_usd=Decimal("200000.00"),
        run_lookahead_proof=True,
        include_full_system_omnibus=False,
    )
    # Strict RFC-8259 JSON serialization
    json.dumps(summary, allow_nan=False)

    assert summary["engine_version"] == "21.0.0"
    assert summary["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert summary["live_order_capable"] is False

    # Lookahead invariance & exact Decimal conservation
    assert summary["statistical_validation"]["lookahead_invariance"]["passed"] is True
    assert summary["statistical_validation"]["lookahead_invariance"]["mismatches"] == 0
    acct = summary["flagship_grand_stack"]["decimal_nav_accounting"]
    assert acct["exact_conservation_passed"] is True
    assert acct["conservation_residual_usd"] == "0.00"
    assert summary["flagship_grand_stack"]["portfolio_telemetry"]["max_standalone_venue_margin_util"] <= 0.8000001

    # Wave 20 Profit-Uncapping Ablation block
    abl = summary["wave20_profit_uncapping_ablation"]
    assert "wave19_legacy_constrained" in abl and "wave20_uncapped_flagship" in abl
    for key in ("cagr_delta_pct_pts", "sharpe_delta", "max_dd_delta_pct_pts", "enb_delta", "ending_nav_delta_usd"):
        assert key in abl

    # Sleeve hygiene summary & per-sleeve pruning_status tags
    hyg = summary["sleeve_hygiene_summary"]
    total_tagged = (
        hyg["active_diamonds"]
        + hyg["active_diversifiers"]
        + hyg["causally_quarantined_bleeders"]
        + hyg["causally_standby_marginal"]
        + hyg["inactive_insufficient_data"]
    )
    assert total_tagged == hyg["total_sleeves"] == len(summary["flagship_grand_stack"]["sleeves"])
    valid_tags = {
        "ACTIVE_DIAMOND",
        "ACTIVE_DIVERSIFIER",
        "CAUSALLY_QUARANTINED_BLEEDER",
        "CAUSALLY_STANDBY_MARGINAL",
        "INACTIVE_INSUFFICIENT_DATA",
    }
    for sdata in summary["flagship_grand_stack"]["sleeves"].values():
        assert sdata["pruning_status"] in valid_tags

    # Pure HL-Only flagship block
    hl = summary["hyperliquid_only_flagship"]
    assert hl["venue_mode"] == GM.VENUE_MODE_HL_ONLY
    assert hl["profile"] == "DYNAMIC_RATCHET"
    assert hl["portfolio_telemetry"]["max_standalone_venue_margin_util"] <= 0.8000001

    # Crypto summary hash integrity check
    ok_int, reason = GM.verify_grand_summary_integrity(summary)
    assert ok_int is True, reason


def test_hl_native_paxg_gold_trend_closed_and_unclosed_fail_closed(tmp_path):
    """Verify native HL PAXG gold sleeve loads cleanly on closed daily bars and flags unclosed bars."""
    d1_dir = tmp_path / "data" / "hl" / "d1"
    d1_dir.mkdir(parents=True, exist_ok=True)
    base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    rows = []
    dates = []
    px = 2600.0
    for i in range(90):
        px *= 1.002 if (i % 7 != 0) else 0.997
        dt = base + timedelta(days=i)
        dates.append(dt.strftime("%Y-%m-%d"))
        rows.append({
            "timestamp": dt,
            "open": px * 0.999,
            "high": px * 1.004,
            "low": px * 0.996,
            "close": px,
            "volume": 1000.0 + i,
        })
    paxg_p = d1_dir / "PAXG.parquet"
    pd.DataFrame(rows).to_parquet(paxg_p, index=False)

    # 1. Closed cutoff: 2026-04-02 00:00Z (after last bar 2026-03-31 + 24h = 2026-04-01 00:00Z)
    closed_cutoff = datetime(2026, 4, 2, 0, 0, tzinfo=timezone.utc).timestamp()
    unclosed_flag = [False]
    validated = {paxg_p.resolve(): paxg_p.read_bytes()}
    results, _warnings = GM._load_live_core_early_nov_sleeves(
        tmp_path,
        tuple(dates),
        now_ts=closed_cutoff,
        unclosed_flag=unclosed_flag,
        validated_file_bytes=validated,
    )
    paxg_rows = [r for r in results if r[0] == "hl_native_paxg_gold_trend"]
    assert len(paxg_rows) == 1
    sid, _label, engine_id, hl_only, sl_dates, sl_rets, _is_carry = paxg_rows[0]
    assert sid == "hl_native_paxg_gold_trend"
    assert engine_id == "hl_native_paxg_gold"
    assert hl_only is True
    assert len(sl_dates) == len(sl_rets) >= 50
    assert unclosed_flag[0] is False

    # 2. Unclosed cutoff: last bar 2026-03-31 00:00Z is NOT closed at 2026-03-31 12:00Z!
    unclosed_cutoff = datetime(2026, 3, 31, 12, 0, tzinfo=timezone.utc).timestamp()
    unclosed_flag2 = [False]
    GM._load_live_core_early_nov_sleeves(
        tmp_path,
        tuple(dates),
        now_ts=unclosed_cutoff,
        unclosed_flag=unclosed_flag2,
    )
    assert unclosed_flag2[0] is True


# ---------------------------------------------------------------------------
# 2. APEX Terminal v18.0.0 UI, Smart Navigation & Wave 20 Telemetry Tests
# ---------------------------------------------------------------------------
def test_terminal_v18_version_and_sw_shell():
    assert V.VERSION == "26.10.2"
    sw_src = SW_JS.read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw_src


def test_terminal_v18_golive_pill_wizard_declutter_and_fuzzy_cmdk(tmp_path):
    """Run app.js pure UI functions in Node VM to verify v18.0.0 top-bar pill, wizard, tabs, and Ctrl+K."""
    app_src = APP_JS.read_text(encoding="utf-8")
    assert '["golive", "Go live"]' in app_src
    # Promoted Go live to tab #1 of treasury
    treasury_idx = app_src.index('id: "treasury"')
    golive_idx = app_src.index('["golive", "Go live"]', treasury_idx)
    balances_idx = app_src.index('["balances", "Balances"]', treasury_idx)
    assert golive_idx < balances_idx

    vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");

function bootApp(role) {
  const els = new Map();
  function makeEl(id) {
    return {
      id: id || "",
      value: "",
      content: "",
      innerHTML: "",
      textContent: "",
      open: false,
      hidden: false,
      dataset: {},
      style: {},
      classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      addEventListener() {},
      removeEventListener() {},
      setAttribute() {},
      removeAttribute() {},
      getAttribute(k) { return k === "content" ? this.content : null; },
      appendChild() {},
      querySelector: (s) => getEl(s),
      querySelectorAll: () => [],
      focus() {},
      close() { this.open = false; },
      showModal() { this.open = true; },
    };
  }
  function getEl(sel) {
    if (!els.has(sel)) els.set(sel, makeEl(sel));
    return els.get(sel);
  }
  getEl('meta[name="apex-role"]').content = role;
  const loc = { hash: "#/home/cockpit", pathname: "/v2/", search: "", origin: "http://127.0.0.1:8787", protocol: "http:" };
  const sandbox = {
    window: {
      location: loc,
      addEventListener() {},
      removeEventListener() {},
      matchMedia: () => ({ matches: false, addEventListener() {} }),
      navigator: {},
      history: { replaceState() {}, pushState() {} },
      innerWidth: 1280,
    },
    document: {
      documentElement: makeEl("html"),
      body: makeEl("body"),
      getElementById: (id) => getEl("#" + id),
      querySelector: (sel) => getEl(sel),
      querySelectorAll: () => [],
      addEventListener() {},
      createElement: (tag) => makeEl(tag),
    },
    location: loc,
    localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    navigator: { clipboard: { writeText: () => Promise.resolve() } },
    fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve("") }),
    setTimeout: () => 0,
    clearTimeout() {},
    setInterval: () => 0,
    clearInterval() {},
    requestAnimationFrame: () => 0,
    URLSearchParams,
    console,
  };
  sandbox.window.document = sandbox.document;
  sandbox.window.localStorage = sandbox.localStorage;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(
    code + '\nglobalThis.__v18 = { SECTIONS, SECONDARY_TABS, goLivePill, goliveHtml, cmdItems, cmdFilter, CMD, DATA, keyOf };',
    sandbox,
    { filename: "app.js" }
  );
  return { v18: sandbox.__v18, getEl };
}

const ownerBoot = bootApp("owner");
const v18 = ownerBoot.v18;
const byId = (id) => v18.SECTIONS.find((s) => s.id === id);

// 1. Decluttered tabs: Strategies primary = 3, Treasury primary = 3, Markets primary = 4
const hasSec = (col, id) => (col && typeof col.has === "function" ? col.has(id) : Array.isArray(col) && col.includes(id));
const stratPrim = byId("strategies").tabs.filter(([id]) => !hasSec(v18.SECONDARY_TABS.strategies, id)).map(([id]) => id);
const treasPrim = byId("treasury").tabs.filter(([id]) => !hasSec(v18.SECONDARY_TABS.treasury, id)).map(([id]) => id);
const mktsPrim = byId("markets").tabs.filter(([id]) => !hasSec(v18.SECONDARY_TABS.markets, id)).map(([id]) => id);

// 2. Top-bar Go-Live pill for Owner (7/12 ready, disarmed) vs Armed vs Viewer (hidden)
const deskPayload = {
  mainnet_armed: false,
  mainnet_readiness: { green: 7, total: 12, ready: false },
};
const mainnetPayload = {
  armed: null,
  arm_phrase: "ARM MAINNET $5,000",
  launcher: false,
  halt: false,
  flatten: false,
  hard_cap: 5000,
  readiness: {
    ran: "2026-11-24T05:08:59",
    ready: false,
    items: [
      { key: "limits", ok: true, label: "Limits set" },
      { key: "approved", ok: true, label: "Shares approved" },
      { key: "clock", ok: true, label: "Clock synced" },
      { key: "testnet", ok: true, label: "Testnet ok" },
      { key: "health", ok: true, label: "Health ok" },
      { key: "halts", ok: true, label: "No halts" },
      { key: "caps", ok: true, label: "Caps set" },
      { key: "dry_run", ok: false, label: "Dry-run check" },
      { key: "address", ok: false, label: "Account address entered" },
      { key: "agent", ok: false, label: "API wallet address entered" },
      { key: "launcher", ok: false, label: "Launcher in place" },
      { key: "armed", ok: false, label: "Armed" },
    ],
  },
  config: { cap_usd: 5000, max_dd: 0.10, max_day: 0.03, address: "", agent_address: "" },
};
v18.DATA[v18.keyOf("/api/desk")] = { body: deskPayload, at: Date.now() };
v18.DATA[v18.keyOf("/api/mainnet")] = { body: mainnetPayload, at: Date.now() };

const ownerPill = v18.goLivePill();
const wizardHtml = v18.goliveHtml();

deskPayload.mainnet_armed = true;
mainnetPayload.armed = { at: "2026-11-24T06:00:00Z", cap_usd: 5000 };
const armedPill = v18.goLivePill();

const viewerBoot = bootApp("viewer");
viewerBoot.v18.DATA[viewerBoot.v18.keyOf("/api/desk")] = { body: { mainnet_armed: false, mainnet_readiness: { green: 7, total: 12, ready: false } }, at: Date.now() };
const viewerPill = viewerBoot.v18.goLivePill();

// 3. Multi-token fuzzy Ctrl+K smart navigation
const runCmdQuery = (q) => {
  ownerBoot.getEl("#cmdk-input").value = q;
  v18.cmdFilter();
  return v18.CMD.items.map((x) => x.label);
};
const matchSetup = runCmdQuery("new account setup");
const matchW20 = runCmdQuery("wave 20 diamonds");
const matchMulti = runCmdQuery("treasury venues");

process.stdout.write(JSON.stringify({
  stratPrim,
  treasPrim,
  mktsPrim,
  ownerPill,
  viewerPill,
  armedPill,
  wizardHtml,
  topSetupTitle: matchSetup[0] || "",
  topW20Title: matchW20[0] || "",
  matchMultiCount: matchMulti.length,
}));
"""
    harness = tmp_path / "run_app_v18.js"
    harness.write_text(vm_script, encoding="utf-8")
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run([node, str(harness), str(APP_JS)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"node failed:\n{res.stderr}"
    out = json.loads(res.stdout)

    assert set(out["stratPrim"]) == {"arsenal", "predictions", "stacks"}
    assert out["treasPrim"] == ["golive", "venues", "licensing"]
    assert out["mktsPrim"] == ["moving", "arb"]

    assert "Setup 7/12" in out["ownerPill"]
    assert "#/treasury/golive" in out["ownerPill"]
    assert out["viewerPill"] == ""
    assert "LIVE ARMED" in out["armedPill"]

    assert "New Account Launch Checklist" in out["wizardHtml"]
    assert "7 of 12 green" in out["wizardHtml"]
    assert "gl-wizard" in out["wizardHtml"]
    assert "Step 1" in out["wizardHtml"] and "Step 5" in out["wizardHtml"]
    assert "scripts/mainnet_run.ps1.template" in out["wizardHtml"]
    assert "Copy run.ps1.template" not in out["wizardHtml"]
    assert "Copy <code>run.ps1.template</code>" not in out["wizardHtml"]
    assert "named trade-only API wallet" in out["wizardHtml"]

    assert "NEW ACCOUNT SETUP" in out["topSetupTitle"]
    assert "WAVE 20" in out["topW20Title"]
    assert out["matchMultiCount"] >= 1


def test_arsenal_and_predictions_viz_wave20_cards_and_active_filter(tmp_path):
    """Verify Arsenal Section B0 Wave 20 card, Active Real-PC Only toggle, and Predictions Wave 20 lift."""
    arsenal_payload = AD.build_arsenal_payload(root=ROOT, as_of_utc="2026-11-24T00:00:00Z")
    arsenal_payload["grand_main_stack"] = {
        "available": True,
        "status": "ON_DISK_VERIFIED",
        "total_sleeves_loaded": 73,
        "date_range": {"start": "2024-01-01", "end": "2026-11-23", "days": 1058},
        "flagship_metrics": {"cagr": 0.3258, "sharpe": 1.94, "max_drawdown": 0.1208},
        "flagship_telemetry": {"avg_enb": 5.71},
        "flagship_accounting": {"ending_nav_usd": "432065.76", "conservation_residual_usd": "0.00"},
        "wave20_profit_uncapping_ablation": {
            "wave19_legacy_constrained": {"cagr_pct": 21.73, "sharpe": 1.61, "ending_nav_usd": "342224.00"},
            "wave20_uncapped_flagship": {"cagr_pct": 32.58, "sharpe": 1.94, "ending_nav_usd": "432065.76"},
            "cagr_delta_pct_pts": 10.85,
            "sharpe_delta": 0.33,
            "enb_delta": 0.39,
            "ending_nav_delta_usd": "89841.76",
        },
        "sleeve_hygiene_summary": {
            "total_sleeves": 73,
            "active_diamonds": 21,
            "active_diversifiers": 12,
            "causally_standby_marginal": 0,
            "causally_quarantined_bleeders": 36,
            "inactive_insufficient_data": 4,
            "top_active_diamonds": [
                {"sleeve_id": "hl_native_paxg_gold_trend", "label": "HL Native PAXG Gold", "standalone_sharpe": 1.75},
            ],
        },
        "hyperliquid_only_flagship": {
            "eligible_sleeves": 23,
            "metrics": {"cagr": 0.0704, "sharpe": 0.72, "max_drawdown": 0.0882},
        },
        "cost_stress_ladder": [
            {"cost_mult": 2.0, "cagr_pct": 15.66, "sharpe": 1.04, "max_drawdown_pct": 13.79, "passes_positive_return": True},
        ],
        "statistical_validation": {"lookahead_invariance": {"passed": True, "mismatches": 0}},
    }

    pred_payload = PD.build_predictions_and_performance_payload(root=ROOT)
    grand_mock = {
        "present": True,
        "status": "ACTIVE",
        "state_path": "state/paper/grand_main_stack/grand_main_summary.json",
        "real_historical_market_data": True,
        "engines_loaded": ["live_core", "w17_omni", "hl_native_paxg_gold"],
        "total_sleeves_loaded": 73,
        "date_range": {"start": "2024-01-01", "end": "2026-11-23", "days": 1058},
        "flagship_metrics": {"cagr": 0.3258, "sharpe": 1.94, "max_drawdown": 0.1208},
        "flagship_telemetry": {"avg_enb": 5.71, "avg_margin_util": 0.50},
        "flagship_accounting": {"ending_nav_usd": "432065.76", "conservation_residual_usd": "0.00"},
        "wave20_profit_uncapping_ablation": arsenal_payload["grand_main_stack"]["wave20_profit_uncapping_ablation"],
        "sleeve_hygiene_summary": arsenal_payload["grand_main_stack"]["sleeve_hygiene_summary"],
        "hyperliquid_only_flagship": arsenal_payload["grand_main_stack"]["hyperliquid_only_flagship"],
        "three_way_stacking_ab_proof": {
            "grand_all_waves_combined": {"cagr_pct": 32.58, "sharpe": 1.94, "max_drawdown_pct": 12.08, "avg_enb": 5.71, "eligible_sleeves": 73},
        },
        "statistical_validation": {"lookahead_invariance": {"passed": True, "mismatches": 0}, "purged_walk_forward_oos": {"oos_sharpe": 1.75}},
    }
    pred_payload["grand_main_stack"] = grand_mock
    for k in ("stack_performance", "performance", "strategy_performance"):
        if isinstance(pred_payload.get(k), dict):
            pred_payload[k]["grand_main_stack"] = grand_mock

    vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const bundle = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const arCode = fs.readFileSync(bundle.arsenalJs, "utf8");
const prCode = fs.readFileSync(bundle.predictionsJs, "utf8");

const sandbox = { window: {}, globalThis: {}, console };
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(arCode, sandbox, { filename: "arsenal_viz.js" });
vm.runInContext(prCode, sandbox, { filename: "predictions_viz.js" });

const listeners = {};
const box = {
  innerHTML: "",
  addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
  removeEventListener(t, fn) { listeners[t] = (listeners[t] || []).filter((f) => f !== fn); },
};
const ctrl = sandbox.ApexArsenal.mountArsenalView(box, bundle.arsenalPayload, {});
const allHtml = box.innerHTML;
const allCount = (allHtml.match(/data-ar-engine-row="/g) || []).length;

// Toggle Active Real-PC Only chip
const target = {
  getAttribute: (n) => (n === "data-ar-active-only" ? "1" : null),
  closest: (s) => (s === "[data-ar-active-only]" ? target : null),
};
for (const fn of listeners.click || []) fn({ target });
const activeHtml = box.innerHTML;
const activeCount = (activeHtml.match(/data-ar-engine-row="/g) || []).length;
const stateAfter = ctrl.getState();
ctrl.destroy();

const predHtml = sandbox.ApexPredictions.renderPredictionsView(bundle.predPayload, {});

process.stdout.write(JSON.stringify({
  allHtml,
  allCount,
  activeCount,
  stateAfter,
  predHtml,
}));
"""
    out = _run_node(
        vm_script,
        tmp_path,
        payload={
            "arsenalJs": str(ARSENAL_JS),
            "predictionsJs": str(PREDICTIONS_JS),
            "arsenalPayload": arsenal_payload,
            "predPayload": pred_payload,
        },
    )

    assert 'data-ar-section="wave20-grand-main"' in out["allHtml"]
    assert "+32.58%" in out["allHtml"]
    assert "+10.85 pp" in out["allHtml"]
    assert "HL Native PAXG Gold" in out["allHtml"]
    assert "2.0x COST GATE PASS" in out["allHtml"]
    assert "Active Real-PC Only" in out["allHtml"]
    assert out["stateAfter"]["activeOnly"] is True
    assert 0 < out["activeCount"] < out["allCount"]

    assert "Wave 20 Uncapped Grand All-Waves Combined Main Super-Stack" in out["predHtml"]
    assert "Wave 20 Uncapping Lift (vs W19)" in out["predHtml"]
    assert "Pure Hyperliquid-Only (Zero Binance)" in out["predHtml"]
    assert "21 Active Diamonds" in out["predHtml"]
    assert "36 Causally Quarantined Bleeders" in out["predHtml"]


# ---------------------------------------------------------------------------
# 3. Codex Round-1 Sign-Off Regression Tests (All 5 Findings Locked Closed)
# ---------------------------------------------------------------------------
def test_codex_r1_collateral_quantizer_and_zero_demand_bounds():
    """Finding 1: Quantizer never exceeds cap (0.750000 max) and zero-demand enforces [floor, cap]."""
    hl_sleeve = GM.GrandSleeveSeries(
        sleeve_id="hl_only_test",
        label="HL Test",
        engine_id="hl_test",
        wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV",
        hl_only_eligible=True,
        daily_returns=(0.001,) * 10,
        venue_split=(("hyperliquid_perp", 1.0),),
    )
    smap = {"hl_only_test": hl_sleeve}
    floors = {vb: 0.005 for vb in GM.VENUE_BUCKETS}
    caps = {vb: 0.75 for vb in GM.VENUE_BUCKETS}

    # All target demand on HL -> quantized share must stay <= 0.750000 and sum to exact 1.000000
    raw_sh, _ = GM._rebalance_venue_collateral_causal(
        {"hl_only_test": 1.0},
        smap,
        GM.DEFAULT_VENUE_COLLATERAL_SHARES,
        min_idle_floor=0.005,
        max_venue_share=0.75,
        demand_blend=0.80,
    )
    q_sh = GM._quantize_shares_sum_one(raw_sh, floors=floors, caps=caps)
    assert round(sum(q_sh.values()), 6) == 1.0
    assert max(q_sh.values()) <= 0.75 + 1e-12
    assert min(q_sh.values()) >= 0.005 - 1e-12

    # Zero demand with 100/0 starting split must project into [0.005, 0.75] (never leave zeros)
    skewed_start = {vb: (1.0 if vb == "hyperliquid_perp" else 0.0) for vb in GM.VENUE_BUCKETS}
    zero_sh, shifted = GM._rebalance_venue_collateral_causal(
        {},
        smap,
        skewed_start,
        min_idle_floor=0.005,
        max_venue_share=0.75,
    )
    q_zero = GM._quantize_shares_sum_one(zero_sh, floors=floors, caps=caps)
    assert shifted > 0.0
    assert round(sum(q_zero.values()), 6) == 1.0
    assert max(q_zero.values()) <= 0.75 + 1e-12
    assert min(q_zero.values()) >= 0.005 - 1e-12


def test_codex_r1_paxg_gap_no_multi_day_return_and_validated_bytes_after_unlink(tmp_path):
    """Finding 2: Missing PAXG candle never books a 2-day jump, and validated bytes survive file removal."""
    d1_dir = tmp_path / "data" / "hl" / "d1"
    d1_dir.mkdir(parents=True, exist_ok=True)
    base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    rows = []
    dates = []
    px = 2600.0
    gap_idx = 72  # drop 1 daily candle in the active window
    gap_next_date = (base + timedelta(days=gap_idx + 1)).strftime("%Y-%m-%d")
    for i in range(90):
        dt = base + timedelta(days=i)
        dates.append(dt.strftime("%Y-%m-%d"))
        px *= 1.01
        if i == gap_idx:
            continue
        rows.append({
            "timestamp": dt,
            "open": px * 0.999,
            "high": px * 1.002,
            "low": px * 0.998,
            "close": px,
            "volume": 1000.0,
        })
    paxg_p = d1_dir / "PAXG.parquet"
    pd.DataFrame(rows).to_parquet(paxg_p, index=False)
    validated = {paxg_p.resolve(): paxg_p.read_bytes()}
    # Remove file from disk after validation -> loader must still read from validated bytes!
    paxg_p.unlink()

    closed_cutoff = datetime(2026, 4, 2, 0, 0, tzinfo=timezone.utc).timestamp()
    unclosed_flag = [False]
    results, _ = GM._load_live_core_early_nov_sleeves(
        tmp_path,
        tuple(dates),
        now_ts=closed_cutoff,
        unclosed_flag=unclosed_flag,
        validated_file_bytes=validated,
    )
    paxg_rows = [r for r in results if r[0] == "hl_native_paxg_gold_trend"]
    assert len(paxg_rows) == 1
    sl_dates, sl_rets = paxg_rows[0][4], paxg_rows[0][5]
    # Reopening day immediately after dropped candle MUST NOT book a 2-day return!
    assert gap_next_date not in sl_dates
    assert unclosed_flag[0] is False


def test_codex_r1_w19_ablation_uses_legacy_50_50_blend_and_quarantined_zero_pnl():
    """Findings 3 & 5b: Wave 19 ablation uses exact 0.50 collateral blend; quarantined bleeders have $0.00 P&L."""
    panel = GM.build_grand_fixture_panel(n_days=260)
    summary = GM.run_complete_grand_main_study(
        panel,
        starting_capital_usd=Decimal("200000.00"),
        run_lookahead_proof=False,
        include_full_system_omnibus=False,
    )
    # Direct Wave 19 legacy simulation with exact bfe2b0e1 0.70 demand blend must match ablation baseline to the cent
    direct_w19 = GM.simulate_grand_main_stack(
        panel,
        GM.GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=GM.VENUE_MODE_SEPARATE,
            starting_capital_usd=Decimal("200000.00"),
            use_bandit_router=True,
            use_sharpe_tilt=False,
            use_hysteresis_gate=False,
            cold_sharpe_cutoff=0.35,
            min_causal_t_stat=1.25,
            min_sr90_gate=0.15,
            top_k_sleeves=16,
            max_analytical_l2mm_vol_scale=3.5,
            max_analytical_l2mm_weight=0.14,
            rebal_cadence_days=7,
            rebal_deadband=0.20,
            collateral_min_idle_floor=0.04,
            collateral_max_venue_share=0.42,
            collateral_demand_blend=0.70,
        ),
    )
    assert (
        summary["wave20_profit_uncapping_ablation"]["wave19_legacy_constrained"]["ending_nav_usd"]
        == direct_w19["decimal_nav_accounting"]["ending_nav_usd"]
    )
    # Exact match to bfe2b0e1 + bounded quantizer ($264,792.02; $0.15 delta from bfe2b0e1's 2-micro-unit cap overflow fix)
    assert direct_w19["decimal_nav_accounting"]["ending_nav_usd"] == "264792.02"

    # Every CAUSALLY_QUARANTINED_BLEEDER must genuinely have 0 weight and $0.00 realized P&L
    for sdata in summary["flagship_grand_stack"]["sleeves"].values():
        if sdata["pruning_status"] == "CAUSALLY_QUARANTINED_BLEEDER":
            assert float(sdata["avg_weight"]) == 0.0
            assert Decimal(str(sdata["pnl_contribution_usd"])) == Decimal("0.00")


def test_codex_r1_golive_stale_desk_and_unchecked_wizard_plus_honest_w19_offline_labels(tmp_path):
    """Findings 4 & 5a: Authoritative /api/mainnet armed:null beats stale desk, unchecked wizard says NOT CHECKED YET,
    and Wave 19 offline preview never renders as Wave 20 or Real-PC Verified."""
    vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const bundle = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const appCode = fs.readFileSync(bundle.appJs, "utf8");
const arCode = fs.readFileSync(bundle.arsenalJs, "utf8");
const prCode = fs.readFileSync(bundle.predictionsJs, "utf8");

const els = new Map();
function makeEl(id) {
  return {
    id: id || "", value: "", content: "", innerHTML: "", textContent: "",
    open: false, hidden: false, dataset: {}, style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {}, removeEventListener() {},
    setAttribute() {}, removeAttribute() {},
    getAttribute(k) { return k === "content" ? this.content : null; },
    appendChild() {}, querySelector: (s) => getEl(s), querySelectorAll: () => [],
    focus() {}, close() {}, showModal() {},
  };
}
function getEl(sel) { if (!els.has(sel)) els.set(sel, makeEl(sel)); return els.get(sel); }
getEl('meta[name="apex-role"]').content = "owner";
const loc = { hash: "#/home/cockpit", pathname: "/v2/", search: "", origin: "http://127.0.0.1:8787", protocol: "http:" };
const sb = {
  window: { location: loc, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }), navigator: {}, history: { replaceState() {}, pushState() {} }, innerWidth: 1280 },
  document: { documentElement: makeEl("html"), body: makeEl("body"), getElementById: (id) => getEl("#" + id), querySelector: (sel) => getEl(sel), querySelectorAll: () => [], addEventListener() {}, createElement: (tag) => makeEl(tag) },
  location: loc, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve("") }),
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, requestAnimationFrame: () => 0,
  URLSearchParams, console,
};
sb.window.document = sb.document;
sb.window.localStorage = sb.localStorage;
sb.globalThis = sb;
vm.createContext(sb);
vm.runInContext(appCode + '\nglobalThis.__app = { goLivePill, goliveHtml, DATA, keyOf };', sb, { filename: "app.js" });

// Stale /api/desk says mainnet_armed:true while authoritative /api/mainnet says armed:null + readiness:{}
sb.__app.DATA[sb.__app.keyOf("/api/desk")] = { body: { mainnet_armed: true }, at: Date.now() - 60000 };
sb.__app.DATA[sb.__app.keyOf("/api/mainnet")] = { body: { armed: null, readiness: {}, config: { cap_usd: 5000, max_dd: 0.1, max_day: 0.03 } }, at: Date.now() };
const staleDeskPill = sb.__app.goLivePill();
const uncheckedWizard = sb.__app.goliveHtml();

// Wave 19 offline fixture payload in Arsenal & Predictions
const sb2 = { window: {}, globalThis: {}, console };
sb2.window = sb2; sb2.globalThis = sb2;
vm.createContext(sb2);
vm.runInContext(arCode, sb2, { filename: "arsenal_viz.js" });
vm.runInContext(prCode, sb2, { filename: "predictions_viz.js" });

const w19ArHtml = sb2.ApexArsenal.renderArsenalView({
  summary: {}, proven_core: { stacks: [], strategies: [] }, frontier_catalog: [],
  grand_main_stack: {
    available: true, engine_version: "19.0.0", real_historical_market_data: false,
    total_sleeves_loaded: 12, date_range: { start: "2025-01-01", end: "2025-09-01", days: 240 },
    flagship_metrics: { cagr: 0.12, sharpe: 1.1, max_drawdown: 0.08 },
    flagship_telemetry: { avg_enb: 3.1 }, flagship_accounting: { ending_nav_usd: "224000.00", conservation_residual_usd: "0.00" },
  },
}, {});

const w19PrHtml = sb2.ApexPredictions.renderPredictionsView({
  stack_performance: {
    stacks: [],
    grand_main_stack: {
      present: true, status: "ACTIVE", engine_version: "19.0.0", real_historical_market_data: false,
      engines_loaded: ["fixture"], total_sleeves_loaded: 12,
      date_range: { start: "2025-01-01", end: "2025-09-01", sim_days: 240 },
      flagship_metrics: { cagr: 0.12, sharpe: 1.1, max_drawdown: 0.08 },
      flagship_telemetry: { avg_enb: 3.1 }, flagship_accounting: { ending_nav_usd: "224000.00", conservation_residual_usd: "0.00" },
      three_way_stacking_ab_proof: { grand_all_waves_combined: { cagr_pct: 12.0, sharpe: 1.1, max_drawdown_pct: 8.0, avg_enb: 3.1, eligible_sleeves: 12 } },
    },
  },
}, {});

process.stdout.write(JSON.stringify({ staleDeskPill, uncheckedWizard, w19ArHtml, w19PrHtml }));
"""
    out = _run_node(
        vm_script,
        tmp_path,
        payload={"appJs": str(APP_JS), "arsenalJs": str(ARSENAL_JS), "predictionsJs": str(PREDICTIONS_JS)},
    )
    assert "LIVE ARMED" not in out["staleDeskPill"]
    assert "READY TO ARM" not in out["uncheckedWizard"]
    assert "NOT CHECKED YET" in out["uncheckedWizard"]
    assert "Wave 19 Grand All-Waves Combined Main Super-Stack (Offline Preview Fixture)" in out["w19ArHtml"]
    assert "Real-PC Verified" not in out["w19ArHtml"]
    assert "Wave 20" not in out["w19ArHtml"]
    assert "Wave 19 Grand All-Waves Combined Main Super-Stack" in out["w19PrHtml"]
    assert "Wave 19 Grand Preview" in out["w19PrHtml"]
    assert "Wave 20" not in out["w19PrHtml"]


def test_codex_r2_strict_infeasible_bounds_relative_live_path_and_arm_disabled(tmp_path, monkeypatch):
    """Codex Round-2 regressions: feasible 0.20 cap honored, infeasible 0.49+0.49 caps rejected,
    relative live path denied under empty snapshot, and Arm button disabled on unchecked readiness."""
    # 1. Feasible 0.20 cap across 6 venues on 100/0 zero-demand must honor <= 0.20 (never silently bump to 0.25)
    skewed = {vb: (1.0 if vb == "hyperliquid_perp" else 0.0) for vb in GM.VENUE_BUCKETS}
    sh_20, _ = GM._rebalance_venue_collateral_causal({}, {}, skewed, min_idle_floor=0.005, max_venue_share=0.20)
    assert max(sh_20.values()) <= 0.20 + 1e-12
    assert min(sh_20.values()) >= 0.005 - 1e-12
    assert abs(sum(sh_20.values()) - 1.0) <= 1e-12

    # 2. Infeasible caps/floors MUST raise ValueError (never silently raise caps or relax bounds)
    with pytest.raises(ValueError, match="Infeasible collateral caps"):
        GM._quantize_shares_sum_one({"a": 0.5, "b": 0.5}, caps={"a": 0.49, "b": 0.49})
    with pytest.raises(ValueError, match="Infeasible collateral bounds"):
        GM._rebalance_venue_collateral_causal(
            {}, {}, skewed, min_required_shares={"hyperliquid_perp": 0.30}, min_idle_floor=0.005, max_venue_share=0.20
        )
    with pytest.raises(ValueError, match="Infeasible collateral floors"):
        GM._rebalance_venue_collateral_causal(
            {},
            {},
            skewed,
            min_required_shares={vb: 0.1666667 for vb in GM.VENUE_BUCKETS},
            min_idle_floor=0.005,
            max_venue_share=0.75,
        )
    # Exact Fraction feasibility catches 4*0.25 + 1e-30 > 1.0 (beyond Decimal 28-digit precision)
    with pytest.raises(ValueError, match="Infeasible collateral floors"):
        GM._rebalance_venue_collateral_causal(
            {},
            {},
            skewed,
            min_required_shares={
                GM.VENUE_BUCKETS[0]: 0.25,
                GM.VENUE_BUCKETS[1]: 0.25,
                GM.VENUE_BUCKETS[2]: 0.25,
                GM.VENUE_BUCKETS[3]: 0.25,
                GM.VENUE_BUCKETS[4]: 1e-30,
                GM.VENUE_BUCKETS[5]: 0.0,
            },
            min_idle_floor=0.0,
            max_venue_share=0.75,
        )
    # Tiny 1e-33 floor preserved (never rounded to 0.0), and 1.0000000000001 zero-demand drift corrected
    tiny_in = {vb: (0.25 if i < 4 else (1e-33 if i == 4 else 1e-13)) for i, vb in enumerate(GM.VENUE_BUCKETS)}
    tiny_out, _ = GM._rebalance_venue_collateral_causal(
        {},
        {},
        tiny_in,
        min_required_shares={GM.VENUE_BUCKETS[4]: 1e-33},
        min_idle_floor=0.0,
        max_venue_share=0.75,
    )
    assert tiny_out[GM.VENUE_BUCKETS[4]] >= 1e-33
    assert abs(sum(tiny_out.values()) - 1.0) <= 1e-14
    # Near-infeasible quantized cap (0.16666666666666669 -> 6*166666=999996 < 1e6) AND binary-float floor sum > 1
    # (0.2025 + 5*0.1595 == 1 + 2^-55) both freeze shares cleanly instead of raising ValueError
    mini_panel = GM.build_grand_fixture_panel(n_days=90)
    res_freeze = GM.simulate_grand_main_stack(
        mini_panel,
        GM.GrandMainStackConfig(
            profile="DYNAMIC_RATCHET",
            venue_mode=GM.VENUE_MODE_SEPARATE,
            collateral_min_idle_floor=0.005,
            collateral_max_venue_share=0.16666666666666669,
        ),
    )
    assert res_freeze["decimal_nav_accounting"]["exact_conservation_passed"] is True
    # End-to-end simulator regression for 0.2025 + 5*0.1595 (quantized sum == 1_000_000, exact Fraction sum == 1 + 2^-55 > 1):
    # simulator MUST freeze collateral shares fail-closed instead of raising ValueError, with exact NAV conservation.
    from fractions import Fraction as _F
    bin_floors = {GM.VENUE_BUCKETS[0]: 0.2025, **{vb: 0.1595 for vb in GM.VENUE_BUCKETS[1:]}}
    assert sum((_F(v) for v in bin_floors.values()), _F(0)) > _F(1)
    with pytest.raises(ValueError, match="Infeasible collateral floors"):
        GM._rebalance_venue_collateral_causal({}, {}, skewed, min_required_shares=bin_floors, min_idle_floor=0.0, max_venue_share=0.75)

    n_sim_bars = 92
    stale_idx = 90  # (90 - warmup=60) % 30 == 0 -> hits the monthly collateral rebalance bar (loop runs range(60, 91))
    base_dt = datetime(2025, 1, 1, tzinfo=timezone.utc)
    sim_dates = tuple((base_dt + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(n_sim_bars))
    # Calibrate single-sleeve cap so 6-dp pre-stale weight (1.182520) yields carried_req == 0.203745 on hyperliquid_perp
    # with 5 other venues at 0.159251: quantized sum == 1_000_000 micro-units, while exact Fraction sum == 1 + 2^-55 > 1!
    mpg = float(GM.VENUE_SPECS[GM.VENUE_MODE_SEPARATE]["margin_rate_per_gross"])
    max_gross = float(GM.GRAND_PROFILES["DYNAMIC_RATCHET"]["max_gross_leverage"])
    unit_cap = (1.18252 + 1e-8) / max_gross
    idle_fl = 0.159251
    rets_hl = tuple(None if i == stale_idx else (0.004 if i % 3 != 0 else 0.001) for i in range(n_sim_bars))
    sl_hl = GM.GrandSleeveSeries(
        sleeve_id="hl_stale_exact_floor",
        label="HL Stale Floor Test",
        engine_id="hl_stale_test",
        wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV",
        hl_only_eligible=True,
        daily_returns=rets_hl,
        venue_split=(("hyperliquid_perp", 1.0),),
    )
    stale_panel = GM.GrandMarketPanel(
        dates=sim_dates,
        sleeves=(sl_hl,),
        btc_returns=tuple(0.001 for _ in range(n_sim_bars)),
        source_label="deterministic_stale_floor_fixture",
    )
    cfg_bin = GM.GrandMainStackConfig(
        profile="DYNAMIC_RATCHET",
        venue_mode=GM.VENUE_MODE_SEPARATE,
        warmup_days=60,
        max_single_sleeve_weight=unit_cap,
        max_cluster_weight=max(0.28, unit_cap),
        max_pillar_weight=max(0.38, unit_cap),
        collateral_min_idle_floor=idle_fl,
        collateral_max_venue_share=0.75,
        use_svi_put_hedge=False,
    )
    # Pre-stale panel ends right before bar 90 (last simulated decision bar is 89)
    pre_panel = GM.GrandMarketPanel(
        dates=sim_dates[: stale_idx + 1],
        sleeves=(GM.GrandSleeveSeries(
            sleeve_id=sl_hl.sleeve_id, label=sl_hl.label, engine_id=sl_hl.engine_id,
            wave_cohort=sl_hl.wave_cohort, pillar=sl_hl.pillar, hl_only_eligible=True,
            daily_returns=tuple(0.004 if i % 3 != 0 else 0.001 for i in range(stale_idx + 1)),
            venue_split=sl_hl.venue_split,
        ),),
        btc_returns=tuple(0.001 for _ in range(stale_idx + 1)),
        source_label="deterministic_stale_floor_fixture",
    )
    res_pre = GM.simulate_grand_main_stack(pre_panel, cfg_bin)
    pw_pre = float(res_pre["portfolio_telemetry"]["latest_scaled_weights"]["hl_stale_exact_floor"])
    carried_hl = ((pw_pre * mpg) / (0.80 * 0.999)) * 1.02
    from decimal import ROUND_CEILING as _RC
    eff_fl_test = {"hyperliquid_perp": max(idle_fl, carried_hl), **{vb: idle_fl for vb in GM.VENUE_BUCKETS if vb != "hyperliquid_perp"}}
    # Prove bar 90 genuinely hits the exact boundary: quantized sum == 1_000_000 AND exact Fraction sum == 1 + 2^-55 > 1
    assert sum(int((Decimal(repr(v)) * 1_000_000).to_integral_value(rounding=_RC)) for v in eff_fl_test.values()) == 1_000_000
    assert sum((_F(v) for v in eff_fl_test.values()), _F(0)) == _F(1) + _F(1, 36028797018963968)
    # Run through bar 90 (monthly rebalance with stale HL bar): simulator MUST freeze venue shares fail-closed!
    rebal_calls = []
    orig_rebal = GM._rebalance_venue_collateral_causal
    def _spy_rebal(*args, **kwargs):
        rebal_calls.append(kwargs.get("min_required_shares"))
        return orig_rebal(*args, **kwargs)
    monkeypatch.setattr(GM, "_rebalance_venue_collateral_causal", _spy_rebal)
    res_stale = GM.simulate_grand_main_stack(stale_panel, cfg_bin)
    # Only bar 60 called rebalancer; bar 90 skipped it fail-closed (frozen shares) instead of raising ValueError!
    assert len(rebal_calls) == 1
    assert res_stale["decimal_nav_accounting"]["exact_conservation_passed"] is True
    assert res_stale["decimal_nav_accounting"]["conservation_residual_usd"] == "0.00"
    assert (
        res_stale["portfolio_telemetry"]["latest_venue_collateral_shares"]
        == res_pre["portfolio_telemetry"]["latest_venue_collateral_shares"]
    )

    # 3. Relative live path denied under empty validated_file_bytes snapshot
    live_dir = tmp_path / "data" / "hl" / "live" / "d1"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "PAXG.parquet").write_bytes(b"stub")
    monkeypatch.chdir(tmp_path)
    assert GM._can_read_parquet(Path("data/hl/live/d1/PAXG.parquet"), validated_file_bytes={}) is False
    assert GM._can_read_parquet((live_dir / "PAXG.parquet").resolve(), validated_file_bytes={}) is False

    # 4. Unchecked readiness ({}) disables the Arm button alongside NOT CHECKED YET
    vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const bundle = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const appCode = fs.readFileSync(bundle.appJs, "utf8");
const els = new Map();
function makeEl(id) {
  return {
    id: id || "", value: "", content: "", innerHTML: "", textContent: "",
    open: false, hidden: false, dataset: {}, style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {}, removeEventListener() {},
    setAttribute() {}, removeAttribute() {},
    getAttribute(k) { return k === "content" ? this.content : null; },
    appendChild() {}, querySelector: (s) => getEl(s), querySelectorAll: () => [],
    focus() {}, close() {}, showModal() {},
  };
}
function getEl(sel) { if (!els.has(sel)) els.set(sel, makeEl(sel)); return els.get(sel); }
getEl('meta[name="apex-role"]').content = "owner";
const loc = { hash: "#/treasury/golive", pathname: "/v2/", search: "", origin: "http://127.0.0.1:8787", protocol: "http:" };
const sb = {
  window: { location: loc, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }), navigator: {}, history: { replaceState() {}, pushState() {} }, innerWidth: 1280 },
  document: { documentElement: makeEl("html"), body: makeEl("body"), getElementById: (id) => getEl("#" + id), querySelector: (sel) => getEl(sel), querySelectorAll: () => [], addEventListener() {}, createElement: (tag) => makeEl(tag) },
  location: loc, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve("") }),
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, requestAnimationFrame: () => 0,
  URLSearchParams, console,
};
sb.window.document = sb.document; sb.window.localStorage = sb.localStorage; sb.globalThis = sb;
vm.createContext(sb);
vm.runInContext(appCode + '\nglobalThis.__app = { goliveHtml, DATA, keyOf };', sb, { filename: "app.js" });
sb.__app.DATA[sb.__app.keyOf("/api/mainnet")] = { body: { armed: null, arm_phrase: "ARM MAINNET $5,000", readiness: {}, config: { cap_usd: 5000, max_dd: 0.1, max_day: 0.03 } }, at: Date.now() };
process.stdout.write(JSON.stringify({ html: sb.__app.goliveHtml() }));
"""
    out = _run_node(vm_script, tmp_path, payload={"appJs": str(APP_JS)})
    assert "NOT CHECKED YET" in out["html"]
    assert 'data-act="mainnet.arm"' in out["html"]
    # Extract the mainnet.arm button tag and verify disabled attribute is present
    idx = out["html"].index('data-act="mainnet.arm"')
    tag_open = out["html"].rfind("<button", 0, idx)
    tag_close = out["html"].find(">", idx)
    btn_tag = out["html"][tag_open : tag_close + 1]
    assert "disabled" in btn_tag


def test_v18_1_grand_main_live_paper_cockpit_hero_and_honest_empty_state(tmp_path):
    """Verify v18.1.0 Best Stack of Everything hero on Home > Cockpit and Strategies > Stacks."""
    from apex.app import apex2_data as A2

    # 1. Honest empty state when state/paper/grand_main_stack does not exist (never fabricates)
    empty_gm = A2._load_grand_main_live_cockpit(tmp_path)
    assert empty_gm["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert empty_gm["live_order_capable"] is False
    assert empty_gm["forward_active"] is False
    assert empty_gm["summary_present"] is False
    assert empty_gm["provenance_tier"] == "NOT_INITIALIZED"
    assert json.dumps(empty_gm, allow_nan=False)

    # 2. Populated live forward paper shadow + verified summary
    gm_dir = tmp_path / "state" / "paper" / "grand_main_stack"
    gm_dir.mkdir(parents=True, exist_ok=True)
    (gm_dir / "ENABLED").write_text("enabled\n", encoding="utf-8")
    (tmp_path / "state" / "mainnet").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "mainnet" / "config.json").write_text(json.dumps({"cap_usd": 30_000.0}), encoding="utf-8")
    (gm_dir / "forward_shadow_latest.json").write_text(
        json.dumps({
            "status": "ACTIVE_FORWARD_SHADOW_TICK",
            "as_of_utc": "2026-11-24T10:06:24Z",
            "latest_bar_date": "2026-11-23",
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
            "hl_only_snapshot": {"active_sleeves": 1, "ending_nav_usd": "235366.17", "gross_leverage": 0.72, "target_weights": {"core_hl_carry_binance_ranked": 0.72}},
            "all_exchanges_separate_snapshot": {
                "active_sleeves": 2,
                "ending_nav_usd": "414542.07",
                "exact_conservation": True,
                "gross_leverage": 3.64,
                "regime": "TREND_EXPANSION",
                "target_weights": {"core_hl_carry_binance_ranked": 0.728, "founder_superatr_gold_mt5_2bp": 0.728},
                "venue_collateral_shares": {"ic_markets_mt5": 0.4621, "hyperliquid_perp": 0.2770, "binance_cex": 0.1505, "okx_bybit_cex": 0.1004, "hip3_builder": 0.005, "deribit_defi_pred": 0.005},
            },
            "ledger_verification": {"valid": True, "entries": 1, "head_sha256": "38d35983dca86b09" + "0" * 48},
        }),
        encoding="utf-8",
    )
    (gm_dir / "grand_main_summary.json").write_text(
        json.dumps({
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
            "engine_version": "20.0.0",
            "real_historical_market_data": True,
            "total_sleeves_loaded": 73,
            "date_range": {"start": "2024-01-01", "end": "2026-11-23", "days": 1058},
            "flagship_grand_stack": {
                "metrics": {"cagr": 0.3059, "sharpe": 1.80, "max_drawdown": 0.1285},
                "portfolio_telemetry": {"avg_enb": 5.62, "latest_regime": "TREND_EXPANSION"},
                "decimal_nav_accounting": {"ending_nav_usd": "414571.56", "conservation_residual_usd": "0.00", "exact_conservation_passed": True},
            },
            "hyperliquid_only_flagship": {"eligible_sleeves": 23, "metrics": {"cagr": 0.0668, "sharpe": 0.71}},
            "wave20_profit_uncapping_ablation": {"cagr_delta_pct_pts": 6.99, "ending_nav_delta_usd": "57817.00"},
            "sleeve_hygiene_summary": {"total_sleeves": 73, "active_diamonds": 21, "active_diversifiers": 12, "causally_quarantined_bleeders": 36, "inactive_insufficient_data": 4},
            "statistical_validation": {"purged_walk_forward_oos": {"oos_cagr": 0.3996, "oos_sharpe": 2.46}, "lookahead_invariance": {"passed": True}},
        }),
        encoding="utf-8",
    )
    pop_gm = A2._load_grand_main_live_cockpit(tmp_path, role="owner")
    assert pop_gm["forward_active"] is True
    assert pop_gm["summary_present"] is True
    assert pop_gm["mainnet_armed"] is False
    assert pop_gm["provenance_tier"] == "LIVE_FORWARD_ON_DISK_SHADOW"
    assert pop_gm["forward_tick"]["ledger_valid"] is True
    assert pop_gm["owner_mainnet_cap_usd"] == 30_000.0
    assert len(pop_gm["venue_split_100k"]) == 6
    hl_row = next(v for v in pop_gm["venue_split_100k"] if v["venue_id"] == "hyperliquid_perp")
    assert "PAPER_SHADOW_ONLY" in hl_row["execution_status"]
    assert "LIVE READY" not in hl_row["execution_status"]
    assert "$30,000 cap" in hl_row["execution_status"]
    assert json.dumps(pop_gm, allow_nan=False)

    # 2b. Viewer RBAC: cap_usd from state/mainnet/config.json is NEVER exposed to viewers (both loader & server.for_viewer)
    viewer_gm = A2._load_grand_main_live_cockpit(tmp_path, role="viewer")
    assert "owner_mainnet_cap_usd" not in viewer_gm
    v_hl_row = next(v for v in viewer_gm["venue_split_100k"] if v["venue_id"] == "hyperliquid_perp")
    assert "$30,000" not in v_hl_row["execution_status"]
    assert "PAPER_SHADOW_ONLY" in v_hl_row["execution_status"]

    from apex.app import server as S
    scrubbed_ck = S.for_viewer("/api/cockpit", {"role": "owner", "grand_main_stack": pop_gm})
    assert "owner_mainnet_cap_usd" not in scrubbed_ck["grand_main_stack"]
    sv_hl = next(v for v in scrubbed_ck["grand_main_stack"]["venue_split_100k"] if v["venue_id"] == "hyperliquid_perp")
    assert "$30,000" not in sv_hl["execution_status"]
    assert "PAPER_SHADOW_ONLY" in sv_hl["execution_status"]

    # 2c. Strict RFC-8259 & malformed-field hardening (NaN/Inf, string booleans, bad ints/floats, zero leverage, missing engine_version)
    bad_dir = tmp_path / "bad_case" / "state" / "paper" / "grand_main_stack"
    bad_dir.mkdir(parents=True, exist_ok=True)
    # Non-finite JSON constant (NaN) MUST be rejected by strict parser
    (bad_dir / "forward_shadow_latest.json").write_text(
        '{"status":"ACTIVE_FORWARD_SHADOW_TICK","execution_mode":"PAPER_SHADOW_ONLY","live_order_capable":false,"all_exchanges_separate_snapshot":{"ending_nav_usd":NaN}}',
        encoding="utf-8",
    )
    nan_gm = A2._load_grand_main_live_cockpit(tmp_path / "bad_case")
    assert nan_gm["forward_active"] is False
    assert nan_gm["engine_version"] is None
    assert json.dumps(nan_gm, allow_nan=False)

    # Malformed fields (bad ints/floats, string "false" booleans, NaN strings, 0.0 gross_leverage) MUST NOT crash and MUST NOT fabricate
    (bad_dir / "forward_shadow_latest.json").write_text(
        json.dumps({
            "status": "ACTIVE_FORWARD_SHADOW_TICK",
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
            "as_of_utc": 12345,
            "all_exchanges_separate_snapshot": {
                "ending_nav_usd": "1e999999999",
                "exact_conservation": "false",
                "gross_leverage": 0.0,
                "regime": 999,
                "target_weights": {"overflow_sleeve": 1e305, "ok_sleeve": 0.5},
                "venue_collateral_shares": {"hyperliquid_perp": 1e307, "ic_markets_mt5": 0.5},
            },
            "hl_only_snapshot": {
                "ending_nav_usd": "Infinity",
                "gross_leverage": "bad",
                "target_weights": {"hl_overflow": 1e305, "hl_ok": 0.25},
            },
            "ledger_verification": {"valid": "false", "entries": "abc", "head_sha256": 123},
        }),
        encoding="utf-8",
    )
    (bad_dir / "grand_main_summary.json").write_text(
        json.dumps({
            "execution_mode": "PAPER_SHADOW_ONLY",
            "live_order_capable": False,
            "real_historical_market_data": "false",
            "total_sleeves_loaded": "bad",
            "date_range": {"start": 2024, "end": None, "days": "x"},
            "flagship_grand_stack": {
                "metrics": {"cagr": "0.5", "sharpe": "not-a-num", "max_drawdown": "bad"},
                "portfolio_telemetry": {"avg_gross_leverage": 2.5},
                "decimal_nav_accounting": {"ending_nav_usd": "NaN", "conservation_residual_usd": "Inf", "exact_conservation_passed": "false"},
            },
            "statistical_validation": {"lookahead_invariance": {"passed": "false"}},
        }),
        encoding="utf-8",
    )
    mal_gm = A2._load_grand_main_live_cockpit(tmp_path / "bad_case")
    assert mal_gm["forward_active"] is True
    assert mal_gm["engine_version"] is None
    assert mal_gm["forward_tick"]["all_exchanges_gross"] == 0.0  # 0.0 NOT treated as falsy!
    assert mal_gm["forward_tick"]["all_exchanges_nav_usd"] is None
    assert mal_gm["forward_tick"]["hl_only_nav_usd"] is None
    assert mal_gm["forward_tick"]["exact_conservation"] is False
    assert mal_gm["forward_tick"]["ledger_valid"] is False
    assert mal_gm["forward_tick"]["ledger_entries"] is None
    assert mal_gm["forward_tick"]["regime"] is None
    assert mal_gm["verified_study"]["days"] is None
    assert mal_gm["verified_study"]["cagr_pct"] == 50.0  # valid numeric string handled safely without TypeError
    assert mal_gm["verified_study"]["real_historical_market_data"] is False
    assert mal_gm["verified_study"]["lookahead_passed"] is False
    assert [r["sleeve_id"] for r in mal_gm["live_target_sleeves"]] == ["ok_sleeve"]
    assert [r["sleeve_id"] for r in mal_gm["hl_only_target_sleeves"]] == ["hl_ok"]
    assert [r["venue_id"] for r in mal_gm["venue_split_100k"]] == ["ic_markets_mt5"]
    assert json.dumps(mal_gm, allow_nan=False)

    # 3. Verify cockpitHtml() & stacksHtml() render both populated and sparse payloads cleanly in Node VM (no invented placeholders)
    vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const bundle = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const appCode = fs.readFileSync(bundle.appJs, "utf8");
const els = new Map();
function makeEl(id) {
  return { id: id || "", value: "", content: "", innerHTML: "", textContent: "", open: false, hidden: false, dataset: {}, style: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    addEventListener() {}, removeEventListener() {}, setAttribute() {}, removeAttribute() {},
    getAttribute(k) { return k === "content" ? this.content : null; },
    appendChild() {}, querySelector: (s) => getEl(s), querySelectorAll: () => [], focus() {}, close() {}, showModal() {} };
}
function getEl(sel) { if (!els.has(sel)) els.set(sel, makeEl(sel)); return els.get(sel); }
getEl('meta[name="apex-role"]').content = "owner";
const loc = { hash: "#/home/cockpit", pathname: "/v2/", search: "", origin: "http://127.0.0.1:18765", protocol: "http:" };
const sb = {
  window: { location: loc, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }), navigator: {}, history: { replaceState() {}, pushState() {} }, innerWidth: 1280 },
  document: { documentElement: makeEl("html"), body: makeEl("body"), getElementById: (id) => getEl("#" + id), querySelector: (sel) => getEl(sel), querySelectorAll: () => [], addEventListener() {}, createElement: (tag) => makeEl(tag) },
  location: loc, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: () => Promise.resolve() } },
  fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve("") }),
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, requestAnimationFrame: () => 0,
  URLSearchParams, console,
};
sb.window.document = sb.document; sb.window.localStorage = sb.localStorage; sb.globalThis = sb;
vm.createContext(sb);
vm.runInContext(appCode + '\nglobalThis.__app = { cockpitHtml, stacksHtml, DATA, keyOf };', sb, { filename: "app.js" });
sb.__app.DATA[sb.__app.keyOf("/api/cockpit")] = { body: { brief: { headline: "ok", bullets: [] }, glossary: [], grand_main_stack: bundle.gm }, at: Date.now() };
sb.__app.DATA[sb.__app.keyOf("/api/strategies")] = { body: { rows: {}, stacks: [], dynamic: {}, desk: {} }, at: Date.now() };
const ck = sb.__app.cockpitHtml();
const st = sb.__app.stacksHtml();
sb.__app.DATA[sb.__app.keyOf("/api/cockpit")] = { body: { brief: { headline: "ok", bullets: [] }, glossary: [], grand_main_stack: bundle.malGm }, at: Date.now() };
const sparseCk = sb.__app.cockpitHtml();
process.stdout.write(JSON.stringify({ ck, st, sparseCk }));
"""
    out = _run_node(vm_script, tmp_path, payload={"appJs": str(APP_JS), "gm": pop_gm, "malGm": mal_gm})
    for html in (out["ck"], out["st"]):
        assert 'data-gm-hero="1"' in html
        assert "LIVE REALISTIC PAPER" in html
        assert "PAPER_SHADOW_ONLY" in html
        assert "LIVE READY" not in html
        assert "33 of 73 sleeves deploy capital" in html and "0% weight automatically" in html
        assert "IC Markets MT5" in html and "$30,000 cap" in html
        assert "core_hl_carry_binance_ranked" in html
    # Sparse payload MUST NOT invent "TREND", "Tick #1", "2024", "73", or "native PAXG Gold"
    sp = out["sparseCk"]
    assert "Tick #1" not in sp
    assert ">TREND<" not in sp
    assert "native PAXG Gold" not in sp
    assert "Full Strategy Library (73)" not in sp
    assert "Full Strategy Library" in sp
    assert "Ledger VALID" not in sp


def test_v19_frontier_unified_home_honesty_and_modes(tmp_path):
    """Verify Frontier v19.0.0 puts the Flagship Hero on default #/home, fixes all honesty bugs, and enforces viewer RBAC."""
    vm_script = r"""
const fs = require("fs");
const vm = require("vm");
const bundle = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const appCode = fs.readFileSync(bundle.appJs, "utf8");
function runRole(role) {
  const els = new Map();
  function makeEl(id) {
    return { id: id || "", value: "", content: "", innerHTML: "", textContent: "", open: false, hidden: false, dataset: {}, style: {},
      classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
      addEventListener() {}, removeEventListener() {}, setAttribute() {}, removeAttribute() {},
      getAttribute(k) { return k === "content" ? this.content : null; },
      appendChild() {}, querySelector: (s) => getEl(s), querySelectorAll: () => [], focus() {}, close() {}, showModal() {} };
  }
  function getEl(sel) { if (!els.has(sel)) els.set(sel, makeEl(sel)); return els.get(sel); }
  getEl('meta[name="apex-role"]').content = role;
  const loc = { hash: "#/home", pathname: "/v2/", search: "", origin: "http://127.0.0.1:8765", protocol: "http:" };
  const sb = {
    window: { location: loc, addEventListener() {}, removeEventListener() {}, matchMedia: () => ({ matches: false, addEventListener() {} }), navigator: {}, history: { replaceState() {}, pushState() {} }, innerWidth: 1280 },
    document: { documentElement: makeEl("html"), body: makeEl("body"), getElementById: (id) => getEl("#" + id), querySelector: (sel) => getEl(sel), querySelectorAll: () => [], addEventListener() {}, createElement: (tag) => makeEl(tag), dispatchEvent() {} },
    location: loc, localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    navigator: { clipboard: { writeText: () => Promise.resolve() } },
    fetch: () => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}), text: () => Promise.resolve("") }),
    setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, requestAnimationFrame: () => 0,
    URLSearchParams, console,
  };
  sb.window.document = sb.document; sb.window.localStorage = sb.localStorage; sb.globalThis = sb;
  vm.createContext(sb);
  vm.runInContext(appCode + '\nglobalThis.__app = { PAGES, DATA, UI, keyOf, needs, warRoomHtml, drawChrome, route };', sb, { filename: "app.js" });
  sb.__app.DATA[sb.__app.keyOf("/api/cockpit")] = { body: { brief: { headline: "ok", bullets: [] }, glossary: [], grand_main_stack: bundle.gm }, at: Date.now() };
  sb.__app.DATA[sb.__app.keyOf("/api/overview")] = { body: { flags: [{ runner: "stack_core/testnet", flag: "HALT" }], health: { bad: [] } }, at: Date.now() };
  sb.__app.DATA[sb.__app.keyOf("/api/war-room")] = { body: { ai_council: {}, go_live: {} }, at: Date.now() };
  sb.__app.DATA[sb.__app.keyOf("/api/mainnet")] = { body: { armed: false, halt: false, flatten: false }, at: Date.now() };
  sb.__app.UI.money = "paper";
  const homeHtml = sb.__app.PAGES.home.render({ sec: "home", tab: "overview" });
  const needList = sb.__app.needs();
  const wrHtml = sb.__app.warRoomHtml();
  const sysNeeds = sb.__app.PAGES.system.needs({ sec: "system", tab: "status" });
  sb.__app.drawChrome({ sec: "home", tab: "overview" });
  const tabbarHtml = getEl("#tabbar").innerHTML;
  return { homeHtml, needList, wrHtml, sysNeeds, tabbarHtml };
}
process.stdout.write(JSON.stringify({ owner: runRole("owner"), viewer: runRole("viewer") }));
"""
    gm = {
        "execution_mode": "PAPER_SHADOW_ONLY",
        "live_order_capable": False,
        "enabled": True,
        "forward_active": True,
        "summary_present": True,
        "forward_tick": {"all_exchanges_nav_usd": "414542.07", "all_exchanges_gross": 3.64, "regime": "TREND_EXPANSION", "latest_bar_date": "2026-11-23", "ledger_valid": True, "ledger_entries": 1, "exact_conservation": True},
        "verified_study": {"cagr_pct": 30.59, "sharpe": 1.80, "max_dd_pct": 12.85, "days": 997, "hl_only_cagr_pct": 6.68},
        "sleeve_hygiene": {"total_sleeves": 66, "active_diamonds": 17, "active_diversifiers": 10, "causally_quarantined_bleeders": 23},
        "live_target_sleeves": [{"sleeve_id": "spot_basis_notices_combined", "weight": 0.728, "notional_per_100k_usd": 72800.0}],
        "venue_split_100k": [],
    }
    out = _run_node(vm_script, tmp_path, payload={"appJs": str(APP_JS), "gm": gm})
    # 1. Default #/home renders the Frontier Flagship Super-Stack right on landing page!
    assert 'data-frontier-home="1"' in out["owner"]["homeHtml"]
    assert "$414,542" in out["owner"]["homeHtml"]
    assert 'id="fv-home-equity"' in out["owner"]["homeHtml"]
    assert 'id="fv-home-allocator"' in out["owner"]["homeHtml"]
    assert 'data-enter-preview="1"' in out["owner"]["homeHtml"]
    assert "Tick Paper Now" in out["owner"]["homeHtml"]
    # 2. Cross-lens safety: Testnet HALT is visible even while viewing Paper mode!
    assert any("HALT" in x["text"] and "Testnet" in x["text"] for x in out["owner"]["needList"])
    # 3. Honest DDQ empty badge (no fabricated "AIMA DDQ Ready")
    assert "DDQ not generated" in out["owner"]["wrHtml"]
    assert "AIMA DDQ Ready" not in out["owner"]["wrHtml"]
    # 4. Mobile tabbar cleanly capped at <= 6 icons (no 9-icon overflow; viewer gets 5)
    assert out["owner"]["tabbarHtml"].count("<a ") == 6
    assert out["viewer"]["tabbarHtml"].count("<a ") == 5
    # 5. Viewer isolation: zero data-act, zero OWNER_ONLY fetches on System, zero Preview button
    assert 'data-act=' not in out["viewer"]["homeHtml"]
    assert 'data-enter-preview=' not in out["viewer"]["homeHtml"]
    assert ["/api/services"] not in out["viewer"]["sysNeeds"]
    assert "Tear Sheet (PDF)" in out["viewer"]["homeHtml"]
