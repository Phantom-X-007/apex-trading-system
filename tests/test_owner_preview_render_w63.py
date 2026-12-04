"""W63 E2 / E8 rendered check (Pure Lane A): the owner's investor preview at 1440, 390 and 360 px.

A stand-in server renders the shipped v2 page the way server.py does for an owner preview (role owner + <meta name="apex-preview">):
the banner shows with Exit inside the viewport, the HALT button stays and is the only control, the reads carry X-APEX-View-As, a HALT
goes out with the owner's authority (no view-as header), ?t= leaves the address bar, Exit leaves ?preview, and the page has no
overflow, console errors or CSP violations. A team link's page never gets any of it, even if the flag were present.
"""
from __future__ import annotations

import http.server
import json
import mimetypes
import socketserver
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from apex.app import version as V

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "apex" / "app" / "static"
V2 = STATIC / "v2"
INDEX = V2 / "index.html"
TOKEN = "w63-token"
CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; form-action 'self'")
RISK_ACTIONS = {"runner.halt", "runner.flatten", "mainnet.halt", "mainnet.flatten", "mainnet.disarm"}
API = {
    "/api/overview": {"ok": True, "health": {"bad": []}, "loops": [], "flags": [], "notices": []},
    "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03},
                     "readiness": {"items": []}, "allocation": {}},
    "/api/kill_status": {"mainnet": {"armed": False, "halt": {"active": False}, "flatten": {"active": False}}, "unified": {"overall_severity": "ok"}},
    "/api/apex2": {"oms_switches": {"on_count": 19, "total_count": 21, "switches": []}, "venues": [], "brand": {}, "stops": {}, "clock": {"measured": False}},
    "/api/desk": {"mainnet_armed": False, "live": {"ok": False}, "open": [], "closed": []},
    "/api/runners": {"runners": [{"name": "paper_core", "flags": {}, "testnet": False}]},
}


