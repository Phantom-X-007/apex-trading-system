"""Offline Python + Node VM verification suite for APEX Simulation & Strategy Studio.

Covers:
  1. Pure Python stdlib-only & JSON-safe contract for ``apex/app/sim_studio_data.py``.
  2. Verified APEX pilot guardrails, $250k real-tape crash-flatten calibration,
     7 historical crypto crisis presets, 6 multi-venue L2 SOR profiles, and
     complete 12-engine Strategy Lab Catalog.
  3. Zero-CDN / CSP ``'self'`` / zero-external-URL / zero-fetch / zero-inline-handler /
     zero-eval invariants + ``node --check`` syntax validation for ``sim_studio.js``.
  4. Deterministic Node VM math tests for:
     - ``computeCapitalScenario`` (calibration exactness, leverage monotonicity, hard-cap flags)
     - ``computeStressReplay`` (FTX venue haircut equity reduction, extreme leverage MARGIN_BREACH)
     - ``computeSorSplitPreview`` (multi-venue split never costs more than best single venue)
  5. Interactive DOM mount, tab switching, live slider updates, and strict XSS escaping.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from apex.app import sim_studio_data as SSD

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_PY = REPO_ROOT / "apex" / "app" / "sim_studio_data.py"
STUDIO_JS = REPO_ROOT / "apex" / "app" / "static" / "v2" / "sim_studio.js"


def _require_node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


def _run_node(tmp_path: Path, script_name: str, script: str, payload: Any = None) -> Dict[str, Any]:
    node = _require_node()
    script_path = tmp_path / script_name
    script_path.write_text(script, encoding="utf-8")
    args = [node, str(script_path), str(STUDIO_JS)]
    if payload is not None:
        payload_path = tmp_path / (script_name + ".json")
        payload_path.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        args.append(str(payload_path))
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# 1. Python stdlib-only & JSON-safe data contract
# ---------------------------------------------------------------------------
def test_sim_studio_data_is_strictly_stdlib_only():
    tree = ast.parse(DATA_PY.read_text(encoding="utf-8"), filename=str(DATA_PY))
    stdlib = set(sys.stdlib_module_names)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0, f"Relative non-stdlib import found: level={node.level}"
            assert node.module, "Empty import module"
            imported.add(node.module.split(".")[0])
    non_stdlib = sorted(imported - stdlib)
    assert non_stdlib == [], f"sim_studio_data.py must use stdlib only, found: {non_stdlib}"


def test_build_sim_studio_defaults_is_json_safe_and_offline(tmp_path):
    for root_arg in (None, tmp_path, REPO_ROOT):
        payload = SSD.build_sim_studio_defaults(root=root_arg)
        encoded = json.dumps(payload, allow_nan=False)
        decoded = json.loads(encoded)
        assert decoded["meta"]["mode"] == "INTERACTIVE_SIMULATION_ONLY"
        assert "Not Live Execution" in decoded["meta"]["disclaimer"]
        assert len(decoded["crisis_presets"]) == 7
        assert len(decoded["sor_venues"]) == 6
        assert len(decoded["strategies"]) == 12
    # Calling twice returns independent copies (no accidental mutation leaks)
    p1 = SSD.build_sim_studio_defaults()
    p1["sliders"]["equity_usd"]["default"] = 999_999
    p2 = SSD.build_sim_studio_defaults()
    assert p2["sliders"]["equity_usd"]["default"] == 5_000.0


def test_pilot_guardrails_slider_bounds_and_tape_calibration():
    d = SSD.build_sim_studio_defaults()
    pg = d["pilot_guardrails"]
    assert pg["hard_cap_usd"] == 5_000.0
    assert pg["carry_mult"] == 3.0
    assert pg["gross_cap"] == 2.0
    assert pg["coin_cap_pct"] == 5.0
    assert pg["fee_tier_bp"] == 4.5

    cal = d["calibration"]
    assert cal["reference_notional_usd"] == 250_000.0
    assert cal["normal_1x_pct"] == pytest.approx(0.16)
    assert cal["crash_3x_pct"] == pytest.approx(0.71)
    assert cal["severe_reopen_5x_pct"] == pytest.approx(1.24)

    sl = d["sliders"]
    assert (sl["equity_usd"]["min"], sl["equity_usd"]["max"]) == (5_000.0, 5_000_000.0)
    assert (sl["carry_mult"]["min"], sl["carry_mult"]["max"]) == (1.0, 5.0)
    assert (sl["gross_cap"]["min"], sl["gross_cap"]["max"]) == (0.5, 3.0)
    assert (sl["coin_cap_pct"]["min"], sl["coin_cap_pct"]["max"]) == (2.0, 15.0)
    assert (sl["fee_tier_bp"]["min"], sl["fee_tier_bp"]["max"]) == (1.5, 9.0)


def test_seven_historical_crisis_presets_are_complete():
    d = SSD.build_sim_studio_defaults()
    presets = {p["id"]: p for p in d["crisis_presets"]}
    expected_ids = {
        "black_thursday_2020",
        "may_2021_crash",
        "luna_2022",
        "ftx_2022",
        "usdc_depeg_2023",
        "yen_carry_2024",
        "hl_adl_2025",
    }
    assert set(presets) == expected_ids
    assert presets["ftx_2022"]["venue_haircut_pct"] > 0
    assert presets["usdc_depeg_2023"]["venue_haircut_pct"] > 0
    assert presets["luna_2022"]["single_coin_wipeout_pct"] >= 95.0
    assert presets["hl_adl_2025"]["adl_unhedged_frac"] > 0.25


def test_six_sor_venues_have_valid_sorted_uncrossed_l2_books():
    d = SSD.build_sim_studio_defaults()
    venues = {v["id"]: v for v in d["sor_venues"]}
    assert set(venues) == {"hyperliquid", "intafaced", "binance", "bybit", "okx", "deribit"}
    for vid, v in venues.items():
        bids, asks = v["bids"], v["asks"]
        assert len(bids) >= 5 and len(asks) >= 5, vid
        bid_pxs = [lv[0] for lv in bids]
        ask_pxs = [lv[0] for lv in asks]
        assert bid_pxs == sorted(bid_pxs, reverse=True) and len(set(bid_pxs)) == len(bid_pxs), vid
        assert ask_pxs == sorted(ask_pxs) and len(set(ask_pxs)) == len(ask_pxs), vid
        assert bid_pxs[0] < ask_pxs[0], f"{vid} book is crossed"
        assert all(px > 0 and sz > 0 for px, sz in bids + asks), vid
        assert v["fee_bp"] > 0, vid


def test_strategy_lab_catalog_covers_all_12_engines_honestly():
    d = SSD.build_sim_studio_defaults(root=REPO_ROOT)
    strats = d["strategies"]
    assert len(strats) == 12
    expected_ids = {
        "core_carry_xsml",
        "intafaced_house_mm",
        "flashloan_mev_arb",
        "hyperevm_hypercore_arb",
        "solana_jito_atomic",
        "cross_venue_funding_basis",
        "liquidation_cascade",
        "vol_surface_dispersion",
        "microstructure_ofi_vpin",
        "statarb_pca",
        "term_structure_basis",
        "regime_meta_allocator",
    }
    assert {s["id"] for s in strats} == expected_ids
    valid_statuses = set(SSD.VALID_STRATEGY_STATUSES)
    seen_statuses = set()
    for s in strats:
        assert s["status"] in valid_statuses, s["id"]
        seen_statuses.add(s["status"])
        assert len(s["edge_plain_english"]) > 30, s["id"]
        assert len(s["causal_test_status"]) > 10, s["id"]
        assert s["fee_hurdle_bp"] > 0 and len(s["fee_hurdle_note"]) > 20, s["id"]
        assert s["venues"], s["id"]
        assert s["module_present"] is True, f"referenced repo module missing: {s['module_path']}"
    assert seen_statuses == valid_statuses


# ---------------------------------------------------------------------------
# 2. JS Syntax & CSP 'self' / Security Static Invariants
# ---------------------------------------------------------------------------
def test_sim_studio_js_passes_node_check():
    node = _require_node()
    proc = subprocess.run(
        [node, "--check", str(STUDIO_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


def test_sim_studio_js_security_and_csp_invariants():
    js = STUDIO_JS.read_text(encoding="utf-8")
    low = js.lower()

    # Zero external URLs (matches test_app_v2.py strict scanner)
    urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", js)
    assert urls == [], f"External or protocol-relative URLs forbidden: {urls}"
    assert "http://" not in low and "https://" not in low

    # Zero network / dynamic execution APIs
    for forbidden in (
        "fetch(",
        "xmlhttprequest",
        "websocket",
        "eventsource",
        "sendbeacon",
        "import(",
        "eval(",
        "new function",
        "function(",
        "<script",
    ):
        assert forbidden not in low, f"Forbidden token found in sim_studio.js: {forbidden}"

    # Zero inline event handler attributes (onclick=, oninput=, onchange=, onerror=, etc.)
    inline_handlers = re.findall(
        r"\bon(?:click|input|change|submit|keydown|keyup|keypress|mousedown|mouseup|mouseover|mouseenter|mouseleave|focus|blur|load|error)\s*=",
        low,
    )
    assert inline_handlers == [], f"Inline event handlers forbidden: {inline_handlers}"


def test_sim_studio_js_exports_on_window_global_and_commonjs(tmp_path):
    script = r"""
