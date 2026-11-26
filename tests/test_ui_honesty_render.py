"""Rendered Control Center pages (node VM) show "—" for missing data, label simulated or projected figures, and keep the
mainnet cap (owner-only data) away from view-only links."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

V2 = Path(__file__).resolve().parents[1] / "apex" / "app" / "static" / "v2"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def _node(script: str, *args: str) -> dict:
    res = subprocess.run([NODE, "-e", script, *args], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


# ------------------------------------------------------------------------------------------------ rendered pages
APP_HARNESS = r"""
const fs = require("fs"), path = require("path"), vm = require("vm");
const mkEl = () => ({ innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "", dataset: {}, style: { setProperty() {} }, children: [],
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, setAttribute() {}, getAttribute: () => null, addEventListener() {}, removeEventListener() {},
  appendChild() {}, focus() {}, showModal() {}, close() {}, remove() {}, querySelector: () => null, querySelectorAll: () => [],
  getContext: () => new Proxy({}, { get: (t, k) => (k === "measureText" ? (s) => ({ width: String(s || "").length * 6 }) : k.startsWith("create") ? () => ({ addColorStop() {} }) : () => {}) }),
  getBoundingClientRect: () => ({ width: 720, height: 320, left: 0, top: 0 }) });
const els = {}, role = process.argv[3];
const document = { documentElement: { setAttribute() {}, style: { setProperty() {} } }, querySelectorAll: () => [], addEventListener() {}, body: mkEl(), hidden: false, activeElement: null, title: "",
  querySelector: (s) => (s.startsWith("meta") ? { content: s.includes("token") ? "tok" : s.includes("role") ? role : "" } : (els[s] = els[s] || mkEl())) };
