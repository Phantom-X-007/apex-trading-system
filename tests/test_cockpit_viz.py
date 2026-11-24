"""Offline Python + Node VM + headless Canvas verification suite for APEX Visual Intelligence Cockpit.

Covers:
  - Pure Python stdlib-only imports & strict JSON safety (no NaN/Inf) in ``apex/app/cockpit_data.py``.
  - ``build_venue_constellation`` hub-and-spoke schema, venue statuses, directed arb edges, & dirty-input sanitization.
  - ``build_regime_dna_payload`` 4-state regime probabilities & normalized Strategy Sleeve DNA breakdown.
  - ``explain_portfolio_plain_english`` deterministic grading across healthy, stressed, and halted portfolios.
  - ``node --check apex/app/static/v2/cockpit_viz.js`` syntax validation.
  - Strict zero-external-URL, zero-eval, zero-fetch, zero-inline-handler, zero-innerHTML CSP audit.
  - Isolated Node VM execution of all 5 renderers (headless mock HiDPI Canvas + CommonJS/global exports).
  - Adversarial XSS escaping verification across malicious venue, label, and narrative strings.
"""
from __future__ import annotations

import ast
import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from apex.app.cockpit_data import (
    REGIME_ORDER,
    VALID_VENUE_STATUSES,
    build_regime_dna_payload,
    build_venue_constellation,
    explain_portfolio_plain_english,
)

ROOT = Path(__file__).resolve().parents[1]
PY_MOD = ROOT / "apex" / "app" / "cockpit_data.py"
VIZ_JS = ROOT / "apex" / "app" / "static" / "v2" / "cockpit_viz.js"


# --------------------------------------------------------------------------- 1. Python stdlib & data layer
def test_cockpit_data_uses_python_stdlib_only():
    tree = ast.parse(PY_MOD.read_text(encoding="utf-8"))
    allowed = set(sys.stdlib_module_names) | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in allowed, f"non-stdlib import in cockpit_data.py: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module != "apex.trials":
            assert node.level == 0 and node.module is not None
            top = node.module.split(".")[0]
            assert top in allowed, f"non-stdlib from-import in cockpit_data.py: {node.module}"


def test_venue_constellation_default_structure_and_json_safety():
    payload = build_venue_constellation()

    # Strict JSON-safety (no NaN / Inf)
    raw = json.dumps(payload, allow_nan=False)
    assert raw

    # Hub node contract
    assert payload["hub"]["label"] == "APEX / Intafaced Core"
    assert payload["hub"]["is_hub"] is True
    assert payload["nodes"][0]["id"] == "apex_core"

    # All 9 required connected venues exist
    labels = {n["label"] for n in payload["nodes"]}
    expected_labels = {
        "APEX / Intafaced Core",
        "Hyperliquid",
        "Intafaced",
        "Binance",
        "Bybit",
        "OKX",
        "Deribit",
        "HyperEVM",
        "Solana Jito",
        "CCXT 100+ Cluster",
    }
    assert expected_labels <= labels

    node_ids = {n["id"] for n in payload["nodes"]}
    for n in payload["nodes"]:
        assert n["status"] in VALID_VENUE_STATUSES
        assert math.isfinite(n["latency_ms"]) and n["latency_ms"] >= 0.0
        assert math.isfinite(n["margin_util_pct"]) and 0.0 <= n["margin_util_pct"] <= 100.0
        assert math.isfinite(n["best_funding_ann_pct"])
        assert isinstance(n["plain_english"], str) and len(n["plain_english"]) > 10

    # Directed arbitrage flow edges
    assert len(payload["edges"]) >= 4
    spreads = [e["spread_ann_pct"] for e in payload["edges"]]
    assert spreads == sorted(spreads, reverse=True)
    for edge in payload["edges"]:
        assert edge["source"] in node_ids and edge["target"] in node_ids
        assert edge["source"] != edge["target"]
        assert math.isfinite(edge["spread_ann_pct"]) and edge["spread_ann_pct"] >= 0.0
        assert isinstance(edge["direction_label"], str) and edge["direction_label"]


