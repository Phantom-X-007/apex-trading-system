"""Wave 40-E (Pure Lane A): frontend IP-firewall sealing, zero-flicker render stability, 60fps canvas/scroll and a compact Home.

Proves every fix of the read-only frontend audit on 926060b6, in three layers:
  1. static contracts      `node --check`, the service worker's pin and pruning, NEVER_KEPT, the CSS ground and blur rules;
  2. Node VM               the licensed terminal's public-market-only payload, the commercial calculators, the coalesced planner
                           sliders, the edition-aware toast gate, the idling oscilloscope, depth/chart hover without layout reads;
  3. headless Chromium     behind the production CSP at 1440x900 and 390x844: APEX TERMINAL is leak-free (ticker, tape, toasts,
                           status, guide, help, Ctrl+K, network reads, file paths), the owner's #view survives background refreshes
                           (DOM identity, open drawers, table scroll, HALT node), depth never stacks canvases, the scope sleeps and
                           wakes, the phone HUD is one row, cards are unblurred and a viewer's stored edition is never overwritten.

No real server, network, key or order is touched: a local stub serves the real page, static files, fixtures and a short SSE stream.
"""
from __future__ import annotations

import http.server
import json
import mimetypes
import re
import shutil
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from apex import security_audit as SA
from apex.app import version as V
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
SW_JS = STATIC / "sw.js"
INDEX = V2 / "index.html"
APP_JS = V2 / "app.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")

CHANGED_FILES = (
    "apex/app/static/v2/app.js",
    "apex/app/static/v2/live.js",
    "apex/app/static/v2/edition_studio.js",
    "apex/app/static/v2/alert_triage.js",
    "apex/app/static/v2/chart.js",
    "apex/app/static/v2/depth.js",
    "apex/app/static/v2/frontier_os.css",
    "apex/app/static/v2/wow_skin.css",
    "apex/app/static/sw.js",
    "tests/test_wave40e_frontend_firewall_and_perf.py",
    "tests/test_wave39b_frontier_editions_and_design.py",
    "tests/test_wave39c_v22_frontier_os_e2e.py",
)

# What the licensed edition must never read (Wave 40-E IP firewall): internal services, controls, strategies, guide, accounts, books.
TERMINAL_FORBIDDEN_API = ("/api/services", "/api/controls", "/api/strategies", "/api/guide", "/api/mainnet", "/api/desk", "/api/runners",
                          "/api/apex2", "/api/audit", "/api/cockpit", "/api/health", "/api/testnet")


def _css(name: str) -> str:
    return re.sub(r"/\*.*?\*/", "", (V2 / name).read_text(encoding="utf-8"), flags=re.S)


