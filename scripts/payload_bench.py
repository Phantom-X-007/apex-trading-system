"""Control Center cold-load payload bench: what a phone (and the desktop) downloads to open the app, measured, not guessed.

    python scripts/payload_bench.py                         # the full matrix (about 3-6 minutes), text table
    python scripts/payload_bench.py --quick                 # PRIME landing page only: mobile, desktop, repeat visit, throttled
    python scripts/payload_bench.py --json out.json --markdown out.md
    python scripts/payload_bench.py --shots DIR             # no-feature-lost capture: every edition's pages, screenshot + signature
    python scripts/payload_bench.py --compare BEFORE AFTER  # exit 1 unless text, controls, images and errors match (SSIM reported)

How it measures (Lane A, offline):
  * Server. This checkout's own apex.app.server.App (the Lane B handler, unmodified) on 127.0.0.1:<free port>, twice: behind a
    throwaway TLS wrapper for the phone (a phone reaches the PC over HTTPS, and v2/app.js registers the service worker only on
    https:; Chromium trusts the throwaway key by its SPKI pin, so its HTTP cache behaves as a phone's does) and plain for the
    desktop (the launcher's http://127.0.0.1). State is a temporary fixture folder and every /api/
    read answers fixture JSON (the SSE stream sends one fixed frame), so nothing reads state/, the network, a key or an order.
  * Wire bytes. A counting wrapper around each response's socket writer records every byte the server sends (status line, headers
    and the gzip body it chose), per request, with its Content-Type and Sec-Fetch-* headers: the service worker's install-time
    precache fetches are counted like the page's own. Cross-checks: the page target's CDP Network.loadingFinished encodedDataLength
    (requests that reached the network) and Playwright's service-worker requests (request.sizes()).
  * Browser. Headless Chromium, a fresh context per cold load (empty HTTP cache, no service worker), mobile 390x844 at DPR 3 with
    touch and a mobile user agent, desktop 1440x900. A load ends when the page fired load, the service worker (https only) is
    active, and the server saw no request start or finish for QUIET_S (the live stream excluded), capped at MAX_WAIT_S.
  * Repeat visit: a new tab in the same context (warm HTTP cache and service worker), measured the same way.
  * Throttled: a separate cold load with CDP Network.emulateNetworkConditions (1.6 Mbps down, 750 kbps up, 150 ms RTT) on the
    page target, reporting DOMContentLoaded, load and largest-contentful-paint. CDP shapes the page target only: the service
    worker's own fetches are not slowed (they start after load).
  * Offline: after the visits the context goes offline and opens the app again: what the phone shows (the service worker's page).

Determinism: fixture answers and fixed viewports make the static bytes repeat to within a few header bytes (X-Apex-Latency-Ms and the
Date header vary in length by a byte or two); timings vary run to run, so compare them with care.
"""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import socket
import ssl
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TOKEN = "payload-bench-owner-token-" + "0" * 14        # the bench server's own fixture token (never a real one)
QUIET_S = 1.5
MAX_WAIT_S = 90.0
THROTTLE = {"offline": False, "latency": 150, "downloadThroughput": 1_600_000 / 8, "uploadThroughput": 750_000 / 8}
MOBILE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 3, "is_mobile": True, "has_touch": True,
          "user_agent": ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/131.0.0.0 Mobile Safari/537.36")}
DESKTOP = {"viewport": {"width": 1440, "height": 900}, "device_scale_factor": 1, "is_mobile": False, "has_touch": False}
EDITIONS = {                                              # edition -> (query, landing hash, localStorage edition or None)
    "prime": ("", "#/home", None),
    "intafaced": ("", "#/intafaced", "intafaced"),
    "terminal": ("?edition=terminal", "#/licensed", None),
}
WORKSPACES = {                                            # the 8 PRIME workspaces of v2/app.js WORKSPACES (their hrefs)
    "home": "#/home", "neural": "#/home/neural", "trading": "#/trade/positions", "strategies": "#/strategies/stacks",
    "risk": "#/risk/limits", "money": "#/treasury/venues", "admin": "#/admin", "system": "#/system/status",
}
TYPES = ("html", "js", "css", "image", "font", "json", "sse", "other")
INIT_JS = """
window.__csp = []; window.__lcp = 0;
document.addEventListener('securitypolicyviolation', (e) => window.__csp.push(e.violatedDirective + ' ' + e.blockedURI));
try { new PerformanceObserver((l) => { for (const e of l.getEntries()) window.__lcp = e.startTime; })
        .observe({ type: 'largest-contentful-paint', buffered: true }); } catch (e) {}
"""


# ------------------------------------------------------------------------------------------------ fixture state and answers
def _candles(n: int = 120) -> list:
    t0, px, out = 1_765_000_000_000, 96000.0, []
    for i in range(n):
        o = px
        px = px * (1 + (((i * 37) % 11) - 5) / 1000.0)
        out.append([t0 + i * 3_600_000, round(o, 2), round(max(o, px) * 1.002, 2), round(min(o, px) * 0.998, 2), round(px, 2), 100.0 + (i % 17) * 9])
    return out