def test_venue_constellation_merges_inputs_and_sanitizes_dirty_values():
    cross_matrix = {
        "venues": {
            "hyperliquid": {
                "status": "LIVE",
                "latency_ms": 11.4,
                "margin_util_pct": 42.5,
                "best_funding_ann_pct": 24.0,
            },
            "binance": {
                "status": "connected",
                "latency_ms": float("nan"),  # ignored safely
                "margin_util": 0.31,         # fraction auto-scaled to 31.0%
                "best_funding_ann_pct": 6.5,
            },
            "bybit": {
                "status": "PAPER",
                "margin_util_pct": 145.0,    # clamped to 100.0
                "best_funding_ann_pct": float("inf"),  # ignored safely
            },
        },
        "opportunities": [
            {
                "coin": "ETH",
                "long_venue": "binance",
                "short_venue": "hyperliquid",
                "spread_ann_pct": 17.5,
                "kind": "funding_arb",
            },
            {
                "source": "okx",
                "target": "intafaced",
                "net_ann_edge": 0.112,       # decimal APR auto-scaled to 11.2%
                "kind": "mm_hedge",
            },
            {"source": "binance", "target": "binance", "spread_ann_pct": 99.0},  # self-loop dropped
            {"source": "binance", "target": "okx", "spread_ann_pct": float("nan")},  # NaN dropped
        ],
    }
    ccxt = {
        "discovered_count": 114,
        "avg_latency_ms": 54.2,
        "best_funding_ann_pct": 21.3,
        "status": "DISCOVERED",
    }
    treasury = {
        "total_equity_usd": 250000.0,
        "margin_util_pct": 33.8,
        "venues": {
            "intafaced": {"equity_usd": 80000.0, "margin_util_pct": 19.5},
        },
    }

    res = build_venue_constellation(cross_matrix, ccxt, treasury)
    assert json.dumps(res, allow_nan=False)

    by_id = {n["id"]: n for n in res["nodes"]}
    assert by_id["hyperliquid"]["latency_ms"] == pytest.approx(11.4)
    assert by_id["hyperliquid"]["margin_util_pct"] == pytest.approx(42.5)
    assert by_id["binance"]["status"] == "LIVE"
    assert by_id["binance"]["margin_util_pct"] == pytest.approx(31.0)
    assert by_id["bybit"]["margin_util_pct"] == pytest.approx(100.0)
    assert by_id["intafaced"]["equity_usd"] == pytest.approx(80000.0)
    assert by_id["ccxt_cluster"]["venue_count"] == 114
    assert by_id["ccxt_cluster"]["label"] == "CCXT 114+ Cluster"
    assert res["hub"]["equity_usd"] == pytest.approx(250000.0)
    assert res["hub"]["margin_util_pct"] == pytest.approx(33.8)

    assert len(res["edges"]) == 2
    assert res["edges"][0]["source"] == "binance"
    assert res["edges"][0]["target"] == "hyperliquid"
    assert res["edges"][0]["spread_ann_pct"] == pytest.approx(17.5)
    assert "ETH" in res["edges"][0]["direction_label"]
    assert res["edges"][1]["spread_ann_pct"] == pytest.approx(11.2)