# ------------------------------------------------------------------------------------------ 1. static contracts
@needs_node
@pytest.mark.parametrize("path", [SW_JS] + sorted(V2.glob("*.js")), ids=lambda p: p.name)
def test_node_check_sw_and_every_v2_script(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr


def test_shell_pin_is_left_for_wave_40f():
    assert 'const SHELL = "apex-shell-v26-10-1";' in SW_JS.read_text(encoding="utf-8")
    assert V.SHELL == "apex-shell-v26-10-1" and V.VERSION == "26.10.1"


@needs_node
def test_service_worker_prunes_older_versioned_copies_of_the_same_file():
    script = r"""
const fs = require("fs"), vm = require("vm");
const store = new Map(), deleted = [];
const cache = {
  async match(req) { return store.get(typeof req === "string" ? req : req.url); },
  async put(req, res) { store.set(typeof req === "string" ? req : req.url, res); },
  async delete(req) { const k = typeof req === "string" ? req : req.url; deleted.push(k); return store.delete(k); },
  async keys() { return [...store.keys()].map((url) => ({ url })); },
};
class R { constructor(b) { this.body = b; this.ok = true; this.status = 200; this.type = "basic"; this.redirected = false; } clone() { return new R(this.body); } async text() { return this.body; } }
const L = {};
const ctx = { URL, Response: R, location: { origin: "https://pc" }, caches: { open: async () => cache, keys: async () => [], delete: async () => true },
  fetch: async (req) => new R("body:" + req.url), self: { addEventListener: (k, f) => (L[k] = f), skipWaiting() {}, clients: { claim: async () => {}, matchAll: async () => [] } },
  setTimeout, clearTimeout, Date, Promise };
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const get = async (url) => { let p = null; L.fetch({ request: { method: "GET", url, mode: "cors" }, respondWith(x) { p = x; }, waitUntil() {} }); return p ? await p : null; };
(async () => {
  store.set("https://pc/v2/app.css", new R("unversioned"));
  await get("https://pc/v2/app.js?v=1");
  await get("https://pc/v2/live.js?v=1");
  await new Promise((r) => setTimeout(r, 20));
  await get("https://pc/v2/app.js?v=2");
  await new Promise((r) => setTimeout(r, 20));
  process.stdout.write(JSON.stringify({ keys: [...store.keys()].sort(), deleted }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    r = subprocess.run([NODE, "-e", script, str(SW_JS)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["keys"] == ["https://pc/v2/app.css", "https://pc/v2/app.js?v=2", "https://pc/v2/live.js?v=1"], out
    assert out["deleted"] == ["https://pc/v2/app.js?v=1"], out


def test_never_kept_drops_candles_and_depth_from_device_storage():
    m = re.search(r"const NEVER_KEPT = (/.+?/);", APP_JS.read_text(encoding="utf-8"))
    assert m
    rx = re.compile(m.group(1)[1:-1].replace("\\/", "/"))
    for path in ("/api/candles?coin=BTC&interval=1h", "/api/depth?coin=ETH", "/api/candles", "/api/services", "/api/admin/control-plane"):
        assert rx.match(path), path
    for path in ("/api/overview", "/api/desk", "/api/candlesx", "/api/depthy", "/api/options"):
        assert not rx.match(path), path


def test_css_ground_is_a_composited_layer_and_cards_are_unblurred():
    fos = _css("frontier_os.css")
    assert "background-attachment" not in fos, "a fixed body background repaints the viewport on every scroll"
    ground = re.search(r"body\[data-edition\]::before\s*\{([^}]*)\}", fos).group(1)
    for decl in ("position: fixed", "inset: 0", "z-index: -1", "pointer-events: none", 'content: ""', "var(--fos-void)", "radial-gradient("):
        assert decl in ground, decl
    assert re.search(r"body\[data-edition\]::after\s*\{[^}]*height: 1px", fos), "the edition accent line moved to ::after"
    assert "content-visibility: auto" in fos and "contain-intrinsic-size: auto 320px" in fos
    phone = fos[fos.rindex("@media (max-width: 699px)"):]
    for sel in ("#fos-hud-slot canvas.fos-scope-canvas", "#fos-hud-slot .fos-tick-rate", "#fos-hud-slot .fos-clock-loc"):
        assert sel in phone, sel
    assert "flex-wrap: nowrap" in phone and "overflow-x: auto" in phone
    wow = _css("wow_skin.css")
    block = wow[wow.rindex("}", 0, wow.rindex("backdrop-filter: none !important")) + 1:]
    first = block[:block.index("}")]
    assert "backdrop-filter: none !important" in first and ".card," in first and ".ic-more-drawer" in first
    assert not re.search(r"(^|\s)\.(rail|drawer|tabbar|cmdk)\s*[,{]", first), "the fixed chrome keeps its blur"


def test_app_js_wiring_for_the_firewall_and_render_stability():
    js = APP_JS.read_text(encoding="utf-8")
    for needle in ("function setHtml(el, h)", 'setHtml($("#halt-slot")', 'setHtml($("#tabs")', 'setHtml($("#rail-links")', 'setHtml($("#tabbar")',
                   'setHtml($("#fos-edition-slot")', 'setHtml($("#golive-slot")', "host.__d.update(data)", "stratSearch: so.search",
                   "stratStatus: so.status", "stratDesk: so.desk", "stratVenue: so.venue", "openDrawers", "function licensedPayload(o)",
                   "function licensedGuideHtml()", "function licensedHelpHtml()", "LICENSED_KEYS", "refreshTermWatchlist", "BRAND_KEY",
                   "textEntryFocused", "patchTimes", "captureView", "restoreView",
                   "licensed: isLicensed(), viewer: VIEWER || isLicensed()"):   # Wave 41-F: explicit for every edition
        assert needle in js, needle
    lic = js[js.index("PAGES.licensed = {"):js.index("PAGES.licensed = {") + 200]
    assert "/api/services" not in lic
    assert "if (busy()) { scheduleRender(); return; }" not in js, "no 80 ms polling spin while a box is focused"
    assert 'store.set("edition", "terminal")' not in js, "a viewer's stored edition is never overwritten by a link"


# ------------------------------------------------------------------------------------------ 2. Node VM
_PRELUDE = r"""
const fs = require("fs"), vm = require("vm");
const V2 = %s;
function load(files, extra) {
  const ctx = Object.assign({ console, Date, Math, JSON, Object, Array, String, Number, Boolean, Set, Map, WeakMap, isFinite, parseFloat, Promise }, extra || {});
  ctx.window = ctx; ctx.globalThis = ctx;
  vm.createContext(ctx);
  for (const f of files) vm.runInContext(fs.readFileSync(V2 + "/" + f, "utf8"), ctx);
  return ctx;
}
function rafQueue() {
  const q = new Map(); let id = 0;
  return { q, raf: (fn) => { id += 1; q.set(id, fn); return id; }, caf: (i) => { q.delete(i); },
    flush(limit) { let n = 0; while (q.size && n < (limit || 5000)) { const [i, fn] = q.entries().next().value; q.delete(i); fn(Date.now()); n += 1; } return n; } };
}
const out = {};
"""


def _node(body: str) -> Any:
    if NODE is None:
        pytest.skip("node is not installed")
    script = (_PRELUDE % json.dumps(str(V2))) + body + "\nprocess.stdout.write(JSON.stringify(out));\n"
    r = subprocess.run([NODE, "-e", script], capture_output=True, text=True, encoding="utf-8", timeout=90)
    assert r.returncode == 0, r.stderr[-4000:]
    return json.loads(r.stdout)


INTERNAL_PAYLOAD = {
    "overview": {"intel_workbench": {"tca": {"available": True, "fill_count": 120, "total_is_bp": 3.1, "maker_fill_ratio_pct": 62.0,
                                             "venues": [{"venue": "hyperliquid", "fill_count": 80, "total_is_bp": 2.8, "best_exec_grade": "A"}]}}},
    "intel_workbench": {
        "sor": {"available": True, "avg_sor_savings_bp": 3.4},
        "tca": {"available": True, "fill_count": 120, "total_is_bp": 3.1, "maker_fill_ratio_pct": 62.0, "avg_markout_30s_bp": -1.2,
                "venues": [{"venue": "hyperliquid", "fill_count": 80, "total_is_bp": 2.8, "best_exec_grade": "A"}]},
        "funding_basis": {"available": True, "top_opps": [{"symbol": "BTC", "net_apr_pct": 11.2, "eligible": True}, {"symbol": "ETH", "net_apr_pct": 2.0}]},
        "mm_quoting": {"available": True, "net_edge_bps": 2.35, "markets": [{"symbol": "BTC", "venue": "hyperliquid"}]},
        "intel_summary": {
            "composable_pod_stack": {"available": True, "comparison": {"fee_spread_reduction_pct": "67.30"}},
            "master_desks_board": {"usd_rate_map": {"feed_backed": True, "cheapest_borrow_venue": "cboe_spx", "cheapest_borrow_instrument": "SPX_BOX_3m",
                                                    "cheapest_borrow_apr_pct": 4.05,
                                                    "rows": [{"venue": "aave_v3", "instrument": "USDC", "tenor": "overnight", "borrow_apr_pct": 5.6, "lend_carry_apr_pct": 4.1}]}},
        },
    },
    "stream": {
        "mids": {"mainnet": {"BTC": 97000.0, "ETH": 3400.0, "SOL": 180.0}, "testnet": {"BTC": 1.0}},
        "ctx": {"mainnet": {"BTC": {"prev": 96000.0, "mark": 97009.7, "fr": 0.0000125}, "ETH": {"prev": 3300.0, "mark": 3399.0, "fr": -0.00002}}},
        "movers24": {"up": [{"coin": "HYPE", "ch": 0.052, "px": 31.5}], "down": []},
        "accounts": {"mainnet": {"ok": True, "equity": 123456.0, "positions": [{"coin": "BTC"}], "fills": [{"id": "f1", "coin": "BTC", "px": 97000}]}},
        "alerts": [{"id": "flag:mainnet:HALT", "kind": "limit", "text": "HALT is in force on mainnet"}],
        "loops": [{"label": "fund tick", "running": True}],
    },
}

LICENSED_LEAKS = ("state/", ".json", "ELIGIBLE", "WATCH", "Center Book", "3.40 bp", "67.3", "120 fills", "80 fills", "Maker fill ratio",
                  "Implementation shortfall", "SNAPSHOT", "data-fos-tca", "123,456", "HALT is in force", "fund tick", "net_edge")


@needs_node
def test_licensed_terminal_reads_public_market_data_only():
    out = _node(r"""
const S = load(["edition_studio.js"]).ApexEditionStudio;
const p = %s;
out.tabs = {};
for (const t of ["overview", "algos", "costs", "research"]) out.tabs[t] = S.renderLicensedTerminalHtml(p, { tab: t });
out.empty = ["overview", "algos", "costs", "research"].map((t) => S.renderLicensedTerminalHtml({}, { tab: t }));
out.pub = S.publicMarketPayload(p);
out.aumCommercial = S.computeAumSavings({ aum_usd: 50000000, turnover_x: 12 }, p, { commercial: true });
out.aumInternal = S.computeAumSavings({ aum_usd: 50000000, turnover_x: 12 }, p);
""" % json.dumps(INTERNAL_PAYLOAD))
    for tab, html in out["tabs"].items():
        for leak in LICENSED_LEAKS:
            assert leak not in html, (tab, leak)
        assert 'data-fos-ip-firewall="1"' in html and "data-act=" not in html, tab
        assert "LIVE PUBLIC MARKET" in html and "COMMERCIAL MODEL" in html, tab
    hub = out["tabs"]["overview"]
    assert "BTC 97,000" in hub and "4.05%" in hub and "cboe_spx" in hub
    assert 'data-fos-public-funding="1"' in hub and "+11.0%" in hub and "BTC" in hub, "public funding, annualised from the public hourly print"
    assert "Public funding leader" in hub and "Execution cost model" in hub
    assert 'data-fos-cost-model-panel="1"' in hub and "toxic below -5 bp" in hub
    assert 'data-fos-commercial="1"' in hub and "COMMERCIAL MODEL PROJECTION" in hub
    for html in out["empty"]:
        assert "state/" not in html and ".json" not in html
        assert "Awaiting live market feed" in html
    pub = out["pub"]
    assert set(pub) == {"usd_rate_map", "stream"}
    assert set(pub["stream"]) == {"mids", "mids_at", "ctx", "ctx_at", "movers24"}
    assert set(pub["stream"]["mids"]) == {"mainnet"} and "accounts" not in json.dumps(pub) and "alerts" not in json.dumps(pub)
    rows = {r["id"]: r for r in out["aumCommercial"]["rows"]}
    assert set(rows) == {"sor", "maker"} and all(r["provenance"] == "MODEL" for r in rows.values())
    assert rows["sor"]["bps"] == 1.8, "the commercial calculator never reads our SOR plan"
    internal = {r["id"]: r for r in out["aumInternal"]["rows"]}
    assert internal["sor"]["provenance"] == "LIVE" and internal["netting"]["provenance"] == "SNAPSHOT", "the internal API is unchanged"


@needs_node
def test_planner_sliders_coalesce_per_frame_and_flash_only_on_change():
    out = _node(r"""
const R = rafQueue();
const S = load(["edition_studio.js"], { requestAnimationFrame: R.raf, cancelAnimationFrame: R.caf }).ApexEditionStudio;
function node(attrs) {
  const a = Object.assign({}, attrs || {});
  return { attrs: a, innerHTML: "", textContent: "", value: a.value || "", parentNode: null,
    classList: { set: new Set(), toggle(c, on) { on ? this.set.add(c) : this.set.delete(c); }, add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); } },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(a, k) ? a[k] : null; }, setAttribute(k, v) { a[k] = String(v); },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(a, k); }, get offsetWidth() { return 0; } };
}
const root = node({}), L = {};
root.addEventListener = (t, fn) => { L[t] = fn; };
root.removeEventListener = (t) => { delete L[t]; };
const mmOut = node({ "data-fos-mm-output": "1" });
root.querySelectorAll = (sel) => (sel === "[data-fos-mm-output]" ? [mmOut] : []);
const events = [], st = {};
const unbind = S.bindInteractiveControls(root, st, (k, s, d) => events.push([k, !!(d && d.live)]));
const before = st.mm.half_spread_bps;
for (const v of ["10", "11", "12", "13", "14"]) { const t = node({ "data-mm-control": "half_spread_bps" }); t.value = v; L.input({ target: t }); }
out.beforeFlush = { value: st.mm.half_spread_bps, events: events.length, unchanged: st.mm.half_spread_bps === before, queued: R.q.size };
R.flush();
out.afterFlush = { value: st.mm.half_spread_bps, events: events.slice(), flashed: mmOut.classList.set.has("fos-flash"), ladder: mmOut.innerHTML.indexOf("data-fos-mm-ladder") >= 0 };
const t2 = node({ "data-mm-control": "half_spread_bps" }); t2.value = "16";
L.change({ target: t2 });
out.afterChange = { value: st.mm.half_spread_bps, flashed: mmOut.classList.set.has("fos-flash"), last: events[events.length - 1] };
const t3 = node({ "data-mm-control": "half_spread_bps" }); t3.value = "18";
L.input({ target: t3 });
unbind();
out.unbound = { listeners: Object.keys(L).length, pendingCancelled: R.q.size === 0 };
""")
    b = out["beforeFlush"]
    assert b["unchanged"] is True and b["events"] == 0 and b["queued"] == 1, "a drag's pixels wait for the next frame, once"
    a = out["afterFlush"]
    assert a["value"] == 14 and a["events"] == [["mm", True]] and a["flashed"] is False and a["ladder"] is True
    c = out["afterChange"]
    assert c["value"] == 16 and c["flashed"] is True and c["last"] == ["mm", False]
    assert out["unbound"] == {"listeners": 0, "pendingCancelled": True}


@needs_node
def test_licensed_alert_drawer_and_toast_gate_hide_internal_alerts():
    out = _node(r"""