def fixture_answers(version: str) -> dict:
    """Deterministic answers for the reads a cold load makes; any other /api/ path answers {} (the page's not-read-yet state)."""
    at = "2026-12-09T08:00:00"
    overview = {
        "version": version, "health": {"bad": [], "at": at}, "flags": [], "notices": [],
        "loops": [{"label": "fund tick", "running": True}, {"label": "fast watch", "running": True}],
        "testnet": {"runner": "paper", "equity": 10040.0, "equity_source": "runner"},
        "alert_triage": {"schema": "apex.alert_triage.v1", "status": "OK", "actionable_live": [], "stale_feeds": [], "simulated_fixtures": [],
                         "actionable_live_count": 0, "stale_feed_count": 0, "simulated_fixture_count": 0},
    }
    account = {"ok": False, "error": "not connected (payload bench fixture)"}
    return {
        "/api/ping": {"app": "apex-control-center", "version": version, "now": at, "app_build": 1, "code_changed_since_start": False},
        "/api/overview": overview,
        "/api/desk": {"mainnet_armed": False, "active": "paper", "mainnet": account, "live": account, "open": [], "closed": []},
        "/api/mainnet": {"armed": False, "halt": False, "flatten": False, "config": {"cap_usd": 5000, "max_dd": 0.10, "max_day": 0.03},
                         "readiness": {"ready": False, "items": []}, "allocation": {}},
        "/api/kill_status": {"mainnet": {"armed": False, "halt": {"active": False}, "flatten": {"active": False}}, "unified": {"overall_severity": "ok"}},
        "/api/runners": {"runners": [{"name": "paper", "flags": {}, "testnet": False}]},
        "/api/apex2": {"oms_switches": {"on_count": 19, "total_count": 21, "switches": []}, "venues": [], "brand": {}, "stops": {},
                       "clock": {"measured": False}, "intafaced_mm": {"modules": [], "ready_modules": 0, "total_modules": 0},
                       "cross_venue_matrix": {"spreads": [], "hl_funding_leaders": []}},
        "/api/candles": {"ok": True, "candles": _candles(), "source": "payload bench fixture"},
        "/api/depth": {"ok": True, "bids": [[96000.0 - i * 5, 0.5 + i * 0.1] for i in range(1, 25)],
                       "asks": [[96000.0 + i * 5, 0.5 + i * 0.1] for i in range(1, 25)]},
    }


def fixture_tick(version: str) -> dict:
    return {"v": 1, "ok": True, "seq": 1, "at": 1_765_270_800_000, "poll_s": 3, "app_version": version,
            "mids": {"mainnet": {"BTC": 96000.0, "ETH": 3400.0, "SOL": 180.0, "HYPE": 31.5}}, "ctx": {"mainnet": {}},
            "top": ["BTC", "ETH", "SOL"], "movers24": {"up": [], "down": [], "of": 0},
            "accounts": {"testnet": {"ok": False, "error": "not connected"}, "mainnet": {"ok": False, "error": "not connected"}},
            "alerts": [], "loops": [{"label": "fund tick", "running": True}], "errors": {}, "streams": 1}


def make_fixture_root(base: Path) -> Path:
    """A miniature checkout (as tests/test_app.py builds one): one paper runner and empty books, under a temporary folder."""
    st = base / "state"
    d = st / "hl_core_exec" / "paper"
    d.mkdir(parents=True)
    (d / "last_run.json").write_text(json.dumps({"ran": "2026-12-09T02:00:00", "status": "traded", "margin_use": 0.5}))
    (d / "journal.jsonl").write_text("\n".join(json.dumps({"ran": f"2026-12-0{i + 1}T02:00:00", "equity": 10000 + 10 * i, "status": "traded"})
                                               for i in range(5)) + "\n")
    (st / "testnet").mkdir()
    (st / "app").mkdir()
    for b in ("fund", "crypto_book"):
        (st / b / "control" / "commands" / "done").mkdir(parents=True)
    return base


