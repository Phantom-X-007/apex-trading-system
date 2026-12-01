"""Sprint 13 — Flagship WOW-Factor APEX Terminal v13 Integration Test Suite.

Strictly offline, deterministic verification covering:
  1. Wave 1 Audit Finding #12 fix in ``apex2_data.cross_venue_matrix()``:
     - Actual recorded timestamp parsing (``read_at`` / ``venue_ts`` / ``t`` / ``at`` / ``time``)
     - Freshness-gated ``connected`` / ``fresh`` / ``has_data`` / ``stale`` / ``age_s`` / ``last_ts`` per venue & per spread leg
     - Hyperliquid ``bin_rate`` annualisation via ``bin_interval_h`` (no hardcoded 8.0)
  2. Sprint 13 read-only API routes & HTML report:
     - ``/api/cockpit``, ``/api/sim-studio``, ``/api/war-room``, ``/api/ddq``, ``/reports/ddq.html``
     - 401 unauthenticated, 200 owner, 200 viewer with strict redaction & read-only isolation
  3. Static asset serving, cache-busting ``?v=<mtime>``, ``VERSION == "13.0.0"``, and ``sw.js`` at ``apex-shell-v13``.
  4. ``node --check`` on EVERY ``.js`` file in ``apex/app/static/v2/`` and ``apex/app/static/sw.js``.
  5. Full Node VM integration render test loading all 5 WOW JS modules + ``app.js`` together.
  6. ``apex.security_audit.run_audit`` returning 0 criticals / 0 findings.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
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

WOW_ASSETS = (
    ("wow_skin.css", "text/css"),
    ("ticker_tape.js", "text/javascript"),
    ("pro_widgets.js", "text/javascript"),
    ("cockpit_viz.js", "text/javascript"),
    ("sim_studio.js", "text/javascript"),
    ("war_room_viz.js", "text/javascript"),
)


def _viewer_token(monkeypatch, root_dir: Path) -> str:
    vpath = root_dir / "state" / "app" / "viewers.json"
    vpath.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(R, "VIEWERS", vpath)
    R.add_viewer("LP Reviewer")
    vs = R.viewers()
    assert vs and vs[0].get("token"), vs
    return vs[0]["token"]


# ------------------------------------------------------------------------------------------------ 1. Finding #12: cross_venue_matrix freshness & bin_interval_h
def test_finding12_cross_venue_matrix_freshness_and_stale_flags(tmp_path):
    now = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)
    fresh_ts = (now - timedelta(minutes=15)).isoformat().replace("+00:00", "Z")
    stale_ts = (now - timedelta(hours=6)).isoformat().replace("+00:00", "Z")

    hl_dir = tmp_path / "hyperliquid"
    bin_dir = tmp_path / "binance"
    okx_dir = tmp_path / "okx"
    for d in (hl_dir, bin_dir, okx_dir):
        d.mkdir(parents=True)

    # Fresh Hyperliquid row using `read_at`
    (hl_dir / "2026-11-22.jsonl").write_text(
        json.dumps({"coin": "BTC", "rate": 0.0001, "interval_h": 1, "read_at": fresh_ts}) + "\n",
        encoding="utf-8",
    )
    # Stale Binance row using `venue_ts` (6h old > 2h max_age_s)
    (bin_dir / "2026-11-22.jsonl").write_text(
        json.dumps({"coin": "BTC", "rate": 0.0001, "interval_h": 8, "venue_ts": stale_ts}) + "\n",
        encoding="utf-8",
    )
    # Timestamp-less OKX row -> must be flagged stale and connected=False
    (okx_dir / "2026-11-22.jsonl").write_text(
        json.dumps({"coin": "ETH", "rate": 0.0002, "interval_h": 8}) + "\n",
        encoding="utf-8",
    )

    xm = A2.cross_venue_matrix(venues_dir=tmp_path, ttl_s=0.0, max_age_s=7200.0, now=now)
    vmap = {v["venue"]: v for v in xm["venues"]}

    assert vmap["hyperliquid"]["has_data"] is True
    assert vmap["hyperliquid"]["fresh"] is True
    assert vmap["hyperliquid"]["stale"] is False
    assert vmap["hyperliquid"]["connected"] is True
    assert vmap["hyperliquid"]["age_s"] == pytest.approx(900.0, abs=1.0)
    assert vmap["hyperliquid"]["last_ts"] is not None

    assert vmap["binance"]["has_data"] is True
    assert vmap["binance"]["fresh"] is False
    assert vmap["binance"]["stale"] is True
    assert vmap["binance"]["connected"] is False
    assert vmap["binance"]["age_s"] == pytest.approx(21600.0, abs=1.0)

    assert vmap["okx"]["has_data"] is True
    assert vmap["okx"]["age_s"] is None
    assert vmap["okx"]["stale"] is True
    assert vmap["okx"]["connected"] is False

    assert "hyperliquid" in xm["fresh_venues"]
    assert "binance" in xm["stale_venues"]
    assert "okx" in xm["stale_venues"]

    btc_spread = next(s for s in xm["spreads"] if s["coin"] == "BTC")
    assert btc_spread["stale"] is True
    assert btc_spread["long_venue"] == "binance"
    assert btc_spread["long_stale"] is True
    assert btc_spread["long_age_s"] == pytest.approx(21600.0, abs=1.0)
    assert btc_spread["short_venue"] == "hyperliquid"
    assert btc_spread["short_stale"] is False
    assert btc_spread["short_age_s"] == pytest.approx(900.0, abs=1.0)


def test_finding12_hyperliquid_bin_rate_uses_bin_interval_h(tmp_path):
    now = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)
    fresh_ts = (now - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    hl_dir = tmp_path / "hyperliquid"
    hl_dir.mkdir(parents=True)

    # BTC has 4h Binance funding interval (`bin_interval_h: 4`), ETH omits it (defaults to 8h)
    rows = [
        {"coin": "BTC", "rate": 0.0001, "interval_h": 1, "bin_rate": 0.0002, "bin_interval_h": 4.0, "read_at": fresh_ts},
        {"coin": "ETH", "rate": 0.0001, "interval_h": 1, "bin_rate": 0.0002, "read_at": fresh_ts},
    ]
    (hl_dir / "2026-11-22.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    xm = A2.cross_venue_matrix(venues_dir=tmp_path, ttl_s=0.0, max_age_s=7200.0, now=now)
    by_coin = {s["coin"]: s for s in xm["spreads"]}

    # BTC: HL 1h = 0.0001*24*365 = 0.876; bin_pred 4h = 0.0002*(24/4)*365 = 0.438 -> spread = 0.438
    assert by_coin["BTC"]["long_venue"] == "binance_pred"
    assert by_coin["BTC"]["long_ann"] == pytest.approx(0.438, abs=1e-3)
    assert by_coin["BTC"]["ann_spread"] == pytest.approx(0.438, abs=1e-3)
    assert by_coin["BTC"]["stale"] is False

    # ETH: HL 1h = 0.876; bin_pred default 8h = 0.0002*(24/8)*365 = 0.219 -> spread = 0.657
    assert by_coin["ETH"]["long_venue"] == "binance_pred"
    assert by_coin["ETH"]["long_ann"] == pytest.approx(0.219, abs=1e-3)
    assert by_coin["ETH"]["ann_spread"] == pytest.approx(0.657, abs=1e-3)


# ------------------------------------------------------------------------------------------------ 2. Version, static assets, and service worker v16
def test_sprint13_version_static_assets_and_sw(server):
    maj, mn = V.VERSION.split(".")[:2]          # the static shell follows apex/app/version.py
    assert int(maj) >= 19
    code, body, _ = _req(server, "/api/ping")
    assert code == 200 and json.loads(body)["version"] == S.VERSION

    code, html_bytes, h = _req(server, "/", headers=CK)
    assert code == 200 and h["Content-Type"].startswith("text/html")
    html = html_bytes.decode("utf-8")
    assert '<div id="wow-ticker"' in html
    assert f"v{S.VERSION}" in html
    for fname, ctype in WOW_ASSETS:
        escaped = re.escape(fname)
        assert re.search(rf'(?:href|src)="/v2/{escaped}\?v=\d+"', html), f"Missing cache-busted tag for {fname}"
        sc, raw, hdrs = _req(server, f"/v2/{fname}?v=1")
        assert sc == 200, fname
        assert hdrs["Content-Type"].startswith(ctype), (fname, hdrs["Content-Type"])
        assert "immutable" in hdrs["Cache-Control"], fname
        assert len(raw) > 200, fname

    sw = (STATIC / "sw.js").read_text(encoding="utf-8")
    assert f'const SHELL = "{V.SHELL}";' in sw and V.SHELL.startswith(f"apex-shell-v{maj}-{mn}")
    assert "hasTokenParam" in sw and "hasAuthTokenMeta" in sw  # Wave 2 M-02 preserved
    for stem in ("wow_skin", "ticker_tape", "pro_widgets", "cockpit_viz", "sim_studio", "war_room_viz", "admin_console", "arsenal_viz", "venue_hub", "predictions_viz", "frontier_viz"):
        assert stem in sw, f"{stem} missing from sw.js unversioned code check"


# ------------------------------------------------------------------------------------------------ 3. New Read-Only API routes + viewer isolation
@pytest.mark.parametrize("path", ["/api/cockpit", "/api/sim-studio", "/api/war-room", "/api/ddq"])
def test_sprint13_api_routes_require_auth_and_answer_owner_and_viewer(server, root, monkeypatch, path):
    A2._cache.clear()
    # Unauthenticated -> 401
    assert _req(server, path)[0] == 401

    # Owner -> 200 valid JSON
    code, body, h = _req(server, path, headers=HDR)
    assert code == 200 and h["Content-Type"].startswith("application/json")
    owner_data = json.loads(body)
    assert isinstance(owner_data, dict)

    # Viewer -> 200 strictly scrubbed & read-only
    vtok = _viewer_token(monkeypatch, root)
    vcode, vbody, _ = _req(server, path, headers={"X-APEX-Token": vtok})
    assert vcode == 200
    viewer_data = json.loads(vbody)
    vtxt = json.dumps(viewer_data)
    assert not FULL_ADDR_RE.search(vtxt), f"Full 0x address leaked to viewer on {path}"
    assert str(root) not in vtxt, f"Local root path leaked to viewer on {path}"

    if path == "/api/cockpit":
        assert {"constellation", "regime_dna", "brief", "workspaces", "glossary"} <= set(owner_data)
        assert owner_data["read_only"] is True
        assert viewer_data["role"] == "viewer"
        assert viewer_data["default_workspace"] == "family_office_lp"
        assert viewer_data["workspaces"]
        assert all(w["can_control"] is False and w["force_read_only"] is True for w in viewer_data["workspaces"])
    elif path == "/api/sim-studio":
        assert owner_data["meta"]["mode"] == "INTERACTIVE_SIMULATION_ONLY"
        assert len(owner_data["crisis_presets"]) == 7
        assert len(owner_data["sor_venues"]) == 6
        assert len(owner_data["strategies"]) >= 10
    elif path == "/api/war-room":
        assert owner_data["read_only"] is True
        assert owner_data["advisory_only"] is True
        assert owner_data["owner_signoff_required"] is True
        assert {"pnl_waterfall", "ai_council", "go_live", "liquidation_clusters"} <= set(owner_data)
    elif path == "/api/ddq":
        assert len(owner_data["section_order"]) == 8
        assert set(owner_data["sections"]) == set(owner_data["section_order"])
        assert viewer_data["root_name"] == "APEX"


def test_sprint13_for_viewer_scrubs_addresses_and_root_without_mutating_owner():
    addr = "0x" + "a1b2c3d4" * 5
    sample = {
        "role": "owner",
        "meta": {"root_name": "secret-worktree"},
        "workspaces": [{"id": "executive", "can_control": True, "force_read_only": False}],
        "note": f"wallet {addr} at {S.D.ROOT}",
    }
    snap_before = json.dumps(sample)
    for route in ("/api/cockpit", "/api/sim-studio", "/api/war-room", "/api/ddq"):
        redacted = S.for_viewer(route, sample)
        blob = json.dumps(redacted)
        assert addr not in blob, route
        assert str(S.D.ROOT) not in blob, route
    assert json.dumps(sample) == snap_before


# ------------------------------------------------------------------------------------------------ 4. /reports/ddq.html export
def test_reports_ddq_html_auth_self_contained_and_viewer_safe(server, root, monkeypatch):
    A2._cache.clear()
    assert _req(server, "/reports/ddq.html")[0] == 401

    vtok = _viewer_token(monkeypatch, root)
    for hdrs in (CK, {"Cookie": f"{S.COOKIE}={vtok}"}):
        code, body, h = _req(server, "/reports/ddq.html", headers=hdrs)
        assert code == 200 and h["Content-Type"].startswith("text/html")
        doc = body.decode("utf-8")
        assert "<script" not in doc.lower()
        assert "http://" not in doc.lower() and "https://" not in doc.lower()
        assert not FULL_ADDR_RE.search(doc)
        assert "Due Diligence Questionnaire" in doc or "DDQ" in doc
        assert "@media print" in doc


# ------------------------------------------------------------------------------------------------ 5. node --check on ALL v2 JS & sw.js
def test_all_v2_js_and_sw_pass_node_syntax_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    js_files = sorted(V2.glob("*.js")) + [STATIC / "sw.js"]
    assert len(js_files) >= 10
    for f in js_files:
        r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, f"node --check failed for {f.name}: {r.stderr}"


# ------------------------------------------------------------------------------------------------ 6. Full Node VM WOW Integration Render Test
SPRINT13_VM_HARNESS = r"""
const fs = require("fs"), path = require("path"), vm = require("vm");
const mkEl = () => ({
  innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "",
  dataset: {}, style: { setProperty() {} }, children: [],
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  setAttribute() {}, getAttribute: () => null,
  addEventListener() {}, removeEventListener() {},
  appendChild() {}, focus() {}, showModal() {}, close() {}, remove() {},
  querySelector: () => null, querySelectorAll: () => [],
  getContext: () => ({
    save() {}, restore() {}, clearRect() {}, fillRect() {}, strokeRect() {}, beginPath() {}, closePath() {},
    moveTo() {}, lineTo() {}, arc() {}, quadraticCurveTo() {}, fill() {}, stroke() {}, fillText() {},
    measureText: (t) => ({ width: String(t || "").length * 6 }), setLineDash() {}, scale() {},
    createLinearGradient: () => ({ addColorStop() {} }), createRadialGradient: () => ({ addColorStop() {} }),
  }),
  getBoundingClientRect: () => ({ width: 720, height: 320, left: 0, top: 0 }),
});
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
const win = { addEventListener() {}, location: { hash: "#/home", hostname: "127.0.0.1", protocol: "http:" }, matchMedia: () => ({ matches: false }) };
const ctx = {
  document, window: win, globalThis: win, location: win.location, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0,
  URLSearchParams, Date, Math, JSON, Object, Array, String, Number, Map, Set, WeakMap, isFinite, encodeURIComponent, decodeURIComponent,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
const v2Dir = process.argv[2];
for (const f of ["ticker_tape.js", "pro_widgets.js", "cockpit_viz.js", "sim_studio.js", "war_room_viz.js", "app.js"]) {
  vm.runInContext(fs.readFileSync(path.join(v2Dir, f), "utf8"), ctx, { filename: f });
}
vm.runInContext("globalThis.__S13 = { DATA, UI, PAGES, mountWowWidgets };", ctx);
const T = ctx.__S13, now = Date.now();
const fx = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
for (const [k, v] of Object.entries(fx)) T.DATA[k] = { body: v, at: now };

const rendered = {
  home_overview: T.PAGES.home.render({ sec: "home", tab: "overview" }),
  home_cockpit: T.PAGES.home.render({ sec: "home", tab: "cockpit" }),
  strategies_studio: T.PAGES.strategies.render({ sec: "strategies", tab: "studio" }),
  risk_limits: T.PAGES.risk.render({ sec: "risk", tab: "limits" }),
  risk_warroom: T.PAGES.risk.render({ sec: "risk", tab: "warroom" }),
  treasury_licensing: T.PAGES.treasury.render({ sec: "treasury", tab: "licensing" }),
};
// Exercise mountWowWidgets across each view without throwing
T.mountWowWidgets({ sec: "home", tab: "cockpit" });
T.mountWowWidgets({ sec: "strategies", tab: "studio" });
T.mountWowWidgets({ sec: "risk", tab: "warroom" });

const tickerHtml = (els["#wow-ticker"] && els["#wow-ticker"].innerHTML) || "";
process.stdout.write(JSON.stringify({
  rendered,
  tickerHtml,
  globals: {
    ticker: !!win.ApexTicker,
    widgets: !!win.ApexWidgets,
    cockpit: !!win.ApexCockpit,
    simStudio: !!win.ApexSimStudio,
    warRoom: !!win.ApexWarRoom,
  },
}));
"""


def test_sprint13_full_wow_ui_integration_in_node_vm(tmp_path):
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
        "/api/sim-studio": A2.sim_studio(REPO_ROOT, ttl_s=0.0),
        "/api/war-room": A2.war_room(REPO_ROOT, ttl_s=0.0),
        "/api/ddq": A2.ddq(REPO_ROOT, ttl_s=0.0),
    }
    h_file = tmp_path / "s13.js"
    fx_file = tmp_path / "fx.json"
    h_file.write_text(SPRINT13_VM_HARNESS, encoding="utf-8")
    fx_file.write_text(json.dumps(fx), encoding="utf-8")

    for role in ("owner", "viewer"):
        r = subprocess.run([node, str(h_file), str(V2), str(fx_file), role], capture_output=True, text=True, encoding="utf-8", timeout=60)
        assert r.returncode == 0, f"VM failed ({role}): {r.stderr}"
        out = json.loads(r.stdout)
        assert all(out["globals"].values()), out["globals"]
        assert "wow-ticker-bar" in out["tickerHtml"]
        rd = out["rendered"]
        assert "pw-ws-bar" in rd["home_cockpit"]          # v21: the workspace bar moved from Home › Overview to the Cockpit tab
        assert "cockpit-brief" in rd["home_overview"]
        assert 'id="ck-constellation"' in rd["home_cockpit"]
        assert 'id="ck-risk-dial"' in rd["home_cockpit"]
        assert 'id="ck-regime-ribbon"' in rd["home_cockpit"]
        assert 'id="sim-studio-host"' in rd["strategies_studio"]
        assert 'id="wr-waterfall"' in rd["risk_warroom"]
        assert 'id="wr-liq-magnet"' in rd["risk_warroom"]
        assert "/reports/ddq.html" in rd["risk_warroom"]
        # v21 (Wave 31): Treasury › Licensing is the client suite, mounted by frontier_viz.js; its data room links the DDQ
        assert 'data-v31-client-room="1"' in rd["treasury_licensing"]
        assert "/reports/ddq.html" in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
        assert "wr-go-live-board" in rd["risk_warroom"]
        if role == "viewer":
            for k, html in rd.items():
                assert "data-act=" not in html, (role, k)
                assert "/export/" not in html, (role, k)
                assert "/track_record.html" not in html, (role, k)


# ------------------------------------------------------------------------------------------------ 7. Security Audit Gate
def test_sprint13_security_audit_passes_with_zero_findings():
    rep = SA.run_audit(REPO_ROOT)
    assert rep["ok"] is True, rep["findings"]
    assert rep["counts"]["CRITICAL"] == 0
    assert rep["counts"]["HIGH"] == 0
    assert rep["findings"] == [], rep["findings"]
