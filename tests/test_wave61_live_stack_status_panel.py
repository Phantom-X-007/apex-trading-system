"""Wave 61 PR-A3 (Pure Lane A, v26.3.0 / apex-shell-v26-3): Control Center Wave 60 live stack status panel.

Capital > Go live gains a read-only panel with one card per Wave 60 live component (Stage 4 MT5 bridge, Stage 5-7 executors,
fleet boot reconciler, live WSS health, carry/fade runner, multi-builder relay fanout, Rust kernels). The page is handed only
existing read feeds (/api/kill_status, /api/mainnet, the overview's intel_summary); every component without a feed renders
NOT WIRED (never green) and names the Lane B read-only endpoint it needs. Verified offline:
  1. Version/SW lockstep, `node --check`, CSP 'self' invariants, no fetch of an unserved endpoint, security audit 7/7, Lane A guard.
  2. Node VM: empty sources (7 NOT WIRED), existing feeds (PARTIAL cards), future dedicated feeds (LIVE cards: RECONCILE_REQUIRED,
     FOREIGN_ORDER / ORPHAN_* / UNWIND_SKIPPED, breaker, gapped streams, NETTING_DISABLED, HYPE leg, per-builder latency, rebuild).
  3. Strict HTML escaping of every dynamic string, and the APEX TERMINAL firewall.
  4. Headless Chromium on desktop (1440) and mobile (390, 360) behind CSP 'self': 0px overflow, zero console/page/CSP errors.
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
from html.parser import HTMLParser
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
WAR_ROOM_JS = V2 / "war_room_viz.js"
APP_JS = V2 / "app.js"
APP_CSS = V2 / "app.css"
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
    "object-src 'none'; form-action 'self'"
)
CARD_IDS = ["mt5_bridge", "stage5_7", "fleet_reconcile", "ws_health", "carry_fade", "relay_fanout", "rust_kernels"]
XSS = '<img src=x onerror="alert(1)">'


def _kill_status(*, armed: bool = False, halt: bool = False, pending: int = 0, corrupt: int = 0) -> dict[str, Any]:
    return {
        "as_of_utc": "2026-12-04T09:00:00Z",
        "mainnet": {"armed": armed, "halt": {"active": halt}, "flatten": {"active": False}},
        "carry_exec": {"state": "disarmed", "armed": False, "halt_active": False, "flatten_active": False, "fail_closed_unknown": False},
        "stage1_runtime": {"available": True, "summary": {"pending_journal_total": pending, "pending_journal_corrupt": corrupt, "unknown_count": 0}},
        "unified": {"overall_severity": "ok", "global_halt_active": False, "unknown_targets": []},
    }


def _intel_summary() -> dict[str, Any]:
    return {
        "solana_speed_stack": {"relay_p50_ms": 4.2, "relay_p95_ms": 9.8, "relay_p99_ms": 14.1},
        "fleet_live_audit": {"rust_hot_path": {"rust_built": False, "total_kernels_count": 3,
                                               "kernels": {"meme_shield": "python", "jito_ev": "python", "hl_alo": "python"}}},
    }


def _future_feeds() -> dict[str, Any]:
    return {
        "mt5_bridge": {"connected": True, "armed": False, "deadman_ok": True, "last_heartbeat_age_s": 4},
        "stage5_7": {"rails": [{"rail": "deribit_vol", "state": "IDLE"}, {"rail": "prediction_pairs", "state": "HALTED", "reconcile_required": True},
                               {"rail": "defi_clmm", "state": "IDLE"}]},
        "fleet_reconcile": {"pass_kind": "BOOT", "findings": [{"code": "FOREIGN_ORDER", "rail": "hl"}, {"code": "ORPHAN_PROTECTIVE_KEPT"},
                                                             {"code": "UNWIND_SKIPPED"}], "breaker": {"tripped": True}},
        "ws_health": {"venues": {"binance": {"connected": True, "stale": False, "connections": 2, "connections_up": 2, "gapped_streams": 1,
                                             "control_errors": 0, "resyncs": 3},
                                 "okx": {"connected": False, "stale": True, "gapped_streams": 0, "control_errors": 2, "resyncs": 0}}},
        "carry_fade": {"mode": "PAPER_SHADOW", "netting_disabled": True, "spot_held_frac": 0.5, "armed": False},
        "relay_fanout": {"builders": [{"builder": "flashbots", "status": "ACCEPTED", "latency_ms": "12.5"},
                                      {"builder": "titan", "status": "TIMEOUT", "latency_ms": None}]},
        "rust_kernels": {"kernels": {"atom_bid": "native", "sor_cap": "twin"}},
    }


def _run_node(script: str, payload: Any = None) -> Any:
    res = subprocess.run([NODE, "-e", script, str(WAR_ROOM_JS)], input=json.dumps(payload) if payload is not None else "",
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert res.returncode == 0, f"Node VM failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    return json.loads(res.stdout)


NODE_HARNESS = r"""
const fs = require("fs");
const vm = require("vm");
const data = JSON.parse(fs.readFileSync(0, "utf8") || "{}");
const sandbox = { console };
sandbox.window = sandbox; sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), sandbox, { filename: "war_room_viz.js" });
const W = sandbox.ApexWarRoom;
const out = {};
for (const [k, v] of Object.entries(data.cases || {})) {
  const m = W.normalizeLiveStack(v.sources);
  out[k] = { html: W.renderLiveStackStatus(v.sources, v.opts || {}), model: JSON.parse(JSON.stringify(m)) };
}
process.stdout.write(JSON.stringify(out));
"""


def _cards(model: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["rail"]["id"]: c for c in model["cards"]}


# ------------------------------------------------------------------ 1. Lockstep, syntax, CSP, no unserved fetch, audit, lane
def test_wave61_version_shell_syntax_csp_audit_and_lane_a():
    assert V.VERSION == "26.3.0"
    assert V.SHELL == "apex-shell-v26-3"
    assert 'const SHELL = "apex-shell-v26-3";' in SW_JS.read_text(encoding="utf-8")
    assert NODE is not None, "Node.js is required for JS syntax verification"
    for js in (SW_JS, WAR_ROOM_JS, APP_JS):
        r = subprocess.run([NODE, "--check", str(js)], capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, f"node --check failed on {js.name}: {r.stderr}"
    for path in (WAR_ROOM_JS, APP_CSS):
        txt = path.read_text(encoding="utf-8")
        assert "http://" not in txt.lower() and "https://" not in txt.lower()
        assert "eval(" not in txt and "new Function" not in txt
        assert not re.search(r"\bon[a-z]+\s*=", txt, re.IGNORECASE), f"inline handler in {path.name}"
    app = APP_JS.read_text(encoding="utf-8")
    assert "function liveStackHtml()" in app and "renderLiveStackStatus" in app
    assert 'R.tab === "golive" ? [["/api/overview"], ["/api/mainnet"], ["/api/kill_status"]' in app
    assert "exp + liveStackHtml() + preAccountDualMeterHtml() + goliveHtml()" in app
    assert 'mnemonic: "LIVESTACK"' in app
    # The panel is read-only and never asks for an endpoint the server does not serve yet.
    assert '"/api/live/' not in app
    wr = WAR_ROOM_JS.read_text(encoding="utf-8")
    block = wr[wr.index("7d. Wave 61"):wr.index("8. Public Export")]
    assert "fetch(" not in block and "XMLHttpRequest" not in block and "/api/control" not in block and "post(" not in block

    audit = SA.run_audit(ROOT)
    assert audit["ok"] is True and audit["critical_violations"] == [] and len(audit["checks"]) == 7, audit
    lg = LG.evaluate_paths(["apex/app/static/v2/war_room_viz.js", "apex/app/static/v2/app.js", "apex/app/static/v2/app.css",
                            "apex/app/static/sw.js", "apex/app/version.py", "tests/test_wave61_live_stack_status_panel.py"])
    assert lg["ok"] is True and lg["verdict"] == "PASS_LANE_A" and lg["lane_b_files"] == [], lg


# ------------------------------------------------------------------ 2. Node VM: wiring states
@needs_node
def test_live_stack_empty_partial_and_live_feeds_node_vm():
    out = _run_node(NODE_HARNESS, {"cases": {
        "empty": {"sources": {}},
        "reading": {"sources": {"kill_status": None}},
        "existing": {"sources": {"kill_status": _kill_status(pending=2), "mainnet": {"armed": False}, "intel_summary": _intel_summary()}},
        "future": {"sources": {"kill_status": _kill_status(armed=True, halt=True), "mainnet": {"armed": True}, "intel_summary": _intel_summary(),
                               **_future_feeds()}},
    }})

    empty = out["empty"]["model"]
    assert [c["rail"]["id"] for c in empty["cards"]] == CARD_IDS
    assert empty["tally"] == {"LIVE": 0, "PARTIAL": 0, "NOT_WIRED": 7}
    assert all(c["tone"] != "ok" for c in empty["cards"]), "a component with no feed must never read green"
    assert empty["killStatus"] == "reading" and empty["armed"] is None
    assert len(empty["missingEndpoints"]) == 7
    h = out["empty"]["html"]
    assert h.count('data-live-stack-card="') == 7 and h.count('data-live-stack-wiring="NOT_WIRED"') == 7
    assert "MAINNET UNKNOWN" in h and "KILL STATUS READING" in h and "0 live · 0 partial · 7 not wired" in h
    assert out["reading"]["model"]["killStatus"] == "unavailable" and "KILL STATUS UNAVAILABLE" in out["reading"]["html"]

    ex = out["existing"]["model"]
    cards = _cards(ex)
    assert ex["tally"] == {"LIVE": 0, "PARTIAL": 4, "NOT_WIRED": 3}
    assert {k for k, c in cards.items() if c["wiring"] == "PARTIAL"} == {"fleet_reconcile", "carry_fade", "relay_fanout", "rust_kernels"}
    assert {k for k, c in cards.items() if c["wiring"] == "NOT_WIRED"} == {"mt5_bridge", "stage5_7", "ws_health"}
    assert cards["fleet_reconcile"]["tone"] == "warn" and any("2 PENDING" in f[0] for f in cards["fleet_reconcile"]["flags"])
    assert cards["rust_kernels"]["state"] == "REBUILD NEEDED"
    assert any("python -m apex.rust_build" in f[0] for f in cards["rust_kernels"]["flags"])
    assert cards["relay_fanout"]["state"] == "AGGREGATE ONLY" and ["Solana relay p95", "9.8 ms", ""] in cards["relay_fanout"]["rows"]
    assert cards["carry_fade"]["state"] == "DISARMED"
    assert ex["armed"] is False and ex["halt"] is False and ex["severity"] == "ok"
    hx = out["existing"]["html"]
    assert "MAINNET DISARMED" in hx and "HALT CLEAR" in hx and "GLOBAL_HALT CLEAR" in hx and "KILL PATH OK" in hx
    assert "/api/live/mt5_bridge" in hx and "/api/live/ws_health" in hx

    fu = out["future"]["model"]
    cards = _cards(fu)
    assert fu["tally"] == {"LIVE": 7, "PARTIAL": 0, "NOT_WIRED": 0} and fu["missingEndpoints"] == []
    assert cards["mt5_bridge"]["state"] == "DISARMED" and cards["mt5_bridge"]["tone"] == "ok"
    assert cards["stage5_7"]["tone"] == "bad" and ["1 RECONCILE_REQUIRED", "bad"] in cards["stage5_7"]["flags"]
    rf = [f[0] for f in cards["fleet_reconcile"]["flags"]]
    assert rf[0] == "SLIPPAGE BREAKER TRIPPED" and "FOREIGN_ORDER ×1" in rf and "ORPHAN_PROTECTIVE_KEPT ×1" in rf and "UNWIND_SKIPPED ×1" in rf
    assert cards["fleet_reconcile"]["state"] == "RAIL HALT"
    assert cards["ws_health"]["state"] == "DEGRADED" and cards["ws_health"]["tone"] == "bad"
    wsf = [f[0] for f in cards["ws_health"]["flags"]]
    assert "1 VENUE DOWN/STALE" in wsf and "1 GAPPED STREAMS" in wsf and "2 CONTROL ERRORS" in wsf
    cf = [f[0] for f in cards["carry_fade"]["flags"]]
    assert "NETTING_DISABLED" in cf and "HYPE LEG HELD" in cf and cards["carry_fade"]["state"] == "PAPER_SHADOW"
    assert cards["relay_fanout"]["state"] == "1 NOT ACCEPTED" and ["flashbots", "ACCEPTED · 12.5 ms", "ok"] in cards["relay_fanout"]["rows"]
    assert cards["rust_kernels"]["state"] == "REBUILD NEEDED" and ["sor_cap", "twin", "warn"] in cards["rust_kernels"]["rows"]
    hf = out["future"]["html"]
    assert "MAINNET ARMED" in hf and "HALT ACTIVE" in hf and "Needs Lane B read-only endpoint" not in hf


# ------------------------------------------------------------------ 3. Escaping and the TERMINAL firewall
class _Inspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        self.attrs.extend((k.lower(), v or "") for k, v in attrs)


@needs_node
def test_live_stack_escapes_every_dynamic_field_and_firewalls_terminal_node_vm():
    evil = {
        "kill_status": {"as_of_utc": XSS, "mainnet": {"armed": False, "halt": {"active": False}, "flatten": {"active": False}},
                        "carry_exec": {"state": XSS}, "unified": {"overall_severity": XSS, "global_halt_active": False}},
        "mt5_bridge": {"connected": True, "armed": False, "last_heartbeat_utc": XSS},
        "stage5_7": {"rails": [{"rail": XSS, "state": XSS}]},
        "fleet_reconcile": {"pass_kind": XSS, "at_utc": XSS, "findings": [{"code": XSS}]},
        "ws_health": {"venues": {XSS: {"connected": True}}},
        "carry_fade": {"mode": XSS},
        "relay_fanout": {"builders": [{"builder": XSS, "status": XSS}]},
        "rust_kernels": {"kernels": {XSS: XSS}},
    }
    out = _run_node(NODE_HARNESS, {"cases": {"evil": {"sources": evil}, "terminal": {"sources": evil, "opts": {"edition": "terminal"}}}})
    html = out["evil"]["html"]
    assert "<img" not in html and "<script" not in html.lower()
    p = _Inspector()
    p.feed(html)
    assert "img" not in p.tags and "script" not in p.tags
    assert not [k for k, _ in p.attrs if k.startswith("on")]
    assert "&lt;img" in html
    term = out["terminal"]["html"]
    assert 'data-live-stack-firewalled="true"' in term and "data-live-stack-card" not in term and "<img" not in term


# ------------------------------------------------------------------ 4. Playwright desktop + mobile on Capital > Go live
def test_playwright_golive_live_stack_desktop_and_mobile_zero_overflow():
    pw = pytest.importorskip("playwright.sync_api")
    index_tpl = (V2 / "index.html").read_text(encoding="utf-8")
    api_static: dict[str, Any] = {
        "/api/overview": {"ok": True, "health": {"bad": []}, "loops": [], "flags": [], "notices": [], "intel_summary": _intel_summary()},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03},
                         "readiness": {"items": []}, "allocation": {}},
        "/api/kill_status": _kill_status(pending=1),
        "/api/strategies": {"stacks": []},
        "/api/apex2": {"oms_switches": {"on_count": 19, "total_count": 21, "switches": []}, "venues": [], "brand": {}, "stops": {}, "clock": {"measured": False}},
        "/api/mainnet/liquidity": {},
        "/api/desk": {"mainnet_armed": False, "live": {"ok": False}, "open": [], "closed": []},
        "/api/runners": {"runners": []},
        "/api/ping": {"ok": True, "version": V.VERSION},
    }
    requested: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path in ("/", "/v2", "/v2/"):
                html = index_tpl.replace("{{TOKEN}}", "w61-token").replace("{{VERSION}}", V.VERSION).replace("{{ROLE}}", "owner").replace("{{WHO}}", "owner")
                return self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            if path == "/api/stream":
                return self._send(200, b": ok\n\n", "text/event-stream")
            if path.startswith("/api/"):
                requested.append(path)
                return self._send(200, json.dumps(api_static.get(path, {})).encode("utf-8"), "application/json; charset=utf-8")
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

    class _Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    httpd = _Server(("127.0.0.1", 0), _Handler)
    base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    csp_recorder = "window.__csp = []; document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective));"
    viewports = (("desktop_1440", {"width": 1440, "height": 900}), ("mobile_390", {"width": 390, "height": 844}),
                 ("mobile_360", {"width": 360, "height": 800}))
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for label, vp in viewports:
                    ctx = browser.new_context(viewport=vp, service_workers="block")
                    ctx.add_init_script(csp_recorder)
                    page = ctx.new_page()
                    errors: list[str] = []
                    page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
                    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
                    page.goto(f"{base_url}/#/treasury/golive", wait_until="domcontentloaded", timeout=20000)
                    page.wait_for_selector('[data-live-stack="1"][data-live-stack-kill="ok"]', state="visible", timeout=15000)
                    panel = page.locator('[data-live-stack="1"]')
                    assert panel.locator("[data-live-stack-card]").count() == 7
                    assert panel.locator('[data-live-stack-wiring="NOT_WIRED"]').count() == 3
                    assert panel.locator('[data-live-stack-wiring="PARTIAL"]').count() == 4
                    assert "MAINNET DISARMED" in panel.inner_text().upper()
                    # Read-only: the panel holds no buttons or form controls.
                    assert panel.locator("button, input, select, form, [data-act]").count() == 0
                    if label.startswith("mobile"):
                        widths = page.evaluate("() => Array.from(document.querySelectorAll('[data-live-stack-card]')).map((e) => e.getBoundingClientRect().width)")
                        assert widths and max(widths) <= vp["width"], f"{label} card wider than viewport: {widths}"
                    dims = page.evaluate("() => ({ w: window.innerWidth, d: document.documentElement.scrollWidth, b: document.body.scrollWidth })")
                    assert dims["d"] <= dims["w"] and dims["b"] <= dims["w"], f"{label} overflow: {dims}"
                    assert page.evaluate("() => window.__csp") == [], f"{label} CSP violations"
                    assert errors == [], f"{label} errors: {errors}"
                    ctx.close()
            finally:
                browser.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert "/api/kill_status" in requested and not [x for x in requested if x.startswith("/api/live/")]