def patch_app_modules(root: Path, answers: dict, tick: dict, stop: threading.Event, setattr_: Callable = setattr) -> list:
    """Point the app's readers at the fixture folder and answer the reads server.py makes outside its routes table with fixtures.
    Every change goes through setattr_ (pytest passes monkeypatch.setattr, so nothing outlives the test). Returns the list the
    server's own error notes (data.note_error) are copied into, for the report."""
    from apex.app import apex2_data as A2
    from apex.app import controls as C
    from apex.app import data as D
    from apex.app import remote as R
    from apex.app import stream as ST

    st = root / "state"
    for mod, name, value in (
        (D, "ROOT", root), (D, "STATE", st), (D, "EXEC", st / "hl_core_exec"), (D, "TESTNET", st / "testnet"), (D, "APP", st / "app"),
        (D, "BOOKS", {"fund": st / "fund", "crypto_book": st / "crypto_book"}), (D, "CACHE", D.Cache()),
        (C, "AUDIT", st / "app" / "audit.jsonl"), (C, "JOBS_DIR", st / "app" / "jobs"),
        (R, "REMOTE", st / "app" / "remote.json"), (R, "VIEWERS", st / "app" / "viewers.json"),
        (A2, "candles", lambda *a, **k: answers["/api/candles"]), (A2, "depth", lambda *a, **k: answers["/api/depth"]),
        (A2, "cockpit", lambda *a, **k: {}), (C, "catalog", lambda *a, **k: {}), (R, "page", lambda *a, **k: {}),
        (D, "intel_summary_snapshot", lambda *a, **k: {}),
    ):
        setattr_(mod, name, value)
    errors: list = []
    note = D.note_error

    def note_error(where, e):
        errors.append(f"{where}: {type(e).__name__}: {e}"[:300])
        return note(where, e)

    setattr_(D, "note_error", note_error)

    def sse(h, poller=None, view=None, still_ok=None, role="owner", *, topics=None, last_event_id=None):
        """One fixed tick, then the stream is held open without further bytes until the tab goes (or the bench stops)."""
        h.close_connection = True
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream; charset=utf-8")
        h.send_header("Cache-Control", "no-store")
        h.send_header("Connection", "close")
        h.end_headers()
        if h.command == "HEAD":
            return
        h.wfile.write(b"retry: 3000\n\n" + ST.sse("tick", view(tick) if view is not None else tick, 1))
        h.wfile.flush()
        h.connection.settimeout(0.25)
        while not stop.is_set():
            try:
                if not h.connection.recv(1):
                    return
            except (TimeoutError, socket.timeout, ssl.SSLWantReadError):
                continue
            except OSError:
                return

    setattr_(ST, "serve", sse)
    return errors