def test_regime_dna_payload_four_states_and_sleeve_normalization():
    # Default baseline
    base = build_regime_dna_payload()
    assert json.dumps(base, allow_nan=False)
    assert [r["id"] for r in base["regimes"]] == list(REGIME_ORDER)
    assert sum(r["probability"] for r in base["regimes"]) == pytest.approx(1.0, abs=1e-3)
    assert base["active_regime"] == "CALM_CARRY"
    assert len(base["sleeves"]) >= 6
    assert sum(s["risk_budget_share"] for s in base["sleeves"]) == pytest.approx(1.0, abs=1e-2)
    for sleeve in base["sleeves"]:
        assert sleeve["status"] and sleeve["role"] and sleeve["plain_english"]
        assert 0.0 <= sleeve["risk_budget_share"] <= 1.0

    # Stress analytics shifts dominant regime to STRESS_LIQUIDATION
    stressed = build_regime_dna_payload(
        port_analytics={"ann_vol": 0.92, "current_dd": -0.24, "sharpe": -0.5, "vpin": 0.88},
        strategy_inventory=[
            {"id": "carry", "name": "Carry Engine", "status": "LIVE", "role": "Carry", "risk_budget_share": 3.0, "plain_english": "Earns funding."},
            {"id": "tail", "name": "Tail Shield", "status": "LIVE", "role": "Tail Defense", "risk_budget_share": 7.0, "plain_english": "Protects downside."},
        ],
    )
    assert json.dumps(stressed, allow_nan=False)
    assert stressed["active_regime"] == "STRESS_LIQUIDATION"
    assert sum(r["probability"] for r in stressed["regimes"]) == pytest.approx(1.0, abs=1e-3)
    assert len(stressed["sleeves"]) == 2
    assert stressed["sleeves"][0]["risk_budget_share"] == pytest.approx(0.3, abs=1e-4)
    assert stressed["sleeves"][1]["risk_budget_share"] == pytest.approx(0.7, abs=1e-4)

    # Explicit regime probabilities + empty inventory
    explicit = build_regime_dna_payload(
        port_analytics={
            "regime_probs": {
                "CALM_CARRY": 0.1,
                "TRENDING_MOMENTUM": 0.65,
                "STRESS_LIQUIDATION": 0.05,
                "CHOPPY_MEAN_REVERT": 0.20,
            }
        },
        strategy_inventory=[],
    )
    assert json.dumps(explicit, allow_nan=False)
    assert explicit["active_regime"] == "TRENDING_MOMENTUM"
    assert explicit["sleeves"] == []
    assert explicit["sleeve_summary"]["total_sleeves"] == 0


def test_plain_english_brief_grades_healthy_stressed_and_halted_portfolios():
    # 1. Elite healthy market-neutral desk -> A+
    healthy = explain_portfolio_plain_english(
        {
            "gross": 1.35,
            "net": 0.04,
            "margin_util": 0.22,
            "carry_ann_pct": 16.4,
            "max_dd_pct": 3.1,
            "sharpe": 2.25,
            "halt_state": "ACTIVE",
            "crash_exit_pct": 0.0,
        }
    )
    assert json.dumps(healthy, allow_nan=False)
    assert healthy["health_grade"] == "A+"
    assert healthy["health_score"] >= 92
    assert healthy["status_tone"] == "ok"
    assert isinstance(healthy["headline"], str) and len(healthy["headline"]) > 20
    assert len(healthy["bullets"]) >= 4
    assert "Hold steady" in healthy["next_action"]

    # 2. Moderately solid portfolio -> A or B
    moderate = explain_portfolio_plain_english(
        {
            "gross": 2.4,
            "net": 0.28,
            "margin_util": 0.48,
            "carry_ann_pct": 6.5,
            "max_dd_pct": 8.4,
            "sharpe": 1.15,
            "halt_state": False,
            "crash_exit_pct": 5.0,
        }
    )
    assert moderate["health_grade"] in ("A", "B")
    assert moderate["health_score"] < healthy["health_score"]

    # 3. Stressed portfolio -> C or D with urgent de-risk recommendation
    stressed = explain_portfolio_plain_english(
        {
            "gross": 4.8,
            "net": 0.72,
            "margin_util": 0.82,
            "carry_ann_pct": -6.5,
            "max_dd_pct": 21.5,
            "sharpe": -0.2,
            "halt_state": False,
            "crash_exit_pct": 55.0,
        }
    )
    assert json.dumps(stressed, allow_nan=False)
    assert stressed["health_grade"] in ("C", "D")
    assert stressed["health_score"] < moderate["health_score"]
    assert "leverage" in stressed["next_action"].lower() or "margin" in stressed["next_action"].lower()

    # 4. Halted portfolio -> automatic D even if underlying metrics look healthy
    halted = explain_portfolio_plain_english(
        {
            "gross": 1.1,
            "net": 0.01,
            "margin_util": 0.18,
            "carry_ann_pct": 14.0,
            "max_dd_pct": 2.0,
            "sharpe": 2.4,
            "halt_state": "EMERGENCY_HALT",
            "crash_exit_pct": 0.0,
        }
    )
    assert json.dumps(halted, allow_nan=False)
    assert halted["health_grade"] == "D"
    assert halted["metrics"]["halted"] is True
    assert "paused" in halted["headline"].lower() or "halt" in halted["headline"].lower()
    assert "reconcile" in halted["next_action"].lower()

    # 5. Malformed / NaN / empty input resilience
    dirty = explain_portfolio_plain_english(
        {
            "gross": float("nan"),
            "net": "bad",
            "margin_util": float("inf"),
            "carry_ann_pct": None,
            "max_dd_pct": float("-inf"),
            "sharpe": True,
            "halt_state": None,
            "crash_exit_pct": "oops",
        }
    )
    assert json.dumps(dirty, allow_nan=False)
    assert dirty["health_grade"] in ("A+", "A", "B", "C", "D")
    assert explain_portfolio_plain_english(None)["health_grade"] in ("A+", "A", "B", "C", "D")


