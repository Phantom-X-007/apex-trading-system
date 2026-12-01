"""Sprint 14 — APEX Terminal v14.0.0 Desktop + Mobile Redesign & Owner Super-Admin Console Tests.

Strictly offline, deterministic verification covering:
  1. VERSION == "14.0.0", apex-shell-v14 service worker, cache-busted /v2/admin_console.js.
  2. Strict fail-closed security boundary on /api/admin/control-plane:
     - Unauthenticated -> 401
     - Viewer / LP token -> 403 (zero cross-tenant or revenue leakage)
     - Defense-in-depth for_viewer("/api/admin/control-plane", ...) -> owner_only=False
     - Owner token -> 200 with verified SHA-256 audit chain, exact Decimal MRR/ARR,
       and masked 16-hex local viewer fingerprints (never raw tokens!)
  3. Full Node VM integration render test across BOTH owner and viewer roles:
     - Owner sees grouped sidebar (COMMAND / EXECUTION / ALPHA & RISK / PLATFORM / SUPER-ADMIN),
       compact v14-exec-strip & v14-ribbon, and mounted window.ApexAdminConsole on #/admin.
     - Viewer has #/admin completely hidden from sidebar, mobile tabbar, Home, and Ctrl+K;
       direct navigation to #/admin fails closed with 403 UI and ZERO controls/secrets.
     - /api/admin/* is strictly blocked from localStorage persistence via NEVER_KEPT.
  4. Mobile PWA touch-target & responsive CSS rules + node --check + security_audit 0 findings.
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


def _viewer_token(monkeypatch, root_dir: Path, name: str = "LP External") -> str:
    vpath = root_dir / "state" / "app" / "viewers.json"
    vpath.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(R, "VIEWERS", vpath)
    R.add_viewer(name)
    vs = R.viewers()
    assert vs and vs[-1].get("token"), vs
    return vs[-1]["token"]


def test_sprint14_version_assets_and_sw_v14(server):
    maj, mn = V.VERSION.split(".")[:2]          # the static shell follows apex/app/version.py
    assert int(maj) >= 19
    assert "/api/admin/control-plane" in S.OWNER_ONLY
    code, body, _ = _req(server, "/api/ping")
    assert code == 200 and json.loads(body)["version"] == S.VERSION

    code, html_bytes, h = _req(server, "/", headers=CK)
    assert code == 200 and h["Content-Type"].startswith("text/html")
    html = html_bytes.decode("utf-8")
    assert f"v{S.VERSION}" in html
    assert re.search(r'src="/v2/admin_console\.js\?v=\d+"', html)

    sc, raw, hdrs = _req(server, "/v2/admin_console.js?v=1")
    assert sc == 200 and hdrs["Content-Type"].startswith("text/javascript")
    assert "immutable" in hdrs["Cache-Control"] and b"ApexAdminConsole" in raw

    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw and V.SHELL.startswith(f"apex-shell-v{maj}-{mn}")
    assert "admin_console" in sw
    assert "hasTokenParam" in sw and "hasAuthTokenMeta" in sw


def test_admin_control_plane_route_strictly_owner_only_and_token_free(server, root, monkeypatch):
    A2._cache.clear()
    # 1. Unauthenticated -> 401
    assert _req(server, "/api/admin/control-plane")[0] == 401

    # 2. Viewer token -> HTTP 403 (fail-closed)
    vtok = _viewer_token(monkeypatch, root, name="External Licensee")
    vcode, vbody, _ = _req(server, "/api/admin/control-plane", headers={"X-APEX-Token": vtok})
    assert vcode == 403
    vtxt = vbody.decode("utf-8")
    assert "tenants" not in vtxt and "mrr" not in vtxt.lower() and vtok not in vtxt

    # 3. Defense-in-depth for_viewer never leaks admin payloads
    red = S.for_viewer("/api/admin/control-plane", {"owner_only": True, "tenants": [{"tenant_id": "t1"}]})
    assert red == {"owner_only": False, "error": "SUPER_ADMIN_ONLY"}

    # 4. Owner token -> 200 complete verified payload with ZERO raw viewer tokens
    code, body, _ = _req(server, "/api/admin/control-plane", headers=HDR)
    assert code == 200
    data = json.loads(body)
    blob = json.dumps(data)
    assert data["owner_only"] is True
    assert data["audit_chain_verified"] is True
    assert isinstance(data["audit_chain"], list) and len(data["audit_chain"]) >= 1
    assert data["kpis"]["active_tenants"] >= 1
    assert float(data["kpis"]["total_mrr_usd"]) > 0.0
    assert data["local_viewer_links"]["count"] >= 1
    assert vtok not in blob
    assert TOKEN not in blob
    for item in data["local_viewer_links"]["items"]:
        assert re.fullmatch(r"[0-9a-f]{16}", item["token_fingerprint"])


def test_admin_control_plane_builder_rejects_non_owner_roles(tmp_path):
    for bad_role in ("viewer", "LICENSED_TENANT_ADMIN", "LICENSED_PRO_TRADER", "LP_READ_ONLY_VIEWER", "admin", "", None):
        with pytest.raises(PermissionError, match="SUPER_ADMIN_ONLY"):
            A2.admin_control_plane(root=tmp_path, role=bad_role, ttl_s=0.0)


SPRINT14_VM_HARNESS = r"""
const fs = require("fs"), path = require("path"), vm = require("vm");
const mkEl = () => {
  const e = {
    innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "",
    dataset: {}, style: { setProperty() {} }, children: [],
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute() {}, getAttribute: () => null,
    addEventListener() {}, removeEventListener() {},
    appendChild() {}, focus() {}, showModal() {}, close() {}, remove() {},
    querySelector(sel) { return e._q && e._q[sel] || null; },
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
const win = { addEventListener() {}, location: { hash: "#/admin", hostname: "127.0.0.1", protocol: "http:" }, matchMedia: () => ({ matches: false }) };
const ctx = {
  document, window: win, globalThis: win, location: win.location, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, Map, Set, WeakMap, isFinite, encodeURIComponent, decodeURIComponent,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
const v2Dir = process.argv[2];
for (const f of ["ticker_tape.js", "pro_widgets.js", "cockpit_viz.js", "sim_studio.js", "war_room_viz.js", "admin_console.js", "app.js"]) {
  vm.runInContext(fs.readFileSync(path.join(v2Dir, f), "utf8"), ctx, { filename: f });
}
vm.runInContext("globalThis.__S14 = { DATA, UI, PAGES, drawChrome, mountWowWidgets, cmdItems, saveCache };", ctx);
const T = ctx.__S14, now = Date.now();
const fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };

// Verify /api/admin/control-plane is NEVER cached into localStorage
T.saveCache("/api/admin/control-plane", fx["/api/admin/control-plane"]);
const cachedKeys = Object.keys(store);

T.drawChrome({ sec: "admin", tab: "control" });
const homeHtml = T.PAGES.home.render({ sec: "home", tab: "overview" });
const adminHtml = T.PAGES.admin.render({ sec: "admin", tab: "control" });
const host = mkEl();
els["#view"]._q = { "#admin-console-host": host };
T.mountWowWidgets({ sec: "admin", tab: "control" });

process.stdout.write(JSON.stringify({
  railHtml: (els["#rail-links"] || {}).innerHTML || "",
  tabbarHtml: (els["#tabbar"] || {}).innerHTML || "",
  homeHtml,
  adminHtml,
  mountedAdminHtml: host.innerHTML || "",
  cmdLabels: T.cmdItems().map((x) => x.label),
  cachedKeys,
  hasAdminGlobal: !!win.ApexAdminConsole,
}));
"""


def test_sprint14_desktop_mobile_and_admin_console_vm(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    A2._cache.clear()
    fx = {
        "/api/overview": {"health": {"bad": []}, "loops": [], "flags": [], "notices": []},
        "/api/runners": {"runners": [{"name": "paper", "equity": 10500.0, "start_equity": 10000.0, "return": 0.05, "ran_age_s": 5, "curve": [], "flags": {}}]},
        "/api/desk": {"testnet_runner": "stack_core", "active": "testnet", "live": {"ok": True, "venue": "Hyperliquid testnet", "equity": 12000.0, "windows": {"track": {"total_pnl": 500.0}, "1d": {"total_pnl": 42.0}}, "curves": {"track": {"pnl": []}}, "open": [], "feed": [], "closed": []}, "mainnet": {"ok": False, "error": "not connected"}, "open": [], "trades": [], "closed": []},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000}, "hard_cap": 5000},
        "/api/apex2": {"venues": [], "trials": 10, "brand": {"product_name": "APEX Terminal", "edition": "Institutional"}, "intafaced_mm": A2.intafaced_mm(REPO_ROOT), "investor_tearsheet": A2.investor_tearsheet(REPO_ROOT), "themes": A2.themes(), "port_analytics": {"primary": None, "books": {}}, "clone_groups": {"groups": []}, "clock": {"measured": False, "source": "h"}, "stops": {}},
        "/api/cockpit": A2.cockpit(REPO_ROOT, role="owner", ttl_s=0.0),
        "/api/admin/control-plane": A2.admin_control_plane(REPO_ROOT, role="owner", ttl_s=0.0),
    }
    h_file = tmp_path / "s14.js"
    fx_file = tmp_path / "fx14.json"
    h_file.write_text(SPRINT14_VM_HARNESS, encoding="utf-8")
    fx_file.write_text(json.dumps(fx), encoding="utf-8")

    # Owner check
    ro = subprocess.run([node, str(h_file), str(V2), str(fx_file), "owner"], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert ro.returncode == 0, ro.stderr
    owner = json.loads(ro.stdout)
    assert owner["hasAdminGlobal"] is True
    assert not any("admin" in k for k in owner["cachedKeys"]), owner["cachedKeys"]
    # v21 regrouped the rail: Admin now sits under the owner-only INTERNAL OPS group (was SUPER-ADMIN)
    assert "INTERNAL OPS" in owner["railHtml"] and 'href="#/admin"' in owner["railHtml"]
    assert 'href="#/admin"' in owner["tabbarHtml"]
    # v21 home: the money ribbon/exec strip gave way to the account bar + Capital in Motion hero
    assert 'data-frontier-home="1"' in owner["homeHtml"]
    assert 'id="admin-console-host"' in owner["adminHtml"]
    assert "OWNER-ONLY CONTROL PLANE" in owner["mountedAdminHtml"]
    assert any("SUPER-ADMIN CONSOLE" in lbl for lbl in owner["cmdLabels"])

    # Viewer check: strictly hidden & fail-closed
    rv = subprocess.run([node, str(h_file), str(V2), str(fx_file), "viewer"], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert rv.returncode == 0, rv.stderr
    viewer = json.loads(rv.stdout)
    assert 'href="#/admin"' not in viewer["railHtml"]
    assert 'href="#/admin"' not in viewer["tabbarHtml"]
    assert 'href="#/admin"' not in viewer["homeHtml"]
    assert not any("SUPER-ADMIN" in lbl or lbl == "Admin" for lbl in viewer["cmdLabels"])
    assert "403" in viewer["adminHtml"] and "Super-Admin Access Restricted" in viewer["adminHtml"]
    assert viewer["mountedAdminHtml"] == ""
    assert "data-act=" not in viewer["adminHtml"]


def test_sprint14_mobile_css_and_security_audit_clean():
    css = (V2 / "wow_skin.css").read_text(encoding="utf-8")
    assert ".v14-exec-strip" in css
    assert ".rail-group" in css
    assert "scroll-snap-type: x proximity" in css  # scrollable mobile bottom tabbar

    rep = SA.run_audit(REPO_ROOT)
    assert rep["ok"] is True, rep["findings"]
    assert rep["counts"]["CRITICAL"] == 0 and rep["counts"]["HIGH"] == 0
    assert rep["findings"] == [], rep["findings"]