# ------------------------------------------------------------------------------------------------ the server and its wire log
class WireLog:
    """Every response the bench server wrote: path, status, type, bytes on the wire (headers + body as sent), timing, fetch headers."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.rows: list[dict] = []
        self.last_event = time.monotonic()

    def add(self, row: dict) -> None:
        with self.lock:
            self.rows.append(row)
            self.last_event = time.monotonic()

    def touch(self) -> None:
        with self.lock:
            self.last_event = time.monotonic()

    def mark(self) -> int:
        with self.lock:
            return len(self.rows)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.rows[mark:]]

    def quiet_for(self) -> float:
        with self.lock:
            busy = any(r.get("t1") is None and not str(r.get("path", "")).startswith("/api/stream") for r in self.rows)
            return 0.0 if busy else time.monotonic() - self.last_event


def _counting_handler(base: type, log: WireLog) -> type:
    class Counting(base):
        def setup(self):
            if isinstance(self.request, ssl.SSLSocket):      # the handshake runs on this request's thread, never the accept loop
                self.request.settimeout(10)
                self.request.do_handshake()
            super().setup()
            raw, rec = self.wfile, {"bytes": 0, "t1": None}
            self._bench_rec = rec

            class _Writer:
                def write(self, b):
                    n = raw.write(b)
                    rec["bytes"] += len(b)
                    return n

                def flush(self):
                    return raw.flush()

                def __getattr__(self, k):
                    return getattr(raw, k)

            self.wfile = _Writer()

        def parse_request(self):
            ok = super().parse_request()
            if getattr(self, "path", None) and "t0" not in self._bench_rec:
                h = self.headers
                self._bench_rec.update(t0=time.monotonic(), method=self.command, path=self.path,
                                       dest=(h.get("Sec-Fetch-Dest") or "") if h else "", mode=(h.get("Sec-Fetch-Mode") or "") if h else "",
                                       sw=(h.get("Service-Worker") or "") if h else "")
                log.add(self._bench_rec)
            return ok

        def send_response(self, code, message=None):
            self._bench_rec["status"] = code
            super().send_response(code, message)

        def send_header(self, keyword, value):
            k = keyword.lower()
            if k == "content-type":
                self._bench_rec["ctype"] = value
            elif k == "content-encoding":
                self._bench_rec["enc"] = value
            super().send_header(keyword, value)

        def finish(self):
            try:
                super().finish()
            finally:
                self._bench_rec["t1"] = time.monotonic()
                log.touch()

    return Counting


def self_signed(folder: Path) -> tuple[Path, Path, str]:
    """A throwaway certificate for 127.0.0.1 and the base64 SHA-256 of its public key, which Chromium is told to trust
    (--ignore-certificate-errors-spki-list). Trusted, not merely ignored: Chromium keeps nothing in its HTTP cache from a
    connection with a certificate error, which would make every repeat visit look like a cold one."""
    import base64
    import hashlib

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(hours=1)).not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.DNSName("localhost")]), critical=False)
            .sign(key, hashes.SHA256()))
    cp, kp = folder / "bench-cert.pem", folder / "bench-key.pem"
    cp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return cp, kp, base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")


class BenchServer:
    def __init__(self, answers: dict, cert: tuple[Path, Path] | None) -> None:
        from apex.app import server as S

        self.log = WireLog()
        self.srv = S.App(("127.0.0.1", 0), TOKEN)
        self.srv.RequestHandlerClass = _counting_handler(S.Handler, self.log)
        self.srv.routes = {k: (lambda q, _k=k: answers.get(_k, {})) for k in self.srv.routes}
        scheme = "http"
        if cert is not None:
            cp, kp = cert
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(cp), str(kp))
            self.srv.socket = ctx.wrap_socket(self.srv.socket, server_side=True, do_handshake_on_connect=False)
            scheme = "https"
        self.base = f"{scheme}://127.0.0.1:{self.srv.server_address[1]}"
        self.cookie = S.COOKIE
        self.thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


# ------------------------------------------------------------------------------------------------ one measured page load
def classify(ctype: str, path: str) -> str:
    c = (ctype or "").split(";")[0].strip().lower()
    if c == "text/html":
        return "html"
    if c in ("text/javascript", "application/javascript"):
        return "js"
    if c == "text/css":
        return "css"
    if c.startswith("image/"):
        return "image"
    if c.startswith("font/") or path.endswith(".woff2"):
        return "font"
    if c in ("application/json", "application/manifest+json"):
        return "json"
    if c == "text/event-stream":
        return "sse"
    return "other"


def origin_of(row: dict) -> str:
    """page: the document and what it asked for; sw-script: /sw.js itself; sw-fetch: a static file the service worker fetched (no
    request destination): its install-time precache, or a page request it passed on once it controlled the page."""
    path = str(row.get("path", ""))
    if row.get("sw") == "script":
        return "sw-script"
    if row.get("dest") == "empty" and (path.startswith("/v2/") or path.startswith("/static/")):
        return "sw-fetch"
    return "page"


def summarize(rows: list[dict]) -> dict:
    by_type = {t: {"bytes": 0, "count": 0} for t in TYPES}
    by_origin: dict[str, dict] = {}
    files = []
    for r in rows:
        t = classify(r.get("ctype", ""), str(r.get("path", "")).split("?")[0])
        by_type[t]["bytes"] += r["bytes"]
        by_type[t]["count"] += 1
        o = by_origin.setdefault(origin_of(r), {"bytes": 0, "count": 0})
        o["bytes"] += r["bytes"]
        o["count"] += 1
        files.append({"path": r.get("path"), "status": r.get("status"), "type": t, "bytes": r["bytes"], "enc": r.get("enc", ""),
                      "origin": origin_of(r)})
    static = sum(r["bytes"] for r in rows if not str(r.get("path", "")).startswith("/api/"))
    return {"bytes": sum(r["bytes"] for r in rows), "requests": len(rows), "static_bytes": static, "by_type": by_type, "by_origin": by_origin,
            "failed": [f for f in files if (f["status"] or 0) >= 400], "files": sorted(files, key=lambda f: -f["bytes"])}


def _wait_settled(page, log: WireLog, want_sw: bool, t_start: float) -> dict:
    out = {"sw_active": None}
    if want_sw:
        try:
            out["sw_active"] = bool(page.evaluate(
                "() => Promise.race([navigator.serviceWorker.ready.then((r) => !!(r && r.active)),"
                " new Promise((ok) => setTimeout(() => ok(false), 60000))])"))
        except Exception as e:                              # noqa: BLE001  a page that closed or navigated: reported, not fatal
            out["sw_error"] = f"{type(e).__name__}: {e}"[:200]
    while time.monotonic() - t_start < MAX_WAIT_S:
        if log.quiet_for() >= QUIET_S:
            break
        time.sleep(0.1)
    out["settled_s"] = round(time.monotonic() - t_start, 2)
    return out


def _open(ctx, url: str, log: WireLog, want_sw: bool, throttle: bool, errors: list) -> dict:
    page = ctx.new_page()
    page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}"[:300]) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"[:300]))
    page.on("requestfailed", lambda r: errors.append(f"requestfailed: {r.url} {r.failure}"[:300]) if "/api/stream" not in r.url else None)
    cdp = ctx.new_cdp_session(page)
    net: dict[str, dict] = {}
    cdp.on("Network.responseReceived", lambda p: net.setdefault(p["requestId"], {}).update(
        url=p["response"]["url"], sw=bool(p["response"].get("fromServiceWorker")),
        cache=bool(p["response"].get("fromDiskCache") or p["response"].get("fromPrefetchCache"))))
    cdp.on("Network.requestServedFromCache", lambda p: net.setdefault(p["requestId"], {}).update(cache=True))
    cdp.on("Network.loadingFinished", lambda p: net.setdefault(p["requestId"], {}).update(encoded=p.get("encodedDataLength", 0)))
    cdp.send("Network.enable")
    if throttle:
        cdp.send("Network.emulateNetworkConditions", THROTTLE)
    mark, t0 = log.mark(), time.monotonic()
    page.goto(url, wait_until="load", timeout=int(MAX_WAIT_S * 1000))
    settle = _wait_settled(page, log, want_sw, t0)
    rows = log.since(mark)
    timing = page.evaluate("""() => { const n = performance.getEntriesByType('navigation')[0] || {};
        return { dcl_ms: Math.round(n.domContentLoadedEventEnd || 0), load_ms: Math.round(n.loadEventEnd || 0), lcp_ms: Math.round(window.__lcp || 0),
                 csp: (window.__csp || []).slice(0, 10),
                 overflow: Math.max(document.documentElement.scrollWidth, document.body ? document.body.scrollWidth : 0) - window.innerWidth,
                 view_text: (document.querySelector('#view') || {}).innerText ? document.querySelector('#view').innerText.length : 0 }; }""")
    cdp_net = [v for v in net.values() if "encoded" in v and not v.get("sw") and not v.get("cache")]
    res = {"url": url, **summarize(rows), **settle, **timing,
           "cdp_page_network_bytes": int(sum(v["encoded"] for v in cdp_net)), "cdp_page_network_requests": len(cdp_net),
           "cdp_page_via_sw": sum(1 for v in net.values() if v.get("sw"))}
    res["_page"] = page
    return res


def run_case(pw_browser, server: BenchServer, edition: str, hash_: str, device: dict, *, repeat: bool, throttle: bool, offline: bool) -> dict:
    query, _, stored = EDITIONS[edition]
    url = f"{server.base}/v2/{query}{hash_}"
    want_sw = server.base.startswith("https:")
    ctx = pw_browser.new_context(service_workers="allow", **device)
    ctx.add_cookies([{"name": server.cookie, "value": TOKEN, "url": server.base}])
    ctx.add_init_script(INIT_JS)
    if stored:
        ctx.add_init_script(f"try {{ localStorage.setItem('apex2.edition', JSON.stringify({json.dumps(stored)})); }} catch (e) {{}}")
    sw_reqs: list = []
    ctx.on("requestfinished", lambda r: sw_reqs.append(r) if getattr(r, "service_worker", None) else None)
    errors: list[str] = []
    try:
        cold = _open(ctx, url, server.log, want_sw, throttle, errors)
        cold_page = cold.pop("_page")
        sw_bytes = 0
        for r in sw_reqs:
            try:
                s = r.sizes()
                sw_bytes += int(s.get("responseBodySize", 0)) + int(s.get("responseHeadersSize", 0))
            except Exception:                               # noqa: BLE001
                pass
        cold["pw_sw_requests"], cold["pw_sw_bytes"] = len(sw_reqs), sw_bytes
        cold["errors"] = list(errors)
        out = {"edition": edition, "hash": hash_, "cold": cold}
        if repeat:
            cold_page.close()
            errors.clear()
            rep = _open(ctx, url, server.log, want_sw, False, errors)
            rep.pop("_page").close()
            rep["errors"] = list(errors)
            out["repeat"] = rep
        if offline and want_sw:
            ctx.set_offline(True)
            page = ctx.new_page()
            try:
                page.goto(url, wait_until="load", timeout=20000)
                out["offline_text"] = page.evaluate("() => document.body ? document.body.innerText.slice(0, 120) : ''")
            except Exception as e:                          # noqa: BLE001
                out["offline_text"] = f"navigation failed: {type(e).__name__}"
            ctx.set_offline(False)
        return out
    finally:
        ctx.close()


# ------------------------------------------------------------------------------------------------ the harness, the matrix and its report
class Harness:
    """The fixture folder, the phone (TLS) and desktop (plain) servers and one headless Chromium that trusts the phone server's key."""

    def __init__(self, setattr_: Callable = setattr) -> None:
        self.setattr_ = setattr_

    def __enter__(self) -> "Harness":
        from playwright.sync_api import sync_playwright

        from apex.app import version as V

        self.version, self.shell = V.VERSION, V.SHELL
        self.stop = threading.Event()
        self.answers, tick = fixture_answers(V.VERSION), fixture_tick(V.VERSION)
        self._tmp = tempfile.TemporaryDirectory(prefix="apex-payload-bench-")
        tmpd = Path(self._tmp.name)
        self.root = make_fixture_root(tmpd / "root")
        self.server_errors = patch_app_modules(self.root, self.answers, tick, self.stop, self.setattr_)
        cp, kp, spki = self_signed(tmpd)
        self.phone, self.desk = BenchServer(self.answers, (cp, kp)), BenchServer(self.answers, None)
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch(headless=True, args=[f"--ignore-certificate-errors-spki-list={spki}"])
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.browser.close()
            self._pw.stop()
        finally:
            self.stop.set()
            self.phone.close()
            self.desk.close()
            self._tmp.cleanup()