def _serve(role: str, preview_meta: bool, log: dict):
    tpl = INDEX.read_text(encoding="utf-8")

    class _H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            return

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path in ("/", "/v2", "/v2/"):
                page = tpl.replace("{{TOKEN}}", TOKEN).replace("{{VERSION}}", V.VERSION).replace("{{ROLE}}", role).replace("{{WHO}}", role)
                if preview_meta and "preview" in q:          # as server.py _page(preview=True) does for an owner
                    meta = f'<meta name="apex-role" content="{role}">'
                    page = page.replace(meta, meta + '\n<meta name="apex-preview" content="investor">', 1)
                return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            if u.path == "/api/stream":
                return self._send(200, b": ok\n\n", "text/event-stream")
            if u.path.startswith("/api/"):
                log["get"].append((u.path, self.headers.get("X-APEX-View-As")))
                return self._send(200, json.dumps(API.get(u.path, {})).encode("utf-8"), "application/json; charset=utf-8")
            for prefix, base in (("/v2/", V2), ("/static/", STATIC)):
                if u.path.startswith(prefix):
                    asset = (base / u.path[len(prefix):]).resolve()
                    if asset.is_file() and str(asset).startswith(str(base.resolve())):
                        ctype = "text/javascript; charset=utf-8" if asset.suffix == ".js" else (mimetypes.guess_type(str(asset))[0] or "application/octet-stream")
                        return self._send(200, asset.read_bytes(), ctype)
            self.send_response(204)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            log["post"].append((urlparse(self.path).path, body, self.headers.get("X-APEX-View-As")))
            return self._send(200, json.dumps({"ok": True, "result": {"note": "done"}}).encode("utf-8"), "application/json")

    class _S(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    httpd = _S(("127.0.0.1", 0), _H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


VIEWPORTS = (("desktop_1440", {"width": 1440, "height": 900}), ("mobile_390", {"width": 390, "height": 844}),
             ("mobile_360", {"width": 360, "height": 800}))
CSP_REC = "window.__csp = []; document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective));"


def _ctx(browser, vp, errors):
    ctx = browser.new_context(viewport=vp, service_workers="block")
    ctx.add_init_script(CSP_REC)
    page = ctx.new_page()
    page.on("console", lambda m: errors.append(f"console: {m.text}") if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
    return ctx, page


def _no_overflow(page, label):
    d = page.evaluate("() => ({ w: window.innerWidth, d: document.documentElement.scrollWidth, b: document.body.scrollWidth })")
    assert d["d"] <= d["w"] and d["b"] <= d["w"], f"{label} overflow: {d}"


def test_playwright_owner_preview_desktop_and_mobile():
    pw = pytest.importorskip("playwright.sync_api")
    shots = Path(__import__("os").environ.get("APEX_W63_SHOTS", "")) if __import__("os").environ.get("APEX_W63_SHOTS") else None
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for label, vp in VIEWPORTS:
                log: dict = {"get": [], "post": []}
                httpd, base = _serve("owner", True, log)
                errors: list[str] = []
                ctx, page = _ctx(browser, vp, errors)
                try:
                    page.goto(f"{base}/v2/?t={TOKEN}&preview=investor#/home", wait_until="domcontentloaded", timeout=20000)
                    banner = page.locator("#preview-banner")
                    banner.wait_for(state="visible", timeout=15000)
                    assert "t=" not in urlparse(page.url).query and "preview=investor" in page.url        # E8: token gone, preview kept
                    assert "Investor preview" in banner.inner_text() and "HALT and FLATTEN still work" in banner.inner_text()
                    exit_btn = banner.locator("[data-exit-preview]")
                    box = exit_btn.bounding_box()
                    assert box and box["x"] >= 0 and box["x"] + box["width"] <= vp["width"], f"{label} Exit off screen: {box}"
                    page.wait_for_selector('#halt-slot [data-act="runner.halt"]', state="attached", timeout=15000)
                    page.wait_for_timeout(600)
                    acts = page.evaluate("() => Array.from(document.querySelectorAll('[data-act]')).map((b) => [b.dataset.act, b.dataset.params])")
                    assert acts, f"{label}: no kill control in the preview"
                    for a, params in acts:                    # only risk reductions are offered in the preview
                        assert a in RISK_ACTIONS and (a == "mainnet.disarm" or json.loads(params).get("value") is True), (a, params)
                    reads = [h for path, h in log["get"] if path != "/api/ping"]
                    assert reads and all(h == "viewer" for h in reads), f"{label} a read went without the view-as header: {log['get']}"
                    _no_overflow(page, label)
                    if shots:
                        page.screenshot(path=str(shots / f"w63_owner_preview_{label}.png"))
                    if label == "desktop_1440":           # a HALT from the preview goes as the owner's
                        page.locator('#halt-slot [data-act="runner.halt"]').click()
                        page.locator("#cf-ok").click()
                        page.wait_for_function("() => true")
                        page.wait_for_timeout(500)
                        assert log["post"] and log["post"][-1][0] == "/api/control"
                        assert log["post"][-1][1]["action"] == "runner.halt" and log["post"][-1][1]["params"]["value"] is True
                        assert log["post"][-1][2] is None, "the HALT carried X-APEX-View-As"
                    exit_btn.click()                          # Exit: the same page without ?preview, so the server renders the owner page
                    page.wait_for_url(lambda u: "preview" not in u, timeout=15000)
                    page.wait_for_selector("#view", state="attached")
                    page.wait_for_timeout(400)
                    assert page.locator("#preview-banner").count() == 0
                    _no_overflow(page, label)
                    assert page.evaluate("() => window.__csp") == [], f"{label} CSP violations"
                    assert errors == [], f"{label} errors: {errors}"
                finally:
                    ctx.close()
                    httpd.shutdown()
                    httpd.server_close()
        finally:
            browser.close()


def test_playwright_team_link_never_gets_the_preview_or_a_control():
    pw = pytest.importorskip("playwright.sync_api")
    with pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            log: dict = {"get": [], "post": []}
            httpd, base = _serve("viewer", True, log)            # even with the flag present, a viewer page ignores it
            errors: list[str] = []
            ctx, page = _ctx(browser, {"width": 390, "height": 844}, errors)
            try:
                page.goto(f"{base}/v2/?preview=investor#/home", wait_until="domcontentloaded", timeout=20000)
                page.wait_for_selector("body.viewer", state="attached", timeout=15000)
                page.wait_for_timeout(1500)
                assert page.locator("#preview-banner").count() == 0
                assert page.locator("[data-act]").count() == 0
                assert page.evaluate("() => document.body.classList.contains('investor-preview')") is False
                _no_overflow(page, "viewer_390")
                assert page.evaluate("() => window.__csp") == [] and errors == [], errors
            finally:
                ctx.close()
                httpd.shutdown()
                httpd.server_close()
        finally:
            browser.close()
