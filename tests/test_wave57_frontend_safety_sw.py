"""Wave 57 Batch A2 (Pure Lane A, v26.10.2 / apex-shell-v26-10-2) — Frontend HALT Safety, Edition/SW Firewall,
Zero-Data Honesty & UI Truth.

Verifies:
  1. Version & SW shell bump (`26.10.2` / `apex-shell-v26-10-2`), JS syntax (`node --check`), security audit 7/7, Lane A guard.
  2. [P1] HALT transport error (`Failed to fetch`) caught cleanly, UNCONFIRMED toast shown, retry button preserved, immediate status re-fetch.
  3. [P1] `GET /api/mainnet` 503 keeps owner's one-way set-HALT button clickable, renders Risk breakers UNAVAILABLE (never Breakers ready), viewer zero controls.
  4. [P1] Service Worker cache extension allowlist, auth-header bypass (`X-APEX-Token`/`Authorization`), TERMINAL artwork firewall, CSS caustic edition gating, and server-injected `<meta name="apex-edition-lock" content="terminal">` bootstrap lock.
  5. [P1/P2] Retired Testnet hygiene (`Ctrl+K` switcher, read-only `#/trade/testnet` archive, All Accounts copy), edition-switch toast/palette cleanup, clean TERMINAL search placeholder, viewer deep-link route guard, `Ctrl+K` strategy drawer post-route open, Skip link hash preservation, `#/coin/%` URIError guard, and `#btn-help` clickable in Focus density on desktop & mobile.
  6. [P1] Zero-data & telemetry honesty across `war_room_viz.js`, `atelier_gallery.js`, `intel_workbench.js`, and `frontier_viz.js`.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

from apex import security_audit as SA
from apex.app import version as V
from scripts import check_lane_guard as LG

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
SW_JS = STATIC / "sw.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _run_node(script: str, *args: str) -> dict[str, Any]:
    r = subprocess.run([NODE, "-e", script, *args], capture_output=True, text=True, encoding="utf-8", timeout=45)
    assert r.returncode == 0, f"node failed:\nSTDOUT: {r.stdout}\nSTDERR: {r.stderr}"
    return json.loads(r.stdout)


# ------------------------------------------------------------------------------------------ 1. Version, Syntax, Security, Lane A
def test_v26_1_0_lockstep_security_and_lane_a_guard():
    assert V.VERSION == "26.10.2"
    assert V.SHELL == "apex-shell-v26-10-2"
    sw = SW_JS.read_text(encoding="utf-8")
    assert 'const SHELL = "apex-shell-v26-10-2";' in sw
    assert 'const VERSION = "26.10.2";' in (V2 / "atelier_gallery.js").read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.2";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.2",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert "v26.10.2" in (V2 / "atelier_os.css").read_text(encoding="utf-8").splitlines()[0]

    report = SA.run_audit(ROOT)
    assert report["ok"] is True and report["critical_violations"] == [] and len(report["checks"]) == 7
    assert all(c["passed"] for c in report["checks"].values())

    lg = LG.evaluate_paths([
        "apex/app/version.py",
        "apex/app/static/sw.js",
        "apex/app/static/v2/index.html",
        "apex/app/static/v2/app.js",
        "apex/app/static/v2/atelier_gallery.js",
        "apex/app/static/v2/atelier_os.css",
        "apex/app/static/v2/intel_workbench.js",
        "apex/app/static/v2/frontier_viz.js",
        "apex/app/static/v2/war_room_viz.js",
        "tests/test_wave57_frontend_safety_sw.py",
    ])
    assert lg["ok"] is True and lg["verdict"] == "PASS_LANE_A" and lg["lane_b_files"] == []


@needs_node
@pytest.mark.parametrize(
    "path",
    [SW_JS, V2 / "app.js", V2 / "live.js", V2 / "atelier_gallery.js", V2 / "intel_workbench.js", V2 / "frontier_viz.js", V2 / "war_room_viz.js"],
    ids=lambda p: p.name,
)
def test_node_syntax_check_all_modified_js(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, f"{path.name}: {r.stderr}"


# ------------------------------------------------------------------------------------------ 2. Service Worker & CSS Firewall
@needs_node
def test_service_worker_extension_allowlist_auth_bypass_and_terminal_art_firewall():
    harness = r"""
const fs = require("fs"), vm = require("vm");
const swSrc = fs.readFileSync(process.argv[1], "utf8");