def run(quick: bool = False, log: Callable[[str], Any] = print, setattr_: Callable = setattr) -> dict:
    with Harness(setattr_) as h:
        report: dict = {"schema": "apex.payload_bench.v1", "version": h.version, "shell": h.shell, "quick": quick,
                        "throttle": THROTTLE, "mobile": {k: v for k, v in MOBILE.items() if k != "user_agent"}, "desktop": DESKTOP, "cases": {}}
        for ed in (["prime"] if quick else list(EDITIONS)):
            hash_ = EDITIONS[ed][1]
            log(f"[bench] mobile cold+repeat+offline {ed} {hash_}")
            report["cases"][f"mobile/{ed}"] = run_case(h.browser, h.phone, ed, hash_, MOBILE, repeat=True, throttle=False, offline=True)
            log(f"[bench] desktop cold+repeat {ed} {hash_}")
            report["cases"][f"desktop/{ed}"] = run_case(h.browser, h.desk, ed, hash_, DESKTOP, repeat=True, throttle=False, offline=False)
            log(f"[bench] mobile throttled {ed} {hash_}")
            report["cases"][f"mobile-throttled/{ed}"] = run_case(h.browser, h.phone, ed, hash_, MOBILE, repeat=False, throttle=True, offline=False)
        if not quick:
            for ws, hash_ in WORKSPACES.items():
                log(f"[bench] mobile cold workspace {ws} {hash_}")
                report["cases"][f"mobile-ws/{ws}"] = run_case(h.browser, h.phone, "prime", hash_, MOBILE, repeat=False, throttle=False, offline=False)
        report["server_errors"] = list(h.server_errors)
    return report