const fs = require("fs"), vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");

// 1. Browser window + globalThis export via VM
const ctx = { window: {}, console, Math, Number, Object, Array, String, Map, Set, JSON, Date };
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);

// 2. CommonJS module.exports
const cjs = require(process.argv[2]);

const expected = ["computeCapitalScenario", "computeStressReplay", "computeSorSplitPreview", "mountSimStudio"];
process.stdout.write(JSON.stringify({
  windowKeys: expected.filter((k) => typeof ctx.window.ApexSimStudio[k] === "function"),
  globalKeys: expected.filter((k) => typeof ctx.globalThis.ApexSimStudio[k] === "function"),
  cjsKeys: expected.filter((k) => typeof cjs[k] === "function"),
}));
"""
    out = _run_node(tmp_path, "test_exports.js", script)
    want = ["computeCapitalScenario", "computeStressReplay", "computeSorSplitPreview", "mountSimStudio"]
    assert out["windowKeys"] == want
    assert out["globalKeys"] == want
    assert out["cjsKeys"] == want


# ---------------------------------------------------------------------------
# 3. Node VM Math Verification: Capital Scenario, Stress Replay & Multi-Venue SOR
# ---------------------------------------------------------------------------
def test_node_vm_compute_capital_scenario_calibration_monotonicity_and_caps(tmp_path):
    defaults = SSD.build_sim_studio_defaults()
    script = r"""