const T = load(["alert_triage.js"]).ApexAlertTriage;
const tri = T.buildTriageFromPayload({ alert_triage: {
  actionable_live: [{ id: "m1", scope: "live", level: "bad", text: "Mainnet drawdown limit reached" }, { id: "k1", scope: "market", text: "OEV spike on BTC" }],
  stale_feeds: [{ id: "s1", label: "Telemetry spine", age_s: 3600, ttl_s: 900 }], simulated_fixtures: [{ id: "x1", text: "SIMULATED outage" }] } }, null, "live");
out.term = ["live", "stale", "sim"].map((t) => T.renderAlertTriageDrawerHtml(tri, { activeTab: t, edition: "terminal" }));
out.prime = T.renderAlertTriageDrawerHtml(tri, { activeTab: "live", edition: "prime" });
const seen = new Set();
out.gate = {
  sysTerminal: T.shouldToastAlert({ id: "h1", kind: "health", level: "bad", text: "Engine snapshot failed" }, "live", seen, "terminal"),
  liveTerminal: T.shouldToastAlert({ id: "l1", kind: "limit", level: "bad", runner: "mainnet", text: "HALT is in force on mainnet" }, "live", seen, "terminal"),
  marketTerminal: T.shouldToastAlert({ id: "k2", scope: "market", level: "warn", text: "Public funding spike on HYPE" }, "live", seen, "terminal"),
  sysPrime: T.shouldToastAlert({ id: "h2", kind: "health", level: "bad", text: "Engine snapshot failed" }, "live", seen, "prime"),
  sysDefault: T.shouldToastAlert({ id: "h3", kind: "health", level: "bad", text: "Engine snapshot failed" }, "live", seen),
};
""")
    for html in out["term"]:
        assert "Commercial Terminal · Public Market Feed Status Only" in html
        assert "internal desk alerts" not in html and "Mainnet drawdown" not in html and "data-act=" not in html
        assert not re.search(r"\d+ internal", html)
    assert "Commercial Terminal" not in out["prime"] and "Mainnet drawdown limit reached" in out["prime"]
    g = out["gate"]
    assert g["sysTerminal"] is False and g["liveTerminal"] is False and g["marketTerminal"] is True
    assert g["sysPrime"] is True and g["sysDefault"] is True


@needs_node
def test_scope_sleeps_at_rest_wakes_on_a_tick_and_draws_crisp():
    out = _node(r"""
const R = rafQueue();
let mo = null, css = 0;
const ctx = load(["alert_triage.js"], {
  requestAnimationFrame: R.raf, cancelAnimationFrame: R.caf, devicePixelRatio: 2,
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  getComputedStyle: () => { css += 1; return { color: css > 1 ? "#22e6d6" : "#ff6a2b" }; },
  MutationObserver: function (cb) { mo = cb; this.observe = () => {}; this.disconnect = () => {}; },
  document: { hidden: false, addEventListener() {}, removeEventListener() {}, documentElement: {}, body: {} },
});
const T = ctx.ApexAlertTriage;
function canvas(w, h) {
  const calls = { stroke: 0, colors: [] };
  const c2d = { clearRect() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() { calls.stroke += 1; calls.colors.push(this.strokeStyle); }, setTransform() {}, lineWidth: 1, strokeStyle: "", globalAlpha: 1 };
  return { calls, el: { isConnected: true, width: 140, height: 28, clientWidth: w, clientHeight: h, getAttribute: (k) => (k === "width" ? "140" : k === "height" ? "28" : null), getContext: () => c2d } };
}
const c = canvas(112, 28);
const ctl = T.mountKineticScope(c.el);
out.size = [c.el.width, c.el.height];
T.pushLiveTick({ priceDeltaPct: 0.04, activeCount: 9, latencyMs: 30 });
out.runningAfterTick = ctl.isRunning();
const frames = R.flush(5000);
out.afterDecay = { frames, running: ctl.isRunning(), idle: ctl.isIdle(), queued: R.q.size };
out.cssReads = css;
T.pushLiveTick({ priceDeltaPct: 0.02, activeCount: 4, latencyMs: 30 });
out.woke = { running: ctl.isRunning(), queued: R.q.size };
R.flush(5000);
mo && mo();
const strokes = c.calls.stroke;
T.pushLiveTick({ priceDeltaPct: 0.01, activeCount: 2 });
R.flush(5000);
out.afterTheme = { cssReads: css, lastColor: c.calls.colors[c.calls.colors.length - 1], drew: c.calls.stroke > strokes };
const hidden = canvas(0, 0);
const hctl = T.mountKineticScope(hidden.el);
const hs = hidden.calls.stroke;
T.pushLiveTick({ priceDeltaPct: 0.05, activeCount: 3 });
R.flush(5000);
out.hidden = { strokes: hidden.calls.stroke - hs, running: hctl.isRunning() };
""")
    assert out["size"] == [224, 56], "the backing store follows the real CSS box (112x28 at 2x), never squashed from 140"
    assert out["runningAfterTick"] is True
    d = out["afterDecay"]
    assert 20 < d["frames"] < 2000 and d["running"] is False and d["idle"] is True and d["queued"] == 0, d
    assert out["cssReads"] == 1, "the stroke colour is resolved once, not once per frame"
    assert out["woke"]["running"] is True and out["woke"]["queued"] == 1
    t = out["afterTheme"]
    assert t["cssReads"] == 2 and t["lastColor"] == "#22e6d6" and t["drew"] is True
    assert out["hidden"] == {"strokes": 0, "running": False}, "a hidden scope (phone) is never drawn"


@needs_node
def test_depth_mount_never_stacks_canvases_and_hover_is_frame_coalesced():
    out = _node(r"""
