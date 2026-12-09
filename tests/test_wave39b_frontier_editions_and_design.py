"""Wave 39-B (Pure Lane A) tests: APEX Frontier Command OS design layer, 3-Edition Studio and
Kinetic Alert Triage HUD.

Covers the three new static/v2 modules:
  - apex/app/static/v2/frontier_os.css   (design system: tokens, editions, motion, mobile)
  - apex/app/static/v2/edition_studio.js (window.ApexEditionStudio)
  - apex/app/static/v2/alert_triage.js   (window.ApexAlertTriage)

JS is executed in a Node `vm` sandbox (no browser, no network). Every render is checked for
escaping, honest empty states, viewer isolation and the APEX TERMINAL IP firewall.
"""
from __future__ import annotations

import copy
import json
import math
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from apex import security_audit as SA
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "apex" / "app" / "static" / "v2"
CSS = V2 / "frontier_os.css"
STUDIO = V2 / "edition_studio.js"
TRIAGE = V2 / "alert_triage.js"
NEW_FILES = (
    "apex/app/static/v2/frontier_os.css",
    "apex/app/static/v2/edition_studio.js",
    "apex/app/static/v2/alert_triage.js",
    "tests/test_wave39b_frontier_editions_and_design.py",
)

NODE = shutil.which("node")

VENUES_14 = (
    ("evm_flash_mev", 1), ("solana_jito_kamino", 1), ("sui_atomic_ptb", 1), ("hyperevm_atomic", 1),
    ("bybit_v5", 2), ("okx_v5", 2), ("hyperliquid", 2), ("binance_usdm", 2), ("coinbase_adv", 2),
    ("deribit", 3), ("ibkr", 3), ("upbit", 3), ("polymarket_kalshi", 3), ("defi_yield_rails", 3),
)

XSS = '<script>alert(1)</script><img src=x onerror=alert(1)>'


def _full_payload() -> dict[str, Any]:
    venues = [
        {"venue_id": vid, "display_name": vid.replace("_", " ").title(), "tier": tier, "status": "ACTIVE", "public_api_probe": "PASS"}
        for vid, tier in VENUES_14
    ]
    venues.append({"venue_id": "drift", "display_name": "Drift Protocol", "tier": None, "status": "HARD_BLOCKED", "public_api_probe": "REFUSED_HARD_BLOCKED"})
    return {
        "stream": {
            "mids": {"mainnet": {"BTC": 97000.0, "ETH": 3400.0, "SOL": 180.0, "HYPE": 31.5}},
            "movers24": {"up": [{"coin": "HYPE", "ch": 0.052, "px": 31.5}], "down": []},
        },
        "intel_workbench": {
            "mm_quoting": {
                "status": "OK", "available": True, "toxicity_regime": "BENIGN", "three_plane_isolated": True,
                "quoted_markets": 4, "market_count": 4, "net_edge_bps": 2.35,
                "markets": [{"symbol": "BTC", "venue": "hyperliquid"}],
            },
            "sor": {"status": "OK", "available": True, "avg_sor_savings_bp": 3.4},
            "tca": {
                "status": "OK", "available": True, "total_is_bp": 3.1, "delay_bp": 0.4, "spread_impact_bp": 1.6,
                "fee_bp": 1.1, "maker_fill_ratio_pct": 62.0, "avg_markout_30s_bp": -1.2, "fill_count": 120,
                "venues": [{"venue": "hyperliquid", "fill_count": 80, "total_is_bp": 2.8, "best_exec_grade": "A"}],
            },
            "funding_basis": {"available": True, "top_opps": [{"symbol": "BTC", "net_apr_pct": 11.2, "eligible": True}]},
            "liq_squeeze": {"available": True, "long_cascade_count": 0, "imminent_squeeze_count": 0},
            "regime": {"available": True, "regime": "TREND", "vol_ratio": 1.1, "fail_closed": False},
            "intel_summary": {
                "multi_venue_golive_connector": {
                    "summary": {"active_venues_count": 14, "public_api_endpoints_passed": 16, "public_api_endpoints_total": 16},
                    "venues": venues,
                },
                "composable_pod_stack": {"available": True, "comparison": {"fee_spread_reduction_pct": "67.30"}},
                "master_desks_board": {
                    "usd_rate_map": {
                        "feed_backed": True, "cheapest_borrow_venue": "cboe_spx", "cheapest_borrow_instrument": "SPX_BOX_3m",
                        "cheapest_borrow_apr_pct": 4.05,
                        "rows": [
                            {"venue": "cboe_spx", "instrument": "SPX_BOX_3m", "tenor": "3m", "borrow_apr_pct": 4.05, "lend_carry_apr_pct": None},
                            {"venue": "aave_v3", "instrument": "USDC", "tenor": "overnight", "borrow_apr_pct": 5.6, "lend_carry_apr_pct": 4.1},
                        ],
                    },
                },
            },
        },
    }


def _malicious_payload() -> dict[str, Any]:
    p = _full_payload()
    iw = p["intel_workbench"]
    iw["mm_quoting"]["toxicity_regime"] = XSS
    iw["mm_quoting"]["markets"] = [{"symbol": XSS, "venue": XSS}]
    iw["tca"]["venues"][0]["venue"] = XSS
    iw["tca"]["venues"][0]["best_exec_grade"] = '"><b>'
    iw["funding_basis"]["top_opps"][0]["symbol"] = XSS
    iw["regime"]["regime"] = XSS
    conn = iw["intel_summary"]["multi_venue_golive_connector"]
    conn["venues"][0]["display_name"] = XSS
    conn["venues"][0]["public_api_probe"] = XSS
    conn["venues"][1]["venue_id"] = 'javascript:alert(1)'
    rm = iw["intel_summary"]["master_desks_board"]["usd_rate_map"]
    rm["cheapest_borrow_venue"] = XSS
    rm["rows"][0]["venue"] = XSS
    rm["rows"][0]["instrument"] = 'onerror=alert(1)'
    p["stream"]["movers24"]["up"][0]["coin"] = XSS
    return p


def _triage_overview() -> dict[str, Any]:
    stale = [
        {"id": f"feed:{i:02d}", "label": f"Snapshot feed {i}", "age_s": 3600 + i, "ttl_s": 900, "source": f"state/feed_{i}.json"}
        for i in range(2)
    ]
    return {
        "alert_triage": {
            "actionable_live": [
                {"id": "flag:testnet01", "kind": "limit", "level": "bad", "runner": "stack_omni/testnet", "text": "FLATTEN is in force on stack_omni/testnet", "age_s": 40},
                {"id": "mainnet:halt01", "kind": "limit", "severity": "critical", "scope": "live", "text": "Mainnet drawdown limit reached", "age_s": 12, "route": "#/risk/limits"},
                {"id": "stale:inlive", "kind": "health", "level": "warn", "text": "Old snapshot", "stale": True, "age_s": 7200, "ttl_s": 600},
            ],
            "stale_feeds": stale,
            "simulated_fixtures": [
                {"id": "sim:01", "text": "SIMULATED liquidation cascade drill", "simulated": True, "source": "tests/fixtures"},
                {"id": "sim:02", "text": "stress fixture: exchange outage", "simulated": True},
                {"id": "sim:03", "text": "SIMULATED oracle depeg", "simulated": True},
            ],
            "actionable_live_count": 2,
            "stale_feed_count": 11,
            "simulated_fixture_count": 3,
        }
    }