function makeSwEnv(swHref) {
  const listeners = {};
  const stores = new Map();
  function getCache(name) {
    if (!stores.has(name)) stores.set(name, new Map());
    const map = stores.get(name);
    return {
      async addAll(urls) { for (const u of urls) map.set(u, { status: 200, ok: true, type: "basic", url: u, headers: { get: () => "" }, clone() { return this; } }); },
      async add(u) { map.set(u, { status: 200, ok: true, type: "basic", url: u, headers: { get: () => "" }, clone() { return this; } }); },
      async match(req) {
        const key = typeof req === "string" ? req : new URL(req.url).pathname;
        return map.get(key) || map.get(typeof req === "string" ? req : req.url) || undefined;
      },
      async put(req, res) {
        const key = typeof req === "string" ? req : new URL(req.url).pathname;
        map.set(key, res);
      },
      async keys() {
        return Array.from(map.keys()).map((u) => ({ url: u.startsWith("http") ? u : "https://apex.local" + u }));
      },
      async delete(req) {
        const key = typeof req === "string" ? req : new URL(req.url).pathname;
        map.delete(key);
        return true;
      },
    };
  }
  const caches = {
    async open(n) { return getCache(n); },
    async keys() { return Array.from(stores.keys()); },
    async delete(n) { return stores.delete(n); },
    async match(req) {
      for (const n of stores.keys()) {
        const hit = await getCache(n).match(req);
        if (hit) return hit;
      }
      return undefined;
    },
  };
  const fetchCalls = [];
  async function fakeFetch(req) {
    const url = typeof req === "string" ? req : req.url;
    fetchCalls.push(url);
    const p = new URL(url, swHref).pathname;
    const ct = p.endsWith(".css") ? "text/css" : p.endsWith(".js") ? "text/javascript" : p.endsWith(".png") ? "image/png" : p.endsWith(".json") ? "application/json" : "text/html";
    return {
      ok: true, status: 200, type: "basic", url: new URL(url, swHref).href,
      headers: { get: (k) => (String(k).toLowerCase() === "content-type" ? ct : "") },
      clone() { return this; },
    };
  }
  const self = {
    location: new URL(swHref),
    addEventListener(type, fn) { listeners[type] = fn; },
    skipWaiting() { return Promise.resolve(); },
    clients: { claim() { return Promise.resolve(); }, matchAll() { return Promise.resolve([]); } },
  };
  const ctx = { self, location: self.location, caches, fetch: fakeFetch, URL, Response: function(b, o) { this.body = b; this.status = o && o.status || 200; }, console, Promise, Set, Map, RegExp, Object, Array, String, Number };
  vm.runInNewContext(swSrc, ctx);

  async function runInstall() {
    let p = Promise.resolve();
    listeners.install({ waitUntil(x) { p = x; } });
    await p;
  }
  function dispatchFetch(path, opts = {}) {
    const hdrs = opts.headers || {};
    const req = {
      method: opts.method || "GET",
      mode: opts.mode || "cors",
      url: "https://apex.local" + path,
      headers: {
        get(k) {
          const lk = String(k).toLowerCase();
          for (const [hk, hv] of Object.entries(hdrs)) if (hk.toLowerCase() === lk) return hv;
          return null;
        },
        has(k) { return this.get(k) !== null; },
      },
    };
    let responded = null;
    listeners.fetch({ request: req, respondWith(p) { responded = p; } });
    return { intercepted: responded !== null, promise: responded };
  }
  async function dispatchMessage(data) {
    let p = Promise.resolve();
    listeners.message({ data, waitUntil(x) { p = x; } });
    await p;
  }
  return { stores, fetchCalls, runInstall, dispatchFetch, dispatchMessage };
}