const R = rafQueue();
let css = 0, mo = null;
function el(tag) {
  const e = { tagName: tag.toUpperCase(), children: [], style: {}, parentNode: null, listeners: {}, isConnected: true, width: 0, height: 0, clientHeight: 190,
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); c.parentNode = null; return c; },
    querySelectorAll(sel) { return sel === "canvas" ? this.children.filter((x) => x.tagName === "CANVAS") : []; },
    addEventListener(k, f) { this.listeners[k] = f; }, removeEventListener(k) { delete this.listeners[k]; },
    getBoundingClientRect() { e.rects = (e.rects || 0) + 1; return { left: 0, top: 0, width: 390, height: 190 }; } };
  if (tag === "canvas") { e.draws = 0; e.getContext = () => new Proxy({}, { get: (t, k) => (k === "fillText" ? () => { e.draws += 0; } : k === "createLinearGradient" ? () => ({ addColorStop() {} }) : k === "measureText" ? (s) => ({ width: String(s).length * 7 }) : k === "setTransform" ? () => { e.draws += 1; } : t[k] || (() => {})), set: (t, k, v) => { t[k] = v; return true; } }); }
  return e;
}
const doc = { createElement: el, documentElement: {}, body: {} };
const ctx = load(["depth.js"], { document: doc, requestAnimationFrame: R.raf, cancelAnimationFrame: R.caf,
  getComputedStyle: () => { css += 1; return { getPropertyValue: () => "" }; },
  MutationObserver: function (cb) { mo = cb; this.observe = () => {}; this.disconnect = () => {}; } });
const D = ctx.ApexDepth;
const host = el("div");
const book = { bids: [[99.9, 4], [99.8, 6]], asks: [[100.1, 2], [100.2, 12]] };
const a = D.mount(host, { data: book });
const b = D.mount(host, { data: book });
const c = D.mount(host, { data: book });
out.canvases = host.children.filter((x) => x.tagName === "CANVAS").length;
out.oldDetached = !a.canvas.listeners.pointermove && !b.canvas.listeners.pointermove && !!c.canvas.listeners.pointermove;
const cv = c.canvas, drawsBefore = cv.draws, cssBefore = css;
cv.listeners.pointerenter && cv.listeners.pointerenter();
const rectsBefore = cv.rects || 0;
for (let i = 0; i < 12; i++) cv.listeners.pointermove({ clientX: 40 + i, clientY: 60 });
out.hover = { drawsBeforeFrame: cv.draws - drawsBefore, queued: R.q.size, rectReads: (cv.rects || 0) - rectsBefore };
R.flush();
out.hover.drawsAfterFrame = cv.draws - drawsBefore;
out.hover.cssReads = css - cssBefore;
mo && mo();
R.flush();
out.themeCss = css - cssBefore;
""")
    assert out["canvases"] == 1, "three mounts on one host leave exactly one canvas"
    assert out["oldDetached"] is True
    h = out["hover"]
    assert h["drawsBeforeFrame"] == 0 and h["queued"] == 1 and h["drawsAfterFrame"] == 1, h
    assert h["rectReads"] == 0 and h["cssReads"] == 0, "hover reads no layout and no style"
    assert out["themeCss"] == 1, "a theme or edition change re-resolves the tokens once"


@needs_node
def test_chart_hover_reads_no_layout_and_no_style_per_frame():
    out = _node(r"""
let css = 0, hudReads = 0, canvasRects = 0;
const docRoot = {};
const win = load(["chart.js"], { document: { documentElement: docRoot } });
win.getComputedStyle = () => { css += 1; return { getPropertyValue: () => "" }; };
const ctx = new Proxy({}, { get: (t, k) => t[k] ?? (() => {}), set: (t, k, v) => { t[k] = v; return true; } });
ctx.measureText = (s) => ({ width: String(s).length * 7 });
ctx.createLinearGradient = () => ({ addColorStop() {} });
const events = {};
const hud = { get offsetHeight() { hudReads += 1; return 24; } };
const canvas = { getContext: () => ctx, getBoundingClientRect: () => { canvasRects += 1; return { left: 0, top: 0, width: 600, height: 340 }; },
  addEventListener: (k, f) => { events[k] = f; } };