# ------------------------------------------------------------------------------------------------ no-feature-lost proof: shots and compare
SIGNATURE_JS = r"""() => {
  const norm = (s) => String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
  const stem = (u) => norm(u).replace(/^https?:\/\/[^/]+/, '').replace(/[?#].*$/, '').replace(/\.(png|webp|jpe?g|avif)$/i, '');
  const shell = document.querySelector('.shell');
  const text = norm((shell || document.body).innerText) + ' | ' + norm((document.querySelector('#tabbar') || {}).innerText);
  const controls = Array.from(document.querySelectorAll('a[href], button, [data-act], input, select, textarea, [role=button], [role=tab]'))
    .map((el) => [el.tagName.toLowerCase(), norm(el.getAttribute('href')), norm(el.getAttribute('data-act')), norm(el.getAttribute('aria-label')),
                  norm(el.innerText).slice(0, 80), el.disabled ? 1 : 0, el.getClientRects().length ? 1 : 0]);
  const images = new Set();
  for (const el of document.querySelectorAll('img')) if (el.getAttribute('src')) images.add('img:' + stem(el.getAttribute('src')));
  for (const el of [document.body, ...document.querySelectorAll('body *')]) {
    for (const pseudo of [null, '::before', '::after']) {
      const bg = getComputedStyle(el, pseudo).backgroundImage || '';
      for (const m of bg.match(/url\("?[^")]+"?\)/g) || []) if (/\/static\//.test(m)) images.add('bg:' + stem(m.replace(/^url\("?|"?\)$/g, '')));
    }
  }
  const de = document.documentElement;
  const imgBoxes = Array.from(document.querySelectorAll('img')).map((el) => { const r = el.getBoundingClientRect();
    return [stem(el.getAttribute('src')), Math.round(r.x), Math.round(r.y + window.scrollY), Math.round(r.width), Math.round(r.height)]; });
  return { title: document.title, text, controls, images: Array.from(images).sort(), canvases: document.querySelectorAll('canvas').length,
           img_boxes: imgBoxes, doc_height: de.scrollHeight,
           overflow: Math.max(de.scrollWidth, document.body ? document.body.scrollWidth : 0) - window.innerWidth,
           csp: (window.__csp || []).slice(0, 10), edition: document.body.dataset.edition || '', env: document.body.dataset.atEnv || '' };
}"""
RAIL_JS = """() => Array.from(new Set(Array.from(document.querySelectorAll('#rail-links a[href^="#/"], #tabbar a[href^="#/"]'))
    .map((a) => a.getAttribute('href'))))"""
FIXED_CLOCK = dt.datetime(2026, 12, 9, 8, 0, 30, tzinfo=dt.timezone.utc)


def _slug(hash_: str) -> str:
    return (hash_.strip("#/").replace("/", "_") or "root")[:60]


