"""Wave 39-C (Pure Lane A) tests: the unified APEX Frontier OS shell, v22.0.0 (`apex-shell-v22-0`).

Wires the four merged Wave 39 tracks into the live Control Center shell:
  - 39-A alert triage payloads   -> the Kinetic Command HUD and the 3-bucket alert drawer (alert_triage.js)
  - 39-B Frontier OS + editions  -> APEX PRIME / APEX INTAFACED / APEX TERMINAL (edition_studio.js, frontier_os.css)
  - 39-D charting                -> Volume Profile + RSI(14) toggles on the Pro chart
  - 39-E executive lenses        -> the Home lens bar over the home deck (default Full Stack)

Static checks (versions, asset order, `node --check`, service worker), Node VM checks of the cross-track seams, and
real headless Chromium at 1440x900 and 390x844 behind the production CSP ('self'), for the owner in all three editions
and for a view-only link. No real server, network, key or order is touched: a local stub serves the page and fixtures.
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
LIVE_JS = V2 / "live.js"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

# The exact policy apex/app/server.py sends with every page.
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")

CHANGED_FILES = (
    "apex/app/version.py",
    "apex/app/static/sw.js",
    "apex/app/static/v2/index.html",
    "apex/app/static/v2/app.js",
    "apex/app/static/v2/live.js",
    "apex/app/static/v2/alert_triage.js",
    "apex/app/static/v2/edition_studio.js",
    "apex/app/static/v2/frontier_os.css",
    "apex/app/static/v2/intel_workbench.js",
    "apex/app/static/v2/frontier_viz.js",
    "scripts/refresh_live_master_app.py",
    "tests/test_wave39c_v22_frontier_os_e2e.py",
)


# ------------------------------------------------------------------------------------------ 1. versions, assets, syntax
def test_v22_version_lockstep_across_every_shell_module():
    assert V.VERSION == "26.10.1"
    assert V.SHELL == "apex-shell-v26-10-1"
    assert f'const SHELL = "{V.SHELL}";' in SW_JS.read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.1";' in (V2 / "intel_workbench.js").read_text(encoding="utf-8")
    assert 'version: "26.10.1",' in (V2 / "frontier_viz.js").read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.1";' in (V2 / "edition_studio.js").read_text(encoding="utf-8")
    assert 'const VERSION = "26.10.1";' in (V2 / "alert_triage.js").read_text(encoding="utf-8")
    assert "v26.10.1" in (ROOT / "scripts" / "refresh_live_master_app.py").read_text(encoding="utf-8")


def test_index_html_loads_frontier_last_and_the_studio_before_app():
    html = INDEX.read_text(encoding="utf-8")
    css = re.findall(r'<link rel="stylesheet" href="([^"]+)"', html)
    assert css == ["/v2/app.css", "/v2/live.css", "/v2/terminal.css", "/v2/wow_skin.css", "/v2/frontier_os.css", "/v2/atelier_os.css",
                   "/v2/liquidation.css"]  # Scoped to .liq-desk, so it cannot restyle the design-system layers above.
    scripts = re.findall(r'<script[^>]*src="([^"]+)"', html)
    assert scripts[-5:] == ["/v2/alert_triage.js", "/v2/edition_studio.js", "/v2/atelier_gallery.js", "/v2/app.js", "/v2/live.js"]
    for s in ("/v2/chart.js", "/v2/depth.js", "/v2/frontier_viz.js", "/v2/intel_workbench.js"):
        assert scripts.index(s) < scripts.index("/v2/alert_triage.js")
    assert "<script>" not in html
    rail = html[html.index('<nav class="rail"'):html.index('<div class="main">')]
    assert rail.index('class="mark"') < rail.index('id="fos-edition-slot"') < rail.index('id="rail-links"')
    main = html[html.index('<div class="main">'):]
    assert main.index('id="fos-hud-slot"') < main.index('id="health-line"')
    # Wave 57 firewall: static index.html #cmdk-input keeps a clean neutral placeholder (never leaks internal desk mnemonics to TERMINAL);
    # edition-aware placeholders + all edition/workbench mnemonics live in app.js.
    placeholder = re.search(r'id="cmdk-input" placeholder="([^"]+)"', html).group(1)
    assert "Search" in placeholder and "Ctrl+K" in placeholder
    app_js = APP_JS.read_text(encoding="utf-8")
    assert "CMDK_PLACEHOLDER_INTERNAL" in app_js and "CMDK_PLACEHOLDER_TERMINAL" in app_js
    for code in ("PRIME", "INTAFACED", "TERMINAL", "ALERTS", "ALGOS", "VENUES14", "PREACCT"):
        assert f'mnemonic: "{code}"' in app_js, code


@needs_node
@pytest.mark.parametrize("path", [SW_JS] + sorted(V2.glob("*.js")), ids=lambda p: p.name)
def test_node_check_passes_on_sw_and_every_v2_script(path: Path):
    r = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr


def test_service_worker_fetches_new_shell_assets_network_first_and_never_keeps_the_api():
    sw = SW_JS.read_text(encoding="utf-8")
    code_re = re.search(r"/\^\\/v2\\/\(([^)]+)\)\\\.\(js\|css\)\$/", sw)
    assert code_re, "network-first list of the app's own code not found"
    names = code_re.group(1).split("|")
    for n in ("app", "live", "intel_workbench", "alert_triage", "edition_studio", "frontier_os"):
        assert n in names, n
    assert 'url.pathname.startsWith("/api/")' in sw and 'url.pathname.startsWith("/export/")' in sw
    assert "hasAuthTokenMeta" in sw


def test_app_js_keeps_every_classic_contract_and_wires_the_editions():
    js = APP_JS.read_text(encoding="utf-8")
    # SECTIONS is untouched: the edition workspaces live outside it (help, parity and Ctrl+K contracts depend on the nine sections).
    assert len(re.findall(r'\{ id: "[a-z]+", label: "[^"]+", title: "[^"]+", q: "([^"]+)"', js)) == 9
    assert '(VIEWER && !KILL_IN_PREVIEW(action, params)) || UI.edition === "terminal" || !V2_ACTIONS.includes(action) ? ""' in js   # W63 E2
    for mn in ("PRIME", "INTAFACED", "TERMINAL", "ALERTS", "ALGOS"):
        assert f'mnemonic: "{mn}"' in js, mn
    for needle in ('["vp", "Vol Profile"', '["rsi", "RSI 14"', "Object.assign({ vp: true, rsi: false }",
                   'store.get("edition", "prime")', 'store.get("fosHomeLens", "all")', 'store.get("hideSimulated", true)',
                   "bindInteractiveControls(view, UI.fosState, onFosChange)", "renderCommandHudBarHtml", "mountKineticScope",
                   "renderAlertTriageDrawerHtml", "renderEditionSwitcherHtml", "getEditionNav", "renderPrimeLensBarHtml",
                   "renderPageGuideBannerHtml", "renderIntafacedDeskHtml", "renderLicensedTerminalHtml", "isRouteAllowed",
                   "PAGES.intafaced = {", "PAGES.licensed = {", "EDITION_HELP"):
        assert needle in js, needle
    assert "eval(" not in js and "new Function" not in js


def test_live_js_guards_the_triage_module_for_ticks_and_toasts():
    js = LIVE_JS.read_text(encoding="utf-8")
    assert 'const T = W.ApexAlertTriage;\n    if (!T || typeof T.pushLiveTick !== "function") return;' in js
    assert 'gate = T && typeof T.shouldToastAlert === "function" ? T : null' in js
    assert "gate.shouldToastAlert(al, money(), L.seenAlerts, edition)" in js   # Wave 40-E: the gate is edition-aware
    assert "priceDeltaPct" in js and "activeCount" in js and "atMs" in js


# ------------------------------------------------------------------------------------------ 2. cross-track seams in a Node VM
def _node(script: str, payload: Any = None) -> Any:
    if NODE is None:
        pytest.skip("node is not installed")
    prelude = (
        "const fs = require('fs'), vm = require('vm');\n"
        "const sandbox = { console, Date, Math, JSON, Object, Array, String, Number, Boolean, Set, Map, WeakMap, isFinite, parseFloat };\n"
        "sandbox.window = sandbox; sandbox.globalThis = sandbox;\n"
        "vm.createContext(sandbox);\n"
        f"vm.runInContext(fs.readFileSync({json.dumps(str(V2 / 'alert_triage.js'))}, 'utf8'), sandbox);\n"
        f"vm.runInContext(fs.readFileSync({json.dumps(str(V2 / 'edition_studio.js'))}, 'utf8'), sandbox);\n"
        "const T = sandbox.ApexAlertTriage, S = sandbox.ApexEditionStudio;\n"
        f"const payload = {json.dumps(payload)};\n"
    )
    r = subprocess.run([NODE, "-e", prelude + script], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@needs_node
def test_triage_rows_show_label_and_summary_together():
    out = _node(r"""
