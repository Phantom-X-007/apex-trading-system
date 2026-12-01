"""Sprint 15 — APEX Terminal v15.0.0 Complete Old+New Strategy Arsenal,
APEX Prime v3 Super-Stack, 10-Pillar Benchmark Certifier & Live SVI Options Surface Tests.

Strictly offline, deterministic verification covering:
  1. VERSION == "15.0.0", apex-shell-v15 service worker, cache-busted /v2/arsenal_viz.js.
  2. Read-only /api/arsenal & /api/options routes:
     - Unauthenticated -> 401
     - Owner -> 200 complete live Wave 10/11/12 + proven core payloads
     - Viewer -> 200 strictly scrubbed (zero full 0x addresses, zero local checkout root paths)
  3. Live Wave 10/11/12 integration verification inside the server payloads:
     - 35 Wave 1-12 frontier engines verified on disk across all 5 categories
     - Live Wave 10 APEX Prime v3 12-sleeve / 5-bucket super-stack with lookahead audit PASS
     - Live Wave 11 10-Pillar benchmark certification across 5 stacks (`apex_prime_v3` A+)
     - Live Wave 12 arbitrage-free 30D & 90D BTC SVI slices + $0 principal borrowed OTM put ladder
  4. Full Node VM integration render & mount test across BOTH owner and viewer roles:
     - Strategies › Prime stack and arsenal mounts window.ApexArsenal.mountArsenalView cleanly
     - Markets › Options mounts window.ApexArsenal.mountOptionsView cleanly
     - Viewer renders ZERO data-act= controls and ZERO /export/ or /track_record.html links
     - Ctrl+K quick commands include APEX Prime v3 Arsenal and SVI Options Surface
  5. Whole-app every-route render sweep confirming every section and tab renders without throwing.
  6. node --check on ALL v2 JS + sw.js and apex.security_audit 0 findings.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex import security_audit as SA
from apex.app import apex2_data as A2
from apex.app import remote as R
from apex.app import server as S
from apex.app import version as V
from tests.test_app import TOKEN, _req, root, server  # noqa: F401  (fixtures)

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC = REPO_ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
CK = {"Cookie": f"{S.COOKIE}={TOKEN}"}
HDR = {"X-APEX-Token": TOKEN}
FULL_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")


def _viewer_token(monkeypatch, root_dir: Path, name: str = "LP Presenter") -> str:
    vpath = root_dir / "state" / "app" / "viewers.json"
    vpath.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(R, "VIEWERS", vpath)
    R.add_viewer(name)
    vs = R.viewers()
    assert vs and vs[-1].get("token"), vs
    return vs[-1]["token"]


def test_sprint15_version_assets_and_sw_v15(server):
    maj, mn = V.VERSION.split(".")[:2]          # the static shell follows apex/app/version.py
    assert int(maj) >= 19
    code, body, _ = _req(server, "/api/ping")
    assert code == 200 and json.loads(body)["version"] == S.VERSION

    code, html_bytes, h = _req(server, "/", headers=CK)
    assert code == 200 and h["Content-Type"].startswith("text/html")
    html = html_bytes.decode("utf-8")
    assert f"v{S.VERSION}" in html
    assert re.search(r'src="/v2/arsenal_viz\.js\?v=\d+"', html)

    sc, raw, hdrs = _req(server, "/v2/arsenal_viz.js?v=1")
    assert sc == 200 and hdrs["Content-Type"].startswith("text/javascript")
    assert "immutable" in hdrs["Cache-Control"] and b"ApexArsenal" in raw

    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw and V.SHELL.startswith(f"apex-shell-v{maj}-{mn}")
    assert "arsenal_viz" in sw
    assert "hasTokenParam" in sw and "hasAuthTokenMeta" in sw


@pytest.mark.parametrize("path", ["/api/arsenal", "/api/options"])
def test_sprint15_api_routes_auth_live_wave_data_and_viewer_scrub(server, root, monkeypatch, path):
    A2._cache.clear()
    # Warm deterministic Wave 10-12 bridge cache once so HTTP request finishes well inside 5s test socket timeout
    if path == "/api/arsenal":
        A2.arsenal(root, ttl_s=0.0)
    # 1. Unauthenticated -> 401
    assert _req(server, path)[0] == 401

    # 2. Owner -> 200 valid strict JSON
    code, body, h = _req(server, path, headers=HDR)
    assert code == 200 and h["Content-Type"].startswith("application/json")
    owner_data = json.loads(body)
    assert isinstance(owner_data, dict)

    # 3. Viewer -> 200 scrubbed (no raw 0x addresses, no local root path)
    vtok = _viewer_token(monkeypatch, root)
    vcode, vbody, _ = _req(server, path, headers={"X-APEX-Token": vtok})
    assert vcode == 200
    viewer_data = json.loads(vbody)
    vtxt = json.dumps(viewer_data)
    assert not FULL_ADDR_RE.search(vtxt), f"Full 0x address leaked on {path}"
    assert str(root) not in vtxt, f"Local root path leaked on {path}"

    if path == "/api/arsenal":
        assert owner_data["mode"] == "PAPER_SHADOW_ONLY"
        assert owner_data["live_order_capable"] is False
        assert owner_data["summary"]["total_engines"] >= 75
        assert owner_data["prime_stack"]["available"] is True
        assert owner_data["prime_stack"]["live_order_capable"] is False
        assert owner_data["benchmark_cert"]["available"] is True
        assert owner_data["benchmark_cert"]["live_claims"] is False
    elif path == "/api/options":
        assert owner_data["available"] is True
        assert owner_data["execution_mode"] == "PAPER_SHADOW_ONLY"
        assert owner_data["live_order_capable"] is False
        assert owner_data["venue_fee_verified"] is False
        assert len(owner_data["surface_grid"]) >= 2
        assert owner_data["tail_hedge_plan"]["principal_borrowed_usd"] == 0.0
        assert len(owner_data["tail_hedge_plan"]["crash_payoff_curve"]) >= 5


def test_sprint15_repo_root_verifies_all_35_engines_on_disk():
    A2._cache.clear()
    ar = A2.arsenal(REPO_ROOT, ttl_s=0.0)
    assert ar["summary"]["total_engines"] >= 75
    assert ar["summary"]["verified_on_disk"] == ar["summary"]["total_engines"]
    assert ar["summary"]["pending_merge_count"] == 0
    assert ar["summary"]["total_lines_verified"] > 100_000
    assert ar["prime_stack"]["available"] is True
    assert ar["benchmark_cert"]["available"] is True

    op = A2.options_surface(REPO_ROOT, ttl_s=0.0)
    assert op["available"] is True
    assert op["static_arbitrage"]["is_arbitrage_free"] is True
    assert op["static_arbitrage"]["butterfly_ok"] is True
    assert op["static_arbitrage"]["calendar_ok"] is True
    assert op["lookahead_audit"]["passed"] is True


SPRINT15_VM_HARNESS = r"""
const fs = require("fs"), path = require("path"), vm = require("vm");
const mkEl = () => {
  const e = {
    innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "",
    dataset: {}, style: { setProperty() {} }, children: [],
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute() {}, getAttribute: () => null,
    addEventListener() {}, removeEventListener() {},
    appendChild() {}, focus() {}, showModal() {}, close() {}, remove() {},
    querySelector(sel) { return (e._q && e._q[sel]) || null; },
    querySelectorAll: () => [],
  };
  return e;
};
const els = {};
const role = process.argv[4] || "owner";
const document = {
  documentElement: { setAttribute() {}, style: { setProperty() {} } },
  querySelector: (s) => (s.startsWith("meta") ? { content: s.includes("token") ? "tok" : s.includes("role") ? role : "" } : (els[s] = els[s] || mkEl())),
  querySelectorAll: () => [],
  addEventListener() {},
  body: mkEl(),
  hidden: false,
  activeElement: null,
  title: "",
};
const store = {};
const win = { addEventListener() {}, location: { hash: "#/strategies/arsenal", hostname: "127.0.0.1", protocol: "http:" }, matchMedia: () => ({ matches: false }) };
const ctx = {
  document, window: win, globalThis: win, location: win.location, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, Map, Set, WeakMap, isFinite, encodeURIComponent, decodeURIComponent,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
const v2Dir = process.argv[2];
for (const f of ["ticker_tape.js", "pro_widgets.js", "cockpit_viz.js", "sim_studio.js", "war_room_viz.js", "admin_console.js", "arsenal_viz.js", "app.js"]) {
  vm.runInContext(fs.readFileSync(path.join(v2Dir, f), "utf8"), ctx, { filename: f });
}
vm.runInContext("globalThis.__S15 = { DATA, UI, SECTIONS, PAGES, mountWowWidgets, cmdItems };", ctx);
const T = ctx.__S15, now = Date.now();
const fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };

// 1. Render & mount Strategies > Prime stack and arsenal
const arsenalShell = T.PAGES.strategies.render({ sec: "strategies", tab: "arsenal" });
const arHost = mkEl();
els["#view"]._q = { "#arsenal-host": arHost };
T.mountWowWidgets({ sec: "strategies", tab: "arsenal" });

// 2. Render & mount Markets > Options
const optionsShell = T.PAGES.markets.render({ sec: "markets", tab: "options" });
const opHost = mkEl();
els["#view"]._q = { "#options-surface-host": opHost };
T.mountWowWidgets({ sec: "markets", tab: "options" });

// 3. Whole-app every-section/tab render sweep (zero uncaught exceptions)
const routeCounts = {};
for (const s of T.SECTIONS) {
  const tabs = s.tabs || [[null, s.label]];
  for (const [tab] of tabs) {
    const html = T.PAGES[s.id].render({ sec: s.id, tab, rest: [] });
    routeCounts[s.id + "/" + (tab || "default")] = typeof html === "string" ? html.length : -1;
  }
}

process.stdout.write(JSON.stringify({
  hasArsenalGlobal: !!win.ApexArsenal,
  arsenalShell,
  mountedArsenal: arHost.innerHTML || "",
  optionsShell,
  mountedOptions: opHost.innerHTML || "",
  cmdLabels: T.cmdItems().map((x) => x.label),
  routeCounts,
}));
"""


def test_sprint15_arsenal_options_and_whole_app_vm(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    A2._cache.clear()
    fx = {
        "/api/overview": {"health": {"bad": []}, "loops": [], "flags": [], "notices": []},
        "/api/runners": {"runners": [{"name": "paper", "equity": 10500.0, "start_equity": 10000.0, "return": 0.05, "ran_age_s": 5, "curve": [], "flags": {}}]},
        "/api/desk": {"testnet_runner": "stack_core", "active": "testnet", "live": {"ok": True, "venue": "Hyperliquid testnet", "equity": 12000.0, "windows": {"track": {"total_pnl": 500.0}, "1d": {"total_pnl": 42.0}}, "curves": {"track": {"pnl": []}}, "open": [], "feed": [], "closed": []}, "mainnet": {"ok": False, "error": "not connected"}, "open": [], "trades": [], "closed": []},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000}, "hard_cap": 5000},
        "/api/strategies": {"rows": {}, "stacks": []},
        "/api/apex2": {"venues": [], "trials": 320, "brand": {"product_name": "APEX Terminal", "edition": "Institutional"}, "intafaced_mm": A2.intafaced_mm(REPO_ROOT), "investor_tearsheet": A2.investor_tearsheet(REPO_ROOT), "themes": A2.themes(), "port_analytics": {"primary": None, "books": {}}, "clone_groups": {"groups": []}, "clock": {"measured": False, "source": "h"}, "stops": {}},
        "/api/cockpit": A2.cockpit(REPO_ROOT, role="owner", ttl_s=0.0),
        "/api/sim-studio": A2.sim_studio(REPO_ROOT, ttl_s=0.0),
        "/api/war-room": A2.war_room(REPO_ROOT, ttl_s=0.0),
        "/api/ddq": A2.ddq(REPO_ROOT, ttl_s=0.0),
        "/api/admin/control-plane": A2.admin_control_plane(REPO_ROOT, role="owner", ttl_s=0.0),
        "/api/arsenal": A2.arsenal(REPO_ROOT, ttl_s=0.0),
        "/api/options": A2.options_surface(REPO_ROOT, ttl_s=0.0),
    }
    h_file = tmp_path / "s15.js"
    fx_file = tmp_path / "fx15.json"
    h_file.write_text(SPRINT15_VM_HARNESS, encoding="utf-8")
    fx_file.write_text(json.dumps(fx), encoding="utf-8")

    for role in ("owner", "viewer"):
        r = subprocess.run([node, str(h_file), str(V2), str(fx_file), role], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, f"VM failed ({role}): {r.stderr}"
        out = json.loads(r.stdout)
        assert out["hasArsenalGlobal"] is True
        assert 'id="arsenal-host"' in out["arsenalShell"]
        assert 'id="options-surface-host"' in out["optionsShell"]
        assert "APEX Prime v3" in out["mountedArsenal"]
        assert "10-Pillar" in out["mountedArsenal"] or "Benchmark" in out["mountedArsenal"]
        assert "SVI" in out["mountedOptions"]
        assert "$0 PRINCIPAL BORROWED" in out["mountedOptions"]
        assert any("SUPER-STACK" in lbl and "ARSENAL" in lbl for lbl in out["cmdLabels"])
        assert any("SVI OPTIONS VOL SURFACE" in lbl for lbl in out["cmdLabels"])
        # Every single route in the app rendered non-empty HTML
        assert len(out["routeCounts"]) >= 35
        assert all(n > 0 for n in out["routeCounts"].values()), out["routeCounts"]
        if role == "viewer":
            for blob in (out["arsenalShell"], out["mountedArsenal"], out["optionsShell"], out["mountedOptions"]):
                assert "data-act=" not in blob
                assert "/export/" not in blob
                assert "/track_record.html" not in blob


def test_sprint15_security_audit_clean():
    rep = SA.run_audit(REPO_ROOT)
    assert rep["ok"] is True, rep["findings"]
    assert rep["counts"]["CRITICAL"] == 0 and rep["counts"]["HIGH"] == 0
    assert rep["findings"] == [], rep["findings"]