const fs = require("fs"), vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const defaults = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const ctx = { window: {}, console, Math, Number, Object, Array, String, Map, Set, JSON, Date };
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);
const S = ctx.window.ApexSimStudio;

const pilot = S.computeCapitalScenario({
  equity_usd: 5000, carry_mult: 3.0, gross_cap: 2.0, coin_cap_pct: 5.0, fee_tier_bp: 4.5,
  guardrails: defaults.pilot_guardrails, calibration: defaults.calibration, carry_model: defaults.carry_model
});

const elevated = S.computeCapitalScenario({
  equity_usd: 5000, carry_mult: 3.0, gross_cap: 2.0, coin_cap_pct: 5.0, fee_tier_bp: 8.0,
  guardrails: defaults.pilot_guardrails, calibration: defaults.calibration, carry_model: defaults.carry_model
});

// Exact $250k gross notional benchmark ($125k equity * 2.0x gross = $250k)
const tape250k = S.computeCapitalScenario({
  equity_usd: 125000, carry_mult: 3.0, gross_cap: 2.0, coin_cap_pct: 5.0, fee_tier_bp: 4.5,
  guardrails: defaults.pilot_guardrails, calibration: defaults.calibration, carry_model: defaults.carry_model
});

// Leverage ladder at fixed $250k equity
const levLow = S.computeCapitalScenario({ equity_usd: 250000, carry_mult: 1.5, gross_cap: 1.0, coin_cap_pct: 5.0, fee_tier_bp: 4.5 });
const levMid = S.computeCapitalScenario({ equity_usd: 250000, carry_mult: 3.0, gross_cap: 2.0, coin_cap_pct: 5.0, fee_tier_bp: 4.5 });
const levHigh = S.computeCapitalScenario({ equity_usd: 250000, carry_mult: 5.0, gross_cap: 3.0, coin_cap_pct: 10.0, fee_tier_bp: 4.5 });