# --------------------------------------------------------------------------- 2. JS syntax & CSP security audit
def test_cockpit_viz_passes_node_syntax_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "--check", str(VIZ_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr


def test_cockpit_viz_strict_csp_and_security_invariants():
    text = VIZ_JS.read_text(encoding="utf-8")
    low = text.lower()
    assert text.strip(), "cockpit_viz.js must not be empty"

    # Zero external URLs or CDN references
    assert "http://" not in low, "http:// found in cockpit_viz.js"
    assert "https://" not in low, "https:// found in cockpit_viz.js"
    assert "cdn" not in low, "cdn reference found in cockpit_viz.js"
    proto_rel = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
    assert not proto_rel, f"protocol-relative URLs found: {proto_rel}"

    # Zero eval, fetch, dynamic code, network APIs, or innerHTML injection sinks
    for forbidden in (
        "eval(",
        "new function",
        "fetch(",
        "xmlhttprequest",
        "websocket",
        "eventsource",
        "sendbeacon",
        "innerhtml",
        "outerhtml",
        "document.write",
        "insertadjacenthtml",
        "<script",
        "javascript:",
        "@import",
    ):
        assert forbidden not in low, f"forbidden token in cockpit_viz.js: {forbidden}"

    # Zero inline HTML event handler attributes (e.g., onclick=, onerror=, onmouseover=)
    inline_handlers = re.findall(r"\bon[a-z]+\s*=", low)
    assert not inline_handlers, f"inline event handler attributes found: {inline_handlers}"


# --------------------------------------------------------------------------- 3. Node VM + headless Canvas + XSS
def _sample_heatmap_history():
    history = []
    for i in range(12):
        mid = 100.0 + 0.12 * i
        history.append(
            {
                "t": 1700000000000 + i * 60000,
                "mid": mid,
                "obi": 0.24 - 0.03 * i,
                "vpin": 0.28 + 0.02 * i,
                "bids": [
                    [mid - 0.05, 80.0 + i * 5],
                    [mid - 0.15, 220.0],
                    [mid - 0.35, 520.0],
                ],
                "asks": [
                    [mid + 0.05, 70.0],
                    [mid + 0.18, 190.0 + i * 8],
                    [mid + 0.40, 480.0],
                ],
            }
        )
    return {"symbol": "ETH-PERP", "history": history}


def test_cockpit_viz_all_five_renderers_in_node_vm_and_headless_canvas():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    constellation = build_venue_constellation()
    regime_dna = build_regime_dna_payload()
    brief = explain_portfolio_plain_english(
        {
            "gross": 1.45,
            "net": 0.05,
            "margin_util": 0.26,
            "carry_ann_pct": 15.8,
            "max_dd_pct": 3.4,
            "sharpe": 2.1,
            "halt_state": "ACTIVE",
            "crash_exit_pct": 0.0,
        }
    )
    heatmap = _sample_heatmap_history()

    runner = r"""
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");
const fx = JSON.parse(process.argv[2]);

function makeMockCanvas(cssW, cssH) {
  const ops = [];
  const texts = [];
  const listeners = {};
  const mockGrad = { addColorStop() {} };
  const ctx = {
    setTransform(a, b, c, d) { ops.push("transform:" + a + "," + d); },
    save() { ops.push("save"); },
    restore() { ops.push("restore"); },
    clearRect() { ops.push("clearRect"); },
    fillRect() { ops.push("fillRect"); },
    strokeRect() { ops.push("strokeRect"); },
    beginPath() {},
    closePath() {},
    moveTo() {},
    lineTo() {},
    quadraticCurveTo() { ops.push("quadCurve"); },
    arc() { ops.push("arc"); },
    ellipse() { ops.push("ellipse"); },
    rect() {},
    clip() {},
    fill() { ops.push("fill"); },
    stroke() { ops.push("stroke"); },
    setLineDash() {},
    fillText(t) { texts.push(String(t)); },
    measureText(t) { return { width: String(t).length * 6.8 }; },
    createLinearGradient() { return mockGrad; },
    createRadialGradient() { return mockGrad; },
  };
  const canvas = {
    nodeType: 1,
    width: cssW,
    height: cssH,
    style: {},
    getBoundingClientRect() { return { left: 0, top: 0, width: cssW, height: cssH }; },
    getContext(kind) { return kind === "2d" ? ctx : null; },
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
    removeEventListener(name, fn) {
      if (!listeners[name]) return;
      listeners[name] = listeners[name].filter((f) => f !== fn);
    },
    _ops: ops,
    _texts: texts,
    _listeners: listeners,
  };
  return canvas;
}

// 1. Load inside isolated Node VM with window + globalThis + devicePixelRatio=2 + CSS theme resolver
const sandbox = {
  Math, Number, Array, Object, Map, Set, String, Boolean, Date, RegExp, Error,
  isFinite, isNaN, parseInt, parseFloat,
  devicePixelRatio: 2,
  getComputedStyle() {
    return {
      getPropertyValue(prop) {
        if (prop === "--acid") return "#d6fb3e";
        if (prop === "--bg") return "#060706";
        return "";
      },
    };
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(code, sandbox, { filename: "cockpit_viz.js" });

const AC = sandbox.window.ApexCockpit;
if (!AC || sandbox.globalThis.ApexCockpit !== AC) {
  throw new Error("ApexCockpit missing on window/globalThis");
}

// Also verify CommonJS require export
const cjs = require(process.argv[1]);
if (!cjs || typeof cjs.renderVenueConstellation !== "function") {
  throw new Error("CommonJS export failed");
}

// Renderer 1: Venue Constellation
const c1 = makeMockCanvas(760, 420);
const ctrl1 = AC.renderVenueConstellation(c1, fx.constellation);
const c1HiDpi = { w: c1.width, h: c1.height };
ctrl1.setHover("hyperliquid");
const c1TextsAfterHover = c1._texts.slice();
ctrl1.update(fx.constellation);
ctrl1.redraw();
ctrl1.destroy();
const c1Empty = makeMockCanvas(760, 420);
AC.renderVenueConstellation(c1Empty, { nodes: [], edges: [] }).destroy();

// Renderer 2: Risk Gauge Dial
const c2 = makeMockCanvas(680, 310);
const ctrl2 = AC.renderRiskGaugeDial(c2, {
  gross: 1.45,
  net: 0.05,
  margin_util_pct: 26.0,
  var_95_pct: 1.75,
  var_99_pct: 3.25,
  crises: [
    { label: "Black Thursday", dd_pct: -8.2 },
    { label: "LUNA", dd_pct: -6.4 },
    { label: "FTX", dd_pct: -5.1 },
    { label: "Yen Carry", dd_pct: -3.8 },
    { label: "HL ADL", dd_pct: -4.2 },
  ],
});
ctrl2.setHover({ x: 400, y: 150 });
ctrl2.destroy();
const c2NoCrises = makeMockCanvas(680, 310);
AC.renderRiskGaugeDial(c2NoCrises, { gross: 1.45, margin_util_pct: 26.0 }).destroy();
const c2Empty = makeMockCanvas(680, 310);
AC.renderRiskGaugeDial(c2Empty, {}).destroy();

// Renderer 3: Regime Ribbon + Strategy DNA
const c3 = makeMockCanvas(700, 276);
const ctrl3 = AC.renderRegimeRibbon(c3, fx.regime_dna);
ctrl3.setHover("regime:CALM_CARRY");
ctrl3.destroy();
const c3Empty = makeMockCanvas(700, 276);
AC.renderRegimeRibbon(c3Empty, { regimes: [], sleeves: [] }).destroy();

// Renderer 4: Liquidity Heatmap
const c4 = makeMockCanvas(720, 300);
const ctrl4 = AC.renderLiquidityHeatmap(c4, fx.heatmap);
ctrl4.setHover({ x: 320, y: 140 });
ctrl4.destroy();
const c4Empty = makeMockCanvas(720, 300);
AC.renderLiquidityHeatmap(c4Empty, []).destroy();

// Renderer 5: Plain-English 5-Second Desk Brief
const briefHtml = AC.renderPlainEnglishBrief(fx.brief);
const briefEmptyHtml = AC.renderPlainEnglishBrief(null);

process.stdout.write(JSON.stringify({
  c1HiDpi,
  c1Ops: c1._ops.length,
  c1HasQuadCurves: c1._ops.includes("quadCurve"),
  c1HasCore: c1TextsAfterHover.includes("APEX") && c1TextsAfterHover.includes("INTAFACED"),
  c1HasVenue: c1TextsAfterHover.some((t) => t.includes("Hyperliquid")),
  c1ListenersCleaned: Object.values(c1._listeners).every((arr) => arr.length === 0),
  c1EmptyDrew: c1Empty._texts.some((t) => t.toLowerCase().includes("offline")),

  c2Ops: c2._ops.length,
  c2HasLev: c2._texts.includes("1.45x"),
  c2HasVar: c2._texts.some((t) => t.includes("-1.75% / -3.25%")),
  c2HasCrises: ["Black Thursday", "LUNA", "FTX", "Yen Carry", "HL ADL"].every((k) =>
    c2._texts.some((t) => t.includes(k))
  ),
  c2EmptyDrew: c2Empty._texts.some((t) => t.toLowerCase().includes("no risk telemetry")),

  c3Ops: c3._ops.length,
  c3HasRegime: c3._texts.some((t) => t.includes("Calm Carry") || t.includes("CALM CARRY")),
  c3HasSleeve: c3._texts.some((t) => t.includes("Funding & Basis Carry")),
  c3EmptyDrew: c3Empty._texts.some((t) => t.toLowerCase().includes("no regime")),

  c4Ops: c4._ops.length,
  c4HasBadge: c4._texts.some((t) => t.includes("OBI ") && t.includes("VPIN ")),
  c4HasSymbol: c4._texts.some((t) => t.includes("ETH-PERP")),
  c4EmptyDrew: c4Empty._texts.some((t) => t.toLowerCase().includes("no orderbook heatmap")),

  briefHtml,
  briefEmptyHtml,
}));
"""
    proc = subprocess.run(
        [
            node,
            "-e",
            runner,
            str(VIZ_JS),
            json.dumps(
                {
                    "constellation": constellation,
                    "regime_dna": regime_dna,
                    "brief": brief,
                    "heatmap": heatmap,
                }
            ),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    # 1. Venue Constellation assertions
    assert out["c1HiDpi"] == {"w": 1520, "h": 840}
    assert out["c1Ops"] > 50
    assert out["c1HasQuadCurves"] is True
    assert out["c1HasCore"] is True
    assert out["c1HasVenue"] is True
    assert out["c1ListenersCleaned"] is True
    assert out["c1EmptyDrew"] is True

    # 2. Risk Gauge Dial assertions
    assert out["c2Ops"] > 40
    assert out["c2HasLev"] is True
    assert out["c2HasVar"] is True
    assert out["c2HasCrises"] is True
    assert out["c2EmptyDrew"] is True

    # 3. Regime Ribbon & Sleeve DNA assertions
    assert out["c3Ops"] > 30
    assert out["c3HasRegime"] is True
    assert out["c3HasSleeve"] is True
    assert out["c3EmptyDrew"] is True

    # 4. Liquidity Heatmap assertions
    assert out["c4Ops"] > 40
    assert out["c4HasBadge"] is True
    assert out["c4HasSymbol"] is True
    assert out["c4EmptyDrew"] is True

    # 5. Plain-English Brief HTML assertions
    html = out["briefHtml"]
    assert "A+" in html
    assert "5-Second Desk Brief" in html
    assert "Explain every metric" in html
    assert "<details" in html and "<summary>" in html
    assert "Next action:" in html
    assert not re.search(r"\bon[a-z]+\s*=", html, re.I)
    assert "Waiting for a portfolio risk snapshot" in out["briefEmptyHtml"]


def test_cockpit_viz_xss_escaping_on_malicious_inputs():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    xss_script = '<script>alert("xss")</script>'
    xss_img = '<img src=x onerror=alert(1)>'
    xss_attr = '" onmouseover="alert(2)" data-x="'

    malicious_brief = {
        "headline": f"Headline {xss_script} {xss_img}",
        "health_grade": f'A+{xss_attr}',
        "health_score": 95,
        "bullets": [
            f"Bullet with {xss_script}",
            f"Attribute break {xss_attr}",
        ],
        "next_action": f"Action {xss_img}",
        "metrics": {"gross": 1.2, "net": 0.0, "margin_util_pct": 20.0, "carry_ann_pct": 12.0, "max_dd_pct": 2.0, "sharpe": 1.9},
        "glossary": [
            {"term": f"Term {xss_script}", "plain_english": f"Def {xss_img}"},
        ],
    }

    malicious_constellation = build_venue_constellation(
        {
            "venues": {
                "hyperliquid": {
                    "label": f"HL {xss_script}\x00\x07",
                    "plain_english": f"Desc {xss_img}",
                }
            }
        }
    )

    runner = r"""
const fs = require("fs");
const AC = require(process.argv[1]);
const fx = JSON.parse(process.argv[2]);

const html = AC.renderPlainEnglishBrief(fx.brief, { title: 'Brief <script>evil()</script> " onclick="pwn()' });

// Also confirm Canvas renderer handles malicious venue strings cleanly without throwing
const drawn = [];
const mockCtx = {
  setTransform() {}, save() {}, restore() {}, clearRect() {}, fillRect() {}, strokeRect() {},
  beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, arc() {}, ellipse() {},
  fill() {}, stroke() {}, setLineDash() {}, fillText(t) { drawn.push(String(t)); },
  measureText(t) { return { width: String(t).length * 6 }; },
  createLinearGradient() { return { addColorStop() {} }; },
  createRadialGradient() { return { addColorStop() {} }; },
};
const mockCanvas = { width: 640, height: 380, style: {}, getContext() { return mockCtx; } };
const ctrl = AC.renderVenueConstellation(mockCanvas, fx.constellation);
ctrl.setHover("hyperliquid");
ctrl.destroy();

process.stdout.write(JSON.stringify({ html, drawnCount: drawn.length }));
"""
    proc = subprocess.run(
        [
            node,
            "-e",
            runner,
            str(VIZ_JS),
            json.dumps({"brief": malicious_brief, "constellation": malicious_constellation}),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    res = json.loads(proc.stdout)
    html = res["html"]

    # Zero raw HTML tags or executable attributes injected (verified with real HTMLParser!)
    from html.parser import HTMLParser

    class _AuditParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = []
            self.attrs = []

        def handle_starttag(self, tag, attrs):
            self.tags.append(tag.lower())
            for k, v in attrs:
                self.attrs.append((tag.lower(), k.lower(), v or ""))

    parser = _AuditParser()
    parser.feed(html)

    assert "script" not in parser.tags
    assert "img" not in parser.tags
    assert "iframe" not in parser.tags
    assert not any(attr_name.startswith("on") for _, attr_name, _ in parser.attrs), parser.attrs
    assert not any("javascript:" in val.lower() for _, _, val in parser.attrs), parser.attrs
    assert "<script" not in html.lower()
    assert "<img" not in html.lower()

    # Grade emblem strictly allowlisted (cannot be injected)
    assert 'aria-label="Health Grade B"' in html

    # Malicious text is preserved safely as HTML entities
    assert "&lt;script&gt;" in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert "&quot; onmouseover=&quot;alert(2)&quot;" in html
    assert "&quot; onclick=&quot;pwn()" in html
    assert res["drawnCount"] > 10


def test_risk_gauge_animation_and_reduced_motion_in_node_vm():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    runner = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");

function runCase(reducedMotion) {
  let frames = 0;
  let fakeNow = 1000;
  let queued = [];
  const sandbox = {
    Math, Number, Array, Object, Map, Set, String, Boolean, RegExp, Error,
    isFinite, isNaN, parseInt, parseFloat,
    Date: { now: () => fakeNow },
    devicePixelRatio: 1,
    matchMedia: () => ({ matches: reducedMotion }),
    requestAnimationFrame(cb) { frames++; queued.push(cb); return frames; },
    cancelAnimationFrame() { queued = []; },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.runInNewContext(code, sandbox, { filename: "cockpit_viz.js" });

  let draws = 0;
  const mockCtx = {
    setTransform() {}, save() {}, restore() {}, clearRect() { draws++; }, fillRect() {}, strokeRect() {},
    beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, arc() {},
    fill() {}, stroke() {}, setLineDash() {}, fillText() {},
    measureText(t) { return { width: String(t).length * 6 }; },
    createLinearGradient() { return { addColorStop() {} }; },
    createRadialGradient() { return { addColorStop() {} }; },
  };
  const canvas = { width: 680, height: 310, style: {}, getContext: () => mockCtx };
  const ctrl = sandbox.window.ApexCockpit.renderRiskGaugeDial(
    canvas,
    { gross: 2.1, net: 0.1, margin_util_pct: 38.0, var_95_pct: 2.1, var_99_pct: 4.0 },
    { animate: true, durationMs: 200 }
  );
  while (queued.length && frames < 10) {
    fakeNow += 120;
    const cb = queued.shift();
    cb();
  }
  ctrl.destroy();
  return { frames, draws };
}

process.stdout.write(JSON.stringify({
  animated: runCase(false),
  reduced: runCase(true),
}));
"""
    proc = subprocess.run([node, "-e", runner, str(VIZ_JS)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["animated"]["frames"] >= 2
    assert out["animated"]["draws"] >= 3
    assert out["reduced"]["frames"] == 0
    assert out["reduced"]["draws"] == 1