const wrap = { getBoundingClientRect: () => ({ left: 0, top: 0, width: 600, height: 340 }), style: {} };
const host = { querySelector: (s) => ({ ".tv-wrap": wrap, ".tv-hud": hud, ".tv-canvas": canvas }[s]) };
const candles = Array.from({ length: 200 }, (_, i) => [i * 60000, 100 + i / 50, 102, 99, 100 + i / 40, 50]);
const api = win.ApexChart.mount(host, { candles, coin: "BTC", overlays: { ema20: true, rsi: true } });
const mount = { css, hudReads, canvasRects };
events.pointerenter();
for (let i = 0; i < 25; i++) events.pointermove({ pointerId: 1, pointerType: "mouse", clientX: 50 + i * 9, clientY: 120 });
out.hover = { css: css - mount.css, hudReads: hudReads - mount.hudReads, canvasRects: canvasRects - mount.canvasRects };
api.draw();
out.explicit = { css: css - mount.css };
""")
    assert out["hover"] == {"css": 0, "hudReads": 0, "canvasRects": 1}, out["hover"]
    assert out["explicit"]["css"] == 1, "an explicit redraw re-reads the theme tokens"


# ------------------------------------------------------------------------------------------ 3. headless Chromium behind the CSP
def _candles(n: int = 220) -> list:
    t0 = 1_764_000_000_000
    out, px = [], 96000.0
    for i in range(n):
        o = px
        px = px * (1 + (((i * 37) % 11) - 5) / 1000.0)
        out.append([t0 + i * 3_600_000, round(o, 2), round(max(o, px) * 1.002, 2), round(min(o, px) * 0.998, 2), round(px, 2), 100.0 + (i % 17) * 9])
    return out


def _overview() -> dict:
    iw = {
        "sor": {"status": "OK", "available": True, "avg_sor_savings_bp": 3.4},
        "tca": {"status": "OK", "available": True, "total_is_bp": 3.1, "delay_bp": 0.4, "spread_impact_bp": 1.6, "fee_bp": 1.1,
                "maker_fill_ratio_pct": 62.0, "avg_markout_30s_bp": -1.2, "fill_count": 120,
                "venues": [{"venue": "hyperliquid", "fill_count": 80, "total_is_bp": 2.8, "best_exec_grade": "A"}]},
        "funding_basis": {"available": True, "top_opps": [{"symbol": "BTC", "net_apr_pct": 11.2, "eligible": True}]},
        "intel_summary": {
            "composable_pod_stack": {"available": True, "comparison": {"fee_spread_reduction_pct": "67.30"}},
            "master_desks_board": {"usd_rate_map": {"feed_backed": True, "cheapest_borrow_venue": "aave_v3", "cheapest_borrow_instrument": "USDC",
                                                    "cheapest_borrow_apr_pct": 5.6,
                                                    "rows": [{"venue": "aave_v3", "instrument": "USDC", "tenor": "overnight", "borrow_apr_pct": 5.6, "lend_carry_apr_pct": 4.1}]}},
        },
    }
    return {
        "version": V.VERSION, "health": {"bad": [], "at": "2026-11-30T08:00:00"}, "flags": [], "notices": [], "loops": [{"label": "fund tick", "running": True}],
        "intel_workbench": iw,
        "alert_triage": {
            "schema": "apex.alert_triage.v1", "status": "ACTION_NEEDED",
            "actionable_live": [
                {"id": "screener:market:oev", "source": "screener", "scope": "market", "severity": "WARN", "label": "OEV · BTC", "summary": "+12 bp",
                 "route": "#/home/neural", "data_origin": "live_public", "stale": False},
                {"id": "golive:system:blockers", "source": "tuesday_golive", "scope": "system", "severity": "CRIT", "label": "Go-live system blockers",
                 "summary": "1 system blocker(s): rpc probe", "route": "#/treasury/golive", "data_origin": "local_verified", "stale": False},
            ],
            "stale_feeds": [], "simulated_fixtures": [], "actionable_live_count": 2, "stale_feed_count": 0, "simulated_fixture_count": 0,
        },
    }


def _account() -> dict:
    return {"ok": True, "venue": "Hyperliquid mainnet", "book": "stack_omni", "equity": 123456.0, "read_ms": int(time.time() * 1000),
            "track_since": "2026-11-01T00:00:00", "windows": {"track": {"total_pnl": 2345.0}, "1d": {"total_pnl": 345.0}},
            "open": [{"coin": "BTC", "side": "long", "qty": 0.5, "value": 48500.0, "entry": 95000.0, "mark": 97000.0, "upnl": 1000.0}],
            "feed": [], "closed": []}


def _frame(seq: int) -> str:
    now = int(time.time() * 1000)
    acct = {"ok": True, "venue": "Hyperliquid mainnet", "equity": 123456.0, "equity_live": 123500.0 + seq, "read_ms": now,
            "positions": [{"coin": "BTC", "side": "long", "value_live": 48500.0, "mark_live": 97000.0 + seq, "upnl_live": 1000.0}],
            "fills": [{"id": f"fill-{i}", "coin": "BTC", "side": "buy", "qty": 0.01, "px": 97000.0, "usd": 970.0} for i in range(1, seq + 1)]}
    snap = {
        "v": 1, "ok": True, "seq": seq, "at": now, "poll_s": 3,
        "mids": {"testnet": {"BTC": 97000.0}, "mainnet": {"BTC": 97000.0 + seq * 12.5, "ETH": 3400.0 + seq, "SOL": 180.0, "HYPE": 31.5}},
        "mids_at": {"testnet": now, "mainnet": now + seq},
        "ctx": {"mainnet": {"BTC": {"prev": 96000.0, "mark": 97010.0, "fr": 0.0000125}, "ETH": {"prev": 3300.0, "mark": 3401.0, "fr": -0.00002}}},
        "ctx_at": {"mainnet": now}, "top": ["BTC", "ETH", "SOL"],
        "movers24": {"up": [{"coin": "HYPE", "ch": 0.052, "px": 31.5, "vol": 1.2e8}], "down": [], "of": 1},
        "accounts": {"testnet": {"ok": False, "error": "not connected yet"}, "mainnet": acct},
        "alerts": [{"id": f"flag:mainnet:HALT:{seq}", "kind": "limit", "level": "bad", "scope": "live", "runner": "mainnet", "text": "HALT is in force on mainnet"}],
        "loops": [{"label": "fund tick", "running": True}, {"label": "fast watch", "running": False, "note": "exit 1"}],
        "heart": {"fund": {"age_s": 420, "errors": 2}, "overview_at": now},
        "clock": {"funding_next_ms": now + 600000, "passes": [{"next_ms": now + 900000, "rule": "the hourly pass of stack_omni"}]},
        "errors": {"testnet": {"error": "timeout", "retry_in_s": 5}}, "streams": 1,
    }
    return f"id: {seq}\nevent: tick\ndata: {json.dumps(snap)}\n\n"


TOAST_RECORDER = """
window.__toastLog = [];
document.addEventListener('DOMContentLoaded', () => {
  const host = document.getElementById('toasts');
  if (!host) return;
  new MutationObserver(() => { for (const t of host.children) { const s = t.textContent || ''; if (s && !window.__toastLog.includes(s)) window.__toastLog.push(s); } })
    .observe(host, { childList: true, subtree: true });
});
"""

# A copy of internal answers warmed on this device by an earlier PRIME visit (the owner's shelf): the licensed edition must not show them.
WARM_CACHE = """
(() => {
  const at = Date.now();
  const put = (k, body) => localStorage.setItem('apex2.c.owner:' + k, JSON.stringify({ at, body }));
  put('/api/mainnet', { armed: true, halt: false, flatten: false, config: { cap_usd: 250000 } });
  put('/api/apex2', { intafaced_mm: { modules: [{ label: 'quoter' }], ready_modules: 1, total_modules: 1 }, investor_tearsheet: { cagr: 0.42 },
    cross_venue_matrix: { spreads: [] } });
  put('/api/desk', { mainnet_armed: true, mainnet: %s, open: [], closed: [] });
  localStorage.setItem('apex2.edition', JSON.stringify('terminal'));
})();
""" % json.dumps(_account())

OVERFLOW_JS = "() => ({ w: window.innerWidth, d: document.documentElement.scrollWidth, b: document.body.scrollWidth })"


class _Stub:
    """The real index.html and static files, fixture JSON, a request log, and an SSE stream that is either busy (a frame every
    0.6 s) or goes quiet after two frames (heartbeat comments only), for the oscilloscope's idle test."""

    def __init__(self) -> None:
        self.role = "owner"
        self.quiet = False
        self.requests: list[str] = []
        self.overview = _overview()
        self.candles = _candles()
        tpl = INDEX.read_text(encoding="utf-8")
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # noqa: D401
                return

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                u = urlparse(self.path)
                path, q = u.path, parse_qs(u.query)
                if path.startswith("/api/"):
                    stub.requests.append(path)
                if path in ("/", "/v2", "/v2/"):
                    role = stub.role
                    page = (tpl.replace("{{TOKEN}}", "test-token").replace("{{VERSION}}", V.VERSION).replace("{{ROLE}}", role)
                            .replace("{{WHO}}", "LP" if role == "viewer" else "owner"))
                    return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/api/stream":
                    if "once" in q:
                        return self._send(200, _frame(2).split("data: ", 1)[1].strip().encode(), "application/json")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Security-Policy", CSP)
                    self.end_headers()
                    try:
                        if stub.quiet:
                            for seq in (1, 2):
                                self.wfile.write(_frame(seq).encode("utf-8"))
                                self.wfile.flush()
                                time.sleep(0.3)
                            for _ in range(60):
                                self.wfile.write(b": beat\n\n")
                                self.wfile.flush()
                                time.sleep(0.5)
                        else:
                            for seq in range(1, 7):
                                self.wfile.write(_frame(seq).encode("utf-8"))
                                self.wfile.flush()
                                time.sleep(0.6)
                    except OSError:
                        pass
                    return
                if path.startswith("/api/"):
                    body: Any = {}
                    if path == "/api/overview":
                        body = stub.overview
                    elif path == "/api/candles":
                        body = {"ok": True, "candles": stub.candles, "source": "fixture candles"}
                    elif path == "/api/depth":
                        mid = 97000.0
                        body = {"ok": True, "bids": [[mid - i * 5, 0.5 + i * 0.1] for i in range(1, 30)],
                                "asks": [[mid + i * 5, 0.5 + i * 0.1] for i in range(1, 30)],
                                "analytics": {"spread_bp": 1.0, "micro_price": mid, "obi_5": 0.1, "bid_depth_usd": 2e6, "ask_depth_usd": 2e6}}
                    elif path == "/api/ping":
                        body = {"ok": True, "app": "apex-control-center", "version": V.VERSION}
                    elif path == "/api/desk":
                        body = {"mainnet_armed": True, "active": "mainnet", "mainnet": _account(), "live": {"ok": False, "error": "not connected yet"}, "open": [], "closed": []}
                    elif path == "/api/mainnet":
                        body = {"armed": True, "halt": False, "flatten": False, "config": {"cap_usd": 250000, "max_dd": 0.1, "max_day": 0.03},
                                "readiness": {"ready": False, "items": []}}
                    elif path == "/api/runners":
                        body = {"runners": []}
                    elif path == "/api/apex2":
                        body = {"intafaced_mm": {"modules": [], "ready_modules": 0, "total_modules": 0}, "investor_tearsheet": {"cagr": 0.42},
                                "cross_venue_matrix": {"spreads": [], "hl_funding_leaders": []}}
                    elif path == "/api/options":
                        body = {"available": True, "underlying": "BTC", "venue": "deribit", "as_of_utc": "2026-11-30T08:00:00Z",
                                "static_arbitrage": {"is_arbitrage_free": True}, "term_structure": [], "surface_grid": [], "skew_arb_signal": {},
                                "tail_hedge_plan": {"total_cost_usd": 4321.0, "available_budget_usd": 98765.0, "portfolio_equity_usd": 765432.0,
                                                    "realized_funding_surplus_usd": 55555.0, "net_carry_after_hedge_usd": 44444.0,
                                                    "legs": [{"strike": 80000, "cost_usd": 4321.0}]}}
                    return self._send(200, json.dumps(body).encode("utf-8"), "application/json; charset=utf-8")
                for prefix, base in (("/v2/", V2), ("/static/", STATIC)):
                    if path.startswith(prefix):
                        asset = (base / path[len(prefix):]).resolve()
                        if asset.is_file() and str(asset).startswith(str(base.resolve())):
                            ctype = mimetypes.guess_type(str(asset))[0] or "application/octet-stream"
                            if asset.suffix == ".js":
                                ctype = "text/javascript; charset=utf-8"
                            return self._send(200, asset.read_bytes(), ctype)
                self.send_response(204)
                self.end_headers()

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.httpd = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def _ctx(browser, vp: dict, init: str = ""):
    ctx = browser.new_context(viewport=vp, service_workers="block")
    ctx.add_init_script(TOAST_RECORDER)
    if init:
        ctx.add_init_script(init)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    return ctx, page, errors