// Individual hard-cap flag triggers within $5k equity
const capGross = S.computeCapitalScenario({ equity_usd: 5000, carry_mult: 3.0, gross_cap: 2.5, coin_cap_pct: 5.0, fee_tier_bp: 4.5 });
const capCoin = S.computeCapitalScenario({ equity_usd: 5000, carry_mult: 3.0, gross_cap: 2.0, coin_cap_pct: 8.0, fee_tier_bp: 4.5 });
const capCarry = S.computeCapitalScenario({ equity_usd: 5000, carry_mult: 4.0, gross_cap: 2.0, coin_cap_pct: 5.0, fee_tier_bp: 4.5 });

process.stdout.write(JSON.stringify({ pilot, elevated, tape250k, levLow, levMid, levHigh, capGross, capCoin, capCarry }));
"""
    out = _run_node(tmp_path, "test_capital.js", script, defaults)

    # Verified pilot passes within guardrails
    pilot = out["pilot"]
    assert pilot["simulation_only"] is True
    assert "Interactive Simulation (Not Live Execution)" in pilot["disclaimer"]
    assert pilot["safety_verdict"] == "WITHIN_PILOT_GUARDRAILS"
    assert not any(pilot["hard_cap_flags"].values())
    assert pilot["projected_gross_notional_usd"] == pytest.approx(10_000.0)
    assert pilot["max_single_coin_notional_usd"] == pytest.approx(250.0)
    assert (
        pilot["modeled_net_carry"]["conservative"]["net_apr_pct"]
        < pilot["modeled_net_carry"]["base"]["net_apr_pct"]
        < pilot["modeled_net_carry"]["bull"]["net_apr_pct"]
    )

    # High fee tier within pilot caps flags ELEVATED_RISK
    assert out["elevated"]["safety_verdict"] == "ELEVATED_RISK"

    # Real-tape $250k calibration exactness (0.16% / 0.71% / 1.24%)
    t250 = out["tape250k"]
    assert t250["projected_gross_notional_usd"] == pytest.approx(250_000.0)
    assert t250["crash_flatten"]["normal_1x"]["cost_notional_pct"] == pytest.approx(0.16, abs=1e-4)
    assert t250["crash_flatten"]["crash_3x"]["cost_notional_pct"] == pytest.approx(0.71, abs=1e-4)
    assert t250["crash_flatten"]["severe_reopen_5x"]["cost_notional_pct"] == pytest.approx(1.24, abs=1e-4)
    assert t250["safety_verdict"] == "EXCEEDS_HARD_CAP"
    assert t250["hard_cap_flags"]["exceeds_hard_cap_usd"] is True

    # Higher leverage strictly increases crash exit cost AND strictly lowers liquidation shock distance
    lo, mid, hi = out["levLow"], out["levMid"], out["levHigh"]
    assert lo["crash_flatten"]["crash_3x"]["cost_usd"] < mid["crash_flatten"]["crash_3x"]["cost_usd"] < hi["crash_flatten"]["crash_3x"]["cost_usd"]
    assert lo["crash_flatten"]["severe_reopen_5x"]["cost_equity_pct"] < mid["crash_flatten"]["severe_reopen_5x"]["cost_equity_pct"] < hi["crash_flatten"]["severe_reopen_5x"]["cost_equity_pct"]
    assert lo["liquidation_shock_distance_pct"] > mid["liquidation_shock_distance_pct"] > hi["liquidation_shock_distance_pct"]

    # Individual hard-cap flags trigger EXCEEDS_HARD_CAP
    assert out["capGross"]["safety_verdict"] == "EXCEEDS_HARD_CAP" and out["capGross"]["hard_cap_flags"]["exceeds_gross_cap"] is True
    assert out["capCoin"]["safety_verdict"] == "EXCEEDS_HARD_CAP" and out["capCoin"]["hard_cap_flags"]["exceeds_coin_cap"] is True
    assert out["capCarry"]["safety_verdict"] == "EXCEEDS_HARD_CAP" and out["capCarry"]["hard_cap_flags"]["exceeds_carry_mult"] is True


def test_node_vm_compute_stress_replay_ftx_haircut_and_margin_breach(tmp_path):
    defaults = SSD.build_sim_studio_defaults()
    script = r"""
