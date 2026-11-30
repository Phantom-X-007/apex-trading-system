"""Offline contracts for the shared terminal's chart and L2 upgrades."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest


V2 = Path(__file__).resolve().parents[1] / "apex" / "app" / "static" / "v2"


@pytest.fixture(scope="module")
def node():
    path = shutil.which("node")
    if not path:
        pytest.skip("Node.js is unavailable")
    return path


@pytest.mark.parametrize("asset", ["chart.js", "depth.js"])
def test_node_syntax(node, asset):
    result = subprocess.run([node, "--check", str(V2 / asset)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def run_vm(node, asset, script):
    bootstrap = """
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = require("node:fs").readFileSync(process.argv[1], "utf8");
const load = (extra = {}) => {
  const sandbox = {window: {}, ...extra};
  vm.runInNewContext(source, sandbox);
  return sandbox.window;
};
const close = (actual, expected) => assert.ok(
  typeof actual === "number" && Math.abs(actual - expected) < 1e-9, [actual, expected]
);
const plain = result => JSON.parse(JSON.stringify(result));
"""
    result = subprocess.run(
        [node, "-e", bootstrap + script, str(V2 / asset)], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr


def test_wilder_indicators_and_causal_prefix(node):
    run_vm(node, "chart.js", """
const {calcATR, calcRSI} = load().ApexChart;
const rows = [
  [0, 10, 11, 9, 10], [1, 13, 14, 12, 13], [2, 13, 14, 12, 12], [3, 12, 12, 10, 11]
];
const atr = calcATR(rows, 2);
const rsi = calcRSI(rows, 2);
assert.equal(atr[0], null);
assert.equal(rsi[1], null);
close(atr[1].usd, 3);  // gap up: true range 4, even though high - low is 2
close(atr[2].usd, 2.5);
close(atr[2].bps, 2.5 / 12 * 10000);
close(rsi[2], 75);
close(rsi[3], 50);
const flat = Array.from({length: 16}, () => rows[0]);
close(calcRSI(flat)[14], 50);
assert.equal(calcRSI(rows.slice(0, 3), 2)[2], rsi[2]);
assert.equal(calcRSI(rows.map((r, i) => [r[0], 1, 4, 1, i + 1]), 2)[2], 100);
assert.equal(calcRSI(rows.map((r, i) => [r[0], 1, 4, 1, 4 - i]), 2)[2], 0);
assert.equal(calcATR([[0, 0, 1, 0, 0]], 1)[0].bps, null);
const bars = Array.from({length: 50}, (_, i) => [i, 100, 105 + i, 98, 100 + i % 9]);
const changed = bars.map((r, i) => i < 31 ? r : [i, 200, 250, 100, 200 - i]);
for (const indicator of [calcATR, calcRSI]) {
  assert.deepEqual(plain(indicator(bars).slice(0, 31)), plain(indicator(changed).slice(0, 31)));
  assert.deepEqual(plain(indicator(bars).slice(0, 31)), plain(indicator(bars.slice(0, 31))));
  assert.deepEqual(plain(indicator([])), []);
}
""")


def test_visible_volume_profile(node):
    run_vm(node, "chart.js", """
const {calcVolumeProfile} = load().ApexChart;
const rows = [[0, 10, 14, 10, 13, 12], [1, 13, 13, 13, 13, 6]];
const p = calcVolumeProfile(rows, 2);
assert.deepEqual(plain(p.buckets), [
  {px: 11, volume: 6, width: 0.5},
  {px: 13, volume: 12, width: 1}
]);
assert.equal(p.pocPx, 13);
assert.equal(calcVolumeProfile(rows.slice(0, 1), 2).pocPx, 11);
assert.deepEqual(plain(calcVolumeProfile(rows.slice(1)).buckets), [{px: 13, volume: 6, width: 1}]);
assert.equal(calcVolumeProfile([]).pocPx, null);
assert.equal(calcVolumeProfile([[0, 10, 14, 10, 13, NaN]]).pocPx, null);
""")


def test_microprice_range_imbalance_and_walls(node):
    run_vm(node, "depth.js", """
const {computeMicroprice, computeOrderbookImbalance} = load().ApexDepth;
const bids = [[99.75, 20], ["99.9", "3"], [99.9, 1], [NaN, 50], [99.74, 900]];
const asks = [{price: 100.1, qty: 2}, [100.2, 12], [100.26, 1000], [100.3, NaN]];
const m = computeMicroprice(bids, asks);
close(m.mid, 100);
close(m.microPrice, (100.1 * 4 + 99.9 * 2) / 6);
close(m.skewBps, 10 / 3);
const obi = computeOrderbookImbalance(bids, asks);
close(obi.topImbalance, 1 / 3);
const bidUsd = 99.9 * 4 + 99.75 * 20, askUsd = 100.1 * 2 + 100.2 * 12;
close(obi.bidDepthUsd, bidUsd);
close(obi.askDepthUsd, askUsd);
close(obi.depthImbalance, (bidUsd - askUsd) / (bidUsd + askUsd));
assert.deepEqual(plain(obi.largestBidWall), {px: 99.75, usd: 1995, distanceBps: 25});
close(obi.largestAskWall.distanceBps, 20);
close(obi.largestAskWall.usd, 100.2 * 12);
assert.equal(computeOrderbookImbalance(bids, asks, 5).largestBidWall, null);
assert.equal(computeOrderbookImbalance(bids, asks, 5).depthImbalance, 0);
assert.equal(computeOrderbookImbalance(bids, asks, NaN).depthImbalance, null);
for (const [b, a] of [[[], []], [[[99, NaN]], asks], [[[101, 5]], asks], [[[100.1, 5]], asks]]) {
  assert.deepEqual(plain(computeMicroprice(b, a)), {mid: null, microPrice: null, skewBps: null});
  const empty = computeOrderbookImbalance(b, a);
  assert.equal(empty.topImbalance, null);
  assert.equal(empty.depthImbalance, null);
  assert.equal(empty.largestAskWall, null);
}
""")


def test_chart_render_and_view_controls(node):
    run_vm(node, "chart.js", """