def _go(page, url: str, hash_: str) -> None:
    page.goto(f"{url}/{hash_}", wait_until="domcontentloaded", timeout=20000)


def _wait_hash(page, want: str) -> None:
    page.wait_for_function("(h) => location.hash === h", arg=want, timeout=10000)


def _no_overflow(page, where: str) -> None:
    d = page.evaluate(OVERFLOW_JS)
    assert d["d"] <= d["w"] and d["b"] <= d["w"], f"{where}: horizontal overflow {d}"


GUIDE_BANNED = re.compile(r"mainnet|stack_max|HL_EDGE|\bHALT\b|\bARM\b|\bARMED\b|FLATTEN|Go[- ]live|code ceiling|\$250,000|Treasury|state/|\.json|testnet", re.I)


def _terminal_flow(page, stub: _Stub, url: str, label: str) -> None:
    """APEX TERMINAL, with internal answers warmed on the device: nothing internal is drawn, toasted, read or linked."""
    stub.requests.clear()
    _go(page, url, "#/licensed")
    page.wait_for_selector('[data-fos-ip-firewall="1"]', state="visible", timeout=15000)
    assert page.evaluate("() => document.body.dataset.edition") == "terminal"
    page.wait_for_selector("#lv-tape a.lv-item", state="attached", timeout=15000)
    page.wait_for_function("() => document.querySelectorAll('#lv-tape a.lv-item').length >= 3", timeout=10000)
    time.sleep(2.2)                                                   # several frames, each with a new fill and a new limit alert

    # P0-1: the warm ticker never draws
    tk = page.evaluate("() => { const s = document.getElementById('wow-ticker'); return { hidden: s.hidden, html: s.innerHTML, shown: s.offsetParent !== null }; }")
    assert tk == {"hidden": True, "html": "", "shown": False}, tk
    body = page.evaluate("() => document.body.innerText")
    for leak in ("MAINNET ARMED", "123,456", "intafaced", "tear sheet", "Tear sheet"):
        assert leak not in body, (label, leak)

    # P0-2: the tape holds no position, links to the licensed chart, and no internal status or toast shows
    tape = page.evaluate("""() => Array.from(document.querySelectorAll('#lv-tape a.lv-item')).map((a) => ({ cls: a.className,
        href: a.getAttribute('href'), coin: a.getAttribute('data-term-coin'), src: a.getAttribute('data-lv-src') || '' }))""")
    assert tape and all("held" not in t["cls"] and "held" not in t["src"] for t in tape), tape
    assert all(t["href"] == "#/terminal" and t["coin"] for t in tape), tape
    status = page.evaluate("() => ['lv-pass', 'lv-loops', 'lv-hour'].map((id) => document.getElementById(id).textContent)")
    assert status == ["", "", ""], status
    srcs = page.evaluate("() => Array.from(document.querySelectorAll('[data-lv-src]')).map((e) => e.getAttribute('data-lv-src')).join(' | ')")
    for leak in ("state/fund/health.json", "Loops", "stream(s) open on the PC", "not read:", "hourly pass"):
        assert leak not in srcs, (label, leak)
    toasts = page.evaluate("() => window.__toastLog")
    assert not any(re.search(r"Fill|Limit tripped|HALT|Loop stopped|Status check", t) for t in toasts), toasts
    assert page.locator("#btn-hide").is_hidden()

    # Every licensed page: no internal file path, figure or verdict in what is drawn
    for route in ("#/licensed", "#/licensed/algos", "#/licensed/costs", "#/terminal", "#/markets/moving", "#/markets/options", "#/strategies/research"):
        _go(page, url, route)
        page.wait_for_function("() => document.querySelector('#view').children.length > 0", timeout=10000)
        time.sleep(0.4)
        txt = page.locator("#view").inner_text()
        for leak in ("state/", ".json", "ELIGIBLE", "Center Book", "3.40 bp", "67.3", "120 fills", "4,321", "98,765", "765,432", "55,555", "MAINNET ARMED"):
            assert leak not in txt, (label, route, leak)
        assert page.locator("#view [data-act]").count() == 0, route
        _no_overflow(page, f"{label} terminal {route}")

    # P0-3: the guide and the "?" help are the licensed edition's own
    _go(page, url, "#/system/guide")
    page.wait_for_selector('[data-licensed-guide="1"]', state="visible", timeout=10000)
    guide = page.locator("#view").inner_text()
    assert not GUIDE_BANNED.search(guide), GUIDE_BANNED.search(guide)
    for route in ("#/licensed", "#/terminal", "#/markets/moving", "#/strategies/research", "#/system/guide"):
        _go(page, url, route)
        page.wait_for_function("() => document.querySelector('#view').children.length > 0", timeout=10000)
        page.evaluate("() => document.getElementById('view').focus({ preventScroll: true })")
        page.keyboard.press("?")                                      # the "?" shortcut (the button is folded away in Focus density)
        page.wait_for_selector('#drawer [data-licensed-help="1"]', state="visible", timeout=5000)
        helptxt = page.locator("#drawer").inner_text()
        assert not GUIDE_BANNED.search(helptxt), (route, GUIDE_BANNED.search(helptxt))
        assert "g then" not in helptxt
        page.click("#drawer-close")
        page.wait_for_selector("#drawer", state="hidden", timeout=5000)

    # Ctrl+K: licensed pages and coins only, and no internal list is read to fill it
    page.keyboard.press("Control+k")
    page.wait_for_selector("#cmdk[open]", state="attached", timeout=5000)
    gos = page.evaluate("() => cmdItems().filter((x) => x.go).map((x) => x.go)")
    assert gos and all(g.startswith(("#/licensed", "#/terminal", "#/markets/moving", "#/markets/options", "#/markets/outcomes", "#/strategies/research", "#/system/guide")) for g in gos), gos
    page.fill("#cmdk-input", "ETH · Pro chart")
    page.keyboard.press("Enter")
    _wait_hash(page, "#/terminal")
    page.wait_for_selector('.term-wl-row.on[data-term-coin="ETH"]', state="attached", timeout=10000)

    # P1-9: the watchlist carries live public prices; a tape coin opens the licensed chart on that coin
    page.wait_for_function("() => /\\d/.test((document.querySelector('[data-term-px=\"BTC\"] [data-term-mid]') || {}).textContent || '')", timeout=10000)
    assert "watch" not in page.locator(".term-wl").inner_text()
    # The tape is folded away in Focus density; its link is clicked as a reader on the Pro density would.
    page.evaluate("() => document.querySelector('#lv-tape a.lv-item[data-term-coin=\"SOL\"]').click()")
    page.wait_for_selector('.term-wl-row.on[data-term-coin="SOL"]', state="attached", timeout=10000)
    assert page.evaluate("() => location.hash") == "#/terminal"

    # P0-4: no internal API was read during the whole licensed session
    bad = sorted({p for p in stub.requests if p.startswith(TERMINAL_FORBIDDEN_API)})
    assert bad == [], (label, bad)