NODE_DRIVER = r"""
const fs = require("fs");
const vm = require("vm");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const studioSrc = fs.readFileSync(process.argv[1], "utf8");
const triageSrc = fs.readFileSync(process.argv[2], "utf8");

function makeCtx(extra) {
  const ctx = Object.assign({ console }, extra || {});
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.runInNewContext(studioSrc, ctx);
  vm.runInNewContext(triageSrc, ctx);
  return ctx;
}

const ctx = makeCtx();
const S = ctx.ApexEditionStudio;
const A = ctx.ApexAlertTriage;
const full = input.full;
const mal = input.malicious;
const out = { studio: {}, triage: {} };

/* ---------------- studio */
const so = out.studio;
so.version = S.VERSION;
so.editionIds = Array.from(S.EDITION_IDS);
so.editions = JSON.parse(JSON.stringify(S.EDITIONS));
so.terminalAllowed = Array.from(S.TERMINAL_ALLOWED_ROUTES);
so.viewerDenied = Array.from(S.VIEWER_DENIED_ROUTES);
so.normalize = [
  S.normalizeEdition(undefined), S.normalizeEdition("terminal"), S.normalizeEdition(" INTAFACED "),
  S.normalizeEdition("bogus"), S.normalizeEdition("bogus", { viewer: true }), S.normalizeEdition("intafaced", { viewer: true }),
  S.normalizeEdition("prime", { viewer: true }), S.normalizeEdition(null, { viewer: true }),
];
so.nav = {};
for (const ed of ["prime", "intafaced", "terminal"]) {
  so.nav[ed] = { owner: S.getEditionNav(ed, { viewer: false }), viewer: S.getEditionNav(ed, { viewer: true }) };
}
so.routes = {
  termAdmin: S.isRouteAllowed("terminal", "#/admin"),
  termLogs: S.isRouteAllowed("terminal", "#/system/logs"),
  termStacks: S.isRouteAllowed("terminal", "#/strategies/stacks"),
  termGolive: S.isRouteAllowed("terminal", "#/treasury/golive"),
  termTrade: S.isRouteAllowed("terminal", "#/trade/positions"),
  termLicensedAlgos: S.isRouteAllowed("terminal", "#/licensed/algos"),
  termTerminal: S.isRouteAllowed("terminal", "#/terminal"),
  termPrefixTrick: S.isRouteAllowed("terminal", "#/terminalx"),
  viewerAdmin: S.isRouteAllowed("prime", "#/admin", { viewer: true }),
  viewerPhones: S.isRouteAllowed("prime", "#/system/phones", { viewer: true }),
  viewerHome: S.isRouteAllowed("prime", "#/home", { viewer: true }),
  ownerAdmin: S.isRouteAllowed("prime", "#/admin"),
  jsUri: S.isRouteAllowed("prime", "javascript:alert(1)"),
  resolveTerm: S.resolveRoute("terminal", "#/admin"),
  resolveViewer: S.resolveRoute("intafaced", "#/home", { viewer: true }),
};
so.switchOwner = S.renderEditionSwitcherHtml("intafaced", {});
so.switchViewer = S.renderEditionSwitcherHtml("intafaced", { viewer: true });
so.switchCompact = S.renderEditionSwitcherHtml("terminal", { compact: true });
so.ribbon = {
  primeHome: S.renderPageGuideBannerHtml("home", null, "prime", {}),
  primeHomeViewer: S.renderPageGuideBannerHtml("home", null, "prime", { viewer: true }),
  viewerAdmin: S.renderPageGuideBannerHtml("admin", null, "prime", { viewer: true }),
  termStacks: S.renderPageGuideBannerHtml("strategies", "stacks", "terminal", {}),
  termAlgos: S.renderPageGuideBannerHtml("licensed", "algos", "terminal", {}),
  intafaced: S.renderPageGuideBannerHtml("intafaced", null, "intafaced", {}),
  xss: S.renderPageGuideBannerHtml("<script>alert(1)</script>", "\"><img>", "prime", {}),
};
so.lens = S.renderPrimeLensBarHtml("alpha", { alpha: "+1.30 OOS SR", golive: "<b>x</b>" });
so.lensDefault = S.renderPrimeLensBarHtml("nope", null);
so.lensBlocksAll = S.lensBlocks("all");
so.intafacedFull = S.renderIntafacedDeskHtml(full, { mm: { symbol: "BTC", half_spread_bps: 4, skew_pct: 60, size_usd: 20000, gamma: 0.3 } });
so.intafacedEmpty = S.renderIntafacedDeskHtml({}, {});
so.intafacedNull = S.renderIntafacedDeskHtml(null, null);
so.intafacedViewer = S.renderIntafacedDeskHtml(full, { viewer: true });
so.intafacedMal = S.renderIntafacedDeskHtml(mal, {});
const breach = JSON.parse(JSON.stringify(full));
breach.intel_workbench.mm_quoting.three_plane_isolated = false;
so.intafacedBreach = S.renderIntafacedDeskHtml(breach, {});
so.terminalFull = S.renderLicensedTerminalHtml(full, { algo: { algo: "vwap", notional_usd: 2500000, urgency: "passive", horizon: "4h", asset: "ETH" }, aum: { aum_usd: 50000000, turnover_x: 12 } });
so.terminalEmpty = S.renderLicensedTerminalHtml({}, {});
so.terminalViewer = S.renderLicensedTerminalHtml(full, { viewer: true });
so.terminalMal = S.renderLicensedTerminalHtml(mal, { algo: { algo: "<script>", asset: "<img>", horizon: "javascript:", urgency: "\"" } });
so.mmCase = S.computeMmQuote({ symbol: "BTC", half_spread_bps: 4, skew_pct: 60, size_usd: 20000, gamma: 0.3 }, full);
so.mmCap = S.computeMmQuote({ symbol: "HYPE", half_spread_bps: 2, skew_pct: 100, size_usd: 50000, gamma: 1 }, {});
so.mmClamp = S.computeMmQuote({ symbol: "DOGE", half_spread_bps: "abc", skew_pct: 500, size_usd: -5, gamma: NaN }, {});
so.algoPlans = {};
for (const a of S.ALGOS) {
  for (const h of ["15m", "1h", "4h", "1d"]) {
    so.algoPlans[a.id + "_" + h] = S.computeAlgoPlan({ algo: a.id, notional_usd: 1000000, urgency: "balanced", horizon: h, asset: "BTC" });
  }
}
so.algoHuge = S.computeAlgoPlan({ algo: "twap", notional_usd: 25000000, urgency: "aggressive", horizon: "15m", asset: "HYPE" });
so.algoClamp = S.computeAlgoPlan({ algo: "zzz", notional_usd: 1e12, urgency: "?", horizon: "9y", asset: "XRP" });
so.aumLive = S.computeAumSavings({ aum_usd: 50000000, turnover_x: 12 }, full);
so.aumEmpty = S.computeAumSavings({ aum_usd: 1000000, turnover_x: 12 }, {});

/* bindInteractiveControls against a minimal fake DOM */
function fakeNode(attrs) {
  const a = Object.assign({}, attrs || {});
  return {
    attrs: a, innerHTML: "", textContent: "", value: a.value || "", parentNode: null,
    classList: { set: new Set(), toggle(c, on) { on ? this.set.add(c) : this.set.delete(c); }, add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); } },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(a, k) ? a[k] : null; },
    setAttribute(k, v) { a[k] = String(v); },
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(a, k); },
    get offsetWidth() { return 0; },
  };
}
const rootEl = fakeNode({});
const listeners = {};
rootEl.addEventListener = (t, fn) => { listeners[t] = fn; };
rootEl.removeEventListener = (t) => { delete listeners[t]; };
const mmOut = fakeNode({ "data-fos-mm-output": "1" });
const algoOut = fakeNode({ "data-fos-algo-output": "1" });
const aumOut = fakeNode({ "data-fos-aum-output": "1" });
const edBtns = ["prime", "intafaced", "terminal"].map((e) => fakeNode({ "data-set-edition": e, "aria-pressed": "false" }));
const skewReadout = fakeNode({ "data-fos-readout": "mm:skew_pct" });
const table = {
  "[data-fos-mm-output]": [mmOut], "[data-fos-algo-output]": [algoOut], "[data-fos-aum-output]": [aumOut],
  "[data-set-edition]": edBtns, '[data-fos-readout="mm:skew_pct"]': [skewReadout],
};
rootEl.querySelectorAll = (sel) => table[sel] || [];
const events = [];
const state = { payload: full };
const unbind = S.bindInteractiveControls(rootEl, state, (kind, st) => events.push(kind));
const edTarget = fakeNode({ "data-set-edition": "terminal" });
edTarget.parentNode = rootEl;
listeners.click({ target: edTarget });
const skewInput = fakeNode({ "data-mm-control": "skew_pct", value: "40" });
skewInput.value = "40";
listeners.input({ target: skewInput });
const algoBtn = fakeNode({ "data-algo-control": "algo", "data-value": "iceberg" });
listeners.click({ target: algoBtn });
const presetBtn = fakeNode({ "data-aum-preset": "250000000", "data-aum-control": "aum_usd", "data-value": "250000000" });
listeners.click({ target: presetBtn });
const lensBtn = fakeNode({ "data-fos-lens": "desks" });
listeners.click({ target: lensBtn });
so.bind = {
  edition: state.edition, events, skew: state.mm.skew_pct, algo: state.algo.algo, aum: state.aum.aum_usd, lens: state.lens,
  mmOutHasLadder: mmOut.innerHTML.indexOf("data-fos-mm-ladder") >= 0, algoOutHasSvg: algoOut.innerHTML.indexOf("data-fos-schedule-svg") >= 0,
  aumOutLen: aumOut.innerHTML.length, skewReadout: skewReadout.textContent,
  edPressed: edBtns.map((b) => b.getAttribute("aria-pressed")),
};
unbind();
so.bind.unbound = Object.keys(listeners).length;
const vState = { viewer: true };
S.bindInteractiveControls(rootEl, vState, null);
const intaTarget = fakeNode({ "data-set-edition": "intafaced" });
listeners.click({ target: intaTarget });
so.bind.viewerEdition = vState.edition;

/* ---------------- triage */
const to = out.triage;
to.version = A.VERSION;
const tri = A.buildTriageFromPayload(input.triageOverview, null, "live");
to.tri = tri;
to.triTestnet = A.buildTriageFromPayload(input.triageOverview, null, "testnet");
to.hudOwner = A.renderCommandHudBarHtml(tri, "prime", { nowMs: 1796000000000, connection: "live" });
to.hudTerminal = A.renderCommandHudBarHtml(tri, "terminal", { nowMs: 1796000000000 });
to.drawerLive = A.renderAlertTriageDrawerHtml(tri, { activeTab: "live" });
to.drawerStaleOwner = A.renderAlertTriageDrawerHtml(tri, { activeTab: "stale" });
to.drawerStaleViewer = A.renderAlertTriageDrawerHtml(tri, { activeTab: "stale", viewer: true });
to.drawerStaleTerminal = A.renderAlertTriageDrawerHtml(tri, { activeTab: "stale", edition: "terminal" });
to.drawerSimOwner = A.renderAlertTriageDrawerHtml(tri, { activeTab: "sim" });
to.drawerSimTerminal = A.renderAlertTriageDrawerHtml(tri, { activeTab: "sim", edition: "terminal" });
to.drawerLiveViewer = A.renderAlertTriageDrawerHtml(tri, { activeTab: "live", viewer: true });
const clean = A.buildTriageFromPayload({}, { alerts: [] }, "live");
to.clean = clean;
to.hudClean = A.renderCommandHudBarHtml(clean, "prime", { nowMs: 1796000000000 });
to.drawerClean = A.renderAlertTriageDrawerHtml(clean, {});
to.garbage = A.buildTriageFromPayload("x", 5, null);
to.hudGarbage = A.renderCommandHudBarHtml(null, undefined, undefined);
to.drawerGarbage = A.renderAlertTriageDrawerHtml(undefined, { activeTab: "<script>" });
const fb = A.buildTriageFromPayload({ alerts: [{ id: "health:abc123", kind: "health", level: "bad", text: "Fund tick loop late" }] }, {
  alerts: [
    { id: "flag:t1", kind: "limit", level: "bad", runner: "stack_omni/testnet", text: "FLATTEN is in force on stack_omni/testnet" },
    { id: "notice:s1", kind: "notice", level: "info", text: "SIMULATED venue outage drill" },
    { id: "health:old", kind: "health", level: "warn", text: "Old status", age_s: 5000, ttl_s: 600 },
    { id: "health:abc123", kind: "health", level: "bad", text: "Fund tick loop late" },
  ],
}, "live");
to.fallback = fb;
const xssTri = A.buildTriageFromPayload({ alert_triage: { actionable_live: [{ id: "<img src=x onerror=alert(1)>", text: input.xss, route: "javascript:alert(1)", scope: "market", level: "bad" }], stale_feeds: [{ label: input.xss, age_s: "NaN", ttl_s: null }], simulated_fixtures: [{ text: input.xss }] } }, null, "live");
to.xssHud = A.renderCommandHudBarHtml(xssTri, { id: "prime", name: input.xss }, { nowMs: 1796000000000 });
to.xssDrawers = ["live", "stale", "sim"].map((t) => A.renderAlertTriageDrawerHtml(xssTri, { activeTab: t }));
to.xssIds = xssTri.actionable_live.map((a) => a.id);

/* toast gate (fresh context, with a fake sessionStorage) */
const store = {};
const tctx = makeCtx({ sessionStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; } } });
const T = tctx.ApexAlertTriage;
const seen = new Set();
const g = {};
g.testnetOnLive = T.shouldToastAlert({ id: "flag:tn1", kind: "limit", level: "bad", runner: "stack_omni/testnet", text: "FLATTEN is in force on stack_omni/testnet" }, "live", seen);
g.testnetOnPaper = T.shouldToastAlert({ id: "flag:tn1", kind: "limit", level: "bad", runner: "stack_omni/testnet", text: "FLATTEN is in force on stack_omni/testnet" }, "paper", seen);
g.testnetOnTestnet = T.shouldToastAlert({ id: "flag:tn2", kind: "limit", level: "bad", runner: "stack_omni/testnet", text: "FLATTEN is in force on stack_omni/testnet" }, "testnet", seen);
g.staleAlert = T.shouldToastAlert({ id: "health:st1", kind: "health", level: "bad", text: "Fund tick late", stale: true }, "live", seen);
g.agedAlert = T.shouldToastAlert({ id: "health:st2", kind: "health", level: "bad", text: "Fund tick late", age_s: 4000, ttl_s: 600 }, "live", seen);
g.simAlert = T.shouldToastAlert({ id: "notice:sim1", kind: "notice", text: "SIMULATED exchange outage" }, "live", seen);
g.mainnetFirst = T.shouldToastAlert({ id: "flag:mn1", kind: "limit", level: "bad", runner: "mainnet", text: "HALT is in force on mainnet" }, "live", seen);
g.mainnetRepeat = T.shouldToastAlert({ id: "flag:mn1", kind: "limit", level: "bad", runner: "mainnet", text: "HALT is in force on mainnet" }, "live", seen);
g.mainnetOnTestnetView = T.shouldToastAlert({ id: "flag:mn2", kind: "limit", level: "bad", runner: "mainnet", text: "HALT is in force on mainnet" }, "testnet", seen);
g.systemAlert = T.shouldToastAlert({ id: "health:sys1", kind: "health", level: "bad", text: "Engine snapshot failed" }, "live", seen);
g.lowercaseSimMention = T.shouldToastAlert({ id: "flag:mn3", kind: "limit", level: "bad", runner: "mainnet", text: "mainnet fill differs from the simulated quote" }, "live", seen);
g.reconnectNewSet = T.shouldToastAlert({ id: "flag:mn1", kind: "limit", level: "bad", runner: "mainnet", text: "HALT is in force on mainnet" }, "live", new Set());
g.nullAlert = T.shouldToastAlert(null, "live", seen);
g.stored = store[T.SEEN_KEY] || null;
T.resetSeenAlerts();
g.afterReset = T.shouldToastAlert({ id: "flag:mn1", kind: "limit", level: "bad", runner: "mainnet", text: "HALT is in force on mainnet" }, "live", new Set());
const bctx = { console };
bctx.window = bctx;
bctx.globalThis = bctx;
Object.defineProperty(bctx, "sessionStorage", { get() { throw new Error("blocked"); } });
vm.runInNewContext(triageSrc, bctx);
g.blockedStorage = bctx.ApexAlertTriage.shouldToastAlert({ id: "flag:b1", kind: "health", level: "bad", text: "x" }, "live", new Set());
g.blockedStorageRepeat = bctx.ApexAlertTriage.shouldToastAlert({ id: "flag:b1", kind: "health", level: "bad", text: "x" }, "live", new Set());
to.gate = g;

/* kinetic scope: reduced motion draws one static frame; full motion starts a RAF loop */
function fakeCanvas() {
  const calls = { stroke: 0, clear: 0, lineTo: 0 };
  const c2d = { clearRect() { calls.clear++; }, beginPath() {}, moveTo() {}, lineTo() { calls.lineTo++; }, stroke() { calls.stroke++; }, setTransform() {}, lineWidth: 1, strokeStyle: "", globalAlpha: 1 };
  return { calls, el: { isConnected: true, width: 140, height: 28, getAttribute: (k) => (k === "width" ? "140" : k === "height" ? "28" : null), getContext: () => c2d } };
}
let rafCount = 0;
const reducedCtx = makeCtx({ matchMedia: () => ({ matches: true, addEventListener() {} }), requestAnimationFrame: () => { rafCount++; return rafCount; }, cancelAnimationFrame() {}, document: { hidden: false, addEventListener() {}, removeEventListener() {} } });
const rc = fakeCanvas();
const rctl = reducedCtx.ApexAlertTriage.mountKineticScope(rc.el);
const strokesBefore = rc.calls.stroke;
reducedCtx.ApexAlertTriage.pushLiveTick({ priceDeltaPct: 0.02, activeCount: 12, latencyMs: 40 });
const k = { reducedRunning: rctl.isRunning(), reducedRaf: rafCount, reducedRedrawOnTick: rc.calls.stroke > strokesBefore, reducedFlag: rctl.isReducedMotion() };
let rafCount2 = 0;
const motionCtx = makeCtx({ matchMedia: () => ({ matches: false, addEventListener() {} }), requestAnimationFrame: () => { rafCount2++; return rafCount2; }, cancelAnimationFrame() {}, document: { hidden: false, addEventListener() {}, removeEventListener() {} } });
const mc = fakeCanvas();
const mctl = motionCtx.ApexAlertTriage.mountKineticScope(mc.el);
k.motionRunning = mctl.isRunning();
k.motionRaf = rafCount2;
k.sameController = motionCtx.ApexAlertTriage.mountKineticScope(mc.el) === mctl;
mctl.destroy();
k.destroyedRunning = mctl.isRunning();
k.inert = A.mountKineticScope(null).isRunning();
const base = Date.now();
for (let i = 0; i < 30; i++) A.pushLiveTick({ priceDeltaPct: (i % 5) * 0.01, activeCount: i, latencyMs: 20 + i, atMs: base + i * 1000 });
k.tickRate = A.getTickRate(base + 30000);
k.tickRateLater = A.getTickRate(base + 200000);
k.badTick = A.pushLiveTick({ priceDeltaPct: "NaN", activeCount: undefined, latencyMs: Infinity });
to.scope = k;

process.stdout.write(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def vm_out() -> dict[str, Any]:
    assert NODE, "Node.js is required for the JS VM verification"
    stdin = {
        "full": _full_payload(),
        "malicious": _malicious_payload(),
        "triageOverview": _triage_overview(),
        "xss": XSS,
    }
    res = subprocess.run(
        [NODE, "-e", NODE_DRIVER, str(STUDIO), str(TRIAGE)],
        input=json.dumps(stdin),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert res.returncode == 0, res.stderr[-4000:]
    return json.loads(res.stdout)


def _hrefs(html: str) -> list[str]:
    return re.findall(r'href="([^"]*)"', html)


def _no_bad_tokens(html: str) -> None:
    for tok in ("NaN", "undefined", "Infinity", "[object Object]"):
        assert tok not in html, f"{tok!r} leaked into rendered HTML"


def _no_injection(html: str) -> None:
    low = html.lower()
    assert "<script" not in low
    assert "<img" not in low
    assert not re.search(r"<[^>]*\son[a-z]+\s*=", html), "inline handler attribute injected"
    assert not re.search(r'href\s*=\s*"[^"]*javascript:', low), "javascript: URI in href"


# ------------------------------------------------------------------ 1. Syntax & static integrity
def test_node_check_passes_on_both_modules():
    assert NODE, "Node.js is required"
    for path in (STUDIO, TRIAGE):
        res = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("path", [STUDIO, TRIAGE], ids=["edition_studio", "alert_triage"])
def test_js_static_security_invariants(path: Path):
    src = path.read_text(encoding="utf-8")
    assert '"use strict";' in src
    assert src.lstrip().startswith("/*") and "(function (root) {" in src
    assert re.search(r"https?://", src) is None, "external URL in JS"
    for banned in ("eval(", "new Function", "document.write", "innerHTML =", "localStorage", "fetch(", "XMLHttpRequest", "WebSocket", "EventSource", "import(", "setInterval("):
        if banned == "innerHTML =" and path == STUDIO:
            continue  # the studio writes its own escaped renders back into output wells
        assert banned not in src, f"{banned} found in {path.name}"
    assert re.search(r"""['"`]\s*javascript:""", src, re.IGNORECASE) is None
    # No inline DOM handler attributes inside any HTML string the module renders.
    assert re.search(r"""\son(?:click|change|input|load|error|mouseover|focus|blur|submit|keydown|keyup)\s*=(?!=)\s*\\?["']""", src, re.IGNORECASE) is None
    assert "esc(" in src
    assert 'VERSION = "26.10.1"' in src


def test_studio_never_renders_data_act_and_triage_only_health_refresh():
    studio = STUDIO.read_text(encoding="utf-8")
    triage = TRIAGE.read_text(encoding="utf-8")
    assert "data-act=" not in studio
    acts = re.findall(r'data-act="([^"]+)"', triage)
    assert acts == ["health.refresh"], acts


# ------------------------------------------------------------------ 2. CSS design system
def _css() -> str:
    return CSS.read_text(encoding="utf-8")


def _css_nocomments() -> str:
    return re.sub(r"/\*.*?\*/", "", _css(), flags=re.S)


def _block(css: str, selector_regex: str) -> str:
    m = re.search(selector_regex + r"\s*\{", css)
    assert m, f"selector {selector_regex} missing"
    depth = 0
    for i in range(m.end() - 1, len(css)):
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[m.end():i]
    raise AssertionError("unbalanced block")


def _tokens(block: str) -> dict[str, str]:
    return {k: v.lower() for k, v in re.findall(r"(--fos-[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6,8})\s*;", block)}


def _lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")[:6]
    chans = []
    for i in (0, 2, 4):
        c = int(h[i:i + 2], 16) / 255.0
        chans.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2]