const store = {}, win = { addEventListener() {}, location: { hash: "#/home", hostname: "127.0.0.1", protocol: "http:" }, matchMedia: () => ({ matches: false }) };
const ctx = { document, window: win, globalThis: win, location: win.location, console, fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, Map, Set, WeakMap, isFinite, encodeURIComponent, decodeURIComponent };
ctx.globalThis = ctx;
vm.createContext(ctx);
for (const f of ["ticker_tape.js", "pro_widgets.js", "cockpit_viz.js", "sim_studio.js", "war_room_viz.js", "app.js"]) vm.runInContext(fs.readFileSync(path.join(process.argv[1], f), "utf8"), ctx, { filename: f });
vm.runInContext("globalThis.__T = { DATA, UI, PAGES };", ctx);
const T = ctx.__T, now = Date.now(), fx = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };
const out = { warroom: T.PAGES.risk.render({ sec: "risk", tab: "warroom" }), limits: T.PAGES.risk.render({ sec: "risk", tab: "limits" }) };
T.UI.money = "paper";
for (const m of ["total_12pillar", "omnibus_82", "real_pc"]) { T.UI.heroMode = m; out["home_" + m] = T.PAGES.home.render({ sec: "home", tab: "overview" }); }
process.stdout.write(JSON.stringify(out));
"""

BASE_FX = {
    "/api/overview": {"health": {"bad": []}, "loops": [], "flags": [], "notices": []},
    "/api/runners": {"runners": [{"name": "paper", "equity": 10500.0, "start_equity": 10000.0, "return": 0.05, "ran_age_s": 5, "curve": [], "flags": {}}]},
    "/api/desk": {"testnet_runner": "stack_core", "active": "testnet", "live": {"ok": False, "error": "not connected"}, "mainnet": {"ok": False, "error": "not connected"}, "open": [], "trades": [], "closed": []},
    "/api/apex2": {"venues": [], "trials": 10, "brand": {}, "themes": [], "port_analytics": {"primary": None, "books": {}}, "clone_groups": {"groups": []}, "clock": {"measured": False}, "stops": {}},
    "/api/kill_status": {},
    "/api/war-room": {"pnl_waterfall": {}, "liquidation_clusters": {}, "ai_council": {}, "go_live": {}},
    "/api/cockpit": {"grand_main_stack": {"summary_present": True, "flashloan_mev_suite": {}, "total_system_12pillar_suite": {}, "full_system_omnibus": {}}},
}


def _render(tmp_path, role, **fx_over):
    fx = {**BASE_FX, **fx_over}
    fx = {k: v for k, v in fx.items() if v is not None}
    f = tmp_path / f"fx_{role}.json"
    f.write_text(json.dumps(fx), encoding="utf-8")
    return _node(APP_HARNESS, str(V2), str(f), role)


MAINNET = {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 30000, "max_dd": 0.1, "max_day": 0.03}, "hard_cap": 250000}


@needs_node
def test_war_room_and_limits_show_the_real_cap_to_the_owner_only(tmp_path):
    own = _render(tmp_path, "owner", **{"/api/mainnet": MAINNET})
    view = _render(tmp_path, "viewer", **{"/api/mainnet": MAINNET})
    assert "MAINNET DISARMED · $30,000 CAP" in own["warroom"] and "MAINNET DISARMED · $30,000 CAP" in own["limits"]
    assert "10% DD / 3% Day stop" in own["warroom"]
    for page in ("warroom", "limits"):
        assert "$5k" not in own[page] and "$5k" not in view[page]
        assert "MAINNET DISARMED" in view[page] and "30,000" not in view[page]
    unknown = _render(tmp_path, "owner", **{"/api/mainnet": None})
    assert "MAINNET STATUS –" in unknown["warroom"] and "MAINNET DISARMED" not in unknown["warroom"]


@needs_node
def test_war_room_claims_nothing_without_data(tmp_path):
    wr = _render(tmp_path, "viewer", **{"/api/mainnet": MAINNET})["warroom"]
    for invented in ("7/7 Security Audit PASS", "0.00 Residual", "12/12 OMS", "6/6 UI", "(3/3)", "/10)", "$100,000", "Balanced Book", "BTC-PERP"):
        assert invented not in wr, invented
    assert "Security audit not in the DDQ yet" in wr and "Residual not reported" in wr
    sample = _render(tmp_path, "viewer", **{"/api/war-room": {"pnl_waterfall": {"source": "sample_institutional_model", "start_equity": 100000, "end_equity": 104510, "residual_usd": 0, "reconciled": True}}})["warroom"]
    assert "SAMPLE MODEL · NOT A RESULT" in sample and "0.00 Residual" not in sample


@needs_node
def test_home_hero_counts_come_from_the_payload(tmp_path):
    out = _render(tmp_path, "viewer", **{"/api/mainnet": MAINNET})
    for mode in ("total_12pillar", "omnibus_82"):
        html = out["home_" + mode]
        for invented in ("8/8", "/8 ", "6 vec", "6 vectors", "7/7 crises", "82 sleeves", "82 total sleeves", "91 sleeves", "66 Real-PC", "16 infra models"):
            assert invented not in html, (mode, invented)
    assert "VERIFIED REAL-PC" not in out["home_real_pc"] and "Verified Real-PC" not in out["home_real_pc"]


@needs_node
def test_home_venue_chips_come_from_the_connectivity_check(tmp_path):
    vc = {"venues": [{"id": "binance", "short_label": "Binance", "status_tone": "warn", "headline_status": "STALE FEED · SHADOW"},
                     {"id": "hyperliquid_mainnet", "short_label": "HL Main", "status_tone": "info", "headline_status": "DISARMED · READY"}]}
    html = _render(tmp_path, "owner", **{"/api/mainnet": MAINNET, "/api/venues/connectivity": vc})["home_real_pc"]
    assert '<span class="ax-dot-inline warn"></span>Binance' in html and '<span class="ax-dot-inline "></span>HL Main' in html
    for fabricated in ("Polymarket", "PumpFun", '<span class="ax-dot-inline ok"></span>OKX'):
        assert fabricated not in html
    assert "Venue status not loaded yet" in _render(tmp_path, "owner", **{"/api/mainnet": MAINNET})["home_real_pc"]


LAUNCH_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const host = { innerHTML: "", querySelectorAll() { return []; }, querySelector() { return null; } };
const document = { body: { classList: { contains() { return false; } } }, querySelector(s) { return s === 'meta[name="apex-role"]' ? { content: "owner", getAttribute() { return "owner"; } } : null; } };
const sb = { window: {}, globalThis: {}, document, console, Math, Number, String, Array, Object, Date, JSON, WeakMap, Map, Set, RegExp, parseFloat, parseInt, isFinite, isNaN };
sb.window = sb; sb.globalThis = sb;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sb);
sb.window.ApexFrontier.mountLiveLaunchHub(host, JSON.parse(process.argv[2]), { moneyLabel: "Live", activeAccount: { ok: true, money: "live", equity: 12345, pnl: 0, day: 0, openCount: 0 } });
process.stdout.write(JSON.stringify({ html: host.innerHTML }));
"""


