"""Sprint 16 — APEX Terminal v16.0.0 Full Institutional Integration Suite.

Strictly offline, deterministic verification covering:
  1. VERSION == "16.0.0", apex-shell-v16 service worker, cache-busted /v2/venue_hub.js & /v2/predictions_viz.js.
  2. Read-only /api/venues/connectivity & /api/predictions routes:
     - Unauthenticated -> 401
     - Owner -> 200 complete live payloads
     - Viewer -> 200 strictly scrubbed (zero full 0x addresses, zero local checkout root paths)
  3. /api/cockpit embeds live 4-layer venue_connectivity overlay onto Constellation nodes.
  4. Full Node VM integration loading ALL 10 v2 visualization scripts + app.js across BOTH owner & viewer:
     - Home › Overview renders compact 4-dot D·A·K·E venue connectivity grid
     - Home › Cockpit mounts 3-tier Constellation + synced VenueHub (onSelect -> selectVenue)
     - Treasury › Venues and accounts mounts full 4-layer 11-venue Connectivity Command Center
     - Strategies › Predictions and performance mounts Equity/Drawdown SVG charts, 9 live on-disk engine cards,
       filterable Causal Predictions Board, and 12x12 Correlation Matrix SVG
     - Strategies › Prime stack and arsenal mounts 75-engine catalog + 10-pillar Radar & Capacity SVGs
     - Markets › Options mounts SVI Vol Smile & Convex Crash Payoff SVGs
     - Viewer has ZERO data-act=, /export/, or /track_record.html across all mounted views
  5. node --check on ALL 14 JS files + apex.security_audit 0 findings.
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


def _viewer_token(monkeypatch, root_dir: Path, name: str = "LP Institutional") -> str:
    vpath = root_dir / "state" / "app" / "viewers.json"
    vpath.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(R, "VIEWERS", vpath)
    R.add_viewer(name)
    vs = R.viewers()
    assert vs and vs[-1].get("token"), vs
    return vs[-1]["token"]


def test_sprint16_version_assets_and_sw_v16(server):
    maj, mn = V.VERSION.split(".")[:2]          # the static shell follows apex/app/version.py
    assert int(maj) >= 19
    code, body, _ = _req(server, "/api/ping")
    assert code == 200 and json.loads(body)["version"] == S.VERSION

    code, html_bytes, h = _req(server, "/", headers=CK)
    assert code == 200 and h["Content-Type"].startswith("text/html")
    html = html_bytes.decode("utf-8")
    assert f"v{S.VERSION}" in html
    for asset in ("venue_hub.js", "predictions_viz.js", "arsenal_viz.js", "cockpit_viz.js", "frontier_viz.js"):
        assert re.search(rf'src="/v2/{re.escape(asset)}\?v=\d+"', html), asset
        sc, raw, hdrs = _req(server, f"/v2/{asset}?v=1")
        assert sc == 200 and hdrs["Content-Type"].startswith("text/javascript") and "immutable" in hdrs["Cache-Control"]
        assert len(raw) > 500

    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw and V.SHELL.startswith(f"apex-shell-v{maj}-{mn}")
    # v16.1.0 mobile safe-area & zero-overlap regression locks
    app_css = (REPO_ROOT / "apex" / "app" / "static" / "v2" / "app.css").read_text(encoding="utf-8")
    wow_css = (REPO_ROOT / "apex" / "app" / "static" / "v2" / "wow_skin.css").read_text(encoding="utf-8")
    term_css = (REPO_ROOT / "apex" / "app" / "static" / "v2" / "terminal.css").read_text(encoding="utf-8")
    assert "env(safe-area-inset-top" in app_css and "env(safe-area-inset-top" in wow_css
    assert ".acp-org-grid" in wow_css and "display-mode: standalone" in wow_css
    assert ".port-grid" in term_css and "repeat(2, minmax(0, 1fr))" in term_css
    assert "venue_hub" in sw and "predictions_viz" in sw
    assert "hasTokenParam" in sw and "hasAuthTokenMeta" in sw


@pytest.mark.parametrize("path", ["/api/venues/connectivity", "/api/predictions"])
def test_sprint16_api_routes_auth_and_viewer_scrub(server, root, monkeypatch, path):
    A2._cache.clear()
    if path == "/api/predictions":
        A2.predictions(root, ttl_s=0.0)
    assert _req(server, path)[0] == 401

    code, body, h = _req(server, path, headers=HDR)
    assert code == 200 and h["Content-Type"].startswith("application/json")
    owner_data = json.loads(body)
    assert isinstance(owner_data, dict)

    vtok = _viewer_token(monkeypatch, root)
    vcode, vbody, _ = _req(server, path, headers={"X-APEX-Token": vtok})
    assert vcode == 200
    vtxt = json.dumps(json.loads(vbody))
    assert not FULL_ADDR_RE.search(vtxt), f"Raw 0x address leaked on {path}"
    assert str(root) not in vtxt, f"Local root path leaked on {path}"

    if path == "/api/venues/connectivity":
        assert len(owner_data["venues"]) == 11
        assert owner_data["summary"]["total_venues"] == 11
        assert isinstance(owner_data["summary"]["verified_adapter_venues"], int)
        real_vc = A2.venue_connectivity(REPO_ROOT, ttl_s=0.0)
        assert real_vc["summary"]["verified_adapter_venues"] == 11
        assert real_vc["summary"]["total_verified_loc"] > 10_000
    elif path == "/api/predictions":
        assert owner_data["summary"]["live_order_capable"] is False
        assert owner_data["stack_performance"]["available"] is True
        assert len(owner_data["stack_performance"]["stacks"]) >= 5
        assert len(owner_data["live_forward_engines"]) == 9
        assert len(owner_data["alpha_predictions"]) >= 5


def test_sprint16_cockpit_enriches_constellation_with_4layer_pipeline():
    A2._cache.clear()
    ck = A2.cockpit(REPO_ROOT, role="owner", ttl_s=0.0)
    assert "venue_connectivity" in ck
    assert len(ck["venue_connectivity"]["venues"]) == 11
    spokes = [n for n in ck["constellation"]["nodes"] if not n.get("is_hub")]
    assert any(isinstance(n.get("pipeline"), dict) for n in spokes), "Constellation nodes missing 4-layer pipeline overlay"


SPRINT16_VM_HARNESS = r"""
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
    getContext: () => ({
      setTransform() {}, save() {}, restore() {}, clearRect() {}, fillRect() {}, strokeRect() {},
      beginPath() {}, closePath() {}, moveTo() {}, lineTo() {}, quadraticCurveTo() {}, arc() {},
      ellipse() {}, rect() {}, clip() {}, fill() {}, stroke() {}, fillText() {}, setLineDash() {},
      measureText: (t) => ({ width: String(t || "").length * 6.5 }),
      createLinearGradient: () => ({ addColorStop() {} }),
      createRadialGradient: () => ({ addColorStop() {} }),
    }),
    getBoundingClientRect: () => ({ width: 980, height: 490, left: 0, top: 0 }),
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
const win = { addEventListener() {}, location: { hash: "#/strategies/predictions", hostname: "127.0.0.1", protocol: "http:" }, matchMedia: () => ({ matches: false }) };
const ctx = {
  document, window: win, globalThis: win, location: win.location, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, Map, Set, WeakMap, isFinite, encodeURIComponent, decodeURIComponent,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
const v2Dir = process.argv[2];
for (const f of ["ticker_tape.js", "pro_widgets.js", "cockpit_viz.js", "sim_studio.js", "war_room_viz.js", "admin_console.js", "arsenal_viz.js", "venue_hub.js", "predictions_viz.js", "app.js"]) {
  vm.runInContext(fs.readFileSync(path.join(v2Dir, f), "utf8"), ctx, { filename: f });
}
vm.runInContext("globalThis.__S16 = { DATA, UI, SECTIONS, PAGES, mountWowWidgets, cmdItems };", ctx);
const T = ctx.__S16, now = Date.now();
const fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };

// 1. Home Overview compact venue connectivity grid
const homeHtml = T.PAGES.home.render({ sec: "home", tab: "overview" });

// 2. Home Cockpit 3-tier Constellation + synced VenueHub
const cockpitShell = T.PAGES.home.render({ sec: "home", tab: "cockpit" });
const ckConst = mkEl(), ckHub = mkEl(), ckDial = mkEl(), ckReg = mkEl();
els["#view"]._q = { "#ck-constellation": ckConst, "#cockpit-venue-hub": ckHub, "#ck-risk-dial": ckDial, "#ck-regime-ribbon": ckReg };
T.mountWowWidgets({ sec: "home", tab: "cockpit" });

// 3. Treasury > Venues and accounts full VenueHub
const venuesShell = T.PAGES.treasury.render({ sec: "treasury", tab: "venues" });
const trHub = mkEl();
els["#view"]._q = { "#treasury-venue-hub": trHub };
T.mountWowWidgets({ sec: "treasury", tab: "venues" });

// 4. Strategies > Predictions and performance
const predShell = T.PAGES.strategies.render({ sec: "strategies", tab: "predictions" });
const prHost = mkEl();
els["#view"]._q = { "#predictions-host": prHost };
T.mountWowWidgets({ sec: "strategies", tab: "predictions" });