def _shot(h: Harness, device_name: str, device: dict, edition: str, hash_: str, out: Path) -> dict:
    query, _, stored = EDITIONS[edition]
    ctx = h.browser.new_context(service_workers="block", reduced_motion="reduce", **device)
    ctx.add_cookies([{"name": h.desk.cookie, "value": TOKEN, "url": h.desk.base}])
    ctx.add_init_script(INIT_JS)
    if stored:
        ctx.add_init_script(f"try {{ localStorage.setItem('apex2.edition', JSON.stringify({json.dumps(stored)})); }} catch (e) {{}}")
    ctx.clock.set_fixed_time(FIXED_CLOCK)
    errors: list[str] = []
    page = ctx.new_page()
    page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}"[:300]) if m.type == "error" else None)
    page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"[:300]))
    page.on("requestfailed", lambda r: errors.append(f"requestfailed: {r.url} {r.failure}"[:300]) if "/api/stream" not in r.url else None)
    try:
        mark, t0 = h.desk.log.mark(), time.monotonic()
        page.goto(f"{h.desk.base}/v2/{query}{hash_}", wait_until="load", timeout=int(MAX_WAIT_S * 1000))
        _wait_settled(page, h.desk.log, False, t0)
        page.wait_for_timeout(800)
        sig = page.evaluate(SIGNATURE_JS)
        rows = h.desk.log.since(mark)
        sig.update(app_version=h.version, errors=errors, failed=[f"{r.get('path')} {r.get('status')}" for r in rows if (r.get("status") or 0) >= 400],
                   sse=[r.get("status") for r in rows if str(r.get("path", "")).startswith("/api/stream") and "once" not in str(r.get("path"))],
                   rail=page.evaluate(RAIL_JS), hash=hash_, url_after=page.url.split("/v2/", 1)[-1])
        folder = out / device_name / edition
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(folder / f"{_slug(hash_)}.png"))
        (folder / f"{_slug(hash_)}.json").write_text(json.dumps(sig, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
        return sig
    finally:
        ctx.close()


def shots(out: Path, log: Callable[[str], Any] = print, setattr_: Callable = setattr) -> dict:
    """Every edition's landing page and every page its rail and phone tab bar link to, at 1440x900 and 390x844: a viewport
    screenshot and a signature (visible text, every control, every image stem, overflow, console errors, failed requests,
    the live stream's status, CSP violations). Served plain over http (the page is the same; the service worker is blocked)."""
    summary: dict = {}
    with Harness(setattr_) as h:
        for device_name, device in (("desktop", DESKTOP), ("mobile", MOBILE)):
            for ed, (_, land, _) in EDITIONS.items():
                first = _shot(h, device_name, device, ed, land, out)
                routes = [land] + [r for r in first["rail"] if r != land]
                for r in routes[1:]:
                    log(f"[shots] {device_name} {ed} {r}")
                    _shot(h, device_name, device, ed, r, out)
                summary[f"{device_name}/{ed}"] = routes
        summary["server_errors"] = list(h.server_errors)
    (out / "routes.json").write_text(json.dumps(summary, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    return summary


def _ssim_luma(a, b) -> float:
    import numpy as np
    from scipy.ndimage import gaussian_filter

    def luma(x):
        x = np.asarray(x.convert("RGB"), dtype=np.float64)
        return 0.299 * x[..., 0] + 0.587 * x[..., 1] + 0.114 * x[..., 2]

    x, y = luma(a), luma(b)
    if x.shape != y.shape:
        return 0.0
    c1, c2, f = (0.01 * 255) ** 2, (0.03 * 255) ** 2, (lambda z: gaussian_filter(z, 1.5, truncate=3.5))
    mx, my = f(x), f(y)
    sxx, syy, sxy = f(x * x) - mx * mx, f(y * y) - my * my, f(x * y) - mx * my
    return float((((2 * mx * my + c1) * (2 * sxy + c2)) / ((mx * mx + my * my + c1) * (sxx + syy + c2))).mean())


def _versionless(sig: dict) -> dict:
    """The app's own version label (v26.9.0 in the rail footer, and so on) is masked: a payload PR bumps it by rule (AGENTS.md)."""
    import re

    ver = sig.get("app_version")
    rx = re.compile(re.escape(ver), re.I) if ver else re.compile(r"(?<![\w.])[vV]?\d+\.\d+\.\d+(?![\w.])")   # older captures: any vX.Y.Z
    out = dict(sig)
    out["text"] = rx.sub("<VERSION>", str(sig.get("text", "")))
    out["controls"] = [[rx.sub("<VERSION>", c) if isinstance(c, str) else c for c in row] for row in sig.get("controls") or []]
    return out


def compare(before: Path, after: Path) -> dict:
    """Pairs every <device>/<edition>/<page>.json of two shots runs: text, controls and image stems must be identical (the app's
    version label masked), overflow 0, no console error, failed request or CSP violation, the live stream answered 200;
    screenshots are scored by SSIM (luma)."""
    from PIL import Image

    rows, ok = [], True
    for a in sorted(before.glob("*/*/*.json")):
        rel = a.relative_to(before)
        b = after / rel
        row = {"page": str(rel.with_suffix("")).replace("\\", "/")}
        if not b.is_file():
            row["missing_after"] = True
            ok = False
            rows.append(row)
            continue
        sa, sb = _versionless(json.loads(a.read_text(encoding="utf-8"))), _versionless(json.loads(b.read_text(encoding="utf-8")))
        for k in ("title", "text", "controls", "images", "canvases", "edition", "env", "rail"):
            row[f"same_{k}"] = sa.get(k) == sb.get(k)
        for k in ("img_boxes", "doc_height"):                        # layout, below the fold too (older captures lack it: not checked)
            row[f"same_{k}"] = None if (k not in sa or k not in sb) else sa[k] == sb[k]
        row["overflow_after"] = sb.get("overflow")
        row["errors_after"] = len(sb.get("errors") or []) + len(sb.get("failed") or []) + len(sb.get("csp") or [])
        row["sse_after"] = sb.get("sse")
        pa, pb = a.with_suffix(".png"), b.with_suffix(".png")
        row["ssim"] = round(_ssim_luma(Image.open(pa), Image.open(pb)), 5) if pa.is_file() and pb.is_file() else None
        good = all(row[f"same_{k}"] for k in ("title", "text", "controls", "images", "canvases", "edition", "env", "rail")) \
            and row["same_img_boxes"] is not False and row["same_doc_height"] is not False \
            and (row["overflow_after"] or 0) <= 0 and row["errors_after"] == 0 and (not row["sse_after"] or all(s == 200 for s in row["sse_after"]))
        row["ok"] = good
        ok = ok and good
        rows.append(row)
    extra = sorted(str(p.relative_to(after)) for p in after.glob("*/*/*.json") if not (before / p.relative_to(after)).is_file())
    return {"ok": ok and not extra, "pages": len(rows), "rows": rows, "only_after": extra,
            "min_ssim": min((r["ssim"] for r in rows if r.get("ssim") is not None), default=None)}


def _kb(n: float) -> str:
    return f"{n / 1024:,.1f} KB" if n < 1024 * 1024 else f"{n / 1048576:,.2f} MB"


def format_table(report: dict) -> str:
    lines = [f"APEX Control Center payload bench  v{report['version']}  {report['shell']}", ""]
    hdr = f"{'case':28} {'bytes':>11} {'reqs':>5} {'static':>11} {'html':>9} {'js':>10} {'css':>9} {'image':>10} {'font':>9} {'json':>9} {'sw-fetch':>10} {'repeat':>10} {'DCL':>7} {'load':>7} {'LCP':>7} err"
    lines.append(hdr)
    for name, case in report["cases"].items():
        c, bt = case["cold"], case["cold"]["by_type"]
        rep = case.get("repeat", {}).get("bytes")
        swf = c["by_origin"].get("sw-fetch", {}).get("bytes", 0)
        timing = name.startswith("mobile-throttled")
        lines.append(f"{name:28} {_kb(c['bytes']):>11} {c['requests']:>5} {_kb(c['static_bytes']):>11} {_kb(bt['html']['bytes']):>9} {_kb(bt['js']['bytes']):>10} "
                     f"{_kb(bt['css']['bytes']):>9} {_kb(bt['image']['bytes']):>10} {_kb(bt['font']['bytes']):>9} {_kb(bt['json']['bytes']):>9} {_kb(swf):>10} "
                     f"{(_kb(rep) if rep is not None else '-'):>10} {(str(c['dcl_ms']) if timing else '-'):>7} {(str(c['load_ms']) if timing else '-'):>7} "
                     f"{(str(c['lcp_ms']) if timing else '-'):>7} {len(c['errors']) + len(c['failed'])}")
    return "\n".join(lines)


def format_markdown(report: dict) -> str:
    rows = ["| case | wire bytes | requests | static | js | css | image | font | sw precache | repeat visit | DCL ms | load ms | LCP ms |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for name, case in report["cases"].items():
        c, bt = case["cold"], case["cold"]["by_type"]
        rep = case.get("repeat", {}).get("bytes")
        timing = name.startswith("mobile-throttled")
        rows.append(f"| {name} | {c['bytes']:,} | {c['requests']} | {c['static_bytes']:,} | {bt['js']['bytes']:,} | {bt['css']['bytes']:,} | "
                    f"{bt['image']['bytes']:,} | {bt['font']['bytes']:,} | {c['by_origin'].get('sw-fetch', {}).get('bytes', 0):,} | "
                    f"{(f'{rep:,}' if rep is not None else '-')} | {(c['dcl_ms'] if timing else '-')} | {(c['load_ms'] if timing else '-')} | "
                    f"{(c['lcp_ms'] if timing else '-')} |")
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quick", action="store_true", help="PRIME landing page only (mobile, desktop, throttled)")
    ap.add_argument("--json", dest="json_out", default="", help="write the full report (every request) as JSON here")
    ap.add_argument("--markdown", dest="md_out", default="", help="write the summary table as Markdown here")
    ap.add_argument("--shots", default="", help="no-feature-lost capture: screenshots + signatures of every edition's pages into DIR")
    ap.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"), help="compare two --shots folders; exit 1 on any difference")
    args = ap.parse_args(argv)
    if args.shots:
        print(json.dumps(shots(Path(args.shots)), indent=1))
        return 0
    if args.compare:
        res = compare(Path(args.compare[0]), Path(args.compare[1]))
        for r in res["rows"]:
            if not r.get("ok"):
                print("DIFF", json.dumps(r))
        print(json.dumps({k: v for k, v in res.items() if k != "rows"}, indent=1))
        return 0 if res["ok"] else 1
    report = run(quick=args.quick)
    print(format_table(report))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=1, sort_keys=True), encoding="utf-8", newline="\n")
    if args.md_out:
        Path(args.md_out).write_text(format_markdown(report) + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