const rows = [
  { id: "a1", label: "OEV · xyz:RELIANCE", summary: "+81.5 bp · dispersion_crit", scope: "market", severity: "WARN" },
  { id: "a2", label: "Status check", summary: "Status check", scope: "system" },
  { id: "a3", label: "fund stopped", summary: "fund stopped (exit 1)", scope: "system" },
  { id: "a4", summary: "only a summary here", scope: "system" },
  { id: "a5", text: "explicit text wins", label: "L", summary: "S" },
  { id: "a6", label: "<img src=x onerror=alert(1)>", summary: "<script>alert(1)</script>" },
  { id: "a7", label: "L".repeat(200), summary: "S".repeat(200) },
];
const n = rows.map((r) => T.normalizeAlert(r, null).text);
const drawer = T.renderAlertTriageDrawerHtml(T.buildTriageFromPayload({ alert_triage: { actionable_live: rows } }, null, "live"), { activeTab: "live" });
process.stdout.write(JSON.stringify({ n, drawer }));
""")
    n = out["n"]
    assert n[0] == "OEV · xyz:RELIANCE — +81.5 bp · dispersion_crit"
    assert n[1] == "Status check"
    assert n[2] == "fund stopped (exit 1)"
    assert n[3] == "only a summary here"
    assert n[4] == "explicit text wins"
    assert len(n[6]) == 240 and n[6].endswith("…")
    d = out["drawer"]
    assert "OEV · xyz:RELIANCE — +81.5 bp · dispersion_crit" in d
    assert "<script>" not in d and "<img" not in d and "&lt;script&gt;" in d


@needs_node
def test_licensed_tabs_are_focused_slices_and_the_default_hub_is_unchanged():
    out = _node(r"""