// 5. Strategies > Prime stack and arsenal (75 engines + radar/capacity SVGs)
const arShell = T.PAGES.strategies.render({ sec: "strategies", tab: "arsenal" });
const arHost = mkEl();
els["#view"]._q = { "#arsenal-host": arHost };
T.mountWowWidgets({ sec: "strategies", tab: "arsenal" });

// 6. Markets > Options (SVI smile + crash payoff SVGs)
const opShell = T.PAGES.markets.render({ sec: "markets", tab: "options" });
const opHost = mkEl();
els["#view"]._q = { "#options-surface-host": opHost };
T.mountWowWidgets({ sec: "markets", tab: "options" });

process.stdout.write(JSON.stringify({
  globals: {
    venueHub: !!win.ApexVenueHub,
    predictions: !!win.ApexPredictions,
    arsenal: !!win.ApexArsenal,
    cockpit: !!win.ApexCockpit,
  },
  homeHtml,
  cockpitShell,
  mountedCkHub: ckHub.innerHTML || "",
  venuesShell,
  mountedTrHub: trHub.innerHTML || "",
  predShell,
  mountedPred: prHost.innerHTML || "",
  mountedArsenal: arHost.innerHTML || "",
  mountedOptions: opHost.innerHTML || "",
  cmdLabels: T.cmdItems().map((x) => x.label),
}));
"""


def test_sprint16_full_v16_integration_in_node_vm(tmp_path):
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
        "/api/apex2": {"venues": A2.venues(), "accounts": A2.accounts(), "trials": 320, "brand": {"product_name": "APEX Terminal", "edition": "Institutional"}, "intafaced_mm": A2.intafaced_mm(REPO_ROOT), "investor_tearsheet": A2.investor_tearsheet(REPO_ROOT), "themes": A2.themes(), "port_analytics": {"primary": None, "books": {}}, "clone_groups": {"groups": []}, "clock": {"measured": False, "source": "h"}, "stops": {}},
        "/api/cockpit": A2.cockpit(REPO_ROOT, role="owner", ttl_s=0.0),
        "/api/venues/connectivity": A2.venue_connectivity(REPO_ROOT, ttl_s=0.0),
        "/api/predictions": A2.predictions(REPO_ROOT, ttl_s=0.0),
        "/api/arsenal": A2.arsenal(REPO_ROOT, ttl_s=0.0),
        "/api/options": A2.options_surface(REPO_ROOT, ttl_s=0.0),
    }
    h_file = tmp_path / "s16.js"
    fx_file = tmp_path / "fx16.json"
    h_file.write_text(SPRINT16_VM_HARNESS, encoding="utf-8")
    fx_file.write_text(json.dumps(fx), encoding="utf-8")

    for role in ("owner", "viewer"):
        r = subprocess.run([node, str(h_file), str(V2), str(fx_file), role], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, f"VM failed ({role}): {r.stderr}"
        out = json.loads(r.stdout)
        assert all(out["globals"].values()), out["globals"]
        assert "vh-compact-grid" in out["homeHtml"]
        assert 'id="cockpit-venue-hub"' in out["cockpitShell"]
        assert "vh-root" in out["mountedCkHub"] or "Hyperliquid" in out["mountedCkHub"]
        assert "vh-root" in out["mountedTrHub"] or "Hyperliquid" in out["mountedTrHub"]
        assert 'data-pr-svg="equity"' in out["mountedPred"]
        assert 'data-pr-svg="corr"' in out["mountedPred"]
        assert 'data-ar-svg="radar"' in out["mountedArsenal"]
        assert 'data-ar-svg="capacity"' in out["mountedArsenal"]
        assert 'data-ar-svg="svi-smile"' in out["mountedOptions"]
        assert 'data-ar-svg="crash-payoff"' in out["mountedOptions"]
        assert any("LIVE PREDICTIONS" in lbl for lbl in out["cmdLabels"])
        assert any("110-ENGINE" in lbl for lbl in out["cmdLabels"])
        if role == "viewer":
            for k in ("homeHtml", "mountedCkHub", "mountedTrHub", "mountedPred", "mountedArsenal", "mountedOptions"):
                assert "data-act=" not in out[k], k
                assert "/export/" not in out[k], k
                assert "/track_record.html" not in out[k], k


def test_sprint16_all_14_js_files_and_security_audit_clean():
    node = shutil.which("node")
    if node:
        js_files = sorted(V2.glob("*.js")) + [STATIC / "sw.js"]
        assert len(js_files) >= 14
        for f in js_files:
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
            assert r.returncode == 0, f"node --check failed for {f.name}: {r.stderr}"
    rep = SA.run_audit(REPO_ROOT)
    assert rep["ok"] is True, rep["findings"]
    assert rep["counts"]["CRITICAL"] == 0 and rep["counts"]["HIGH"] == 0
    assert rep["findings"] == [], rep["findings"]