(async () => {
  // 1. Standard internal SW
  const pub = makeSwEnv("https://apex.local/sw.js");
  await pub.runInstall();
  const shellCache = pub.stores.get("apex-shell-v26-10-2");
  const precacheKeys = Array.from(shellCache.keys());

  // Auth headers must completely bypass SW cache
  const authTokenBypass = pub.dispatchFetch("/v2/app.js", { headers: { "X-APEX-Token": "secret" } }).intercepted;
  const authBearerBypass = pub.dispatchFetch("/v2/app.css", { headers: { Authorization: "Bearer secret" } }).intercepted;

  // Non-navigation HTML shell, /api/*, arbitrary JSON must NOT be cached
  const v2ShellFetch = pub.dispatchFetch("/v2/");
  const v2IndexFetch = pub.dispatchFetch("/v2/index.html");
  const apiFetch = pub.dispatchFetch("/api/overview");
  const arbJsonFetch = pub.dispatchFetch("/v2/state.json");

  // Explicit static asset (.css) IS intercepted & cached
  const cssFetch = pub.dispatchFetch("/v2/custom_check.css");
  if (cssFetch.promise) await cssFetch.promise;
  // Wait microtasks for cache.put
  await new Promise((r) => setTimeout(r, 20));
  const cachedAfterCss = Array.from(shellCache.keys());

  // Edition message switches to terminal & purges /static/art/*
  const hadArtBeforePurge = precacheKeys.some((k) => k.startsWith("/static/art/"));
  await pub.dispatchMessage({ type: "apex-edition", edition: "terminal" });
  const keysAfterTerminalPurge = Array.from(shellCache.keys());
  const hasArtAfterPurge = keysAfterTerminalPurge.some((k) => k.startsWith("/static/art/"));

  // 2. TERMINAL-scoped SW (?edition=terminal)
  const term = makeSwEnv("https://apex.local/sw.js?edition=terminal");
  await term.runInstall();
  const termCache = term.stores.get("apex-shell-v26-10-2");
  const termPrecacheKeys = Array.from(termCache.keys());
  const termArtIntercepted = term.dispatchFetch("/static/art/hero-atelier-command.png").intercepted;

  process.stdout.write(JSON.stringify({
    precacheCount: precacheKeys.length,
    hadArtBeforePurge,
    hasArtAfterPurge,
    authTokenBypass,
    authBearerBypass,
    v2ShellIntercepted: v2ShellFetch.intercepted,
    v2IndexIntercepted: v2IndexFetch.intercepted,
    apiIntercepted: apiFetch.intercepted,
    arbJsonIntercepted: arbJsonFetch.intercepted,
    cssIntercepted: cssFetch.intercepted,
    cssCached: cachedAfterCss.includes("/v2/custom_check.css"),
    termHasAnyArt: termPrecacheKeys.some((k) => k.startsWith("/static/art/")),
    termHasCoreApp: termPrecacheKeys.includes("/v2/live.js") && termPrecacheKeys.includes("/v2/edition_studio.js"),
    termArtIntercepted,
  }));
})();
"""
    out = _run_node(harness, str(SW_JS))
    assert out["hadArtBeforePurge"] is True
    assert out["hasArtAfterPurge"] is False
    assert out["authTokenBypass"] is False
    assert out["authBearerBypass"] is False
    assert out["v2ShellIntercepted"] is False
    assert out["v2IndexIntercepted"] is False
    assert out["apiIntercepted"] is False
    assert out["arbJsonIntercepted"] is False
    assert out["cssIntercepted"] is True and out["cssCached"] is True
    assert out["termHasAnyArt"] is False and out["termHasCoreApp"] is True
    assert out["termArtIntercepted"] is False


def test_css_caustic_artwork_gated_on_internal_editions_and_help_button_visible():
    css = (V2 / "atelier_os.css").read_text(encoding="utf-8")
    # Every rule referencing art-glass-caustics-card.png must be explicitly scoped to prime/intafaced/mm
    for m in re.finditer(r"([^{}]+)\{[^}]*art-glass-caustics-card\.png[^}]*\}", css, re.S):
        sel = m.group(1)
        assert 'data-edition="prime"' in sel and 'data-edition="mm"' in sel, f"Unscoped caustic rule: {sel}"
        assert 'data-edition="terminal"' not in sel
    # Help button override beats wow_skin.css body[data-density="simple"] #btn-help
    assert "html body[data-density] header.top #btn-help" in css
    # Static index.html placeholder must not leak internal desk mnemonics
    idx_html = (V2 / "index.html").read_text(encoding="utf-8")
    assert 'data-skip-view="1"' in idx_html
    m_inp = re.search(r'<input[^>]*id="cmdk-input"[^>]*>', idx_html)
    assert m_inp, "cmdk-input missing"
    for internal_word in ("OEV", "HIP3", "SQUEEZE", "CRISIS", "LAYOUT RISK", "AMBER"):
        assert internal_word not in m_inp.group(0), f"index.html leaks {internal_word} to licensed seats"


# ------------------------------------------------------------------------------------------ 3. Zero-Data & Telemetry Honesty (Node VM)
@needs_node
def test_zero_data_and_telemetry_honesty_across_gallery_workbench_frontier_and_warroom():
    harness = r"""
const fs = require("fs"), path = require("path"), vm = require("vm");
const v2 = process.argv[1];
function loadMod(file) {
  const ctx = { console, Math, Number, String, Array, Object, Date, JSON, Map, Set, WeakMap, RegExp, parseFloat, parseInt, isFinite, isNaN,
    document: { body: { classList: { contains: () => false } }, querySelector: () => ({ content: "owner", getAttribute: () => "owner" }) } };
  ctx.window = ctx; ctx.globalThis = ctx;
  vm.runInNewContext(fs.readFileSync(path.join(v2, file), "utf8"), ctx, { filename: file });
  return ctx;
}

const AT = loadMod("atelier_gallery.js").ApexAtelier;
const IW = loadMod("intel_workbench.js").ApexIntelWorkbench;
const FV = loadMod("frontier_viz.js").ApexFrontier;
const WR = loadMod("war_room_viz.js").ApexWarRoom;