def _prime_to_terminal_flow(page, url: str, label: str) -> None:
    """The owner warms PRIME (ticker drawn, fills toasted), then switches: the ticker is destroyed, emptied and hidden; back in
    PRIME it shows again."""
    _go(page, url, "#/home/overview")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    page.wait_for_function("() => document.getElementById('wow-ticker').innerHTML.length > 50", timeout=15000)
    page.wait_for_function("() => window.__toastLog.some((t) => t.includes('Fill'))", timeout=15000)   # proves the stream does toast in PRIME
    assert page.evaluate("() => document.getElementById('wow-ticker').hidden") is False
    page.locator('[data-set-edition="terminal"]:visible').first.click()
    _wait_hash(page, "#/licensed")
    page.wait_for_function("() => document.body.dataset.edition === 'terminal'", timeout=5000)
    page.wait_for_function("() => { const s = document.getElementById('wow-ticker'); return s.hidden && s.innerHTML === ''; }", timeout=5000)
    page.evaluate("() => { window.__toastLog.length = 0; }")
    time.sleep(2.0)
    assert not any("Fill" in t or "Limit" in t for t in page.evaluate("() => window.__toastLog")), label
    page.wait_for_function("() => document.querySelectorAll('#lv-tape a.lv-item.held').length === 0 && document.querySelectorAll('#lv-tape a.lv-item').length > 0", timeout=10000)
    page.locator('[data-set-edition="prime"]:visible').first.click()
    _wait_hash(page, "#/home")
    _go(page, url, "#/home/overview")                                 # Launch keeps the ticker folded away by design
    page.wait_for_function("() => { const s = document.getElementById('wow-ticker'); return !s.hidden && s.innerHTML.length > 50; }", timeout=10000)


def _stability_flow(page, url: str) -> None:
    """Background refreshes (with moving read timestamps) never tear down #view, an open drawer, a table's scroll or the HALT node."""
    _go(page, url, "#/home/overview")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    page.wait_for_function("() => document.querySelectorAll('#view time[data-at]').length > 0 && document.querySelector('#halt-slot button')", timeout=15000)
    time.sleep(1.5)
    page.evaluate("""() => { window.__v = document.querySelector('#view').firstElementChild; window.__h = document.querySelector('#halt-slot button');
        window.__t = Array.from(document.querySelectorAll('#view time[data-at]')).map((t) => t.getAttribute('data-at')); }""")
    for _ in range(2):
        page.evaluate("() => refreshNow()")
        time.sleep(1.4)
    keep = page.evaluate("""() => ({ view: document.querySelector('#view').firstElementChild === window.__v,
        halt: document.querySelector('#halt-slot button') === window.__h,
        moved: Array.from(document.querySelectorAll('#view time[data-at]')).some((t, i) => t.getAttribute('data-at') !== window.__t[i]) })""")
    assert keep == {"view": True, "halt": True, "moved": True}, keep

    # The 167-row ledger folds into a drawer on Launch; opened by hand, it stays open through refreshes and redraws.
    _go(page, url, "#/home/launch")
    page.wait_for_selector('[data-lt-tab="perf_ledger"]', state="visible", timeout=15000)
    page.click('[data-lt-tab="perf_ledger"]')
    page.wait_for_selector('details.fos-deep-drawer[data-fos-drawer="perf-ledger"]', state="attached", timeout=10000)
    page.click('details.fos-deep-drawer[data-fos-drawer="perf-ledger"] > summary')
    page.wait_for_function("() => document.querySelector('details[data-fos-drawer=\"perf-ledger\"]').open === true", timeout=5000)
    page.evaluate("() => { window.__v2 = document.querySelector('#view').firstElementChild; }")
    for _ in range(2):
        page.evaluate("() => refreshNow()")
        time.sleep(1.3)
    st = page.evaluate("""() => { const d = document.querySelector('details[data-fos-drawer="perf-ledger"]');
        return { open: !!(d && d.open), same: document.querySelector('#view').firstElementChild === window.__v2 }; }""")
    assert st == {"open": True, "same": True}, st
    # A real redraw of the same page (a lens round trip) carries the open drawer across.
    page.click('[data-lt-tab="estate"]')
    time.sleep(0.6)
    page.click('[data-lt-tab="perf_ledger"]')
    page.wait_for_function("() => { const d = document.querySelector('details[data-fos-drawer=\"perf-ledger\"]'); return d && d.open; }", timeout=5000)

    # P0-6: depth never stacks canvases, whatever the refreshes
    _go(page, url, "#/terminal")
    page.wait_for_selector(".depth-host canvas", state="attached", timeout=15000)
    for _ in range(3):
        page.evaluate("() => refreshNow()")
        time.sleep(1.0)
    counts = page.evaluate("() => Array.from(document.querySelectorAll('.depth-host')).map((h) => h.querySelectorAll('canvas').length)")
    assert counts and all(c == 1 for c in counts), counts
    assert page.locator(".tv-host canvas").count() == 1


def _scroll_flow(page, url: str) -> None:
    """On a phone a wide table scrolls sideways: a background refresh keeps the very node and its scroll; a real redraw of the same
    page (a toggle that changes its markup) restores the scroll on the new node."""
    _go(page, url, "#/home/overview")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    page.wait_for_function("() => Array.from(document.querySelectorAll('#view .tw')).some((t) => t.scrollWidth > t.clientWidth + 40)", timeout=15000)
    time.sleep(1.0)
    idx = page.evaluate("""() => { const all = Array.from(document.querySelectorAll('#view .tw, #view .fos-scroll'));
        const i = all.findIndex((t) => t.scrollWidth > t.clientWidth + 40); all[i].scrollLeft = 80;
        window.__v3 = document.querySelector('#view').firstElementChild; return i; }""")
    read = "(i) => [document.querySelector('#view').firstElementChild === window.__v3, document.querySelectorAll('#view .tw, #view .fos-scroll')[i].scrollLeft]"
    page.evaluate("() => refreshNow()")
    time.sleep(1.4)
    assert page.evaluate(read, idx) == [True, 80], "a background refresh tore the page down or lost the table's scroll"
    page.click('[data-fos-hide-sim="1"]')
    page.wait_for_selector('[data-fos-hide-sim="1"][aria-pressed="false"]', state="attached", timeout=5000)
    assert page.evaluate(read, idx) == [False, 80], "a real redraw must carry the table's scroll to the new node"
    page.click('[data-fos-hide-sim="1"]')
    page.wait_for_selector('[data-fos-hide-sim="1"][aria-pressed="true"]', state="attached", timeout=5000)


