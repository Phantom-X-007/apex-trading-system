"""Offline Python + Node verification suite for the APEX L2 Orderbook Depth Engine.

Covers:
  - Pure stdlib-only Python invariant for ``apex/app/orderbook_depth.py``.
  - Exact micro-price formula & OBI algebraic identity.
  - OBI bounds strictly within [-1, 1] across balanced, skewed, one-sided, and empty books.
  - Monotonic slippage impact across $1k..$250k and execution realism (NEVER mid fills).
  - Kyle's lambda scaling & partial-fill resilience on thin books.
  - Multi-venue NBBO consolidation, liquidity shares, fee-adjusted touch, and cross-venue arb detection.
  - Empty / malformed / NaN / Inf / unsorted / duplicate-tier book resilience and strict JSON safety.
  - ``node --check apex/app/static/v2/depth.js``, Node VM tests of ``ApexDepth.computeCurve``
    and ``lookupAtPrice`` + headless Canvas render, and zero external URL / CSP compliance checks.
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

from apex.app.orderbook_depth import book_analytics, consolidate_books

ROOT = Path(__file__).resolve().parents[1]
PY_MOD = ROOT / "apex" / "app" / "orderbook_depth.py"
DEPTH_JS = ROOT / "apex" / "app" / "static" / "v2" / "depth.js"


def _deep_book():
    """Symmetric multi-tier L2 book (~$1.3M depth per side) around $100.00 mid."""
    bids = [
        [99.95, 50.0],     # $4,997.50
        [99.90, 150.0],    # $14,985.00
        [99.80, 400.0],    # $39,920.00
        [99.60, 1200.0],   # $119,520.00
        [99.20, 3000.0],   # $297,600.00
        [98.50, 8000.0],   # $788,000.00
    ]
    asks = [
        [100.05, 50.0],    # $5,002.50
        [100.10, 150.0],   # $15,015.00
        [100.20, 400.0],   # $40,080.00
        [100.40, 1200.0],  # $120,480.00
        [100.80, 3000.0],  # $302,400.00
        [101.50, 8000.0],  # $812,000.00
    ]
    return bids, asks


# ---------------------------------------------------------------------------- stdlib-only guard
def test_orderbook_depth_uses_python_stdlib_only():
    tree = ast.parse(PY_MOD.read_text(encoding="utf-8"))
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


# ---------------------------------------------------------------------------- micro-price & OBI
def test_exact_micro_price_formula_and_obi_identity():
    bids = [[100.0, 30.0], [99.5, 20.0]]
    asks = [[101.0, 10.0], [101.5, 50.0]]
    res = book_analytics(bids, asks)

    assert res["best_bid"] == pytest.approx(100.0)
    assert res["best_ask"] == pytest.approx(101.0)
    assert res["mid"] == pytest.approx(100.5)
    assert res["spread_usd"] == pytest.approx(1.0)
    assert res["spread_bp"] == pytest.approx((1.0 / 100.5) * 10_000.0)

    # Exact formula: (bid * ask_sz + ask * bid_sz) / (bid_sz + ask_sz)
    expected_micro = (100.0 * 10.0 + 101.0 * 30.0) / (30.0 + 10.0)
    assert expected_micro == pytest.approx(100.75)
    assert res["micro_price"] == pytest.approx(expected_micro)

    # Algebraic identity: micro_price == mid + 0.5 * spread_usd * obi_1
    assert res["obi_1"] == pytest.approx((30.0 - 10.0) / (30.0 + 10.0))
    assert res["micro_price"] == pytest.approx(res["mid"] + 0.5 * res["spread_usd"] * res["obi_1"])

    # Equal top-of-book sizes yield micro_price == mid and obi_1 == 0
    sym = book_analytics([[100.0, 25.0]], [[102.0, 25.0]])
    assert sym["micro_price"] == pytest.approx(101.0)
    assert sym["obi_1"] == pytest.approx(0.0)


def test_obi_bounds_across_skewed_and_multi_tier_books():
    # Top level heavily bid-skewed, deeper levels ask-skewed
    bids = [[100.0 - 0.1 * i, 100.0 if i == 0 else 1.0] for i in range(25)]
    asks = [[100.1 + 0.1 * i, 1.0 if i == 0 else 50.0] for i in range(25)]
    res = book_analytics(bids, asks)

    for key in ("obi_1", "obi_5", "obi_20"):
        assert -1.0 <= res[key] <= 1.0
    assert res["obi_1"] > 0.95
    assert res["obi_5"] < 0.0
    assert res["obi_20"] < res["obi_5"]

    # One-sided books hit exact boundaries [-1, +1]
    bid_only = book_analytics([[100.0, 10.0]], [])
    ask_only = book_analytics([], [[100.0, 10.0]])
    assert bid_only["obi_1"] == 1.0 and bid_only["obi_5"] == 1.0 and bid_only["obi_20"] == 1.0
    assert ask_only["obi_1"] == -1.0 and ask_only["obi_5"] == -1.0 and ask_only["obi_20"] == -1.0


# ---------------------------------------------------------------------------- L2 walk impact & Kyle lambda
def test_monotonic_slippage_impact_and_never_mid_fills():
    bids, asks = _deep_book()
    res = book_analytics(bids, asks, sizes_usd=(1000.0, 10000.0, 50000.0, 250000.0))

    table = res["impact_table"]
    assert [row["size_usd"] for row in table] == [1000.0, 10000.0, 50000.0, 250000.0]

    buy_slips = [row["buy"]["slippage_bp"] for row in table]
    sell_slips = [row["sell"]["slippage_bp"] for row in table]

    for row in table:
        # Execution realism: NEVER mid fills!
        assert row["buy"]["vwap"] >= res["best_ask"] > res["mid"]
        assert row["sell"]["vwap"] <= res["best_bid"] < res["mid"]
        assert row["buy"]["slippage_bp"] >= res["spread_bp"] / 2.0 - 1e-9
        assert row["sell"]["slippage_bp"] >= res["spread_bp"] / 2.0 - 1e-9
        assert row["buy"]["fill_pct"] == pytest.approx(100.0)
        assert row["sell"]["fill_pct"] == pytest.approx(100.0)
        assert row["buy"]["partial"] is False
        assert row["sell"]["partial"] is False

    # Strictly increasing slippage across $1k < $10k < $50k < $250k on this multi-tier book
    for i in range(len(buy_slips) - 1):
        assert buy_slips[i] < buy_slips[i + 1]
        assert sell_slips[i] < sell_slips[i + 1]

    # Hand-verify exact $10,000 buy L2 walk:
    # Level 1 ask: 50 @ 100.05 = $5,002.50 (50.0 base)
    # Remaining: $4,997.50 @ 100.10 -> 49.925074925... base
    expected_qty_10k = 50.0 + (10000.0 - 50.0 * 100.05) / 100.10
    expected_vwap_10k = 10000.0 / expected_qty_10k
    assert table[1]["buy"]["vwap"] == pytest.approx(expected_vwap_10k, rel=1e-12)
    assert table[1]["buy"]["levels_consumed"] == 2

    # Kyle's lambda is positive and decreases when book liquidity doubles
    assert res["kyle_lambda_bp_per_100k"] > 0.0
    double_bids = [[px, sz * 2.0] for px, sz in bids]
    double_asks = [[px, sz * 2.0] for px, sz in asks]
    res_double = book_analytics(double_bids, double_asks)
    assert res_double["kyle_lambda_bp_per_100k"] < res["kyle_lambda_bp_per_100k"]

    # Depth curve monotonicity
    assert res["depth_curve"]["max_cum_usd"] == pytest.approx(max(res["bid_depth_usd"], res["ask_depth_usd"]))
    bid_cums = [p["cum_usd"] for p in res["depth_curve"]["bids"]]
    ask_cums = [p["cum_usd"] for p in res["depth_curve"]["asks"]]
    assert bid_cums == sorted(bid_cums) and ask_cums == sorted(ask_cums)


def test_partial_fill_handling_on_thin_books():
    # Total ask liquidity = $15,000; total bid liquidity = $8,000
    bids = [[100.0, 50.0], [99.0, 30.0 / 0.99]]  # $5,000 + $3,000 = $8,000
    asks = [[100.2, 50.0], [101.0, 9990.0 / 101.0]]  # $5,010 + $9,990 = $15,000
    res = book_analytics(bids, asks, sizes_usd=(1000.0, 10000.0, 50000.0, 250000.0))

    by_size = {row["size_usd"]: row for row in res["impact_table"]}

    # Buy side ($15k available): $1k and $10k full, $50k 30%, $250k 6%
    assert by_size[1000.0]["buy"]["fill_pct"] == pytest.approx(100.0)
    assert by_size[1000.0]["buy"]["partial"] is False
    assert by_size[10000.0]["buy"]["fill_pct"] == pytest.approx(100.0)
    assert by_size[10000.0]["buy"]["partial"] is False
    assert by_size[50000.0]["buy"]["fill_pct"] == pytest.approx(30.0, rel=1e-6)
    assert by_size[50000.0]["buy"]["partial"] is True
    assert by_size[250000.0]["buy"]["fill_pct"] == pytest.approx(6.0, rel=1e-6)
    assert by_size[250000.0]["buy"]["partial"] is True
    # Saturated tails keep the full-book VWAP (monotonic non-decreasing slippage)
    assert by_size[250000.0]["buy"]["vwap"] == pytest.approx(by_size[50000.0]["buy"]["vwap"])

    # Sell side ($8k available): $1k full, $10k 80%
    assert by_size[1000.0]["sell"]["fill_pct"] == pytest.approx(100.0)
    assert by_size[10000.0]["sell"]["fill_pct"] == pytest.approx(80.0, rel=1e-6)
    assert by_size[10000.0]["sell"]["partial"] is True

    # Kyle's lambda stays finite and positive despite saturated $50k/$250k requests
    assert res["kyle_lambda_bp_per_100k"] is not None
    assert math.isfinite(res["kyle_lambda_bp_per_100k"])
    assert res["kyle_lambda_bp_per_100k"] > 0.0


# ---------------------------------------------------------------------------- multi-venue consolidation & arb
def test_multi_venue_nbbo_consolidation_and_liquidity_shares():
    venue_books = {
        "hyperliquid": {
            "bids": [[99.96, 100.0], [99.90, 200.0]],
            "asks": [[100.06, 100.0], [100.12, 200.0]],
            "fee_bp": 4.5,
        },
        "binance": {
            "bids": [[99.98, 250.0], [99.92, 500.0]],
            "asks": [[100.04, 250.0], [100.10, 500.0]],
            "fee_bp": 5.0,
        },
        "bybit": {
            "bids": [[99.95, 150.0]],
            "asks": [[100.05, 150.0]],
            "fee_bp": 5.5,
        },
    }
    res = consolidate_books(venue_books)

    assert res["best_bid"] == pytest.approx(99.98)
    assert res["best_bid_venue"] == "binance"
    assert res["best_ask"] == pytest.approx(100.04)
    assert res["best_ask_venue"] == "binance"
    assert res["mid"] == pytest.approx(100.01)
    assert res["crossed_spread_bp"] == 0.0
    assert res["fee_adjusted_crossed_spread_bp"] == 0.0
    assert res["arb_detected"] is False
    assert res["arb_opportunity"] is None

    # Fee-adjusted NBBO accounts for each venue's taker fee
    assert res["fee_adjusted_best_bid"] == pytest.approx(99.98 * (1.0 - 5.0 / 10_000.0))
    assert res["fee_adjusted_best_ask"] == pytest.approx(100.04 * (1.0 + 5.0 / 10_000.0))

    # Per-venue liquidity shares sum to 1.0
    shares = res["venue_shares"]
    assert set(shares.keys()) == {"hyperliquid", "binance", "bybit"}
    assert sum(v["bid_share"] for v in shares.values()) == pytest.approx(1.0)
    assert sum(v["ask_share"] for v in shares.values()) == pytest.approx(1.0)
    assert sum(v["total_share"] for v in shares.values()) == pytest.approx(1.0)
    assert shares["binance"]["total_share"] > shares["hyperliquid"]["total_share"] > shares["bybit"]["total_share"]

    # Consolidated depth improves slippage compared to any single venue at $50k
    hl_only = book_analytics(venue_books["hyperliquid"]["bids"], venue_books["hyperliquid"]["asks"])
    bn_only = book_analytics(venue_books["binance"]["bids"], venue_books["binance"]["asks"])
    cons_50k = {r["size_usd"]: r for r in res["analytics"]["impact_table"]}[50000.0]
    hl_50k = {r["size_usd"]: r for r in hl_only["impact_table"]}[50000.0]
    bn_50k = {r["size_usd"]: r for r in bn_only["impact_table"]}[50000.0]
    assert cons_50k["buy"]["fill_pct"] >= hl_50k["buy"]["fill_pct"]
    assert cons_50k["buy"]["slippage_bp"] <= bn_50k["buy"]["slippage_bp"] + 1e-9

    # Strict JSON safety
    assert json.dumps(res, allow_nan=False)


def test_cross_venue_arbitrage_detection_respects_fees():
    # Case 1: Raw book is crossed by +5 bp, but combined taker fees (4.5 + 5.0 = 9.5 bp) wipe out profit -> NO arb
    fee_wiped = consolidate_books(
        {
            "hyperliquid": {"bids": [[99.95, 100.0]], "asks": [[100.00, 100.0]], "fee_bp": 4.5},
            "binance": {"bids": [[100.05, 100.0]], "asks": [[100.10, 100.0]], "fee_bp": 5.0},
        }
    )
    assert fee_wiped["crossed_spread_bp"] > 4.0
    assert fee_wiped["fee_adjusted_best_bid"] < fee_wiped["fee_adjusted_best_ask"]
    assert fee_wiped["fee_adjusted_crossed_spread_bp"] == 0.0
    assert fee_wiped["net_arb_edge_bp"] < 0.0
    assert fee_wiped["arb_detected"] is False
    assert fee_wiped["arb_opportunity"] is None

    # Case 2: Gross cross is ~30 bp vs 9.5 bp fees -> real ~20.5 bp post-fee arbitrage
    arb = consolidate_books(
        {
            "hyperliquid": {"bids": [[99.95, 100.0]], "asks": [[100.00, 40.0], [100.15, 60.0]], "fee_bp": 4.5},
            "binance": {"bids": [[100.30, 50.0], [100.05, 50.0]], "asks": [[100.35, 100.0]], "fee_bp": 5.0},
        }
    )
    assert arb["crossed_spread_bp"] == pytest.approx(((100.30 - 100.00) / 100.15) * 10_000.0)
    assert arb["fee_adjusted_best_bid"] == pytest.approx(100.30 * (1.0 - 5.0 / 10_000.0))
    assert arb["fee_adjusted_best_ask"] == pytest.approx(100.00 * (1.0 + 4.5 / 10_000.0))
    assert arb["fee_adjusted_best_bid"] > arb["fee_adjusted_best_ask"]
    assert arb["fee_adjusted_crossed_spread_bp"] > 20.0
    assert arb["arb_detected"] is True

    opp = arb["arb_opportunity"]
    assert opp is not None
    assert opp["buy_venue"] == "hyperliquid"
    assert opp["sell_venue"] == "binance"
    # Walks 40 units @ (100.00 ask vs 100.30 bid), then 10 units @ (100.15 ask vs 100.30 bid) -> 50 total units!
    # Next level (100.15 ask vs 100.05 bid) is uncrossed so walk stops cleanly at 50 units.
    assert opp["max_executable_qty"] == pytest.approx(50.0)
    expected_profit = (
        40.0 * (100.30 * (1.0 - 5.0 / 10_000.0) - 100.00 * (1.0 + 4.5 / 10_000.0))
        + 10.0 * (100.30 * (1.0 - 5.0 / 10_000.0) - 100.15 * (1.0 + 4.5 / 10_000.0))
    )
    assert opp["est_profit_usd"] == pytest.approx(expected_profit, rel=1e-9)
    assert opp["est_profit_usd"] > 0.0


# ---------------------------------------------------------------------------- empty / malformed resilience
def test_empty_and_malformed_books_are_resilient_and_json_safe():
    # Completely empty
    empty = book_analytics([], [])
    assert empty["best_bid"] is None and empty["best_ask"] is None and empty["mid"] is None
    assert empty["micro_price"] is None and empty["kyle_lambda_bp_per_100k"] is None
    assert empty["obi_1"] == 0.0 and empty["bid_depth_usd"] == 0.0 and empty["ask_depth_usd"] == 0.0
    assert json.dumps(empty, allow_nan=False)

    # Malformed rows, NaN, Inf, negatives, booleans, unsorted duplicates, numeric strings
    dirty_bids = [
        None,
        "bad",
        [float("nan"), 10.0],
        [float("inf"), 10.0],
        [-50.0, 10.0],
        [100.0, 0.0],
        [100.0, -5.0],
        [True, 10.0],
        ["99.0", "5.0"],
        [100.0, 3.0],
        [100.0, 7.0],  # duplicate price should aggregate to 10.0
        {"px": 98.5, "sz": 4.0},
    ]
    dirty_asks = [
        [101.0, float("inf")],
        [102.0, 5.0],
        ["101.0", "10.0"],
        {"price": 101.0, "size": 5.0},  # duplicate price should aggregate to 15.0
    ]
    res = book_analytics(dirty_bids, dirty_asks, sizes_usd=(float("nan"), -100.0, 500.0))
    assert res["best_bid"] == pytest.approx(100.0)
    assert res["best_bid_sz"] == pytest.approx(10.0)
    assert res["best_ask"] == pytest.approx(101.0)
    assert res["best_ask_sz"] == pytest.approx(15.0)
    assert res["bid_levels"] == 3 and res["ask_levels"] == 2
    assert len(res["impact_table"]) == 1 and res["impact_table"][0]["size_usd"] == 500.0
    assert json.dumps(res, allow_nan=False)

    # Empty / malformed venue_books
    for bad_vb in ({}, None, {"empty_v": None, "bad_v": {"bids": "oops", "asks": None, "fee_bp": "nan"}}):
        c = consolidate_books(bad_vb)  # type: ignore[arg-type]
        assert c["arb_detected"] is False
        assert c["crossed_spread_bp"] == 0.0
        assert json.dumps(c, allow_nan=False)


# ---------------------------------------------------------------------------- JS syntax, CSP & Node VM tests
def test_depth_js_has_zero_external_urls_and_is_csp_safe():
    text = DEPTH_JS.read_text(encoding="utf-8")
    assert text.strip(), "depth.js must not be empty"
    # Zero http://, https://, or protocol-relative //host URLs
    urls = re.findall(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", text)
    assert not urls, f"external or protocol-relative URLs found in depth.js: {urls}"
    for forbidden in ("fetch(", "XMLHttpRequest", "WebSocket", "EventSource", "@import", "<script", "eval(", "new Function"):
        assert forbidden not in text, f"CSP/offline violation in depth.js: {forbidden}"


def test_depth_js_passes_node_syntax_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "--check", str(DEPTH_JS)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr


def test_depth_js_compute_curve_and_canvas_in_node_vm():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    bids, asks = _deep_book()
    py_res = book_analytics(bids, asks, sizes_usd=(10000.0, 50000.0, 250000.0))

    runner = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[1], "utf8");
const payload = JSON.parse(process.argv[2]);

// Run in isolated Node VM WITHOUT document/DOM to guarantee zero DOM crashes
const sandbox = {
  Math, Number, Array, Object, Map, Set, String, Boolean, isFinite, isNaN,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
vm.runInNewContext(code, sandbox, { filename: "depth.js" });

const AD = sandbox.window.ApexDepth;
if (!AD || typeof AD.computeCurve !== "function") {
  throw new Error("window.ApexDepth.computeCurve not exported");
}

const curve = AD.computeCurve(payload.bids, payload.asks);
const hitBid = AD.lookupAtPrice(curve, 99.85);
const hitBidInner = AD.lookupAtPrice(curve, 99.92);
const hitAsk = AD.lookupAtPrice(curve, 100.25);
const hitAskInner = AD.lookupAtPrice(curve, 100.07);
const hitSpread = AD.lookupAtPrice(curve, 100.00);
const emptyCurve = AD.computeCurve([], []);
const dirtyCurve = AD.computeCurve([[NaN, 1], [-10, 5], [100, 2], [100, 3]], [[101, 5]]);

// Headless Canvas draw smoke test via minimal mock 2D context
const calls = [];
const mockGrad = { addColorStop() {} };
const mockCtx = {
  save() { calls.push("save"); },
  restore() { calls.push("restore"); },
  clearRect() {},
  fillRect() {},
  beginPath() {},
  closePath() {},
  moveTo() {},
  lineTo() {},
  quadraticCurveTo() {},
  rect() {},
  clip() {},
  fill() { calls.push("fill"); },
  stroke() { calls.push("stroke"); },
  arc() {},
  setLineDash() {},
  fillText(t) { calls.push("text:" + t); },
  measureText(t) { return { width: String(t).length * 7 }; },
  createLinearGradient() { return mockGrad; },
};
AD.drawCanvas(mockCtx, 720, 340, curve, { x: 260, y: 120 });
AD.drawCanvas(mockCtx, 720, 340, emptyCurve, null);

process.stdout.write(JSON.stringify({
  curve,
  hitBid,
  hitBidInner,
  hitAsk,
  hitAskInner,
  hitSpread,
  emptyCurve,
  dirtyCurve,
  drawCallCount: calls.length,
  drewMidBadge: calls.some((c) => c.includes("MID ")),
  drewEmptyLabel: calls.some((c) => c.includes("No orderbook depth available")),
}));
"""
    proc = subprocess.run(
        [node, "-e", runner, str(DEPTH_JS), json.dumps({"bids": bids, "asks": asks})],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    js_curve = out["curve"]

    # Parity check between JS ApexDepth.computeCurve and Python book_analytics
    assert js_curve["bestBid"] == pytest.approx(py_res["best_bid"])
    assert js_curve["bestAsk"] == pytest.approx(py_res["best_ask"])
    assert js_curve["mid"] == pytest.approx(py_res["mid"])
    assert js_curve["spreadBp"] == pytest.approx(py_res["spread_bp"])
    assert js_curve["microPrice"] == pytest.approx(py_res["micro_price"])
    assert js_curve["obi1"] == pytest.approx(py_res["obi_1"])
    assert js_curve["obi5"] == pytest.approx(py_res["obi_5"])
    assert js_curve["obi20"] == pytest.approx(py_res["obi_20"])
    assert js_curve["bidDepthUsd"] == pytest.approx(py_res["bid_depth_usd"])
    assert js_curve["askDepthUsd"] == pytest.approx(py_res["ask_depth_usd"])

    # Benchmark slippage parity ($10k / $50k / $250k)
    assert len(js_curve["impact"]) == 3
    for js_row, py_row in zip(js_curve["impact"], py_res["impact_table"]):
        assert js_row["sizeUsd"] == pytest.approx(py_row["size_usd"])
        assert js_row["buy"]["vwap"] == pytest.approx(py_row["buy"]["vwap"], rel=1e-12)
        assert js_row["buy"]["slippageBp"] == pytest.approx(py_row["buy"]["slippage_bp"], rel=1e-12)
        assert js_row["sell"]["vwap"] == pytest.approx(py_row["sell"]["vwap"], rel=1e-12)
        assert js_row["sell"]["slippageBp"] == pytest.approx(py_row["sell"]["slippage_bp"], rel=1e-12)

    # Stepped curve coordinates ordered left-to-right (non-decreasing price)
    bid_step_px = [p["px"] for p in js_curve["bidSteps"]]
    ask_step_px = [p["px"] for p in js_curve["askSteps"]]
    assert bid_step_px == sorted(bid_step_px)
    assert ask_step_px == sorted(ask_step_px)

    # Crosshair lookup verification and exact alignment with stepped curve plateaus
    # Between 99.90 and 99.95, only the 99.95 tier ($4,997.50) sits at or above 99.92
    assert out["hitBidInner"]["side"] == "bid"
    assert out["hitBidInner"]["cumUsd"] == pytest.approx(99.95 * 50.0)
    assert out["hitBid"]["side"] == "bid"
    assert out["hitBid"]["cumUsd"] == pytest.approx(99.95 * 50.0 + 99.90 * 150.0)
    assert out["hitBid"]["distBp"] < 0
    # Between 100.05 and 100.10, only the 100.05 tier ($5,002.50) sits at or below 100.07
    assert out["hitAskInner"]["side"] == "ask"
    assert out["hitAskInner"]["cumUsd"] == pytest.approx(100.05 * 50.0)
    assert out["hitAsk"]["side"] == "ask"
    assert out["hitAsk"]["cumUsd"] == pytest.approx(100.05 * 50.0 + 100.10 * 150.0 + 100.20 * 400.0)
    assert out["hitAsk"]["distBp"] > 0
    assert out["hitSpread"]["side"] == "spread" and out["hitSpread"]["cumUsd"] == 0
    # Verify bidSteps plateau right before bestBid (99.90 -> 99.95) matches 99.95 * 50.0
    bid_inner_plateau = [p for p in js_curve["bidSteps"] if abs(p["px"] - 99.90) < 1e-9 or abs(p["px"] - 99.95) < 1e-9]
    assert any(abs(p["px"] - 99.90) < 1e-9 and abs(p["cumUsd"] - 99.95 * 50.0) < 1e-6 for p in bid_inner_plateau)
    assert any(abs(p["px"] - 99.95) < 1e-9 and abs(p["cumUsd"] - 99.95 * 50.0) < 1e-6 for p in bid_inner_plateau)
    # Verify askSteps plateau right after bestAsk (100.05 -> 100.10) matches 100.05 * 50.0
    ask_inner_plateau = [p for p in js_curve["askSteps"] if abs(p["px"] - 100.05) < 1e-9 or abs(p["px"] - 100.10) < 1e-9]
    assert any(abs(p["px"] - 100.05) < 1e-9 and abs(p["cumUsd"] - 100.05 * 50.0) < 1e-6 for p in ask_inner_plateau)
    assert any(abs(p["px"] - 100.10) < 1e-9 and abs(p["cumUsd"] - 100.05 * 50.0) < 1e-6 for p in ask_inner_plateau)

    # Empty & dirty inputs handled cleanly in JS
    assert out["emptyCurve"]["mid"] is None and out["emptyCurve"]["bids"] == [] and out["emptyCurve"]["asks"] == []
    assert out["dirtyCurve"]["bestBid"] == pytest.approx(100.0)
    assert out["dirtyCurve"]["bids"][0]["sz"] == pytest.approx(5.0)

    # Canvas draw executed cleanly
    assert out["drawCallCount"] > 20
    assert out["drewMidBadge"] is True
    assert out["drewEmptyLabel"] is True