// 1. atelier_gallery.js: zero-data, real zero, armed vs 7 disarmed fleet rails, Risk 503 unavailable
const atEmptyHome = AT.renderStageHtml("home", {}, { edition: "prime", viewer: false, mainnetArmed: false });
const atZeroHome = AT.renderStageHtml("home", { active_strategies_count: 0, fleet_bots_count: 0, fleet_bots_total: 11, live_rails_total: 7, live_rails_disarmed: 7 }, { edition: "prime", viewer: false, mainnetArmed: false });
const atArmedGoLive = AT.renderStageHtml("golive", {}, { edition: "prime", viewer: false, mainnetArmed: true });
const atRisk503 = AT.renderStageHtml("risk", {}, { edition: "prime", viewer: false, live: { risk: { statusKnown: false, statusErr: "HTTP 503", halt: null } } });
const atRiskUnverified = AT.renderStageHtml("risk", {}, { edition: "prime", viewer: false, live: { risk: {} } });
const atRiskReady = AT.renderStageHtml("risk", {}, { edition: "prime", viewer: false, live: { risk: { statusKnown: true, halt: false, flatten: false } } });
const atLockedPill = AT.renderRailEditionPillHtml("terminal", { viewer: true, editionLock: "terminal" });

// 2. intel_workbench.js: honest labels, real disk vs synthetic fallback, distinct pillar counts
const w51Synth = IW.renderWave51ReadinessSummaryHtml({
  live_rail_promotion_matrix: { available: true, status: "verified", summary: { active_strategies_count: 74, active_with_live_rail_count: 74, rail_coverage_pct: "100.0", live_rails_total_count: 7, live_rails_disarmed_count: 7 }, live_rails: [{ rail_id: "HL_CORE", venue: "hyperliquid", active_strategies_count: 10, family_count: 2, proven_ready_count: 1, collecting_proof_count: 9 }] },
  lake_full_utilization_suite: { available: true, status: "verified", domains_targeted_count: 13, domains_covered_count: 13, domains_with_real_disk_data_count: 0, baseline_domains_present_count: 0, total_lake_domains_with_evga_baseline: 20, projected_evga_utilization_pct: "100.00", causal_proofs_passed: 9, causal_proofs_total: 9 },
}, { edition: "prime" });
const w51RealDisk = IW.renderWave51ReadinessSummaryHtml({
  lake_full_utilization_suite: { available: true, status: "verified", domains_targeted_count: 13, domains_covered_count: 13, domains_with_real_disk_data_count: 13, baseline_domains_present_count: 7, total_lake_domains_with_evga_baseline: 20, projected_evga_utilization_pct: "100.00", causal_proofs_passed: 9, causal_proofs_total: 9 },
}, { edition: "prime" });

const pillars = [];
for (let i = 0; i < 10; i++) pillars.push({ pillar_id: "P" + i, name: "Full " + i, coverage_status: "FULLY_COVERED", maturity_score_0_100: 95 });
for (let i = 0; i < 6; i++) pillars.push({ pillar_id: "Q" + i, name: "Part " + i, coverage_status: "PARTIAL_COVERAGE", maturity_score_0_100: 60 });
const pillarsCompact = IW.renderPillarsGapMapHtml({ estate_verticals_gap_audit: { available: true, pillars, data_lake: { domains: [] }, missed_frontiers: [] } }, { compact: true });

// 3. frontier_viz.js: overrides LIVE MAINNET READY even if backend sends it
const host12 = { innerHTML: "", querySelectorAll: () => [], querySelector: () => null };
FV.mountEdgeCaseRadarAndOscilloscope(host12, { max_profit_blueprint: {
  available: true, testnet_runner: "stack_core", mainnet_armed: false,
  summary: { total_master_engines: 1, live_mainnet_ready_disarmed: 1 },
  groups: [{ tier_title: "Tier I", expected_monthly_usd: "$0", engines: [{ id: "E1", rank: 1, name: "Engine 1", display_status: "LIVE MAINNET READY (DISARMED)", live_proof: "paper", expected_edge: "test", capital_req: "$0" }] }],
} }, {});
const hostLh = { innerHTML: "", querySelectorAll: () => [], querySelector: () => null };
FV.mountLiveLaunchHub(hostLh, {}, { moneyLabel: "Live", activeAccount: { ok: false, money: "live" } });

// 4. war_room_viz.js: empty waterfall never invents $100,000 or $0.00 Residual
const wfEmpty = WR.renderProfitWaterfallGasWatchdogHtml({ pnl_waterfall: {} });
const wfSample = WR.renderProfitWaterfallGasWatchdogHtml({ pnl_waterfall: { source: "sample_institutional_model", start_equity: 100000, end_equity: 104510, residual_usd: 0, reconciled: true } });