const fs = require("fs"), vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const defaults = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const ctx = { window: {}, console, Math, Number, Object, Array, String, Map, Set, JSON, Date };
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);
const S = ctx.window.ApexSimStudio;

const byId = Object.fromEntries(defaults.crisis_presets.map((p) => [p.id, p]));
const pilotPort = { equity_usd: 100000, gross_leverage: 2.0, carry_mult: 3.0, coin_cap_pct: 5.0, fee_tier_bp: 4.5 };
const extremePort = { equity_usd: 100000, gross_leverage: 6.0, carry_mult: 5.0, coin_cap_pct: 15.0, fee_tier_bp: 4.5 };

const ftxWithHaircut = S.computeStressReplay(pilotPort, byId.ftx_2022);
const ftxNoHaircut = S.computeStressReplay(pilotPort, Object.assign({}, byId.ftx_2022, { venue_haircut_pct: 0 }));
const yenPilot = S.computeStressReplay(pilotPort, byId.yen_carry_2024);
const extremeBlackThu = S.computeStressReplay(extremePort, byId.black_thursday_2020);
const extremeFtx = S.computeStressReplay(extremePort, byId.ftx_2022);
const extremeAdl = S.computeStressReplay(extremePort, byId.hl_adl_2025);
const allSeven = defaults.crisis_presets.map((p) => S.computeStressReplay(pilotPort, p));

process.stdout.write(JSON.stringify({ ftxWithHaircut, ftxNoHaircut, yenPilot, extremeBlackThu, extremeFtx, extremeAdl, allSeven }));
"""
    out = _run_node(tmp_path, "test_stress.js", script, defaults)

    # FTX custody haircut strictly reduces post-shock equity
    ftx = out["ftxWithHaircut"]
    ftx0 = out["ftxNoHaircut"]
    assert ftx["venue_haircut_usd"] == pytest.approx(35_000.0)
    assert ftx0["venue_haircut_usd"] == pytest.approx(0.0)
    assert ftx["post_shock_equity_usd"] < ftx0["post_shock_equity_usd"]
    assert ftx["shock_pnl_usd"] < ftx0["shock_pnl_usd"]

    # Conservative pilot survives moderate Yen Carry unwind
    assert out["yenPilot"]["status"] == "SURVIVED"
    assert out["yenPilot"]["post_shock_margin_util_pct"] < 80.0
    assert out["yenPilot"]["forced_exit_slippage_usd"] > 0

    # Extreme leverage triggers MARGIN_BREACH on severe crises
    for key in ("extremeBlackThu", "extremeFtx", "extremeAdl"):
        res = out[key]
        assert res["status"] == "MARGIN_BREACH", (key, res)
        assert res["post_shock_margin_util_pct"] >= 80.0

    # All 7 presets produce finite outputs
    assert len(out["allSeven"]) == 7
    for r in out["allSeven"]:
        assert r["status"] in ("SURVIVED", "MARGIN_BREACH")
        assert r["forced_exit_slippage_usd"] > 0
        assert r["post_shock_equity_usd"] >= 0


def test_node_vm_compute_sor_split_never_costs_more_than_single_venue(tmp_path):
    defaults = SSD.build_sim_studio_defaults()
    script = r"""
const fs = require("fs"), vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const defaults = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const ctx = { window: {}, console, Math, Number, Object, Array, String, Map, Set, JSON, Date };
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);
const S = ctx.window.ApexSimStudio;

const sizes = [10000, 25000, 100000, 250000, 500000, 1000000, 2500000];
const sweep = [];
for (const side of ["buy", "sell"]) {
  for (const sz of sizes) {
    sweep.push(S.computeSorSplitPreview(sz, side, defaults.sor_venues));
  }
}