const text = [], styles = [], events = {};
let accent = "#ff6a2b", barsDrawn = 0;
const docRoot = {};
const win = load({document: {documentElement: docRoot}});
win.getComputedStyle = el => {
  assert.equal(el, docRoot);
  return {getPropertyValue: key => key === "--accent" ? accent : ""};
};
const ctx = new Proxy({}, {
  get: (target, key) => target[key] ?? (() => {}),
  set(target, key, value) {
    if (key === "fillStyle") styles.push(value);
    target[key] = value;
    return true;
  }
});
ctx.fillText = label => text.push(label);
ctx.measureText = label => ({width: label.length * 7});
ctx.createLinearGradient = () => ({addColorStop() {}});
ctx.fillRect = (x, y, w, h) => { if (h === 1.2) barsDrawn++; };
const rect = () => ({left: 0, top: 0, width: 390, height: 340});
const hud = {};
const canvas = {
  getContext: () => ctx, getBoundingClientRect: rect,
  addEventListener: (name, fn) => { events[name] = fn; }
};
const elements = {".tv-wrap": {getBoundingClientRect: rect}, ".tv-hud": hud, ".tv-canvas": canvas};
const host = {querySelector: name => elements[name]};
const candles = Array.from({length: 160}, (_, i) => [i * 60000, 100 + i / 100, 103, 99, 100 + i / 100, 40]);
const opts = {candles, coin: "BTC", overlays: {rsi: true}};
const {draw} = win.ApexChart.mount(host, opts);
assert.equal(barsDrawn, 140);
assert.ok(text.includes("30") && text.includes("70") && text.includes("POC"));
assert.match(hud.innerHTML, /ATR\\(14\\).*bp/);
assert.match(hud.innerHTML, /RSI\\(14\\).*100/);
assert.match(hud.innerHTML, /ΔVWAP.*bp/);
assert.ok(styles.includes(accent));
accent = "#22d3ee";
draw();
assert.ok(styles.includes(accent));
barsDrawn = 0;
events.wheel({clientX: 180, clientY: 150, deltaY: -200, preventDefault() {}});
assert.ok(barsDrawn < 140);
events.dblclick();
barsDrawn = 0;
const touch = (id, x) => ({pointerId: id, pointerType: "touch", button: 0, clientX: x, clientY: 150});
events.pointerdown(touch(1, 120));
events.pointerdown(touch(2, 220));
barsDrawn = 0;
events.pointermove(touch(2, 270));
assert.ok(barsDrawn < 140);
events.pointercancel(touch(2, 270));
events.pointerup(touch(1, 120));
barsDrawn = 0;
events.dblclick();
assert.equal(barsDrawn, 140);
text.length = 0;
win.ApexChart.mount(host, {...opts, overlays: {vp: false}});
assert.ok(!text.includes("POC") && !text.includes("30") && !text.includes("70"));
""")


def test_depth_canvas_wall_and_exact_sweep_readout(node):
    run_vm(node, "depth.js", """
const ad = load().ApexDepth;
const curve = ad.computeCurve([[99.9, 4], [99.75, 20]], [[100.1, 2], [100.2, 12]]);
const labels = [];
const ctx = new Proxy({
  fillText: label => labels.push(label),
  createLinearGradient: () => ({addColorStop() {}}),
  measureText: label => ({width: label.length * 7})
}, {get: (target, key) => target[key] ?? (() => {})});
const bounds = ad.drawCanvas(ctx, 390, 210, curve, null);
const wall = curve.rangeImbalance.largestAskWall;
const x = bounds.plotX + ((wall.px - curve.xMin) / (curve.xMax - curve.xMin)) * bounds.plotW;
ad.drawCanvas(ctx, 390, 210, curve, {x, y: bounds.plotY + 15});
assert.ok(labels.some(label => label.startsWith("MID ") && label.includes("SPR 20.0 bp")));
assert.ok(labels.some(label => label.startsWith("MICRO ") && label.includes("+3.3 bp")));
assert.ok(labels.includes("OBI ±25 bp"));
assert.ok(labels.includes("ASK LIQUIDITY WALL"));
assert.ok(labels.includes("CUM  $1,402.60"));
assert.ok(labels.includes("SLIP +18.57 bp"));
labels.length = 0;
ad.drawCanvas(ctx, 390, 210, ad.computeCurve([[101, 4]], [[100, 2]]), null);
assert.ok(labels.some(label => label.startsWith("CROSSED")));
assert.ok(!labels.some(label => label.startsWith("MICRO ")));
""")


def test_terminal_css_contract():
    css = re.sub(r"/\*.*?\*/", "", (V2 / "terminal.css").read_text(encoding="utf-8"), flags=re.S)
    assert not re.search(r"@import|url\s*\(|https?://", css, flags=re.I)
    depth = 0
    for brace in re.findall(r"[{}]", css):
        depth += 1 if brace == "{" else -1
        assert depth >= 0
    assert depth == 0
    assert "minmax(0, 1fr)" in css
    assert "var(--fos-plate, var(--card))" in css
    assert "var(--accent, var(--acid, #ff6a2b))" in css
    assert "@media (prefers-reduced-motion: reduce)" in css
    mobile = css.split("@media (max-width: 699px)", 1)[1]
    assert re.search(r"\.term-wl-row[^{}]*\.tv-btn[^{}]*\{[^}]*min-height:\s*44px", mobile)