const base = S.renderLicensedTerminalHtml(payload, {});
const ov = S.renderLicensedTerminalHtml(payload, { tab: "overview" });
const bogus = S.renderLicensedTerminalHtml(payload, { tab: "nope" });
const algos = S.renderLicensedTerminalHtml(payload, { tab: "algos" });
const costs = S.renderLicensedTerminalHtml(payload, { tab: "costs" });
const research = S.renderLicensedTerminalHtml(payload, { tab: "research" });
process.stdout.write(JSON.stringify({ base, same: base === ov && base === bogus, algos, costs, research, tabs: S.LICENSED_TABS }));
""", {"stream": {"mids": {"mainnet": {"BTC": 97000.0}}}})
    assert out["same"] is True
    assert out["tabs"] == ["overview", "algos", "costs", "research"]
    base = out["base"]
    assert "data-fos-licensed-tab" not in base and "APEX TERMINAL · Hub" in base
    for html in (base, out["algos"], out["costs"], out["research"]):
        assert 'data-fos-ip-firewall="1"' in html and 'data-fos-firewall-scope="1"' in html
        assert "data-act=" not in html
    assert 'data-fos-licensed-tab="algos"' in out["algos"] and 'data-fos-algo-workbench="1"' in out["algos"]
    assert 'data-fos-cost-toolkit="1"' not in out["algos"]
    assert 'data-fos-cost-toolkit="1"' in out["costs"] and 'data-fos-algo-workbench="1"' not in out["costs"]
    assert 'data-fos-launchpad="1"' in out["research"] and 'data-fos-algo-workbench="1"' not in out["research"]


# ------------------------------------------------------------------------------------------ 3. real Chromium, production CSP
def _candles(n: int = 220) -> list:
    t0 = 1_764_000_000_000
    out, px = [], 96000.0
    for i in range(n):
        o = px
        px = px * (1 + (((i * 37) % 11) - 5) / 1000.0)
        hi, lo = max(o, px) * 1.002, min(o, px) * 0.998
        out.append([t0 + i * 3_600_000, round(o, 2), round(hi, 2), round(lo, 2), round(px, 2), 100.0 + (i % 17) * 9])
    return out


def _overview() -> dict:
    venues = [{"venue_id": v, "display_name": v.replace("_", " ").title(), "tier": t, "status": "ACTIVE", "public_api_probe": "PASS"}
              for v, t in (("hyperliquid", 2), ("bybit_v5", 2), ("okx_v5", 2), ("binance_usdm", 2), ("deribit", 3))]
    iw = {
        "mm_quoting": {"status": "OK", "available": True, "toxicity_regime": "BENIGN", "three_plane_isolated": True, "quoted_markets": 4,
                       "market_count": 4, "net_edge_bps": 2.35, "markets": [{"symbol": "BTC", "venue": "hyperliquid"}]},
        "sor": {"status": "OK", "available": True, "avg_sor_savings_bp": 3.4},
        "tca": {"status": "OK", "available": True, "total_is_bp": 3.1, "delay_bp": 0.4, "spread_impact_bp": 1.6, "fee_bp": 1.1,
                "maker_fill_ratio_pct": 62.0, "avg_markout_30s_bp": -1.2, "fill_count": 120,
                "venues": [{"venue": "hyperliquid", "fill_count": 80, "total_is_bp": 2.8, "best_exec_grade": "A"}]},
        "funding_basis": {"available": True, "top_opps": [{"symbol": "BTC", "net_apr_pct": 11.2, "eligible": True}]},
        "intel_summary": {
            "multi_venue_golive_connector": {"summary": {"active_venues_count": 14, "public_api_endpoints_passed": 16, "public_api_endpoints_total": 16},
                                             "venues": venues},
            "master_desks_board": {"usd_rate_map": {"feed_backed": True, "cheapest_borrow_venue": "aave_v3", "cheapest_borrow_instrument": "USDC",
                                                    "cheapest_borrow_apr_pct": 5.6,
                                                    "rows": [{"venue": "aave_v3", "instrument": "USDC", "tenor": "overnight", "borrow_apr_pct": 5.6, "lend_carry_apr_pct": 4.1}]}},
        },
    }
    return {
        "version": V.VERSION,
        "health": {"bad": []}, "flags": [], "notices": [], "loops": [],
        "intel_workbench": iw,
        "alert_triage": {
            "schema": "apex.alert_triage.v1", "status": "ACTION_NEEDED",
            "actionable_live": [
                {"id": "screener:market:oev", "source": "screener", "scope": "market", "severity": "WARN", "label": "OEV · xyz:RELIANCE",
                 "summary": "+81.5 bp · dispersion_crit", "route": "#/home/neural", "data_origin": "live_public", "stale": False},
                {"id": "runner_flag:testnet:flat", "source": "runner_flag", "scope": "testnet", "severity": "CRIT", "label": "FLATTEN · stack_omni/testnet",
                 "summary": "FLATTEN is in force on stack_omni/testnet", "route": "#/risk/limits", "data_origin": "local_verified", "stale": False},
                {"id": "tuesday_golive:system:blockers", "source": "tuesday_golive", "scope": "system", "severity": "CRIT", "label": "Go-live system blockers",
                 "summary": "1 system blocker(s): rpc probe", "route": "#/treasury/golive", "data_origin": "local_verified", "stale": False},
            ],
            "stale_feeds": [{"feed": "telemetry_spine", "label": "Telemetry spine", "age_s": 3600.0, "ttl_s": 900.0, "data_origin": "live_public", "route": "#/system/status"}],
            "simulated_fixtures": [{"feed": "counterparty_credit", "label": "Counterparty credit", "severity": "CRIT",
                                    "summary": "offline sample fixture reports CRIT", "data_origin": "offline_sample"}],
            "actionable_live_count": 3, "stale_feed_count": 1, "simulated_fixture_count": 1, "live_crit_count": 2, "live_warn_count": 1,
        },
    }


def _stream_frame(seq: int, alerts: list) -> str:
    now = int(time.time() * 1000)
    snap = {
        "v": 1, "ok": True, "seq": seq, "at": now, "poll_s": 3,
        "mids": {"testnet": {"BTC": 97000.0 + seq}, "mainnet": {"BTC": 97000.0 + seq * 12.5, "ETH": 3400.0 + seq, "SOL": 180.0 + seq * 0.2, "HYPE": 31.5}},
        "mids_at": {"testnet": now + seq, "mainnet": now + seq},
        "ctx": {"mainnet": {"BTC": {"prev": 96000.0}}}, "ctx_at": {"mainnet": now},
        "top": ["BTC", "ETH", "SOL"], "movers24": {"up": [{"coin": "HYPE", "ch": 0.052, "px": 31.5, "vol": 1.2e8}], "down": [], "of": 1},
        "accounts": {"testnet": {"ok": False, "error": "not connected yet"}, "mainnet": {"ok": False, "error": "not connected yet"}},
        "alerts": alerts, "loops": [], "heart": {}, "clock": {}, "errors": {}, "streams": 1,
    }
    return f"id: {seq}\nevent: tick\ndata: {json.dumps(snap)}\n\n"


STREAM_ALERTS = [
    {"id": "flag:stack_omni/testnet:FLATTEN", "kind": "limit", "level": "bad", "scope": "testnet", "runner": "stack_omni/testnet",
     "text": "FLATTEN is in force on stack_omni/testnet"},
    {"id": "notice:mainnet:funding", "kind": "notice", "level": "warn", "scope": "live", "text": "Mainnet notice: funding spike on HYPE"},
]

# Every toast the page shows, recorded as it appears (toasts fade away on their own). Injected through the DevTools protocol, which
# the page's CSP does not govern; the page itself still runs under script-src 'self'.
TOAST_RECORDER = """
window.__toastLog = [];
document.addEventListener('DOMContentLoaded', () => {
  const host = document.getElementById('toasts');
  if (!host) return;
  new MutationObserver(() => { for (const t of host.children) { const s = t.textContent || ''; if (s && !window.__toastLog.includes(s)) window.__toastLog.push(s); } })
    .observe(host, { childList: true, subtree: true });
});
"""

OVERFLOW_JS = "() => ({ w: window.innerWidth, d: document.documentElement.scrollWidth, b: document.body.scrollWidth })"


class _Stub:
    """A local stand-in for the Control Center: the real index.html, the real static files, fixture JSON and a short SSE stream."""

    def __init__(self) -> None:
        self.role = "owner"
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
                if path in ("/", "/v2", "/v2/"):
                    role = stub.role
                    page = (tpl.replace("{{TOKEN}}", "test-token").replace("{{VERSION}}", V.VERSION).replace("{{ROLE}}", role)
                            .replace("{{WHO}}", "LP" if role == "viewer" else "owner"))
                    return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                if path == "/api/stream":
                    if "once" in q:
                        return self._send(200, json.dumps(json.loads(_stream_frame(2, STREAM_ALERTS).split("data: ", 1)[1])).encode(), "application/json")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Security-Policy", CSP)
                    self.end_headers()
                    try:
                        self.wfile.write(_stream_frame(1, []).encode("utf-8"))
                        self.wfile.flush()
                        time.sleep(0.9)
                        self.wfile.write(_stream_frame(2, STREAM_ALERTS).encode("utf-8"))
                        self.wfile.flush()
                        time.sleep(0.9)
                        self.wfile.write(_stream_frame(3, STREAM_ALERTS).encode("utf-8"))
                        self.wfile.flush()
                        time.sleep(0.4)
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
                        body = {"mainnet_armed": False, "live": {"ok": False, "error": "not connected yet"}, "mainnet": {"ok": False, "error": "not connected yet"}, "open": [], "closed": []}
                    elif path == "/api/mainnet":
                        body = {"armed": False, "halt": False, "flatten": False, "config": {}, "readiness": {"ready": False, "items": []}}
                    elif path == "/api/runners":
                        body = {"runners": []}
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


def _ctx(browser, vp: dict):
    ctx = browser.new_context(viewport=vp, service_workers="block")
    ctx.add_init_script(TOAST_RECORDER)
    page = ctx.new_page()
    errors: list[str] = []
    page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    return ctx, page, errors


def _go(page, url: str, hash_: str) -> None:
    page.goto(f"{url}/{hash_}", wait_until="domcontentloaded", timeout=20000)


def _no_overflow(page, where: str) -> None:
    d = page.evaluate(OVERFLOW_JS)
    assert d["d"] <= d["w"] and d["b"] <= d["w"], f"{where}: horizontal overflow {d}"


def _wait_hash(page, want: str) -> None:
    page.wait_for_function("(h) => location.hash === h", arg=want, timeout=10000)


def _tap_heights(page, sel: str) -> list[float]:
    return page.evaluate("(s) => Array.from(document.querySelectorAll(s)).filter((e) => e.offsetParent !== null).map((e) => e.getBoundingClientRect().height)", sel)


def _owner_prime(page, url: str, label: str) -> None:
    _go(page, url, "#/home/launch")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    assert page.evaluate("() => document.body.dataset.edition") == "prime"
    assert page.locator("#brand-edition").text_content().startswith("APEX PRIME · v26.10.1")
    assert page.locator('canvas.fos-scope-canvas[data-fos-scope="1"]').count() == 1
    page.evaluate("() => { window.__cv = document.querySelector('canvas[data-fos-scope]'); }")
    assert page.locator("#health-line").is_hidden(), "with the HUD mounted the health line keeps quiet"

    # Kinetic layer: real stream ticks reach the oscilloscope; the anti-spam gate lets the mainnet notice toast and keeps the
    # testnet-scoped FLATTEN flag out of toasts while Live money is watched.
    page.wait_for_function("() => window.ApexAlertTriage && window.ApexAlertTriage.getTickRate() >= 1", timeout=15000)
    page.wait_for_function("() => window.__toastLog.some((t) => t.includes('funding spike on HYPE'))", timeout=15000)
    toasts = page.evaluate("() => window.__toastLog")
    assert not any("FLATTEN" in t for t in toasts), toasts

    # HUD pills: 2 relevant live alerts (market + system; the testnet flag belongs to another money view), 1 stale, 1 fixture.
    live_pill = page.locator('[data-fos-command-hud] [data-fos-pill="live"]')
    assert "2 LIVE" in live_pill.text_content()
    assert "1 STALE" in page.locator('[data-fos-pill="stale"]').text_content()
    assert "1 SIM FIXTURES" in page.locator('[data-fos-pill="sim"]').text_content()

    # The 3-bucket drawer opens from the pill and switches buckets; rows show label and summary together.
    live_pill.click()
    page.wait_for_selector('#drawer [data-fos-alert-drawer="1"]', state="visible", timeout=5000)
    drawer = page.locator("#drawer").text_content()
    assert "OEV · xyz:RELIANCE — +81.5 bp · dispersion_crit" in drawer
    assert "OTHER MONEY VIEW" in drawer
    page.click('#drawer [data-fos-alert-tab="stale"]')
    page.wait_for_selector('#drawer [data-fos-alert-panel="stale"]', state="visible", timeout=5000)
    assert page.locator('#drawer [data-act="health.refresh"]').count() == 1, "the owner's read-only status refresh"
    page.click('#drawer [data-fos-alert-tab="sim"]')
    page.wait_for_selector('#drawer [data-fos-alert-panel="sim"]', state="visible", timeout=5000)
    assert "SIMULATED" in page.locator("#drawer").text_content()
    page.click('#drawer-close')
    page.wait_for_selector("#drawer", state="hidden", timeout=5000)

    # Executive lenses: Full Stack until a lens is picked; each lens redraws the deck; the HUD canvas survives every redraw.
    page.wait_for_selector('[data-fos-home-lenses="1"]', state="visible", timeout=10000)
    page.wait_for_selector('[data-fos-active-lens="all"]', state="attached", timeout=10000)
    assert page.locator('[data-fos-page-ribbon="1"]').count() >= 1
    for lens in ("pulse", "golive", "alpha", "desks", "all"):
        page.click(f'[data-fos-lens="{lens}"]')
        page.wait_for_selector(f'[data-fos-active-lens="{lens}"]', state="attached", timeout=10000)
        assert page.locator(f'[data-fos-lens="{lens}"][aria-selected="true"]').count() == 1
    page.click('[data-fos-hide-sim="1"]')
    page.wait_for_selector('[data-fos-hide-sim="1"][aria-pressed="false"]', state="attached", timeout=5000)
    page.click('[data-fos-hide-sim="1"]')
    page.wait_for_selector('[data-fos-hide-sim="1"][aria-pressed="true"]', state="attached", timeout=5000)
    assert page.evaluate("() => document.querySelector('canvas[data-fos-scope]') === window.__cv"), "HUD canvas was recreated"
    _no_overflow(page, f"{label} owner prime #/home/launch")

    # Neural Command keeps the full deck: 14-venue connector and the 14 live-tracking tabs.
    _go(page, url, "#/home/neural")
    page.wait_for_selector('[data-v21-16-multi-venue-connector="1"]', state="visible", timeout=15000)
    assert page.locator("[data-lt-tab]").count() == 14
    _no_overflow(page, f"{label} owner prime #/home/neural")

    # Pro terminal: Wave 39-D Volume Profile (on) and RSI(14) (off) toggles on the live canvas chart.
    _go(page, url, "#/terminal")
    page.wait_for_selector('[data-ov="vp"]', state="visible", timeout=15000)
    assert page.get_attribute('[data-ov="vp"]', "aria-pressed") == "true"
    assert page.get_attribute('[data-ov="rsi"]', "aria-pressed") == "false"
    page.click('[data-ov="rsi"]')
    page.wait_for_selector('[data-ov="rsi"][aria-pressed="true"]', state="attached", timeout=5000)
    page.wait_for_selector(".tv-host canvas", state="attached", timeout=10000)
    _no_overflow(page, f"{label} owner prime #/terminal")
    assert page.evaluate("() => document.querySelector('canvas[data-fos-scope]') === window.__cv"), "HUD canvas was recreated on navigation"


def _owner_intafaced(page, url: str, label: str) -> None:
    _go(page, url, "#/home/launch")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    page.locator('[data-set-edition="intafaced"]:visible').first.click()
    _wait_hash(page, "#/intafaced")
    page.wait_for_function("() => document.body.dataset.edition === 'intafaced'", timeout=5000)
    page.wait_for_selector('[data-fos-isolation="1"]', state="visible", timeout=10000)
    banner = page.locator('[data-fos-isolation="1"]').text_content()
    assert "3-PLANE DESIGN" in banner and "3-PLANE ISOLATED" not in banner          # W66: design text, never a claim
    assert page.locator('[data-fos-command-hud][data-edition="intafaced"]').count() == 1
    page.wait_for_selector('[data-fos-hedge-matrix="1"]', state="attached", timeout=10000)
    assert page.locator('[data-fos-mm-ladder]').count() >= 1
    before = page.inner_html("[data-fos-mm-output]")
    page.evaluate("""() => { const el = document.querySelector('input[data-mm-control="half_spread_bps"]');
        el.value = String(Number(el.max) || 25); el.dispatchEvent(new Event('input', { bubbles: true })); }""")
    page.wait_for_function("(b) => document.querySelector('[data-fos-mm-output]').innerHTML !== b", arg=before, timeout=5000)
    before2 = page.inner_html("[data-fos-mm-output]")
    page.click('[data-mm-control="symbol"][data-value="ETH"]')
    page.wait_for_function("(b) => document.querySelector('[data-fos-mm-output]').innerHTML !== b", arg=before2, timeout=5000)
    assert page.locator('[data-mm-control="symbol"][data-value="ETH"][aria-pressed="true"]').count() == 1
    _no_overflow(page, f"{label} owner intafaced")

    # Bloomberg command bar: ALERTS opens the triage drawer, ALGOS switches to the licensed edition on its algo workbench.
    page.keyboard.press("Control+k")
    page.wait_for_selector("#cmdk[open]", state="attached", timeout=5000)
    page.fill("#cmdk-input", "ALERTS")
    page.keyboard.press("Enter")
    page.wait_for_selector('#drawer [data-fos-alert-drawer="1"]', state="visible", timeout=5000)
    page.click("#drawer-close")
    page.wait_for_selector("#drawer", state="hidden", timeout=5000)
    page.keyboard.press("Control+k")
    page.wait_for_selector("#cmdk[open]", state="attached", timeout=5000)
    page.fill("#cmdk-input", "ALGOS")
    page.keyboard.press("Enter")
    _wait_hash(page, "#/licensed/algos")
    page.wait_for_function("() => document.body.dataset.edition === 'terminal'", timeout=5000)
    page.wait_for_selector('[data-fos-algo-workbench="1"]', state="visible", timeout=10000)


def _owner_terminal(page, url: str, label: str) -> None:
    _go(page, url, "#/home/launch")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    page.locator('[data-set-edition="terminal"]:visible').first.click()
    _wait_hash(page, "#/licensed")
    page.wait_for_function("() => document.body.dataset.edition === 'terminal'", timeout=5000)
    page.wait_for_selector('[data-fos-ip-firewall="1"]', state="visible", timeout=10000)
    assert page.locator("#brand-edition").text_content().startswith("APEX TERMINAL")

    def firewall_clean(where: str) -> None:
        assert page.locator("[data-act]").count() == 0, f"{where}: a control in the licensed edition"
        assert page.locator("#halt-slot button, #halt-slot a, #golive-slot a, #golive-slot button").count() == 0, where
        assert page.locator("#money").is_hidden(), where
        assert page.locator('[data-fos-pill="sim"]').count() == 0, where

    firewall_clean("#/licensed")
    for blocked in ("#/admin", "#/treasury/golive", "#/system/logs", "#/strategies/runners", "#/intafaced", "#/coin/BTC"):
        _go(page, url, blocked)
        _wait_hash(page, "#/licensed")
        page.wait_for_selector('[data-fos-ip-firewall="1"]', state="visible", timeout=10000)
    _go(page, url, "#/licensed/algos")
    page.wait_for_selector('[data-fos-algo-workbench="1"]', state="visible", timeout=10000)
    for algo in ("vwap", "is", "sor", "twap"):
        before = page.inner_html("[data-fos-algo-output]")
        page.click(f'[data-algo-pick="{algo}"]')
        page.wait_for_selector(f'[data-algo-pick="{algo}"][aria-pressed="true"]', state="attached", timeout=5000)
        page.wait_for_function("(b) => document.querySelector('[data-fos-algo-output]').innerHTML !== b", arg=before, timeout=5000)
        assert page.locator("[data-fos-algo-output] [data-fos-schedule-svg]").count() == 1
    firewall_clean("#/licensed/algos")
    _go(page, url, "#/terminal")
    page.wait_for_selector('[data-ov="vp"]', state="visible", timeout=15000)
    assert page.locator('[data-ov="fills"], [data-ov="levels"]').count() == 0
    assert "Desk Telemetry" not in page.locator("#view").text_content()
    firewall_clean("#/terminal")
    _go(page, url, "#/strategies/research")
    page.wait_for_selector('[data-fos-licensed-tab="research"]', state="visible", timeout=10000)
    firewall_clean("#/strategies/research")
    _no_overflow(page, f"{label} owner terminal")


def _viewer(page, url: str, label: str) -> None:
    _go(page, url, "#/home/overview")
    page.wait_for_selector('[data-fos-command-hud="1"]', state="visible", timeout=15000)
    assert page.evaluate("() => document.body.dataset.edition") == "prime"
    assert page.locator('[data-set-edition="intafaced"]').count() == 0, "a view-only link never sees the MM desk switch"

    def isolated(where: str) -> None:
        assert page.locator("[data-act]").count() == 0, f"{where}: control leaked to a view-only link"
        assert page.locator('a[href="#/treasury/golive"]').count() == 0, f"{where}: Go-Live link leaked"
        _no_overflow(page, f"{label} viewer {where}")

    isolated("#/home/overview")
    page.locator('[data-fos-command-hud] [data-fos-open-alerts]:visible').first.click()
    page.wait_for_selector('#drawer [data-fos-alert-drawer="1"]', state="visible", timeout=5000)
    page.click('#drawer [data-fos-alert-tab="stale"]')
    page.wait_for_selector('#drawer [data-fos-alert-panel="stale"]', state="visible", timeout=5000)
    isolated("alert drawer")
    page.click('#drawer-close')
    page.wait_for_selector("#drawer", state="hidden", timeout=5000)

    _go(page, url, "#/admin")
    _wait_hash(page, "#/home")
    _go(page, url, "#/intafaced")
    _wait_hash(page, "#/licensed")
    page.wait_for_function("() => document.body.dataset.edition === 'terminal'", timeout=5000)
    page.wait_for_selector('[data-fos-ip-firewall="1"]', state="visible", timeout=10000)
    isolated("#/licensed")
    _go(page, url, "#/admin")
    _wait_hash(page, "#/licensed")
    page.locator('[data-set-edition="prime"]:visible').first.click()
    _wait_hash(page, "#/home")
    page.wait_for_function("() => document.body.dataset.edition === 'prime'", timeout=5000)
    page.wait_for_selector('[data-fos-command-hud][data-edition="prime"]', state="visible", timeout=10000)
    isolated("#/home")


def test_playwright_v22_three_editions_owner_and_viewer_desktop_and_mobile():
    pw = pytest.importorskip("playwright.sync_api")
    stub = _Stub()
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in (("desktop", {"width": 1440, "height": 900}), ("mobile", {"width": 390, "height": 844})):
                    stub.role = "owner"
                    for flow in (_owner_prime, _owner_intafaced, _owner_terminal):
                        ctx, page, errors = _ctx(browser, vp)
                        flow(page, stub.url, label)
                        if label == "mobile":
                            tabs = page.locator("nav.tabbar a, nav.tabbar button").count()
                            assert 0 < tabs <= 5, f"owner {flow.__name__} mobile tab bar: {tabs}"
                            assert min(_tap_heights(page, "nav.tabbar a")) >= 44
                            assert min(_tap_heights(page, "#fos-hud-slot [data-set-edition], #fos-hud-slot [data-fos-open-alerts]")) >= 44
                        assert errors == [], f"{label} {flow.__name__}: {errors}"
                        ctx.close()
                    stub.role = "viewer"
                    ctx, page, errors = _ctx(browser, vp)
                    _viewer(page, stub.url, label)
                    if label == "mobile":
                        tabs = page.locator("nav.tabbar a, nav.tabbar button").count()
                        assert 0 < tabs <= 5, f"viewer mobile tab bar: {tabs}"
                        assert min(_tap_heights(page, "nav.tabbar a")) >= 44
                        assert min(_tap_heights(page, "#fos-hud-slot [data-set-edition], #fos-hud-slot [data-fos-open-alerts]")) >= 44
                    assert errors == [], f"{label} viewer: {errors}"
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