process.stdout.write(JSON.stringify({
  atEmptyHome, atZeroHome, atArmedGoLive, atRisk503, atRiskUnverified, atRiskReady, atLockedPill,
  w51Synth, w51RealDisk, pillarsCompact,
  fv12: host12.innerHTML, fvLh: hostLh.innerHTML,
  wfEmpty, wfSample,
}));
"""
    out = _run_node(harness, str(V2))

    # atelier_gallery.js
    empty_home_text = re.sub(r"<[^>]+>", " ", out["atEmptyHome"])
    for fake in ("74/74", "20/20", "86/86", "11 Rust bots", "100%"):
        assert fake not in empty_home_text, f"Empty Home invented {fake}"
    assert "0/11" in out["atZeroHome"] and "74/74" not in out["atZeroHome"]
    assert "Only HL mainnet armed · 7 fleet rails unwired" in out["atArmedGoLive"]
    assert "7 / 7 rails armed" not in out["atArmedGoLive"] and "07/07" not in out["atArmedGoLive"]
    assert "Breakers unavailable" in out["atRisk503"] and "Breakers ready" not in out["atRisk503"]
    assert "Breakers unverified" in out["atRiskUnverified"] and "Breakers ready" not in out["atRiskUnverified"]
    assert "Breakers ready" in out["atRiskReady"]
    assert 'data-edition-locked="terminal"' in out["atLockedPill"] and "data-set-edition" not in out["atLockedPill"]

    # intel_workbench.js
    assert "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT" in out["w51Synth"]
    assert "LIVE MAINNET READY" not in out["w51Synth"]
    assert "0/20 · 0.00% Real Disk" in out["w51Synth"]
    assert "0/13 real disk (13 synthetic fallback)" in out["w51Synth"]
    assert "20/20 · 100.00%" not in out["w51Synth"]
    assert "20/20 · 100.00% Real Disk" in out["w51RealDisk"]
    assert "Show all 16 pillars · 10 fully covered · 6 partial coverage" in out["pillarsCompact"]
    assert "LIVE MAINNET READY" not in out["pillarsCompact"]

    # frontier_viz.js
    assert "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT" in out["fv12"]
    assert "LIVE MAINNET READY" not in out["fv12"]
    assert "BUILT · DISARMED · NOT WIRED TO A LIVE ENTRY POINT" in out["fvLh"]
    assert "LIVE MAINNET READY" not in out["fvLh"]

    # war_room_viz.js
    assert 'data-v23-empty-state="waterfall"' in out["wfEmpty"]
    assert "$100,000" not in out["wfEmpty"] and "0.00 Residual" not in out["wfEmpty"]
    assert "0.00 Residual" not in out["wfSample"] and "Sample Model" in out["wfSample"]


# ------------------------------------------------------------------------------------------ 4. Headless Chromium Playwright E2E
class _Wave57Stub:
    def __init__(self) -> None:
        self.role = "owner"
        self.edition_lock = ""
        self.mainnet_status = 200
        self.mainnet_body: dict[str, Any] = {
            "armed": False, "halt": False, "flatten": False,
            "config": {"cap_usd": 30000, "max_dd": 0.1, "max_day": 0.03},
            "readiness": {"items": [{"key": "k1", "label": "Check 1", "ok": True, "who": "system"}]},
        }
        self.requests: list[dict[str, Any]] = []
        self.control_posts: list[dict[str, Any]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, code: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:;")
                if extra:
                    for k, v in extra.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                p = urlparse(self.path).path
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                data = json.loads(raw.decode("utf-8"))
                stub.control_posts.append({"path": p, "body": data})
                if p == "/api/control" and data.get("action") == "mainnet.halt":
                    stub.mainnet_body["halt"] = bool((data.get("params") or {}).get("value", True))
                    self._send(200, json.dumps({"ok": True, "result": {"note": "HALT written"}}).encode(), "application/json")
                    return
                self._send(200, json.dumps({"ok": True}).encode(), "application/json")

            def do_GET(self) -> None:
                p = urlparse(self.path).path
                ed_hdr = (self.headers.get("X-APEX-Edition") or "").lower()
                stub.requests.append({"path": p, "edition_hdr": ed_hdr, "role": stub.role})

                if p in ("/", "/v2", "/v2/", "/v2/index.html"):
                    html = (V2 / "index.html").read_text(encoding="utf-8")
                    html = html.replace("{{TOKEN}}", "test-tok-w57").replace("{{ROLE}}", stub.role).replace("{{WHO}}", "Test").replace("{{VERSION}}", V.VERSION)
                    if stub.edition_lock:
                        html = html.replace(
                            '<meta name="apex-role"',
                            f'<meta name="apex-edition-lock" content="{stub.edition_lock}"><meta name="apex-role"',
                            1,
                        )
                        html = html.replace("<body>", f'<body data-edition="{stub.edition_lock}" data-edition-lock="{stub.edition_lock}">', 1)
                    self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                    return

                if p.startswith("/v2/"):
                    f = V2 / p[4:]
                    if f.is_file():
                        ext = f.suffix.lower()
                        ct = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".woff2": "font/woff2", ".json": "application/json"}.get(ext, "application/octet-stream")
                        self._send(200, f.read_bytes(), ct)
                        return
                    self._send(404, b"not found", "text/plain")
                    return

                if p.startswith("/static/art/"):
                    f = STATIC / "art" / p[len("/static/art/"):]
                    if f.is_file():
                        self._send(200, f.read_bytes(), "image/png")
                        return
                    self._send(404, b"not found", "text/plain")
                    return

                # Licensed seat 403 firewall mirrors server.py PR #473
                licensed_allowed = {"/api/ping", "/api/candles", "/api/depth", "/api/options", "/api/stream", "/api/apex2", "/api/overview"}
                if stub.edition_lock == "terminal" and p.startswith("/api/") and p not in licensed_allowed:
                    self._send(403, json.dumps({"error": "licensed terminal firewall"}).encode(), "application/json")
                    return

                if p == "/api/mainnet":
                    if stub.mainnet_status != 200:
                        self._send(stub.mainnet_status, json.dumps({"error": f"HTTP {stub.mainnet_status}"}).encode(), "application/json")
                        return
                    self._send(200, json.dumps(stub.mainnet_body).encode(), "application/json")
                    return
                if p == "/api/ping":
                    self._send(200, json.dumps({"ok": True, "app_build": "w57"}).encode(), "application/json")
                    return
                if p == "/api/overview":
                    self._send(200, json.dumps({"health": {"bad": ["test warning"]}, "loops": [], "flags": [], "notices": [], "mainnet": {"armed": False}}).encode(), "application/json")
                    return
                if p == "/api/runners":
                    self._send(200, json.dumps({"runners": [{"name": "stack_core", "equity": 10000.0, "start_equity": 10000.0, "return": 0.0, "ran_age_s": 5, "curve": [], "flags": {}}]}).encode(), "application/json")
                    return
                if p == "/api/desk":
                    self._send(200, json.dumps({"testnet_runner": "stack_core", "mainnet_armed": False, "live": {"ok": False, "error": "not connected"}, "mainnet": {"ok": False, "error": "not connected"}, "open": [], "trades": [], "closed": []}).encode(), "application/json")
                    return
                if p == "/api/testnet":
                    self._send(200, json.dumps({"runner": "stack_core", "gear": 1.0, "runners": ["stack_core"], "summary": {"equity": 5000}, "status": {"status": "idle"}, "gap": {}, "flags": {}, "refused": "old refusal"}).encode(), "application/json")
                    return
                if p == "/api/strategies":
                    self._send(200, json.dumps({"rows": {"trend_vt": {"status": "funded", "kind": "sleeve", "evidence": "ok"}}}).encode(), "application/json")
                    return
                if p == "/api/war-room":
                    self._send(200, json.dumps({"pnl_waterfall": {}, "liquidation_clusters": {}, "ai_council": {}, "go_live": {"gates": []}}).encode(), "application/json")
                    return
                if p == "/api/statarb":
                    self._send(200, json.dumps({"start": "2026-11-16", "books": [], "now": []}).encode(), "application/json")
                    return
                if p == "/api/research":
                    self._send(200, json.dumps({"counts": {}, "registry": [], "studies": [], "clusters": []}).encode(), "application/json")
                    return
                if p == "/api/guide":
                    self._send(200, json.dumps({"sections": {"home": {"title": "Home", "answers": "Overview", "body": "Help body"}}, "keys": []}).encode(), "application/json")
                    return
                if p == "/api/stream":
                    self._send(200, b": ok\n\n", "text/event-stream")
                    return
                self._send(200, json.dumps({}).encode(), "application/json")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_playwright_halt_transport_error_503_bootstrap_lock_navigation_and_help_btn():
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Wave57Stub()
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                # ---- A. HALT transport error (Failed to fetch) + retry recovery
                stub.role = "owner"
                stub.edition_lock = ""
                stub.mainnet_status = 200
                stub.mainnet_body["halt"] = False
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                ctx.add_init_script("localStorage.setItem('apex2.edition', JSON.stringify('prime')); localStorage.setItem('apex2.money', JSON.stringify('live'));")
                page = ctx.new_page()
                page_errors: list[str] = []
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                # Drop POST /api/control with network failure
                page.route("**/api/control", lambda route: route.abort("failed"))
                page.goto(f"{stub.url}/v2/#/risk/limits", wait_until="domcontentloaded")
                page.wait_for_selector('#halt-slot button[data-act="mainnet.halt"]', state="visible", timeout=15000)

                req_before = sum(1 for r in stub.requests if r["path"] == "/api/mainnet")
                page.locator('#halt-slot button[data-act="mainnet.halt"]').click()
                page.wait_for_selector("#confirm[open]", timeout=5000)
                page.locator("#cf-ok").click()
                page.wait_for_selector("#toasts .toast.bad", state="visible", timeout=5000)
                toast_txt = page.locator("#toasts").inner_text()
                assert "UNCONFIRMED" in toast_txt, toast_txt
                # Retry remains available & immediate status re-fetch happened
                page.wait_for_selector('#halt-slot button[data-act="mainnet.halt"][data-halt-unconfirmed="1"]', state="visible", timeout=5000)
                assert "RETRY" in page.locator('#halt-slot button[data-act="mainnet.halt"]').inner_text()
                page.wait_for_timeout(200)
                req_after = sum(1 for r in stub.requests if r["path"] == "/api/mainnet")
                assert req_after > req_before, "HALT transport drop must immediately re-fetch /api/mainnet"
                assert page_errors == [], f"Uncaught page errors on HALT network drop: {page_errors}"

                # Unblock POST /api/control -> retry succeeds cleanly
                page.unroute("**/api/control")
                page.locator('#halt-slot button[data-act="mainnet.halt"]').click()
                page.wait_for_selector("#confirm[open]", timeout=5000)
                page.locator("#cf-ok").click()
                page.wait_for_selector("#halt-slot a.top-halt.on", state="visible", timeout=10000)
                assert "HALTED" in page.locator("#halt-slot").inner_text()
                ctx.close()

                # ---- B. GET /api/mainnet 503 keeps owner's one-way HALT & marks Risk breakers UNAVAILABLE
                stub.mainnet_status = 503
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                ctx.add_init_script("localStorage.setItem('apex2.edition', JSON.stringify('prime')); localStorage.setItem('apex2.money', JSON.stringify('live'));")
                page = ctx.new_page()
                page.goto(f"{stub.url}/v2/#/risk/limits", wait_until="domcontentloaded")
                page.wait_for_selector('[data-w56-deck="risk"]', state="visible", timeout=15000)
                page.wait_for_timeout(300)
                halt_btn = page.locator('#halt-slot button[data-act="mainnet.halt"]')
                assert halt_btn.count() == 1 and halt_btn.is_visible()
                assert halt_btn.get_attribute("data-halt-unverified") == "1"
                risk_txt = page.locator("#view").inner_text()
                assert "Breakers unavailable" in risk_txt or "UNAVAIL" in risk_txt, risk_txt
                assert "Breakers ready" not in risk_txt
                ctx.close()

                # Viewer on 503 still gets zero controls
                stub.role = "viewer"
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                ctx.add_init_script("localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                page = ctx.new_page()
                page.goto(f"{stub.url}/v2/#/risk/limits", wait_until="domcontentloaded")
                page.wait_for_selector("#view", state="attached", timeout=15000)
                page.wait_for_timeout(200)
                assert page.locator("#halt-slot button, #halt-slot a").count() == 0
                ctx.close()

                # ---- C. Licensed-seat bootstrap lock (fresh seat, zero localStorage, zero 403s, zero /static/art/)
                stub.role = "viewer"
                stub.edition_lock = "terminal"
                stub.mainnet_status = 200
                stub.requests.clear()
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                http_403: list[str] = []
                page_errors = []
                page.on("response", lambda r: http_403.append(r.url) if r.status == 403 else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.goto(f"{stub.url}/v2/#/home", wait_until="domcontentloaded")
                page.wait_for_function("() => location.hash.startsWith('#/licensed') && document.body.dataset.edition === 'terminal'", timeout=15000)
                page.wait_for_timeout(400)
                assert http_403 == [], f"Licensed seat triggered 403s: {http_403}"
                assert not any(r["path"].startswith("/static/art/") for r in stub.requests), stub.requests
                assert not any(r["path"] in ("/api/mainnet", "/api/desk", "/api/runners", "/api/services", "/api/controls", "/api/strategies") for r in stub.requests), stub.requests
                assert page.locator('[data-edition-locked="terminal"]').count() >= 1
                assert page.locator("[data-set-edition]").count() == 0
                ph = page.locator("#cmdk-input").get_attribute("placeholder") or ""
                for leaked in ("OEV", "HIP3", "SQUEEZE", "CRISIS", "LAYOUT RISK", "AMBER"):
                    assert leaked not in ph, ph
                assert page_errors == []
                ctx.close()

                # ---- D. Navigation hygiene, Skip link, #/coin/%, retired testnet, strategy drawer, edition switch cleanup, & ? help button (desktop + mobile)
                stub.role = "owner"
                stub.edition_lock = ""
                stub.mainnet_status = 200
                stub.mainnet_body["halt"] = False
                for vp_name, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    ctx = browser.new_context(viewport=vp)
                    ctx.add_init_script("localStorage.setItem('apex2.edition', JSON.stringify('prime')); localStorage.setItem('apex2.density', JSON.stringify('simple'));")
                    page = ctx.new_page()
                    page_errors = []
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.goto(f"{stub.url}/v2/#/risk/warroom", wait_until="domcontentloaded")
                    page.wait_for_selector("#view", state="attached", timeout=15000)
                    page.wait_for_timeout(200)

                    # 1. ? Help button visible & clickable in Focus (simple) density
                    help_btn = page.locator("#btn-help")
                    assert help_btn.is_visible(), f"{vp_name}: #btn-help hidden in Focus density"
                    help_btn.click(timeout=5000)
                    page.wait_for_selector("#drawer:not([hidden])", state="visible", timeout=5000)
                    page.locator("#drawer-close").click()

                    # 2. Skip link focuses #view WITHOUT clobbering current #/risk/warroom hash
                    page.locator('a.skip[href="#view"]').evaluate("el => el.click()")
                    assert page.evaluate("() => location.hash") == "#/risk/warroom"
                    assert page.evaluate("() => document.activeElement && document.activeElement.id") == "view"

                    # 3. Malformed #/coin/% does not throw URIError
                    page.evaluate("() => { location.hash = '#/coin/%'; }")
                    page.wait_for_timeout(150)
                    assert page_errors == [], f"{vp_name} #/coin/% errors: {page_errors}"

                    # 4. #/trade/testnet renders read-only historical archive with zero active testnet mutations
                    page.evaluate("() => { location.hash = '#/trade/testnet'; }")
                    page.wait_for_selector('[data-testnet-archive="1"]', state="visible", timeout=10000)
                    assert page.locator('[data-testnet-readonly="1"]').count() == 1
                    assert page.locator('[data-act^="testnet."]').count() == 0

                    # 5. #/home/accounts does not claim Paper & Testnet active
                    page.evaluate("() => { location.hash = '#/home/accounts'; }")
                    page.wait_for_selector(".v14-ribbon", state="visible", timeout=10000)
                    assert "Paper & Testnet active" not in page.locator(".v14-ribbon").inner_text()

                    # 6. Ctrl+K excludes retired Testnet mode switch & opens strategy drawer AFTER route navigation
                    page.evaluate("() => { location.hash = '#/home'; }")
                    page.wait_for_timeout(150)
                    page.locator("#btn-cmdk").click()
                    page.wait_for_selector("#cmdk[open]", timeout=5000)
                    page.fill("#cmdk-input", "Show Testnet")
                    assert "Show Testnet" not in page.locator("#cmdk-list").inner_text()
                    page.fill("#cmdk-input", "trend_vt")
                    page.wait_for_selector("#cmdk-list li[data-i]", timeout=5000)
                    page.locator("#cmdk-list li[data-i]").first.click()
                    page.wait_for_function("() => location.hash === '#/strategies/pipeline'", timeout=10000)
                    page.wait_for_selector("#drawer:not([hidden])", state="visible", timeout=5000)
                    assert "trend_vt" in page.locator("#drawer").inner_text()

                    # 7. Switching edition clears toasts, closes open drawer, & clears command palette DOM
                    page.evaluate("() => { window.apexToast('Internal Alert', 'secret desk note', true); }")
                    assert page.locator("#toasts .toast").count() >= 1
                    page.locator("#drawer-close").click()
                    page.locator('[data-set-edition="terminal"]:visible').first.click()
                    page.wait_for_function("() => document.body.dataset.edition === 'terminal'", timeout=10000)
                    assert page.locator("#toasts .toast").count() == 0
                    assert page.locator("#cmdk-list li").count() == 0
                    assert page.locator("#drawer:not([hidden])").count() == 0

                    # 8. Zero horizontal overflow & zero page errors
                    ovf = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
                    assert ovf <= 1, f"{vp_name}: overflow {ovf}px"
                    assert page_errors == [], f"{vp_name} page errors: {page_errors}"
                    ctx.close()

                # ---- E. Viewer deep-link route guard (zero owner-only links handed to viewers)
                stub.role = "viewer"
                stub.edition_lock = ""
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                ctx.add_init_script("localStorage.setItem('apex2.edition', JSON.stringify('prime'));")
                page = ctx.new_page()
                for route_hash in ("#/home/accounts", "#/risk/warroom", "#/strategies/statarb", "#/strategies/research", "#/treasury/venues"):
                    page.goto(f"{stub.url}/v2/{route_hash}", wait_until="domcontentloaded")
                    page.wait_for_selector("#view", state="attached", timeout=15000)
                    page.wait_for_timeout(200)
                    bad_links = page.evaluate(
                        """() => Array.from(document.querySelectorAll('#view a[href], #health-line a[href]'))
                          .map((a) => a.getAttribute('href') || '')
                          .filter((h) => /^#\\/(?:admin|intafaced|treasury\\/(?:golive|desk)|system\\/(?:status|jobs|phones|logs|control|docs))(?:\\/|$)/i.test(h))"""
                    )
                    assert bad_links == [], f"Viewer on {route_hash} got owner-only deep links: {bad_links}"
                ctx.close()
            finally:
                browser.close()
    finally:
        stub.close()
