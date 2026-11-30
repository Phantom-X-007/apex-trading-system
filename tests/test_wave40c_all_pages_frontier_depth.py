"""Wave 40-C: Frontier depth across the eight remaining V2 visualizers (Pure Lane A).

Covers ``arsenal_viz.js``, ``cockpit_viz.js``, ``sim_studio.js``, ``predictions_viz.js``,
``admin_console.js``, ``pro_widgets.js``, ``ticker_tape.js`` and ``venue_hub.js``.

Checks
1. Static invariants on every file: zero external URLs, zero ``eval`` / ``new Function``, zero inline
   ``on*=`` handlers, zero ``data-act=`` emitters; ``node --check`` passes.
2. Node VM execution of all eight exported globals (``ApexArsenal``, ``ApexCockpit``, ``ApexSimStudio``,
   ``ApexPredictions``, ``ApexAdminConsole``, ``ApexWidgets``, ``ApexTicker``, ``ApexVenueHub``):
   * each page renders its 3-second Frontier executive strip (``.fos-console`` + ``.fos-kpis``) from a live
     fixture AND from an empty payload, with no ``NaN`` / ``undefined`` / ``null`` text,
   * hostile inputs (``<script>``, ``onerror=``, ``javascript:``) are escaped, never live markup,
   * ``viewer: true`` and ``edition: "terminal"`` never emit ``data-act`` or internal owner links,
   * simulated (``is_simulated`` / ``data_origin == "offline_sample"``) and stale payloads render calm
     ``SIMULATED`` / ``STALE`` pills instead of crimson ``is-crit`` alarms,
   * dense secondary tables fold into ``<details class="fos-deep-drawer">`` with row counts that auto-open
     on search, and the legacy ``data-*`` hooks stay in the markup,
   * ``ticker_tape.js`` strips internal owner routes (and fund-book items) inside the licensed terminal.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "apex" / "app" / "static" / "v2"

MODULES = {
    "arsenal": V2 / "arsenal_viz.js",
    "cockpit": V2 / "cockpit_viz.js",
    "sim": V2 / "sim_studio.js",
    "predictions": V2 / "predictions_viz.js",
    "admin": V2 / "admin_console.js",
    "widgets": V2 / "pro_widgets.js",
    "ticker": V2 / "ticker_tape.js",
    "venues": V2 / "venue_hub.js",
}

OWNER_ROUTES = (
    "#/admin",
    "#/intafaced",
    "#/treasury/golive",
    "#/system/phones",
    "#/system/logs",
)


def _node() -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    return node


# ------------------------------------------------------------------ 1. static invariants
@pytest.mark.parametrize("name", sorted(MODULES))
def test_module_static_csp_invariants_and_syntax(name):
    path = MODULES[name]
    assert path.is_file(), f"{path.name} missing"
    js = path.read_text(encoding="utf-8")
    low = js.lower()

    assert "http://" not in low and "https://" not in low
    assert not re.search(r"(?:https?:)?//[A-Za-z0-9.\-]+(?::\d+)?", js), "external host reference"
    assert "eval(" not in low
    assert "new function" not in low
    assert "data-act" not in low, "module must never emit data-act hooks"
    assert not re.search(r"\bonclick\s*=", low)
    # an inline handler is an on*= attribute whose value opens a quote; a bare `onDisk = ...` variable and the
    # pre-existing data-ar-active-only="1" attribute are not handlers (the lookbehind skips hyphenated names)
    assert not re.search(r"(?<![\w-])on[a-z]+\s*=\s*\\?[\"']", low), "inline on*= handler detected"
    assert "fetch(" not in low and "xmlhttprequest" not in low and "websocket" not in low

    res = subprocess.run(
        [_node(), "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60
    )
    assert res.returncode == 0, res.stderr


# ------------------------------------------------------------------ 2. Node VM harness
HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const paths = JSON.parse(process.argv[2]);

function load(file, extra) {
  const sandbox = Object.assign({ console }, extra || {});
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(file, "utf8"), sandbox, { filename: file });
  return sandbox;
}

const W = {
  arsenal: load(paths.arsenal).ApexArsenal,
  cockpit: load(paths.cockpit).ApexCockpit,
  sim: load(paths.sim).ApexSimStudio,
  predictions: load(paths.predictions).ApexPredictions,
  admin: load(paths.admin).ApexAdminConsole,
  widgets: load(paths.widgets).ApexWidgets,
  ticker: load(paths.ticker).ApexTicker,
  venues: load(paths.venues).ApexVenueHub,
};

const XSS_SCRIPT = "<script>alert(1)</script>";
const XSS_IMG = '<img src=x onerror=alert(2)>';
const XSS_JS = "javascript:alert(3)";

function stripOf(html, id) {
  const re = new RegExp('<section class="fos-console fos-strip" data-fos-strip="' + id + '"[\\s\\S]*?</section>');
  const m = re.exec(html);
  return m ? m[0] : "";
}

/* Real tags only: escaped text (&lt;img ...&gt;) never matches, live markup does. */
function hostileTags(html) {
  const tags = html.match(/<[a-zA-Z][^>]*>/g) || [];
  return tags.filter(function (t) {
    return /\son[a-z]+\s*=/i.test(t) || /javascript:/i.test(t) || /^<script/i.test(t);
  });
}

function badText(strip) {
  const text = strip.replace(/<[^>]*>/g, " ");
  return /NaN|undefined|\bnull\b|\[object|Infinity/.test(text);
}

function ownerLinks(html) {
  const links = [];
  const re = /href="([^"]*)"/g;
  let m;
  while ((m = re.exec(html))) links.push(m[1]);
  return links.filter(function (h) {
    return ["#/admin", "#/intafaced", "#/treasury/golive", "#/treasury/desk", "#/system/phones", "#/system/logs", "#/home/launch"].some(function (r) {
      return h === r || h.indexOf(r + "/") === 0;
    });
  });
}

const out = {};

/* ---------------------------------------------------------------- 1. Arsenal */
const frontier = [];
for (let i = 0; i < 15; i++) {
  frontier.push({
    engine_id: "engine_" + i,
    display_name: i === 0 ? XSS_SCRIPT + XSS_IMG : "Engine " + i,
    category: "ALPHA_ARB",
    category_label: "Alpha / Arb",
    wave: "Wave 12",
    economic_edge: i === 1 ? XSS_JS : "Edge " + i,
    module_path: i === 1 ? XSS_JS : "apex/strategies/e" + i + ".py",
    exists_on_disk: i % 2 === 0,
    line_count: 100 + i,
    causal_audit: "PASS",
    honest_status: "PAPER_SHADOW_ONLY",
    real_pc_perf: i < 3 ? { active_bars: 40, best_sharpe: 0.9 + i * 0.4, total_pnl_usd: 120.5 } : null,
  });
}
const arPayload = {
  summary: { total_engines: 15, verified_on_disk: 8, proven_core_count: 1 },
  proven_core: {
    stacks: [{ id: "stack_core", display_name: "Stack Core", part_count: 4, fully_tested: 4, testnet: true }],
    strategies: [],
  },
  frontier_catalog: frontier,
  prime_stack: {
    available: true,
    stack_comparison_matrix: [
      { stack_name: "apex_prime_v3", net_sharpe: 1.84, sleeve_count: 12, all_crises_survived: true },
      { stack_name: "hl_core", net_sharpe: 0.9, sleeve_count: 3, all_crises_survived: true },
    ],
    sleeves: [{ id: "s1" }, { id: "s2" }],
    buckets: [],
  },
};
const arLive = W.arsenal.renderArsenalView(arPayload, {});
const arSearch = W.arsenal.renderArsenalView(arPayload, { search: "engine" });
const arEmpty = W.arsenal.renderArsenalView({}, {});
const arSim = W.arsenal.renderArsenalView(Object.assign({}, arPayload, { data_origin: "offline_sample" }), {});
const arStale = W.arsenal.renderArsenalView(Object.assign({}, arPayload, { is_stale: true }), {});
const arHost = { innerHTML: "", addEventListener() {}, removeEventListener() {} };
const arCtrl = W.arsenal.mountArsenalView(arHost, arPayload, { viewer: true, edition: "terminal" });
out.arsenal = {
  exports: ["renderArsenalView", "mountArsenalView", "renderOptionsView", "mountOptionsView", "renderArsenalStrip"].every(function (k) { return typeof W.arsenal[k] === "function"; }),
  strip: stripOf(arLive, "arsenal"),
  stripEmpty: stripOf(arEmpty, "arsenal"),
  stripSearch: stripOf(arSearch, "arsenal"),
  stripSim: stripOf(arSim, "arsenal"),
  stripStale: stripOf(arStale, "arsenal"),
  live: arLive,
  search: arSearch,
  empty: arEmpty,
  mountedHtml: arHost.innerHTML,
  mountedState: arCtrl.getState(),
  hostileLive: hostileTags(arLive),
  hostileSearch: hostileTags(W.arsenal.renderArsenalView(arPayload, { search: XSS_SCRIPT })),
  rowHooks: (arLive.match(/data-ar-engine-row="/g) || []).length,
};

/* ---------------------------------------------------------------- 2. Cockpit */
const brief = {
  headline: "Desk is healthy " + XSS_SCRIPT,
  health_grade: "A",
  health_score: 91,
  book_status: "PAPER_SHADOW_FORWARD",
  bullets: ["Gross leverage is low", "Carry is positive " + XSS_IMG, "Margin is calm"],
  next_action: "No action " + XSS_IMG,
  metrics: { gross: 1.2, net: 0.01, margin_util_pct: 20, carry_ann_pct: 11, max_dd_pct: 3, sharpe: 1.7 },
  glossary: [{ term: "Gross", plain_english: "Total exposure " + XSS_SCRIPT }],
};
const ckLive = W.cockpit.renderPlainEnglishBrief(brief, { activeEngines: 5, workspace: "Executive" });
const ckEmpty = W.cockpit.renderPlainEnglishBrief(null);
const ckSim = W.cockpit.renderPlainEnglishBrief(Object.assign({}, brief, { book_status: "OFFLINE_SUMMARY_PREVIEW", data_origin: "offline_sample", health_grade: "D" }), {});
const ckCompact = W.cockpit.renderPlainEnglishBrief(brief, { title: "5-Second Executive Desk Brief" });
out.cockpit = {
  exports: typeof W.cockpit.renderCockpitStrip === "function" && typeof W.cockpit.renderPlainEnglishBrief === "function",
  strip: stripOf(ckLive, "cockpit"),
  stripEmpty: stripOf(ckEmpty, "cockpit"),
  stripSim: stripOf(ckSim, "cockpit"),
  live: ckLive,
  empty: ckEmpty,
  sim: ckSim,
  compactHasStrip: ckCompact.indexOf('data-fos-strip="cockpit"') !== -1,
  hostile: hostileTags(ckLive),
};

/* ---------------------------------------------------------------- 3. Simulation Studio */
function mountSim(data, tab) {
  const host = { innerHTML: "" };
  const ctrl = W.sim.mountSimStudio(host, data);
  if (tab) ctrl.setTab(tab);
  return { html: host.innerHTML, ctrl: ctrl };
}
const simData = {
  meta: { title: "Studio " + XSS_SCRIPT, disclaimer: "Interactive Simulation (Not Live Execution)" },
  crisis_presets: [
    { id: "ftx", name: "FTX " + XSS_IMG, date: "2022-11", btc_shock_pct: -25, alt_shock_pct: -40, basis_dispersion_pct: -6, funding_flip_bp_per_h: -6, shock_duration_h: 18, spread_mult: 4, depth_cut_factor: 0.2, exit_slippage_mult: 3.5, venue_haircut_pct: 10, single_coin_wipeout_pct: 0, adl_unhedged_frac: 0.15 },
  ],
  capital_presets: [],
  sor_venues: [],
  strategies: [{ id: "s1", name: XSS_IMG, category: "Carry", status: "PAPER_TWIN", edge_plain_english: XSS_SCRIPT, venues: ["hl"], fee_hurdle_bp: 8 }],
};
const simCapital = mountSim(simData, null);
const simStress = mountSim(simData, "stress");
const simStrat = mountSim(simData, "strategies");
const simEmpty = mountSim({}, null);
out.sim = {
  exports: typeof W.sim.mountSimStudio === "function" && typeof W.sim.computeCapitalScenario === "function",
  strip: stripOf(simCapital.html, "sim-studio"),
  stripEmpty: stripOf(simEmpty.html, "sim-studio"),
  stripStress: stripOf(simStress.html, "sim-studio"),
  capital: simCapital.html,
  stress: simStress.html,
  strat: simStrat.html,
  empty: simEmpty.html,
  hostile: hostileTags(simCapital.html).concat(hostileTags(simStress.html), hostileTags(simStrat.html)),
};

/* ---------------------------------------------------------------- 4. Predictions */
const prPayload = {
  as_of_utc: "2026-11-30T10:00:00Z",
  summary: { live_on_disk_feeds_active: 2, live_on_disk_feeds_total: 3, total_predictions_count: 3, live_predictions_count: 1, model_predictions_count: 2 },
  stack_performance: { stacks: [], correlation_matrix: { labels: ["A", "B"], matrix: [[1, 0.2], [0.2, 1]] } },
  live_forward_engines: [
    { id: "weather_markets", label: "Weather Markets " + XSS_SCRIPT, present: true, status: "FAILED", is_simulated: true, summary_line: "fixture" },
    { id: "polymarket_feed", label: "Polymarket", present: true, status: "HALTED", is_stale: true, summary_line: "old snapshot" },
    { id: "kalshi_feed", label: "Kalshi", present: true, status: "ACTIVE", summary_line: "ok" },
  ],
  alpha_predictions: [
    { id: "p1", engine: "E1", asset: "BTC", direction: "LONG", conviction_pct: 70, provenance: "LIVE FORWARD ON-DISK", category: "LIVE_ON_DISK", resolution_divergence: true, as_of_utc: "2026-11-30T09:00:00Z" },
    { id: "p2", engine: "E2", asset: XSS_IMG, direction: "SHORT", conviction_pct: 55, provenance: "OFFLINE CAUSAL FORECAST", category: "ALPHA_SIGNALS", data_origin: "offline_sample" },
    { id: "p3", engine: "E3", asset: "ETH", direction: "LONG", conviction_pct: 60, provenance: "LIVE FORWARD ON-DISK", category: "LIVE_ON_DISK", is_stale: true },
  ],
};
const prLive = W.predictions.renderPredictionsView(prPayload, { nowMs: Date.parse("2026-11-30T10:30:00Z") });
const prEmpty = W.predictions.renderPredictionsView({}, {});
const prSimPayload = Object.assign({}, prPayload, { data_origin: "offline_sample" });
const prSim = W.predictions.renderPredictionsView(prSimPayload, {});
const prStalePayload = Object.assign({}, prPayload, { is_stale: true });
const prStale = W.predictions.renderPredictionsView(prStalePayload, {});
const prSearch = W.predictions.renderPredictionsView(prPayload, { search: "kalshi" });
const prHost = { innerHTML: "", addEventListener() {}, removeEventListener() {} };
W.predictions.mountPredictionsView(prHost, prPayload, { viewer: true, edition: "terminal" });
out.predictions = {
  exports: typeof W.predictions.renderPredictionsStrip === "function" && typeof W.predictions.mountPredictionsView === "function",
  strip: stripOf(prLive, "predictions"),
  stripEmpty: stripOf(prEmpty, "predictions"),
  stripSim: stripOf(prSim, "predictions"),
  stripStale: stripOf(prStale, "predictions"),
  live: prLive,
  empty: prEmpty,
  sim: prSim,
  search: prSearch,
  mounted: prHost.innerHTML,
  hostile: hostileTags(prLive),
};

/* ---------------------------------------------------------------- 5. Admin console */
const adPayload = {
  owner_only: true,
  mode: "LIVE_REGISTRY",
  generated_at: "2026-11-30T10:00:00Z",
  audit_chain_verified: true,
  audit_chain_head_hash: "a".repeat(64),
  kpis: { active_tenants: 3, trial_tenants: 1, proprietary_desks: 1, suspended_tenants: 0, total_mrr_usd: 12500, total_arr_usd: 150000, active_seats_used: 7, active_seats_capacity: 20, security_anomaly_count: 0 },
  tenants: [{ tenant_id: "t1", firm_name: "Firm " + XSS_SCRIPT, tier: "HEDGE_FUND", status: "ACTIVE", entitled_modules: ["terminal"] }],
  live_sessions: [{ session_id: "s1", masked_user_id: "u***", token_fingerprint: "abcd", tenant_id: "t1", role: "LICENSED_PRO_TRADER", active_workspace: "pro", status: "ACTIVE" }],
  security_anomalies: [],
  audit_chain: [{ seq: 1, action: "TENANT_CREATED", tenant_id: "t1", summary: "created " + XSS_IMG, actor_fingerprint: "ff", prev_hash: "0".repeat(64), entry_hash: "b".repeat(64), timestamp: "2026-11-30T09:00:00Z" }],
};
const adLive = W.admin.renderAdminConsole(adPayload, {});
const adViewer = W.admin.renderAdminConsole(adPayload, { viewer: true });
const adTerminal = W.admin.renderAdminConsole(adPayload, { edition: "terminal" });
const adLocked = W.admin.renderAdminConsole({ owner_only: false }, {});
const adDemo = W.admin.renderAdminConsole(Object.assign({}, adPayload, { mode: "DEMO_PREVIEW_SAMPLE", audit_chain_verified: false, kpis: Object.assign({}, adPayload.kpis, { security_anomaly_count: 5 }) }), {});
const adEmptyOwner = W.admin.renderAdminConsole({ owner_only: true }, {});
const adAttention = W.admin.renderAdminConsole(Object.assign({}, adPayload, { audit_chain_verified: false }), {});
const adFilter = W.admin.renderAdminConsole(adPayload, { search: "firm" });
out.admin = {
  exports: typeof W.admin.renderAdminStrip === "function" && typeof W.admin.mountAdminConsole === "function",
  strip: stripOf(adLive, "admin"),
  stripEmpty: stripOf(adEmptyOwner, "admin"),
  stripDemo: stripOf(adDemo, "admin"),
  live: adLive,
  viewer: adViewer,
  terminal: adTerminal,
  locked: adLocked,
  demo: adDemo,
  attention: adAttention,
  filter: adFilter,
  hostile: hostileTags(adLive),
  secretLeak: /a{40}|b{40}/.test(adLive),
};

/* ---------------------------------------------------------------- 6. Pro widgets */
const wsPrime = W.widgets.renderWorkspaceBar(null, "executive", {});
const wsTerminal = W.widgets.renderWorkspaceBar(null, "executive", { edition: "terminal" });
const wsViewer = W.widgets.renderWorkspaceBar(null, "executive", { viewer: true });
const port = { cagr: 0.31, sharpe: 1.42, max_dd: -0.08, win_rate: 0.55 };
const portLive = W.widgets.renderPortMetricsGrid(port, { days: 120 });
const portEmpty = W.widgets.renderPortMetricsGrid({}, {});
const portSim = W.widgets.renderPortMetricsGrid(port, { data_origin: "offline_sample" });
const portStale = W.widgets.renderPortMetricsGrid(port, { is_stale: true });
const portTerminal = W.widgets.renderPortMetricsGrid(port, { edition: "terminal" });
const heat = [{ year: 2026, months: { 1: 0.02, 2: -0.01 }, ytd: 0.01 }];
const heatPrime = W.widgets.renderMonthlyHeatmap(heat, {});
const heatTerminal = W.widgets.renderMonthlyHeatmap(heat, { edition: "terminal" });
const instLive = W.widgets.renderInstrumentHeader({ symbol: "BTC" + XSS_SCRIPT, name: XSS_IMG, last: 91234.5, change_pct: 1.25, venue: "hyperliquid", spread_bp: 0.4, volume_24h_usd: 1.2e9 }, { edition: "terminal" });
const instEmpty = W.widgets.renderInstrumentHeader({}, {});
const instSim = W.widgets.renderInstrumentHeader({ symbol: "ETH", last: 3000, is_simulated: true }, {});
const instStale = W.widgets.renderInstrumentHeader({ symbol: "SOL", last: 150, is_stale: true }, {});
const domBodyEdition = load(paths.widgets, { document: { body: { dataset: { edition: "terminal" } } } }).ApexWidgets;
out.widgets = {
  exports: ["renderInstrumentHeader", "filterWorkspacesForEdition", "renderWorkspaceBar", "renderPortMetricsGrid", "renderMonthlyHeatmap"].every(function (k) { return typeof W.widgets[k] === "function"; }),
  stripPort: stripOf(portLive, "port-metrics"),
  stripPortEmpty: stripOf(portEmpty, "port-metrics"),
  stripPortSim: stripOf(portSim, "port-metrics"),
  stripPortStale: stripOf(portStale, "port-metrics"),
  stripInstrument: stripOf(instLive, "instrument"),
  stripInstrumentSim: stripOf(instSim, "instrument"),
  stripInstrumentStale: stripOf(instStale, "instrument"),
  instEmpty: instEmpty,
  wsPrime: wsPrime,
  wsTerminal: wsTerminal,
  wsViewer: wsViewer,
  portLive: portLive,
  portTerminal: portTerminal,
  heatPrime: heatPrime,
  heatTerminal: heatTerminal,
  domWsBar: domBodyEdition.renderWorkspaceBar(null, "executive", {}),
  domPort: domBodyEdition.renderPortMetricsGrid(port, {}),
  instLive: instLive,
  hostile: hostileTags(instLive),
};

/* ---------------------------------------------------------------- 7. Ticker tape */
const rawItems = [
  { id: "a", label: "GOLIVE", value: "1", route: "#/treasury/golive" },
  { id: "b", label: "PHONES", value: "2", route: "#/system/phones" },
  { id: "c", label: "LOGS", value: "3", route: "#/system/logs" },
  { id: "d", label: "ADMIN", value: "4", route: "#/admin" },
  { id: "e", label: "INTAFACED", value: "5", route: "#/intafaced" },
  { id: "f", label: "TERM", value: "6", route: "#/terminal" },
  { id: "g", label: "MKT", value: "7", route: "#/markets" },
  { id: "h", label: "RISK", value: "8", route: "#/risk" },
  { id: "x", label: XSS_IMG, value: XSS_SCRIPT, meta: XSS_JS, route: XSS_JS },
];
const tkPrime = W.ticker.renderTickerHtml(rawItems, { static: true });
const tkTerminal = W.ticker.renderTickerHtml(rawItems, { static: true, edition: "terminal" });
const tkViewer = W.ticker.renderTickerHtml(rawItems, { static: true, viewer: true });
const fund = {
  mode: "MAINNET ARMED",
  portfolio: { nav: 250000, daily_pnl: 120, gross_leverage: 1.1 },
  cross_venue_matrix: { hl_funding_leaders: [{ coin: "BTC", ann: 0.14 }], spreads: [{ coin: "HYPE", long_venue: "binance", short_venue: "hyperliquid", ann_spread: 0.3 }] },
  intafaced_mm: { adapter_status: "live", ready_modules: 6, total_modules: 6 },
  investor_tearsheet: { ledger_lines: 271 },
};
const itemsPrime = W.ticker.buildTickerItems(fund).map(function (i) { return i.id; });
const itemsTerminal = W.ticker.buildTickerItems(fund, { edition: "terminal" }).map(function (i) { return i.id; });
const domTicker = load(paths.ticker, { document: { body: { dataset: { edition: "terminal" } } } }).ApexTicker;
const tkDom = domTicker.renderTickerHtml(rawItems, { static: true });

function fakeContainer() {
  const listeners = {};
  return {
    innerHTML: "",
    listeners: listeners,
    addEventListener(t, fn) { (listeners[t] = listeners[t] || []).push(fn); },
    removeEventListener() {},
    querySelector() { return null; },
  };
}
function clickRoute(opts, route) {
  const box = fakeContainer();
  const nav = [];
  const loc = { hash: "" };
  W.ticker.mountTicker(box, rawItems, Object.assign({ marquee: false, locationObj: loc, onNavigate: function (r) { nav.push(r); } }, opts));
  const node = { getAttribute(n) { return n === "data-wow-route" ? route : n === "href" ? route : null; }, parentNode: null };
  (box.listeners.click || []).forEach(function (fn) { fn({ target: node, preventDefault() {} }); });
  return { hash: loc.hash, nav: nav };
}
out.ticker = {
  exports: ["resolveEdition", "firewallRoute", "renderTickerHtml", "mountTicker", "buildTickerItems"].every(function (k) { return typeof W.ticker[k] === "function"; }),
  prime: tkPrime,
  terminal: tkTerminal,
  viewer: tkViewer,
  dom: tkDom,
  itemsPrime: itemsPrime,
  itemsTerminal: itemsTerminal,
  clickPrimeGolive: clickRoute({}, "#/treasury/golive"),
  clickTerminalGolive: clickRoute({ edition: "terminal" }, "#/treasury/golive"),
  clickTerminalTerm: clickRoute({ edition: "terminal" }, "#/terminal"),
  clickViewerLogs: clickRoute({ viewer: true }, "#/system/logs"),
  hostile: hostileTags(tkPrime).concat(hostileTags(tkTerminal)),
};

/* ---------------------------------------------------------------- 8. Venue hub */
const vhPayload = {
  summary: { total_venues: 4, live_data_feeds: 2, verified_adapter_venues: 3, live_execution_venues: 1, mainnet_armed: false },
  venues: [
    { id: "hyperliquid_mainnet", label: "Hyperliquid " + XSS_IMG, role: "Core perp", status_tone: "ok", headline_status: "LIVE", live_order_capable: true, deep_link: "#/treasury/golive", pipeline: { data_feed: { state: "LIVE" }, adapter_engine: { state: "READY" }, auth_custody: { state: "STAGED" }, execution_path: { state: "STAGED" } }, telemetry: { coins: 200, feed_fresh: true, feed_age_s: 3 } },
    { id: "binance_spot", label: "Binance spot", status_tone: "info", headline_status: "READY", live_order_capable: false, deep_link: "#/treasury/venues", pipeline: { data_feed: { state: "READY" } }, telemetry: { coins: 90, feed_fresh: false } },
    { id: "drift_protocol", label: "Drift " + XSS_SCRIPT, status_tone: "warn", headline_status: "HARD-BLOCKED", live_order_capable: false, pipeline: {}, telemetry: {} },
    { id: "mt5_demo", label: "MetaTrader 5 Demo", status_tone: "info", headline_status: "DEMO ONLY", live_order_capable: false, pipeline: {}, telemetry: {} },
  ],
};
const vhLive = W.venues.renderVenueHub(vhPayload, {});
const vhEmpty = W.venues.renderVenueHub({}, {});
const vhSim = W.venues.renderVenueHub(Object.assign({}, vhPayload, { data_origin: "offline_sample" }), {});
const vhStale = W.venues.renderVenueHub(Object.assign({}, vhPayload, { is_stale: true }), {});
const vhTerminal = W.venues.renderVenueHub(vhPayload, { edition: "terminal" });
const vhViewer = W.venues.renderVenueHub(vhPayload, { viewer: true, selectedId: "hyperliquid_mainnet" });
const vhBreach = W.venues.renderVenueHub({ summary: {}, venues: [{ id: "drift_protocol", label: "Drift", live_order_capable: true, pipeline: {}, telemetry: {} }] }, {});
const vhCompactPrime = W.venues.renderCompactVenueGrid(vhPayload, {});
const vhCompactTerminal = W.venues.renderCompactVenueGrid(vhPayload, {}, { edition: "terminal" });
const vhHost = { innerHTML: "", addEventListener() {}, removeEventListener() {} };
W.venues.mountVenueHub(vhHost, vhPayload, { edition: "terminal", viewer: true });
out.venues = {
  exports: ["renderVenueHub", "mountVenueHub", "renderCompactVenueGrid", "filterVenues"].every(function (k) { return typeof W.venues[k] === "function"; }),
  strip: stripOf(vhLive, "venues"),
  stripEmpty: stripOf(vhEmpty, "venues"),
  stripSim: stripOf(vhSim, "venues"),
  stripStale: stripOf(vhStale, "venues"),
  stripBreach: stripOf(vhBreach, "venues"),
  live: vhLive,
  terminal: vhTerminal,
  viewer: vhViewer,
  compactPrime: vhCompactPrime,
  compactTerminal: vhCompactTerminal,
  mounted: vhHost.innerHTML,
  hostile: hostileTags(vhLive),
};

/* ---------------------------------------------------------------- cross-cutting scans */
const everything = [arLive, arSearch, arEmpty, ckLive, ckEmpty, simCapital.html, simStress.html, simStrat.html, simEmpty.html, prLive, prEmpty, adLive, adViewer, adTerminal, adLocked, wsPrime, wsTerminal, wsViewer, portLive, portTerminal, instLive, tkPrime, tkTerminal, tkViewer, vhLive, vhTerminal, vhViewer, vhCompactPrime, vhCompactTerminal];
out.scan = {
  dataAct: everything.filter(function (h) { return h.indexOf("data-act") !== -1; }).length,
  scriptTags: everything.filter(function (h) { return /<script/i.test(h); }).length,
  externalUrls: everything.filter(function (h) { return /https?:\/\//i.test(h); }).length,
  terminalOwnerLinks: [adTerminal, wsTerminal, portTerminal, tkTerminal, tkDom, vhTerminal, vhCompactTerminal, vhHost.innerHTML].map(ownerLinks),
  viewerOwnerLinks: [adViewer, wsViewer, tkViewer, vhViewer].map(ownerLinks),
};
process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def out(tmp_path_factory):
    node = _node()
    harness = tmp_path_factory.mktemp("w40c") / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    paths = {k: str(v) for k, v in MODULES.items()}
    res = subprocess.run(
        [node, str(harness), json.dumps(paths)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert res.returncode == 0, f"node failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout)


def _no_bad_text(strip: str) -> None:
    text = re.sub(r"<[^>]*>", " ", strip)
    assert not re.search(r"NaN|undefined|\bnull\b|\[object|Infinity", text), text


def _is_strip(strip: str, strip_id: str) -> None:
    assert f'data-fos-strip="{strip_id}"' in strip, f"missing {strip_id} strip"
    assert 'class="fos-console fos-strip"' in strip
    assert 'class="fos-kpis fos-kpi-grid"' in strip
    assert strip.count('class="fos-kpi') >= 4
    _no_bad_text(strip)


# ------------------------------------------------------------------ 3. every global exists and renders its strip
def test_all_eight_globals_export_and_render_executive_strip(out):
    for name in ("arsenal", "cockpit", "sim", "predictions", "admin", "widgets", "ticker", "venues"):
        assert out[name]["exports"] is True, name

    _is_strip(out["arsenal"]["strip"], "arsenal")
    _is_strip(out["cockpit"]["strip"], "cockpit")
    _is_strip(out["sim"]["strip"], "sim-studio")
    _is_strip(out["predictions"]["strip"], "predictions")
    _is_strip(out["admin"]["strip"], "admin")
    _is_strip(out["widgets"]["stripPort"], "port-metrics")
    _is_strip(out["widgets"]["stripInstrument"], "instrument")
    _is_strip(out["venues"]["strip"], "venues")


def test_honest_empty_states_have_zero_nan_or_undefined(out):
    _is_strip(out["arsenal"]["stripEmpty"], "arsenal")
    _is_strip(out["cockpit"]["stripEmpty"], "cockpit")
    _is_strip(out["sim"]["stripEmpty"], "sim-studio")
    _is_strip(out["predictions"]["stripEmpty"], "predictions")
    _is_strip(out["admin"]["stripEmpty"], "admin")
    _is_strip(out["widgets"]["stripPortEmpty"], "port-metrics")
    _is_strip(out["venues"]["stripEmpty"], "venues")
    assert 'data-fos-empty="instrument"' in out["widgets"]["instEmpty"]
    for html in (out["arsenal"]["empty"], out["cockpit"]["empty"], out["predictions"]["empty"], out["sim"]["empty"]):
        assert not re.search(r"NaN|undefined|\[object Object\]", re.sub(r"<[^>]*>", " ", html))
    assert "Waiting for a portfolio risk snapshot" in out["cockpit"]["empty"]
    assert "No arsenal snapshot loaded yet" in out["arsenal"]["stripEmpty"]
    assert "No venue snapshot loaded yet" in out["venues"]["stripEmpty"]
    assert "UNMEASURED" in out["cockpit"]["stripEmpty"]


def test_empty_states_claim_no_verdict(out):
    """An empty payload is STANDBY / not-reported, never CURRENT, HARDENED, TAMPER ALERT or a crimson tone."""
    for key, strip in (
        ("arsenal", out["arsenal"]["stripEmpty"]),
        ("cockpit", out["cockpit"]["stripEmpty"]),
        ("predictions", out["predictions"]["stripEmpty"]),
        ("admin", out["admin"]["stripEmpty"]),
        ("venues", out["venues"]["stripEmpty"]),
        ("port", out["widgets"]["stripPortEmpty"]),
    ):
        assert ">STANDBY<" in strip, key
        assert ">CURRENT<" not in strip and "is-crit" not in strip, key
    ad = out["admin"]["stripEmpty"]
    assert "NOT REPORTED" in ad and "TAMPER ALERT" not in ad and "HARDENED" not in ad
    pr = out["predictions"]["stripEmpty"]
    assert "UNKNOWN" in pr and "CURRENT" not in pr
    vh = out["venues"]["stripEmpty"]
    assert "POLICY" in vh and "HELD" not in vh


def test_strip_content_is_data_driven(out):
    ar = out["arsenal"]["strip"]
    assert "Total engines" in ar and ">16<" in ar  # 15 frontier engines + 1 proven-core stack
    assert "SR 1.84" in ar  # certified comparison-matrix leader
    assert "All shown" in ar
    # searching "engine" keeps the 15 frontier engines and drops the proven-core stack row
    assert "Active: search" in out["arsenal"]["stripSearch"] and "15 shown" in out["arsenal"]["stripSearch"]
    assert "16 total" in out["arsenal"]["stripSearch"]

    ck = out["cockpit"]["strip"]
    assert "Executive" in ck and "FORWARD ACTIVE" in ck and "REAL-PC FORWARD" in ck and ">5<" in ck

    sim = out["sim"]["strip"]
    assert "SIMULATED" in sim and "Capital base" in sim and "Projected net carry" in sim
    assert "SIMULATION STUDIO · ZERO LIVE ORDERS" in out["sim"]["capital"]
    assert "FTX" in out["sim"]["stripStress"]

    pr = out["predictions"]["strip"]
    assert "Live actionable edges" in pr and ">1<" in pr  # one live, non-simulated, non-stale edge
    assert "1 / 3" in pr  # only Kalshi is a live feed: Weather is simulated, Polymarket is stale
    assert "1 simulated" in pr and "1 stale" in pr
    assert "Resolution-divergence risk" in pr and "1</span>" in pr
    assert "updated 30m ago" in pr

    ad = out["admin"]["strip"]
    assert "Active licensees" in ad and "$12,500" in ad and "seats 7 / 20" in ad
    assert "HARDENED" in ad and "VERIFIED" in ad and "OWNER ONLY" in ad

    vh = out["venues"]["strip"]
    assert "Venue readiness" in vh and "2 / 4" in vh and "HELD" in vh and "POLICY" in vh
    assert "Drift hard-blocked" in vh and "MT5 demo-only" in vh

    wp = out["widgets"]["stripPort"]
    assert "CAGR" in wp and "Sharpe" in wp and "Max DD" in wp and "Metrics measured" in wp
    wi = out["widgets"]["stripInstrument"]
    assert "Last" in wi and "24h change" in wi and "LICENSED" in wi


# ------------------------------------------------------------------ 4. XSS escaping
def test_hostile_inputs_are_escaped_everywhere(out):
    for name in ("arsenal", "cockpit", "sim", "predictions", "admin", "widgets", "ticker", "venues"):
        assert out[name].get("hostile", []) == [] or name == "arsenal", (name, out[name].get("hostile"))
    assert out["arsenal"]["hostileLive"] == []
    assert out["arsenal"]["hostileSearch"] == []
    assert out["scan"]["scriptTags"] == 0
    assert out["scan"]["externalUrls"] == 0
    # the hostile text is still shown, as inert escaped text
    assert "&lt;script&gt;" in out["arsenal"]["live"]
    assert "&lt;script&gt;" in out["predictions"]["live"]
    assert "&lt;img src=x onerror=alert(2)&gt;" in out["predictions"]["live"]
    assert "&lt;script&gt;" in out["admin"]["live"]
    assert "&lt;img" in out["venues"]["live"]
    assert 'href="javascript:' not in out["ticker"]["prime"].lower()
    assert "&lt;script&gt;" in out["ticker"]["prime"]


# ------------------------------------------------------------------ 5. viewer / terminal firewall
def test_viewer_and_terminal_never_emit_data_act_or_owner_links(out):
    assert out["scan"]["dataAct"] == 0
    assert all(links == [] for links in out["scan"]["terminalOwnerLinks"]), out["scan"]["terminalOwnerLinks"]
    assert all(links == [] for links in out["scan"]["viewerOwnerLinks"]), out["scan"]["viewerOwnerLinks"]
    assert "data-act" not in out["arsenal"]["mountedHtml"]
    assert "data-act" not in out["predictions"]["mounted"]
    assert "data-act" not in out["venues"]["mounted"]


def test_admin_console_fails_closed_for_viewers_terminal_and_non_owners(out):
    for key in ("viewer", "terminal", "locked"):
        html = out["admin"][key]
        assert 'data-acp="access-denied"' in html, key
        assert "data-fos-strip" not in html, key
        assert 'data-acp="tenant' not in html, key
    assert out["admin"]["secretLeak"] is False
    assert 'data-fos-strip="admin"' in out["admin"]["live"]


def test_pro_widgets_edition_aware_filtering(out):
    w = out["widgets"]
    ids_prime = set(re.findall(r'data-workspace-id="([^"]+)"', w["wsPrime"]))
    ids_terminal = set(re.findall(r'data-workspace-id="([^"]+)"', w["wsTerminal"]))
    ids_viewer = set(re.findall(r'data-workspace-id="([^"]+)"', w["wsViewer"]))
    assert {"executive", "pro_trader", "mm_arb_desk", "risk_officer", "family_office_lp"} <= ids_prime
    assert ids_terminal == {"pro_trader"}
    assert "mm_arb_desk" not in ids_viewer
    assert 'aria-selected="true"' in w["wsTerminal"] and 'data-fos-edition="terminal"' in w["wsTerminal"]
    assert "#/treasury/desk" not in w["wsTerminal"] and "#/risk" not in w["wsTerminal"]
    # fund-book widgets stay hidden markers inside the licensed terminal
    assert 'data-fos-firewall-hidden="port-metrics"' in w["portTerminal"] and "CAGR" not in w["portTerminal"]
    assert 'data-fos-firewall-hidden="monthly-heatmap"' in w["heatTerminal"] and "pw-heatmap" not in w["heatTerminal"]
    assert "pw-heatmap" in w["heatPrime"]
    # body[data-edition="terminal"] alone is enough (no opts needed)
    assert set(re.findall(r'data-workspace-id="([^"]+)"', w["domWsBar"])) == {"pro_trader"}
    assert 'data-fos-firewall-hidden="port-metrics"' in w["domPort"]
    # legacy hooks are untouched for the prime edition
    assert 'data-metric="cagr"' in w["portLive"] and "pw-port-grid" in w["portLive"]


# ------------------------------------------------------------------ 6. ticker edition firewall
def test_ticker_strips_internal_owner_routes_in_terminal_edition(out):
    tk = out["ticker"]
    prime_hrefs = set(re.findall(r'data-wow-route="([^"]+)"', tk["prime"]))
    assert "#/treasury/golive" in prime_hrefs and "#/system/phones" in prime_hrefs  # prime owner keeps its links
    assert "#/terminal" in prime_hrefs and "#/markets" in prime_hrefs

    for key in ("terminal", "dom"):
        hrefs = set(re.findall(r'data-wow-route="([^"]+)"', tk[key]))
        for route in OWNER_ROUTES:
            assert route not in tk[key], (key, route)
        assert hrefs == {"#/terminal", "#/markets/moving"}, (key, hrefs)
        assert 'data-wow-edition="terminal"' in tk[key]
        assert 'data-wow-ticker="1"' in tk[key]
        # de-linked items still render their telemetry as inert spans
        assert "GOLIVE" in tk[key] and "LOGS" in tk[key]

    viewer_hrefs = set(re.findall(r'data-wow-route="([^"]+)"', tk["viewer"]))
    assert not viewer_hrefs & set(OWNER_ROUTES)
    assert {"#/terminal", "#/markets", "#/risk"} <= viewer_hrefs

    assert "desk-mode" in tk["itemsPrime"] and "port-nav" in tk["itemsPrime"] and "intafaced-mm" in tk["itemsPrime"]
    for hidden in ("desk-mode", "port-nav", "port-pnl", "port-lev", "intafaced-mm", "security-ledger"):
        assert hidden not in tk["itemsTerminal"], hidden
    assert any(i.startswith("carry-") for i in tk["itemsTerminal"]) and "arb-best" in tk["itemsTerminal"]


def test_ticker_click_navigation_is_firewalled(out):
    tk = out["ticker"]
    assert tk["clickPrimeGolive"]["hash"] == "#/treasury/golive"
    assert tk["clickTerminalGolive"] == {"hash": "", "nav": []}
    assert tk["clickTerminalTerm"]["hash"] == "#/terminal"
    assert tk["clickViewerLogs"] == {"hash": "", "nav": []}


# ------------------------------------------------------------------ 7. simulated / stale hygiene
def test_simulated_and_stale_render_calm_pills_never_crit(out):
    def crit(html: str) -> bool:
        return "is-crit" in html or "fos-crit" in html

    cases = [
        (out["arsenal"]["stripSim"], "SIMULATED"),
        (out["arsenal"]["stripStale"], "STALE"),
        (out["cockpit"]["stripSim"], "SIMULATED"),
        (out["predictions"]["stripSim"], "SIMULATED"),
        (out["predictions"]["stripStale"], "STALE"),
        (out["admin"]["stripDemo"], "SIMULATED"),
        (out["widgets"]["stripPortSim"], "SIMULATED"),
        (out["widgets"]["stripPortStale"], "STALE"),
        (out["widgets"]["stripInstrumentSim"], "SIMULATED"),
        (out["widgets"]["stripInstrumentStale"], "STALE"),
        (out["venues"]["stripSim"], "SIMULATED"),
        (out["venues"]["stripStale"], "STALE"),
    ]
    for strip, label in cases:
        assert f">{label}<" in strip, (label, strip[:240])
        assert not crit(strip), strip
        _no_bad_text(strip)

    # Admin demo sample with a failed chain and 5 anomalies is a warning, never a crimson CRIT
    assert "UNVERIFIED SAMPLE" in out["admin"]["stripDemo"]
    # A simulated engine row and a stale engine row never render the crimson "pill bad" tone
    pr = out["predictions"]["live"]
    assert " · SIMULATED" in pr and " · STALE" in pr
    assert 'class="pill bad"' not in re.search(r'data-pr-engine-card="weather_markets".*?</article>', pr, re.S).group(0)
    assert 'class="pill bad"' not in re.search(r'data-pr-engine-card="polymarket_feed".*?</article>', pr, re.S).group(0)
    # Simulated brief with grade D softens to warn, not bad
    assert "grade-d warn" in out["cockpit"]["sim"] and "grade-d bad" not in out["cockpit"]["sim"]
    # Drift / MT5 guards still raise a hard CRIT when a blocked venue is ever order-capable
    assert "BREACH" in out["venues"]["stripBreach"] and "is-crit" in out["venues"]["stripBreach"]


# ------------------------------------------------------------------ 8. progressive disclosure drawers
def test_dense_tables_fold_into_deep_drawers_with_counts(out):
    ar = out["arsenal"]
    assert re.search(r'<details class="fos-deep-drawer" data-fos-drawer="arsenal-table">', ar["live"])
    assert "16 of 16 rows" in ar["live"]
    # auto-opens when the operator searches / filters; legacy hooks stay in the markup
    assert re.search(r'<details class="fos-deep-drawer" data-fos-drawer="arsenal-table" open>', ar["search"])
    assert ar["rowHooks"] == 16
    assert 'data-ar-section="prime-stack"' in ar["live"] and 'data-fos-drawer="prime-stack"' in ar["live"]
    assert 'data-ar-search="1"' in ar["live"] and 'data-ar-cat="ALL"' in ar["live"]

    pr = out["predictions"]
    for drawer in ("stack-performance", "live-engines", "correlation"):
        assert f'data-fos-drawer="{drawer}"' in pr["live"], drawer
    assert "3 engines" in pr["live"] and "2 sleeves" in pr["live"]
    assert re.search(r'data-fos-drawer="live-engines" open>', pr["search"])  # search hits the Kalshi engine
    assert not re.search(r'data-fos-drawer="live-engines" open>', pr["live"])
    assert 'data-pr="predictions"' in pr["live"] and 'data-pr-pred-id="p1"' in pr["live"]

    ad = out["admin"]
    assert 'data-fos-drawer="sessions"' in ad["live"] and 'data-fos-drawer="security"' in ad["live"]
    assert "1 sessions" in ad["live"] and "0 alerts · 1 entries" in ad["live"]
    assert not re.search(r'data-fos-drawer="security" open>', ad["live"])
    assert re.search(r'data-fos-drawer="security" open>', ad["attention"])  # failed chain auto-opens
    assert re.search(r'data-fos-drawer="sessions" open>', ad["filter"])  # active search auto-opens
    assert 'data-acp="live-sessions"' in ad["live"] and 'data-acp="audit-chain-panel"' in ad["live"]

    sim = out["sim"]
    assert 'data-fos-drawer="stress-matrix"' in sim["stress"] and "1 crises" in sim["stress"]
    assert 'data-stress-output="1"' in sim["stress"] and "sim-table" in sim["stress"]
    assert 'data-strat-output="1"' in sim["strat"] and 'data-strategy-id="s1"' in sim["strat"]

    ck = out["cockpit"]["live"]
    assert 'data-fos-drawer="brief-bullets"' in ck and "3 reasons" in ck
    assert "<summary>Explain every metric</summary>" in ck and "<details" in ck
    assert out["cockpit"]["compactHasStrip"] is False  # the compact Home card stays uncluttered