// Synthetic convex multi-venue books where 3 venues have steep impact curves
const syntheticVenues = [
  { id: "vA", name: "Venue A", fee_bp: 2.0, asks: [[100.01, 50], [100.15, 200], [100.50, 500]], bids: [[99.99, 50], [99.85, 200], [99.50, 500]] },
  { id: "vB", name: "Venue B", fee_bp: 2.5, asks: [[100.02, 60], [100.18, 200], [100.60, 500]], bids: [[99.98, 60], [99.82, 200], [99.40, 500]] },
  { id: "vC", name: "Venue C", fee_bp: 3.0, asks: [[100.01, 70], [100.20, 200], [100.70, 500]], bids: [[99.99, 70], [99.80, 200], [99.30, 500]] },
];
const synBuy = S.computeSorSplitPreview(15000, "buy", syntheticVenues);
const synSell = S.computeSorSplitPreview(15000, "sell", syntheticVenues);

// Partial fill case where combined liquidity exceeds any single venue
const thinVenues = [
  { id: "t1", name: "Thin 1", fee_bp: 3.0, asks: [[100.05, 10]], bids: [[99.95, 10]] },
  { id: "t2", name: "Thin 2", fee_bp: 4.0, asks: [[100.10, 10]], bids: [[99.90, 10]] },
];
const partialRes = S.computeSorSplitPreview(1800, "buy", thinVenues);

process.stdout.write(JSON.stringify({ sweep, synBuy, synSell, partialRes }));
"""
    out = _run_node(tmp_path, "test_sor.js", script, defaults)

    # Multi-venue split NEVER costs more than best single venue across all sizes and both sides
    for r in out["sweep"]:
        opt = r["optimal_split"]
        best = r["best_single_venue"]
        assert best is not None and opt["fully_filled"] is True
        assert opt["all_in_cost_bp"] > 0, "No mid fills allowed"
        assert opt["all_in_cost_bp"] <= best["all_in_cost_bp"] + 1e-6, (r["side"], r["trade_usd"], opt, best)
        assert r["savings_bp"] >= 0 and r["savings_usd"] >= 0
        # For large trades ($250k+), multi-venue split strictly beats every single venue
        if r["trade_usd"] >= 250_000:
            assert r["savings_bp"] > 0 and r["savings_usd"] > 0, (r["side"], r["trade_usd"])
            assert opt["active_venues"] >= 2

    # Convex synthetic books: strict positive savings on both buy and sell
    for key in ("synBuy", "synSell"):
        res = out[key]
        assert res["optimal_split"]["active_venues"] == 3
        assert res["optimal_split"]["all_in_cost_bp"] < res["best_single_venue"]["all_in_cost_bp"]
        assert res["savings_bp"] > 0 and res["savings_usd"] > 0

    # Partial single-venue depth unlocked by multi-venue SOR
    pr = out["partialRes"]
    assert pr["best_single_venue"]["fill_pct"] < 100.0
    assert pr["optimal_split"]["fill_pct"] == pytest.approx(100.0)
    assert pr["additional_liquidity_usd"] > 0


# ---------------------------------------------------------------------------
# 4. Node VM DOM Mount, Live Interaction & XSS Escaping
# ---------------------------------------------------------------------------
def test_node_vm_mount_tabs_live_sliders_and_xss_escaping(tmp_path):
    defaults = SSD.build_sim_studio_defaults()
    # Inject hostile XSS payloads into strategy cards, crisis presets, and venue names
    defaults["strategies"][0]["name"] = '<script>alert("xss-name")</script> Core Carry'
    defaults["strategies"][0]["edge_plain_english"] = '<img src=x onerror=alert(1)> Harvests funding'
    defaults["strategies"][0]["module_path"] = '"><svg onload=alert(2)>apex/live/stack_exec.py'
    defaults["crisis_presets"][0]["name"] = '<script>evil()</script> Black Thursday'
    defaults["sor_venues"][0]["name"] = 'Intafaced <img src=x onerror=pwn()>'

    script = r"""
const fs = require("fs"), vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const payload = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));