def _scope_flow(page, stub: _Stub, url: str) -> None:
    """The oscilloscope sleeps (zero animation frames) once the energy decays, and a real tick wakes it."""
    _go(page, url, "#/home/launch")
    page.wait_for_selector('canvas.fos-scope-canvas[data-fos-scope="1"]', state="attached", timeout=15000)
    page.wait_for_function("() => window.ApexAlertTriage.getTickRate() >= 1", timeout=15000)
    page.wait_for_function("() => UI.fosScope && UI.fosScope.isRunning() === false && UI.fosScope.isIdle() === true", timeout=20000)
    frames = page.evaluate("""() => new Promise((done) => { let n = 0; const orig = window.requestAnimationFrame;
        window.requestAnimationFrame = (f) => { n += 1; return orig.call(window, f); };
        setTimeout(() => { window.requestAnimationFrame = orig; done(n); }, 1200); })""")
    assert frames <= 3, f"an idle page keeps requesting animation frames: {frames}"
    woke = page.evaluate("() => { window.ApexAlertTriage.pushLiveTick({ priceDeltaPct: 0.05, activeCount: 6, latencyMs: 20 }); return UI.fosScope.isRunning(); }")
    assert woke is True
    page.wait_for_function("() => UI.fosScope.isRunning() === false", timeout=20000)


def _layout_flow(page, url: str, label: str) -> None:
    _go(page, url, "#/home/overview")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    page.wait_for_selector("#view .card", state="attached", timeout=15000)
    css = page.evaluate("""() => { const card = document.querySelector('#view .card'), rail = document.querySelector('.rail');
        const before = getComputedStyle(document.body, '::before');
        return { card: getComputedStyle(card).backdropFilter, rail: getComputedStyle(rail).backdropFilter,
                 attach: getComputedStyle(document.body).backgroundAttachment, ground: before.position, z: before.zIndex }; }""")
    assert css["card"] == "none", css
    assert css["attach"].split(",")[0].strip() != "fixed" and css["ground"] == "fixed" and css["z"] == "-1", css
    if label == "desktop":
        assert css["rail"] != "none", css
    else:
        hud = page.evaluate("""() => { const h = document.querySelector('#fos-hud-slot .fos-hud'); const r = h.getBoundingClientRect();
            const vis = (s) => { const e = document.querySelector(s); return !!(e && e.offsetParent !== null); };
            return { h: r.height, canvas: vis('#fos-hud-slot canvas.fos-scope-canvas'), rate: vis('#fos-hud-slot .fos-tick-rate'),
                     loc: vis('#fos-hud-slot .fos-clock-loc') }; }""")
        assert hud["h"] <= 64 and not hud["canvas"] and not hud["rate"] and not hud["loc"], hud
        assert min(page.evaluate("() => Array.from(document.querySelectorAll('#fos-hud-slot [data-fos-open-alerts]')).filter((e) => e.offsetParent !== null).map((e) => e.getBoundingClientRect().height)")) >= 44
    _no_overflow(page, f"{label} layout")


def _viewer_flow(page, url: str, label: str) -> None:
    _go(page, url, "#/home/overview")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    gos = page.evaluate("() => cmdItems().filter((x) => x.go).map((x) => x.go)")
    for dead in ("#/system/status", "#/system/jobs", "#/system/logs", "#/system/docs", "#/system/control", "#/treasury/desk", "#/treasury/golive", "#/admin"):
        assert dead not in gos, (label, dead)
    assert "#/system/guide" in gos
    assert page.evaluate("() => localStorage.getItem('apex2.edition')") is None
    _go(page, url, "#/intafaced")
    _wait_hash(page, "#/licensed")
    page.wait_for_function("() => document.body.dataset.edition === 'terminal'", timeout=5000)
    page.wait_for_selector('[data-fos-ip-firewall="1"]', state="visible", timeout=10000)
    assert page.evaluate("() => localStorage.getItem('apex2.edition')") is None, "the viewer's stored edition was overwritten"
    assert page.locator("[data-act]").count() == 0
    _no_overflow(page, f"{label} viewer")


def _organizer_flow(page, url: str) -> None:
    """P0-9: what is typed in the Strategy Organizer on Home's alpha lens survives a redraw of the deck."""
    _go(page, url, "#/home/launch")
    page.wait_for_selector('[data-fos-lens="alpha"]', state="visible", timeout=15000)
    page.click('[data-fos-lens="alpha"]')
    page.wait_for_selector('[data-fos-active-lens="alpha"]', state="attached", timeout=10000)
    drawer = page.locator('details.fos-deep-drawer[data-fos-drawer="organizer"]')
    if drawer.count() and not page.evaluate("() => document.querySelector('details[data-fos-drawer=\"organizer\"]').open"):
        page.click('details.fos-deep-drawer[data-fos-drawer="organizer"] > summary')
    box = page.locator("[data-strat-search]").first
    box.click()
    box.fill("funding")
    page.evaluate("() => refreshNow()")
    time.sleep(0.8)
    assert page.evaluate("() => document.activeElement && document.activeElement.hasAttribute('data-strat-search')"), "focus lost while typing"
    page.locator('[data-fos-lens="desks"]').click()
    page.wait_for_selector('[data-fos-active-lens="desks"]', state="attached", timeout=10000)
    page.locator('[data-fos-lens="alpha"]').click()
    page.wait_for_selector('[data-fos-active-lens="alpha"]', state="attached", timeout=10000)
    assert page.locator("[data-strat-search]").first.input_value() == "funding"
    page.locator('[data-fos-lens="all"]').click()
    page.wait_for_selector('[data-fos-active-lens="all"]', state="attached", timeout=10000)


def test_playwright_wave40e_firewall_stability_and_perf_desktop_and_mobile():
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Stub()
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    stub.role, stub.quiet = "owner", False
                    ctx, page, errors = _ctx(browser, vp, WARM_CACHE)
                    _terminal_flow(page, stub, stub.url, label)
                    assert errors == [], f"{label} terminal: {errors}"
                    ctx.close()

                    ctx, page, errors = _ctx(browser, vp)
                    _prime_to_terminal_flow(page, stub.url, label)
                    _layout_flow(page, stub.url, label)
                    if label == "desktop":
                        _stability_flow(page, stub.url)
                        _organizer_flow(page, stub.url)
                    else:
                        _scroll_flow(page, stub.url)
                    assert errors == [], f"{label} owner: {errors}"
                    ctx.close()

                    stub.role = "viewer"
                    ctx, page, errors = _ctx(browser, vp)
                    _viewer_flow(page, stub.url, label)
                    assert errors == [], f"{label} viewer: {errors}"
                    ctx.close()

                stub.role, stub.quiet = "owner", True
                ctx, page, errors = _ctx(browser, {"width": 1440, "height": 900})
                _scope_flow(page, stub, stub.url)
                assert errors == [], f"scope: {errors}"
                ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------ 4. repo gates
def test_security_audit_7_of_7_and_no_findings():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True, report["critical_violations"][:5]
    assert len(report["checks"]) == 7 and all(c["passed"] for c in report["checks"].values()), report["checks"]
    assert len(report["findings"]) == 0


def test_lane_guard_every_changed_file_is_lane_a():
    verdict = LG.evaluate_paths(CHANGED_FILES)
    assert verdict["verdict"] == "PASS_LANE_A", verdict
    assert verdict["lane_b_files"] == []