@needs_node
def test_launch_hub_shows_no_projection_and_claims_no_kit_without_data():
    html = _node(LAUNCH_HARNESS, str(V2 / "frontier_viz.js"), "{}")["html"]
    assert "MEASURED MEV CAPTURE · REAL-CHAIN DRY RUN · NO MONEY AT RISK" in html and "No keeper dry run recorded yet." in html
    for invented in ("1,070%", "$147k", "+1,370%", "HYPOTHETICAL 12-MONTH", "Projected Month", "+$15k/mo", "10/10 tamper"):
        assert invented not in html, invented
    assert "Lock Pending" in html and "SEALED" not in html
    assert "pools not verified" in html and "~$0.002" not in html
    assert "Contract Not Compiled" in html and "13.5 KB" not in html and "Not frozen" in html
    assert "$5,000 cap" not in html                           # the cap comes from the hub payload, never a constant


@needs_node
def test_client_suite_white_label_preview_never_invents_returns():
    script = LAUNCH_HARNESS.replace(
        "sb.window.ApexFrontier.mountLiveLaunchHub(host, JSON.parse(process.argv[2]), { moneyLabel: \"Live\", activeAccount: { ok: true, money: \"live\", equity: 12345, pnl: 0, day: 0, openCount: 0 } });",
        "const c = sb.window.ApexFrontier.mountInstitutionalClientSuite(host, JSON.parse(process.argv[2]), {}); if (c && c.setTab) c.setTab('whitelabel');")
    html = _node(script, str(V2 / "frontier_viz.js"), "{}")["html"]
    if "ic-wl-kpis" not in html:
        pytest.skip("white-label preview tab not reachable through this mount")
    assert "44.9" not in html and "2.15" not in html and "14.1" not in html
    assert "Verified CAGR" not in html and "Simulated CAGR (Study)" in html


WATERFALL_HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const sb = { window: {}, console, Math, Number, String, Array, Object, Date, JSON, Map, Set, WeakMap, isFinite, isNaN, parseFloat };
sb.window = sb; sb.globalThis = sb;
vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sb);
const nw = sb.window.ApexWarRoom.normalizeWaterfall;
const live = { source: "live_state", start_equity: 10000, price_alpha: 120, end_equity: 10120, residual_usd: 0, reconciled: true };
process.stdout.write(JSON.stringify({ empty: nw({}).reconciliationBadge, emptyOk: nw({}).reconciled, live: nw(live).reconciliationBadge, liveOk: nw(live).reconciled }));
"""


@needs_node
def test_waterfall_seal_is_earned_by_reported_data_only():
    out = _node(WATERFALL_HARNESS, str(V2 / "war_room_viz.js"))
    assert out["empty"] == "Attribution not reported" and out["emptyOk"] is False
    assert out["live"] == "0.00 Residual Verified" and out["liveOk"] is True