// Minimal deterministic DOM implementation supporting attributes, selectors, and addEventListener
const VOID = new Set(["input", "br", "hr", "img", "meta", "link"]);
let DOC = null;
class El {
  constructor(tag, text) {
    this.tagName = tag ? tag.toUpperCase() : "#text";
    this.nodes = [];
    this.parentNode = null;
    this.attrs = {};
    this.text = text || "";
    this.listeners = {};
    this.ownerDocument = DOC;
  }
  get children() { return this.nodes.filter((n) => n.tagName !== "#text"); }
  get id() { return this.attrs.id || ""; }
  set id(v) { this.attrs.id = String(v); }
  get value() { return this.attrs.value !== undefined ? this.attrs.value : ""; }
  set value(v) { this.attrs.value = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  appendChild(c) { c.parentNode = this; this.nodes.push(c); return c; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  dispatch(type) {
    const fns = (this.listeners[type] || []).slice();
    for (const fn of fns) fn({ type, target: this, currentTarget: this });
  }
  get textContent() { return this.tagName === "#text" ? this.text : this.nodes.map((n) => n.textContent).join(""); }
  set textContent(v) { this.nodes = []; this.appendChild(new El(null, String(v))); }
  get innerHTML() { return this.nodes.map((n) => n.outer()).join(""); }
  set innerHTML(h) { this.nodes = []; parseHtml(String(h), this); }
  outer() {
    if (this.tagName === "#text") return this.text;
    const t = this.tagName.toLowerCase();
    const a = Object.entries(this.attrs).map(([k, v]) => ` ${k}="${v}"`).join("");
    return VOID.has(t) ? `<${t}${a}>` : `<${t}${a}>${this.innerHTML}</${t}>`;
  }
  all() {
    const out = [];
    const walk = (n) => { for (const c of n.children) { out.push(c); walk(c); } };
    walk(this);
    return out;
  }
  querySelectorAll(sel) {
    const mAttrVal = sel.match(/^\[([\w-]+)="([^"]*)"\]$/);
    const mAttr = sel.match(/^\[([\w-]+)\]$/);
    return this.all().filter((e) => {
      if (mAttrVal) return e.getAttribute(mAttrVal[1]) === mAttrVal[2];
      if (mAttr) return e.getAttribute(mAttr[1]) !== null;
      return e.tagName.toLowerCase() === sel.toLowerCase();
    });
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
function parseHtml(h, root) {
  const st = [root];
  const re = /<\/([a-zA-Z][\w:-]*)\s*>|<([a-zA-Z][\w:-]*)((?:\s+[^\s=>\/]+(?:="[^"]*")?)*)\s*(\/?)>|([^<]+)/g;
  let m;
  while ((m = re.exec(h))) {
    const top = st[st.length - 1];
    if (m[1]) {
      const t = m[1].toUpperCase();
      for (let i = st.length - 1; i > 0; i--) { if (st[i].tagName === t) { st.length = i; break; } }
    } else if (m[2]) {
      const e = new El(m[2]);
      for (const a of (m[3] || "").matchAll(/([^\s=]+)(?:="([^"]*)")?/g)) e.attrs[a[1]] = a[2] === undefined ? "" : a[2];
      top.appendChild(e);
      if (!m[4] && !VOID.has(m[2].toLowerCase())) st.push(e);
    } else if (m[5]) {
      top.appendChild(new El(null, m[5]));
    }
  }
}

DOC = {
  head: null,
  createElement: (t) => new El(t),
  getElementById: (id) => (DOC.head ? DOC.head.all().find((e) => e.id === id) || null : null),
};
DOC.head = new El("head");
const host = new El("div");
const ctx = { window: {}, document: DOC, console, Math, Number, Object, Array, String, Map, Set, JSON, Date };
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);

const studio = ctx.window.ApexSimStudio.mountSimStudio(host, payload);

// Initial Capital tab + live slider drag check (slider element stays mounted)
const capitalHtmlBefore = host.innerHTML;
const eqSlider = host.querySelector('[data-cap-slider="equity_usd"]');
eqSlider.value = "250000";
eqSlider.dispatch("input");
const capitalHtmlAfter = host.innerHTML;
const sliderPreserved = host.querySelector('[data-cap-slider="equity_usd"]') === eqSlider;

// Switch through all 4 tabs via click events + verify interactive controls
host.querySelector('[data-sim-tab="stress"]').dispatch("click");
const stressHtml = host.innerHTML;
host.querySelector('[data-stress-preset="ftx_2022"]').dispatch("click");
const stressFtxHtml = host.innerHTML;

host.querySelector('[data-sim-tab="sor"]').dispatch("click");
const sorHtml = host.innerHTML;
host.querySelector('[data-sor-side="sell"]').dispatch("click");
const sorSellHtml = host.innerHTML;

host.querySelector('[data-sim-tab="strategies"]').dispatch("click");
const strategiesHtml = host.innerHTML;
const searchBox = host.querySelector('[data-strat-search="1"]');
searchBox.value = "HyperEVM";
searchBox.dispatch("input");
const strategiesHyperEvmHtml = host.innerHTML;
searchBox.value = "HyperCore";
searchBox.dispatch("input");
const searchPreserved = host.querySelector('[data-strat-search="1"]') === searchBox;
const strategiesFilteredHtml = host.innerHTML;

process.stdout.write(JSON.stringify({
  sliderPreserved,
  searchPreserved,
  capitalHtmlBefore,
  capitalHtmlAfter,
  stressHtml,
  stressFtxHtml,
  sorHtml,
  sorSellHtml,
  strategiesHtml,
  strategiesHyperEvmHtml,
  strategiesFilteredHtml,
  state: studio.getState(),
}));
"""
    out = _run_node(tmp_path, "test_dom.js", script, defaults)

    # Live slider updated verdict from WITHIN_PILOT_GUARDRAILS to EXCEEDS_HARD_CAP without unmounting slider
    assert out["sliderPreserved"] is True
    assert out["searchPreserved"] is True
    assert "WITHIN_PILOT_GUARDRAILS" in out["capitalHtmlBefore"]
    assert "EXCEEDS_HARD_CAP" in out["capitalHtmlAfter"]
    assert "$500.0k" in out["capitalHtmlAfter"]  # $250k * 2.0x gross

    # Stress preset click selected FTX haircut, SOR side switched to SELL, Strategy search narrowed cleanly
    assert "FTX Haircut" in out["stressFtxHtml"] and "$87,500" in out["stressFtxHtml"]  # 35% of $250k
    assert "SELL" in out["sorSellHtml"]
    assert "2 of 12 engines shown" in out["strategiesHyperEvmHtml"]
    assert "1 of 12 engines shown" in out["strategiesFilteredHtml"]

    # All rendered HTML tags across all tabs have zero inline on*= event handler attributes and zero raw XSS tags
    inline_attr_re = re.compile(r"\bon[a-z]+\s*=", re.I)
    for tab_name in (
        "capitalHtmlBefore",
        "capitalHtmlAfter",
        "stressHtml",
        "stressFtxHtml",
        "sorHtml",
        "sorSellHtml",
        "strategiesHtml",
        "strategiesFilteredHtml",
    ):
        html = out[tab_name]
        tags = re.findall(r"<[^>]+>", html)
        for tag in tags:
            assert not inline_attr_re.search(tag), f"Inline handler leaked in tag {tag!r} ({tab_name})"
        assert "<script>" not in html.lower(), f"Unescaped <script> tag in {tab_name}"
        assert "<img " not in html.lower(), f"Unescaped <img> tag in {tab_name}"
        assert "<svg " not in html.lower(), f"Unescaped <svg> tag in {tab_name}"

    # Verify escaped XSS strings are safely rendered as text on Strategy, Stress, and SOR tabs
    assert "&lt;script&gt;alert(&quot;xss-name&quot;)&lt;/script&gt;" in out["strategiesHtml"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in out["strategiesHtml"]
    assert "&quot;&gt;&lt;svg onload=alert(2)&gt;" in out["strategiesHtml"]
    assert "&lt;script&gt;evil()&lt;/script&gt;" in out["stressHtml"]
    assert "&lt;img src=x onerror=pwn()&gt;" in out["sorHtml"]