def _contrast(a: str, b: str) -> float:
    la, lb = _lum(a), _lum(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def test_css_braces_balanced_and_zero_external_loads():
    raw = _css()
    css = _css_nocomments()
    assert css.count("{") == css.count("}")
    depth = 0
    for ch in css:
        depth += ch == "{"
        depth -= ch == "}"
        assert depth >= 0
    for banned in ("http://", "https://", "//", "@import", "url(", "expression(", "javascript:"):
        assert banned not in raw.lower(), f"{banned} found in frontier_os.css"


def test_css_edition_themes_and_core_components():
    css = _css_nocomments()
    expected = {"prime": "#ff6a2b", "intafaced": "#22e6d6", "terminal": "#f5b544"}
    for ed, accent in expected.items():
        toks = _tokens(_block(css, re.escape(f'[data-edition="{ed}"]')))
        assert toks["--fos-accent"] == accent, ed
        for k in ("--fos-accent-soft", "--fos-accent-line", "--fos-horizon", "--fos-accent-ink"):
            assert k in toks, (ed, k)
    root = _tokens(_block(css, r":root"))
    assert root["--fos-void"] == "#050608"
    for k in ("--fos-void", "--fos-plate", "--fos-well", "--fos-elevated"):
        assert k in root
    assert "body[data-edition]" in css and "radial-gradient(" in css
    for sel in (".fos-ed-switch", ".fos-lens-bar", ".fos-deep-drawer", "canvas.fos-scope-canvas", ".fos-console::before",
                ".fos-console::after", ".fos-hud", ".fos-drawer", ".fos-isolation", ".fos-ip-shield", ".fos-algo-pick",
                ".fos-mm", ".fos-viz", ".fos-launch-tile", ".fos-kpis", ".fos-ribbon", ".fos-live-node::after"):
        assert sel in css, sel
    for kf in ("fos-scan-beam", "fos-pulse-ring", "fos-num-flash"):
        assert f"@keyframes {kf}" in css
    assert "font-variant-numeric: tabular-nums" in css and '"Archivo"' in css
    radii = {k: v for k, v in re.findall(r"(--fos-r-[a-z]+)\s*:\s*(\d+)px", _block(css, r":root"))}
    assert radii and max(int(v) for v in radii.values()) <= 8


def test_css_buttons_hardened_against_global_wow_skin_button_rule():
    """wow_skin.css restyles every <button> with !important and a 0,2,1 hover rule; each frontier
    button class must restate background/colour with !important and pair states with a hover variant."""
    css = _css_nocomments()
    for sel in (".fos-btn", ".fos-ed-opt", ".fos-lens", ".fos-hud-pill", ".fos-tab", ".fos-seg > button", ".fos-algo-opt"):
        bodies = [m.group(1) for m in re.finditer(re.escape(sel) + r"\s*\{([^}]*)\}", css)]
        assert any(re.search(r"background:[^;]*!important", b) and re.search(r"(?<![-\w])color:[^;]*!important", b) for b in bodies), sel
        assert f"{sel}:hover:not(:disabled)" in css, sel
    for state in (".fos-ed-opt.is-on", ".fos-lens.is-on", ".fos-tab.is-on", ".fos-seg > button.is-on", ".fos-algo-opt.is-on",
                  ".fos-hud-pill.is-crit", ".fos-hud-pill.is-warn", ".fos-btn.is-primary"):
        assert f"{state}:hover:not(:disabled)" in css, state
    th = _block(css, re.escape(".fos-table th"))
    assert "color: var(--fos-muted) !important" in th and "font-family: var(--fos-font-mono) !important" in th
    # Hairline cell grids never paint the line colour behind cells (it shows as grey blocks in part-filled rows).
    for sel in (".fos-kpis", ".fos-lens-bar", ".fos-stats", ".fos-rules", ".fos-toxic", ".fos-seg", ".fos-alert-list"):
        assert "background: var(--fos-line)" not in _block(css, re.escape(sel) + r"(?=\s*\{)"), sel
    assert ":where(.fos-kpis, .fos-lens-bar, .fos-alert-list, .fos-stats, .fos-rules, .fos-toxic, .fos-seg) > *" in css


def test_css_mobile_tap_targets_overflow_and_reduced_motion():
    css = _css_nocomments()
    mobile = _block(css, re.escape("@media (max-width: 699px)"))
    assert "min-height: 44px" in mobile and "--fos-tap: 44px" in mobile
    for sel in (".fos-btn", ".fos-tab", ".fos-lens", ".fos-ed-opt", ".fos-hud-pill", "[data-fos-open-alerts]", "[data-set-edition]"):
        assert sel in mobile, sel
    assert "@media (max-width: 960px)" in css
    assert css.count("minmax(min(100%") >= 6, "fluid grid tracks must never exceed the viewport"
    assert "min-width: 0" in css
    reduced = _block(css, re.escape("@media (prefers-reduced-motion: reduce)"))
    assert "animation: none !important" in reduced
    assert "transition-duration: 0.001ms !important" in reduced
    assert "transition: none !important" in reduced and "transform: none !important" in reduced
    animated = set(re.findall(r"animation:\s*(fos-[a-z-]+)", css))
    assert animated <= {"fos-scan-beam", "fos-pulse-ring", "fos-num-flash", "fos-rise"}


def test_css_wcag_contrast_for_text_tokens_on_every_surface():
    css = _css_nocomments()
    root = _tokens(_block(css, r":root"))
    surfaces = [root[k] for k in ("--fos-void", "--fos-well", "--fos-plate", "--fos-elevated", "--fos-hover")]
    text_tokens = ["--fos-text", "--fos-text2", "--fos-muted", "--fos-ok", "--fos-warn", "--fos-crit", "--fos-info", "--fos-sim"]
    for tk in text_tokens:
        for s in surfaces:
            ratio = _contrast(root[tk], s)
            assert ratio >= 4.5, f"{tk} {root[tk]} on {s}: {ratio:.2f}"
    for ed in ("prime", "intafaced", "terminal"):
        toks = _tokens(_block(css, re.escape(f'[data-edition="{ed}"]')))
        for s in surfaces:
            assert _contrast(toks["--fos-accent"], s) >= 4.5, (ed, s)
        assert _contrast(toks["--fos-accent-ink"], toks["--fos-accent"]) >= 4.5, ed
        assert _contrast(toks["--fos-accent-ink"], toks["--fos-accent-2"]) >= 4.5, ed


# ------------------------------------------------------------------ 3. Edition registry, nav & routing
def test_edition_registry_and_normalization(vm_out):
    so = vm_out["studio"]
    assert so["version"] == "26.10.1"
    assert so["editionIds"] == ["prime", "intafaced", "terminal"]
    eds = so["editions"]
    assert eds["prime"]["name"] == "APEX PRIME" and eds["prime"]["accent"] == "#ff6a2b" and eds["prime"]["ipFirewall"] is False
    assert eds["prime"]["defaultRoute"] == "#/home"
    assert eds["intafaced"]["name"] == "APEX INTAFACED" and eds["intafaced"]["accent"] == "#22e6d6" and eds["intafaced"]["ipFirewall"] is False
    assert eds["intafaced"]["defaultRoute"] == "#/intafaced" and eds["intafaced"]["viewerAllowed"] is False
    assert eds["terminal"]["name"] == "APEX TERMINAL" and eds["terminal"]["accent"] == "#f5b544" and eds["terminal"]["ipFirewall"] is True
    assert eds["terminal"]["defaultRoute"] == "#/licensed"
    assert so["normalize"] == ["prime", "terminal", "intafaced", "prime", "terminal", "terminal", "prime", "terminal"]


def test_edition_nav_is_focused_and_viewer_safe(vm_out):
    so = vm_out["studio"]
    nav = so["nav"]
    for ed in ("prime", "intafaced", "terminal"):
        for role in ("owner", "viewer"):
            n = nav[ed][role]
            assert 1 <= len(n["primary"]) <= 5
            assert len(n["mobile"]) <= 5
            for item in n["primary"] + n["quickJump"]:
                assert item["href"].startswith("#/")
    assert [i["label"] for i in nav["intafaced"]["owner"]["primary"]] == ["MM Command", "Pro Terminal", "14-Venue & Arb", "Risk & Guardrails", "Capital & Desk"]
    assert [i["label"] for i in nav["terminal"]["owner"]["primary"]] == ["Terminal Hub", "Pro Charts & Depth", "Execution Algos & TCA", "Markets & Rates", "Data & Research"]
    assert nav["prime"]["owner"]["commandPalette"] == "ALL_ROUTES"
    # A viewer asking for INTAFACED lands on the licensed edition.
    assert nav["intafaced"]["viewer"]["edition"] == "terminal"
    denied = so["viewerDenied"]
    for item in nav["prime"]["viewer"]["primary"] + nav["prime"]["viewer"]["quickJump"]:
        assert not any(item["href"] == d or item["href"].startswith(d + "/") for d in denied), item
    allowed = so["terminalAllowed"]
    for item in nav["terminal"]["owner"]["primary"] + nav["terminal"]["owner"]["quickJump"]:
        assert any(item["href"] == a or item["href"].startswith(a + "/") for a in allowed), item


def test_route_firewall_and_viewer_isolation(vm_out):
    r = vm_out["studio"]["routes"]
    for key in ("termAdmin", "termLogs", "termStacks", "termGolive", "termTrade", "termPrefixTrick", "viewerAdmin", "viewerPhones", "jsUri"):
        assert r[key] is False, key
    for key in ("termLicensedAlgos", "termTerminal", "viewerHome", "ownerAdmin"):
        assert r[key] is True, key
    assert r["resolveTerm"] == "#/licensed"
    # A viewer asking for INTAFACED is normalised to the licensed edition, whose home is #/licensed.
    assert r["resolveViewer"] == "#/licensed"


def test_edition_switcher_and_page_ribbon(vm_out):
    so = vm_out["studio"]
    own = so["switchOwner"]
    assert 'data-fos-edition-switch="1"' in own
    assert re.findall(r'data-set-edition="([a-z]+)"', own) == ["prime", "intafaced", "terminal"]
    assert own.count('aria-pressed="true"') == 1 and "APEX INTAFACED" in own
    viewer = so["switchViewer"]
    assert re.findall(r'data-set-edition="([a-z]+)"', viewer) == ["prime", "terminal"]
    assert "READ-ONLY" in viewer and "data-act=" not in viewer
    assert 'data-fos-compact="1"' in so["switchCompact"] and "IP FIREWALL" in so["switchCompact"]

    rb = so["ribbon"]
    assert 'data-fos-page-ribbon="1"' in rb["primeHome"] and 'href="#/treasury/golive"' in rb["primeHome"]
    assert "01 //" in rb["primeHome"] and "APEX PRIME" in rb["primeHome"]
    assert 'href="#/treasury/licensing"' in rb["primeHomeViewer"] and "#/treasury/golive" not in rb["primeHomeViewer"]
    assert 'data-fos-in-scope="0"' in rb["viewerAdmin"] and 'href="#/home"' in rb["viewerAdmin"]
    assert 'data-fos-in-scope="0"' in rb["termStacks"] and "IP firewall" in rb["termStacks"] and 'href="#/licensed"' in rb["termStacks"]
    assert 'data-fos-in-scope="1"' in rb["termAlgos"] and "03 //" in rb["termAlgos"]
    assert "MM Command" in rb["intafaced"] and 'href="#/markets/arb"' in rb["intafaced"]
    for html in rb.values():
        _no_injection(html)
        _no_bad_tokens(html)
        assert "data-act=" not in html


def test_prime_lens_bar(vm_out):
    so = vm_out["studio"]
    html = so["lens"]
    assert 'data-fos-home-lenses="1"' in html
    assert re.findall(r'data-fos-lens="([a-z]+)"', html) == ["pulse", "golive", "alpha", "desks", "all"]
    for label in ("Executive Pulse", "Go-Live &amp; 14 Venues", "Alpha &amp; Performance", "Neural &amp; 10 Desks", "Full Stack"):
        assert label in html
    assert re.search(r'aria-selected="true" data-fos-lens="alpha"', html)
    assert "+1.30 OOS SR" in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html and "<b>x</b>" not in html
    assert re.search(r'aria-selected="true" data-fos-lens="pulse"', so["lensDefault"])
    assert "account_status" in so["lensBlocksAll"] and "pillar_coverage" in so["lensBlocksAll"] and "*" not in so["lensBlocksAll"]


# ------------------------------------------------------------------ 4. Edition 2: APEX INTAFACED
def test_intafaced_desk_isolation_banner_and_locked_specs(vm_out):
    html = vm_out["studio"]["intafacedFull"]
    assert 'data-fos-intafaced-desk="1"' in html and 'data-edition="intafaced"' in html
    assert ("3-PLANE DESIGN · APEX Unified-Mode MM Account ≠ Intafaced Standard-Mode Builder Address · "
            "Zero Individual Customer Order Read · Zero Custody of Customer Funds") in html
    # W66: no sealed desk check in this payload, so the banner says NOT CHECKED (amber), never a hard-coded verification
    assert "3-PLANE ISOLATED" not in html and "VERIFIED BY DESIGN" not in html
    assert '<span class="fos-pill is-warn">ISOLATION NOT CHECKED</span>' in html and "is-breach" not in html
    assert html.index('data-fos-isolation="1"') < html.index('data-fos-intafaced-kpis="1"')
    for spec in ("0.025%", "0.070%", "0.10%", "$10,000", "80%", "2%", "10%", "0%", "20% / 10%", "Self-custody", "beta.intafaced.com"):
        assert spec in html, spec
    assert "never Blueprint" in html
    # KPIs read the live snapshots.
    assert "2.35 bp" in html and "4/4 markets quoted" in html
    assert "14/14 venues" in html and "16/16 public endpoints PASS" in html
    assert "-67.3%" in html
    assert "data-act=" not in html
    _no_bad_tokens(html)


def test_intafaced_mm_planner_math_and_svg_ladder(vm_out):
    so = vm_out["studio"]
    html = so["intafacedFull"]
    assert "INTERACTIVE MM QUOTE PLANNER · ZERO LIVE ORDERS SENT" in html
    for ctl in ("symbol", "half_spread_bps", "skew_pct", "size_usd", "gamma"):
        assert f'data-mm-control="{ctl}"' in html, ctl
    assert 'data-fos-mm-ladder="1"' in html and "<svg" in html and "fos-svg-bid" in html and "fos-svg-ask" in html
    assert "LIVE PUBLIC MID" in html

    m = so["mmCase"]
    sigma, gamma, q, base, size = 45.0, 0.3, 0.6, 4.0, 20000.0
    inv = gamma * sigma * sigma / 200
    half = base + inv
    shift = -q * gamma * sigma * sigma / 100
    assert math.isclose(m["inventory_premium_bps"], inv, abs_tol=1e-4)
    assert math.isclose(m["half_spread_total_bps"], half, abs_tol=1e-4)
    assert math.isclose(m["reservation_shift_bps"], shift, abs_tol=1e-4)
    assert math.isclose(m["bid_bps"], shift - half, abs_tol=1e-4)
    assert math.isclose(m["ask_bps"], shift + half, abs_tol=1e-4)
    assert math.isclose(m["net_capture_bps"], 2 * half - 2 * 1.5, abs_tol=1e-4)
    assert math.isclose(m["breakeven_adverse_bps"], half - 1.5, abs_tol=1e-4)
    assert math.isclose(m["bid_size_usd"], size * (1 - 0.5 * q), abs_tol=1e-2)
    assert math.isclose(m["ask_size_usd"], size * (1 + 0.5 * q), abs_tol=1e-2)
    assert m["taker_all_in_bps"] == 7.0 and m["maker_fee_bps"] == 1.5
    assert m["mid"] == 97000.0 and m["mid_live"] is True
    assert m["bid_px"] < m["reservation_px"] < 97000.0 < m["ask_px"]
    assert m["edge_state"] == "POSITIVE" and m["skew_capped"] is False

    cap = so["mmCap"]
    assert cap["skew_capped"] is True
    assert cap["ask_bps"] >= 0.5 - 1e-9, "a capped skew must keep the ask post-only above mid"
    assert cap["mid"] is None and cap["mid_provenance"] == "NO LIVE MID"

    clamp = so["mmClamp"]
    assert clamp["state"] == {"symbol": "BTC", "half_spread_bps": 4, "skew_pct": 100, "size_usd": 1000, "gamma": 0.1}


def test_intafaced_hedge_matrix_toxic_strip_and_empty_states(vm_out):
    so = vm_out["studio"]
    html = so["intafacedFull"]
    m = re.search(r'data-fos-hedge-matrix="1".*?</table>', html, re.S)
    assert m
    rows = re.findall(r"<tr", m.group(0))
    assert len(rows) == 1 + 1 + 14  # header + Intafaced native + 14 active venues (Drift excluded)
    assert "Intafaced Exchange" in m.group(0) and "Native Venue" in m.group(0)
    assert m.group(0).count("Zero-Cap Arb") == 4 and "Primary Hedge · Routing Rail" in m.group(0)
    assert "Drift" not in m.group(0)
    for href in ("#/terminal", "#/markets/arb", "#/risk/limits", "#/treasury/desk"):
        assert f'href="{href}"' in html
    assert 'data-fos-toxic-strip="1"' in html
    for label in ("O2 · Cascade veto", "O4 · Vol regime guard", "TCA · 30s markout", "Rate-limit headroom", "-5 bp"):
        assert label in html, label
    assert "CLEAR" in html and "NORMAL" in html and "-1.20 bp" in html

    empty = so["intafacedEmpty"]
    for marker in ("Awaiting state/mm_quoting.json", "CONNECTOR STANDBY", "NO LIVE MID", "Awaiting state/composable_pod_stack.json", "STANDBY"):
        assert marker in empty, marker
    assert len(re.findall(r'<tr', re.search(r'data-fos-hedge-matrix="1".*?</table>', empty, re.S).group(0))) == 16
    for h in (empty, so["intafacedNull"]):
        _no_bad_tokens(h)
        assert "data-act=" not in h

    breach = so["intafacedBreach"]
    assert "is-breach" in breach and "ISOLATION CHECK FAILED" in breach
    assert "ISOLATION NOT CHECKED" not in breach

    viewer = so["intafacedViewer"]
    assert 'data-fos-restricted="1"' in viewer and 'href="#/licensed"' in viewer
    assert "data-mm-control" not in viewer and "97,000" not in viewer and "data-act=" not in viewer


def test_intafaced_xss_escaped(vm_out):
    html = vm_out["studio"]["intafacedMal"]
    _no_injection(html)
    _no_bad_tokens(html)
    assert "&lt;script&gt;" in html
    assert "javascript:" not in html


# ------------------------------------------------------------------ 5. Edition 3: APEX TERMINAL (IP firewall)
def test_terminal_ip_firewall(vm_out):
    so = vm_out["studio"]
    allowed = so["terminalAllowed"]
    for key in ("terminalFull", "terminalEmpty", "terminalViewer", "terminalMal"):
        html = so[key]
        assert 'data-fos-licensed-terminal="1"' in html
        assert "APEX TERMINAL · COMMERCIAL LICENSED EDITION · ZERO PROPRIETARY ALPHA OR LIVE EXECUTION MODELS EXPOSED" in html
        assert "data-act=" not in html
        assert "data-params" not in html
        for href in _hrefs(html):
            assert any(href == a or href.startswith(a + "/") for a in allowed), (key, href)
        for forbidden in ("#/admin", "#/system/phones", "#/system/logs", "#/system/status", "#/strategies/stacks", "#/strategies/arsenal",
                          "#/trade/", "#/treasury/golive", "#/home/launch", "#/intafaced", "mainnet.arm", "runner.flatten", "mainnet.halt"):
            assert forbidden not in html, (key, forbidden)
        _no_bad_tokens(html)


def test_terminal_algo_workbench_six_algos_svg_and_savings(vm_out):
    so = vm_out["studio"]
    html = so["terminalFull"]
    assert 'data-fos-algo-workbench="1"' in html
    assert "CLIENT-SIDE EXECUTION PLANNER · SIMULATED SCHEDULE · ZERO LIVE ORDERS" in html
    assert re.findall(r'data-algo-pick="([a-z]+)"', html) == ["twap", "vwap", "is", "pov", "iceberg", "sor"]
    for code in ("TWAP", "VWAP", "Implementation Shortfall", "POV", "Adaptive Iceberg", "Smart Order Router"):
        assert code in html, code
    for ctl in ("notional_usd", "urgency", "horizon", "asset"):
        assert f'data-algo-control="{ctl}"' in html, ctl
    assert 'data-fos-schedule-svg="1"' in html and "<polyline" in html
    assert re.search(r'data-algo-pick="vwap"[^>]*aria-pressed="true"', html)
    split = re.search(r'data-fos-sor-split="1">(.*?)</ul>', html, re.S).group(1)
    for venue in ("Hyperliquid", "Bybit", "OKX", "Binance", "Coinbase Intl"):
        assert venue in split

    plans = so["algoPlans"]
    assert len(plans) == 24
    for key, p in plans.items():
        w = [s["weight"] for s in p["slices"]]
        assert math.isclose(sum(w), 1.0, abs_tol=1e-4), key
        cums = [s["cumulative"] for s in p["slices"]]
        assert all(b >= a for a, b in zip(cums, cums[1:])) and math.isclose(cums[-1], 1.0, abs_tol=1e-6), key
        assert p["savings_bps"] > 0, key
        assert math.isclose(p["total_cost_bps"], p["impact_bps"] + p["fee_bps"] + p["spread_cost_bps"], abs_tol=1e-3), key
        assert math.isclose(p["savings_usd"], 1_000_000 * p["savings_bps"] / 1e4, abs_tol=0.05), key
    assert len(plans["twap_15m"]["slices"]) == 6 and len(plans["twap_1d"]["slices"]) == 24
    tw = [s["weight"] for s in plans["twap_1h"]["slices"]]
    assert max(tw) - min(tw) < 1e-9
    isw = [s["weight"] for s in plans["is_1h"]["slices"]]
    assert isw[0] > isw[-1] and all(b <= a for a, b in zip(isw, isw[1:]))
    vw = [s["weight"] for s in plans["vwap_4h"]["slices"]]
    assert vw[0] > vw[len(vw) // 2] < vw[-1]

    # Deterministic reference: TWAP, $1M BTC over 1h, balanced (square-root impact model).
    p = plans["twap_1h"]
    adv, sigma, half_spread = 20e9, 250.0, 0.5
    part = 1e6 / (adv / 24)
    impact = 0.1 * sigma * math.sqrt(part) + 0.3 * sigma * (1e6 / adv)
    fee = 0.55 * 1.5 + 0.45 * 4.5
    total = impact + fee + half_spread * 0.45
    sweep = 0.1 * sigma * math.sqrt(1e6 / (adv * 5 / 1440)) * 1.35 + 0.3 * sigma * (1e6 / adv) + 4.5 + half_spread
    assert math.isclose(p["impact_bps"], impact, abs_tol=1e-3)
    assert math.isclose(p["fee_bps"], fee, abs_tol=1e-3)
    assert math.isclose(p["total_cost_bps"], total, abs_tol=1e-3)
    assert math.isclose(p["sweep_cost_bps"], sweep, abs_tol=1e-3)
    assert plans["sor_1h"]["impact_bps"] < plans["twap_1h"]["impact_bps"]
    assert plans["iceberg_1h"]["fee_bps"] < plans["is_1h"]["fee_bps"]

    huge = so["algoHuge"]
    assert huge["participation_capped"] is True and huge["participation_pct"] == 100
    assert so["algoClamp"]["state"] == {"algo": "twap", "notional_usd": 25000000, "urgency": "balanced", "horizon": "1h", "asset": "BTC"}


def test_terminal_kpis_cost_toolkit_and_launchpad(vm_out):
    so = vm_out["studio"]
    html = so["terminalFull"]
    assert 'data-fos-terminal-kpis="1"' in html
    assert "BTC 97,000" in html and "ETH 3,400.0" in html and "LIVE PUBLIC" in html and "top 24h HYPE +5.2%" in html
    assert "4.05%" in html and "cboe_spx" in html
    # Wave 40-E IP firewall: our SOR plan (3.40 bp), pod-stack netting (-67.3%) and funding-carry verdicts never reach the licensed edition.
    assert "3.40 bp" not in html and "67.3" not in html and "ELIGIBLE" not in html and "Center Book" not in html
    assert "LIVE PUBLIC MARKET" in html and "COMMERCIAL MODEL" in html
    assert 'data-fos-cost-toolkit="1"' in html and 'data-fos-rates="1"' in html
    assert 'data-fos-aum-calc="1"' in html
    assert re.findall(r'data-aum-preset="(\d+)"', html) == ["1000000", "10000000", "50000000", "250000000"]
    assert "MODEL PROJECTION" in html and 'data-fos-tca-venues="1"' not in html and "toxic below -5 bp" in html
    assert 'data-fos-launchpad="1"' in html
    for href in ("#/terminal", "#/markets/moving", "#/markets/options", "#/markets/outcomes", "#/strategies/research"):
        assert f'href="{href}"' in html, href

    live = so["aumLive"]
    assert live["traded_usd"] == 600_000_000
    rows = {r["id"]: r for r in live["rows"]}
    assert rows["sor"]["provenance"] == "LIVE" and rows["sor"]["bps"] == 3.4
    assert rows["maker"]["provenance"] == "MODEL" and math.isclose(rows["maker"]["bps"], 1.2, abs_tol=1e-9)
    assert rows["netting"]["provenance"] == "SNAPSHOT" and math.isclose(rows["netting"]["bps"], 7.5 * 0.2 * 0.673, abs_tol=1e-4)
    assert math.isclose(live["total_usd"], 600_000_000 * live["total_bps"] / 1e4, abs_tol=0.05)

    empty = so["aumEmpty"]
    rows_e = {r["id"]: r for r in empty["rows"]}
    assert rows_e["sor"]["provenance"] == "MODEL" and rows_e["netting"]["provenance"] == "STANDBY" and rows_e["netting"]["bps"] == 0


def test_terminal_offline_empty_states_are_honest(vm_out):
    html = vm_out["studio"]["terminalEmpty"]
    for marker in ('data-fos-rates-empty="1"', "Live public stream not connected", "Awaiting live market feed"):
        assert marker in html, marker
    assert "state/" not in html, "Wave 40-E: no internal file path in a licensed empty state"
    assert "97,000" not in html and "LIVE PUBLIC MARKET ·" not in html
    _no_bad_tokens(html)


def test_terminal_xss_escaped(vm_out):
    html = vm_out["studio"]["terminalMal"]
    _no_injection(html)
    assert "&lt;script&gt;" in html
    assert 'data-algo-pick="twap"' in html and re.search(r'data-algo-pick="twap"[^>]*aria-pressed="true"', html)


def test_bind_interactive_controls_delegation(vm_out):
    b = vm_out["studio"]["bind"]
    assert b["edition"] == "terminal"
    assert b["edPressed"] == ["false", "false", "true"]
    assert b["skew"] == 40 and b["skewReadout"] == "+40%"
    assert b["mmOutHasLadder"] is True
    assert b["algo"] == "iceberg" and b["algoOutHasSvg"] is True
    assert b["aum"] == 250_000_000 and b["aumOutLen"] > 0
    assert b["lens"] == "desks"
    assert b["events"] == ["edition", "mm", "algo", "aum", "lens"]
    assert b["unbound"] == 0
    assert b["viewerEdition"] == "terminal", "a viewer can never switch into INTAFACED"


# ------------------------------------------------------------------ 6. Alert triage: 3 buckets, HUD & drawer
def test_triage_three_bucket_separation(vm_out):
    to = vm_out["triage"]
    assert to["version"] == "26.10.1"
    t = to["tri"]
    assert t["source"] == "overview.alert_triage"
    assert [a["id"] for a in t["actionable_live"]] == ["mainnet:halt01", "flag:testnet01"]
    assert {a["id"] for a in t["stale_feeds"]} == {"stale:inlive", "feed:00", "feed:01"}
    assert len(t["simulated_fixtures"]) == 3
    assert t["relevant_live_count"] == 1 and t["other_view_live_count"] == 1
    assert t["stale_feed_count"] == 11 and t["simulated_fixture_count"] == 3
    assert t["tone"] == "crit"
    scopes = {a["id"]: a["scope"] for a in t["actionable_live"]}
    assert scopes == {"mainnet:halt01": "live", "flag:testnet01": "testnet"}
    tt = to["triTestnet"]
    assert tt["relevant_live_count"] == 2


def test_command_hud_pills(vm_out):
    to = vm_out["triage"]
    hud = to["hudOwner"]
    assert 'data-fos-command-hud="1"' in hud
    assert '<canvas class="fos-scope-canvas" data-fos-scope="1" width="140" height="28" aria-hidden="true"></canvas>' in hud
    assert "ticks/min" in hud and "00:53:20 UTC" in hud and "APEX PRIME" in hud and "LIVE STREAM" in hud
    assert ">1 LIVE</button>" in hud and "is-crit" in hud
    assert "11 STALE · Refresh" in hud and "3 SIM FIXTURES" in hud
    assert hud.count('data-fos-open-alerts="1"') == 4
    assert "data-act=" not in hud

    clean = to["hudClean"]
    assert "0 LIVE ALERTS" in clean and "is-clean" in clean
    assert "STALE" not in clean and "SIM FIXTURES" not in clean

    term = to["hudTerminal"]
    assert "APEX TERMINAL" in term and "0 LIVE ALERTS" in term
    assert "STALE" not in term and "SIM FIXTURES" not in term and "data-act=" not in term
    for h in (hud, clean, term, to["hudGarbage"]):
        _no_bad_tokens(h)


def test_alert_drawer_tabs_and_owner_only_refresh(vm_out):
    to = vm_out["triage"]
    live = to["drawerLive"]
    assert 'data-fos-alert-drawer="1"' in live
    for tab in ("Actionable Live (2)", "Stale Feeds (11)", "Simulated Stress Fixtures (3)"):
        assert tab in live, tab
    assert "Mainnet drawdown limit reached" in live and "FLATTEN is in force on stack_omni/testnet" in live
    assert "OTHER MONEY VIEW" in live and "CRITICAL" in live and "TESTNET" in live and "LIVE" in live
    assert 'href="#/risk/limits"' in live and 'href="#/trade/testnet"' in live
    assert "data-act=" not in live

    stale_owner = to["drawerStaleOwner"]
    assert stale_owner.count('data-act="health.refresh"') == 1 and "Refresh Live Feeds" in stale_owner
    assert "Showing 3 of 11 stale feeds" in stale_owner and "age 1.0h vs TTL 15m" in stale_owner
    for key in ("drawerStaleViewer", "drawerStaleTerminal", "drawerLiveViewer", "drawerSimTerminal", "drawerSimOwner"):
        assert "data-act=" not in to[key], key

    sim = to["drawerSimOwner"]
    assert sim.count("SIMULATED") >= 3 and "not a real emergency" in sim

    term = to["drawerSimTerminal"]
    assert "Simulated Stress Fixtures" not in term
    # Wave 40-E: the licensed drawer never says how many internal alerts exist.
    assert "Commercial Terminal · Public Market Feed Status Only" in term and "internal desk alerts" not in term
    assert "stack_omni" not in term and "Mainnet drawdown" not in term

    clean = to["drawerClean"]
    assert 'data-fos-all-clear="1"' in clean and "Actionable Live (0)" in clean
    for h in (live, stale_owner, sim, term, clean, to["drawerGarbage"]):
        _no_bad_tokens(h)


def test_triage_fallback_and_garbage_input(vm_out):
    to = vm_out["triage"]
    fb = to["fallback"]
    assert fb["source"] == "stream.alerts fallback"
    assert [a["id"] for a in fb["actionable_live"]] == ["health:abc123", "flag:t1"]
    assert [a["id"] for a in fb["stale_feeds"]] == ["health:old"]
    assert [a["id"] for a in fb["simulated_fixtures"]] == ["notice:s1"]
    assert fb["relevant_live_count"] == 1 and fb["tone"] == "crit"
    g = to["garbage"]
    assert g["relevant_live_count"] == 0 and g["stale_feed_count"] == 0 and g["simulated_fixture_count"] == 0 and g["tone"] == "clean"


def test_triage_xss_escaped(vm_out):
    to = vm_out["triage"]
    for html in [to["xssHud"], *to["xssDrawers"]]:
        _no_injection(html)
        _no_bad_tokens(html)
        assert "javascript:" not in html
    assert "&lt;script&gt;" in to["xssDrawers"][0]
    assert all(re.fullmatch(r"[A-Za-z0-9:_.-]{1,96}", i) for i in to["xssIds"])


def test_should_toast_alert_anti_spam_gate(vm_out):
    g = vm_out["triage"]["gate"]
    assert g["testnetOnLive"] is False
    assert g["testnetOnPaper"] is False
    assert g["testnetOnTestnet"] is True
    assert g["staleAlert"] is False and g["agedAlert"] is False and g["simAlert"] is False
    assert g["mainnetFirst"] is True, "a genuine mainnet alert must always toast"
    assert g["mainnetRepeat"] is False
    assert g["mainnetOnTestnetView"] is True, "mainnet alerts are never suppressed by the money view"
    assert g["systemAlert"] is True
    assert g["lowercaseSimMention"] is True, "a real alert that mentions a simulation is not quarantined"
    assert g["reconnectNewSet"] is False, "seen ids survive a brief reconnect through sessionStorage"
    assert g["nullAlert"] is False
    stored = json.loads(g["stored"])
    assert "flag:mn1" in stored and all(re.fullmatch(r"[A-Za-z0-9:_.-]{1,96}", s) for s in stored)
    assert not any("HALT" in s or " " in s for s in stored), "only opaque ids are kept, never alert text"
    assert g["afterReset"] is True
    assert g["blockedStorage"] is True and g["blockedStorageRepeat"] is False


def test_kinetic_scope_motion_and_tick_rate(vm_out):
    k = vm_out["triage"]["scope"]
    assert k["reducedFlag"] is True and k["reducedRunning"] is False and k["reducedRaf"] == 0
    assert k["reducedRedrawOnTick"] is True
    assert k["motionRunning"] is True and k["motionRaf"] >= 1
    assert k["sameController"] is True
    assert k["destroyedRunning"] is False
    assert k["inert"] is False
    assert k["tickRate"] == 30
    assert k["tickRateLater"] == 0
    assert all(isinstance(v, (int, float)) and math.isfinite(v) for v in k["badTick"].values())


# ------------------------------------------------------------------ 7. Repo gates: security audit & lane guard
def test_security_audit_clean_for_new_static_files():
    for check in (SA.check_static_v2_external_urls, SA.check_static_v2_xss):
        findings, scanned = check(ROOT)
        assert scanned > 0
        mine = [f for f in findings if f.file in NEW_FILES]
        assert mine == [], [f.to_dict() for f in mine]


def test_full_security_audit_passes():
    report = SA.run_audit(ROOT)
    assert report["ok"] is True, report["critical_violations"][:5]
    assert all(c["passed"] for c in report["checks"].values()), report["checks"]
    assert len(report["checks"]) == 7


def test_lane_guard_pure_lane_a():
    verdict = LG.evaluate_paths(NEW_FILES)
    assert verdict["verdict"] == "PASS_LANE_A", verdict
    assert verdict["lane_b_files"] == []
    for f in NEW_FILES[:3]:
        assert not LG.is_lane_b(f)
