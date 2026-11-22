"""Regression tests for Pre-Go-Live Cybersecurity Hardening Wave 2 (2026-11-22 Red-Team Audit).

Covers:
- H-02: Strict Viewer/LP isolation (OWNER_ONLY logs/docs/services, /reports/dashboard.html 403, for_viewer scrubbing)
- M-01: XSS escaping in chart.js (coin/interval) and v2/app.js describe() (p.target)
- M-02: Service Worker sw.js never caches ?t= or authenticated <meta name="apex-token"> HTML + forget(ignoreSearch: true)
- M-03: Tightened CSP (base-uri 'none'; object-src 'none'; form-action 'self')
- M-07: Atomic token file writes with 0o600 permissions before os.replace (Windows-safe OSError fallback)
- M-08: Handler.timeout == 15 and App BoundedSemaphore(64) concurrency guard releasing in finally
- L-01: html.escape(..., quote=True) for {{WHO}}, {{TOKEN}}, {{ROLE}}, {{VERSION}} in _page()
- L-02: Markdown external URLs disallow protocol-relative //host and non-https schemes
- L-06: CSV export formula injection neutralization preserving pure finite negative numbers
"""
from __future__ import annotations

import csv
import io
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from apex.app import data as D
from apex.app import portfolio as PF
from apex.app import server as S
from apex.app import trading as T
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401  (fixtures)

REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / "apex" / "app" / "static"
V2 = STATIC / "v2"


# ------------------------------------------------------------------------------------------------ H-02: Strict Viewer/LP Isolation
def test_h02_viewer_blocked_on_owner_only_routes_and_dashboard(server, root, phones):
    _, _, viewer_tok = phones
    (root / "README.md").write_text("# APEX\n", encoding="utf-8")
    (root / "reports").mkdir(parents=True, exist_ok=True)
    (root / "reports" / "dashboard.html").write_text("<html><body>internal dashboard</body></html>", encoding="utf-8")

    # Viewer receives 403 on all owner-only API endpoints
    for path in (
        "/api/logs",
        "/api/log?name=test.log",
        "/api/docs",
        "/api/doc?name=README.md",
        "/api/services",
        "/api/audit",
        "/api/account/raw",
        "/api/latency",
    ):
        code, body, _ = _req(server, path, headers={"X-APEX-Token": viewer_tok})
        assert code == 403, f"expected 403 for viewer on {path}, got {code}"
        assert "view-only" in json.loads(body)["error"]

    # Owner still accesses logs, docs, doc, and services
    for path in ("/api/logs", "/api/docs", "/api/doc?name=README.md", "/api/services"):
        code, _, _ = _req(server, path, headers={"X-APEX-Token": TOKEN})
        assert code == 200, f"expected 200 for owner on {path}, got {code}"

    # /reports/dashboard.html: 401 unauth, 403 viewer, 200 owner
    assert _req(server, "/reports/dashboard.html")[0] == 401
    code_v, body_v, _ = _req(server, "/reports/dashboard.html", headers={"Cookie": f"{S.COOKIE}={viewer_tok}"})
    assert code_v == 403 and b"view-only" in body_v
    assert _req(server, "/reports/dashboard.html", headers={"X-APEX-Token": viewer_tok})[0] == 403
    code_o, body_o, _ = _req(server, "/reports/dashboard.html", headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
    assert code_o == 200 and b"internal dashboard" in body_o


def test_h02_for_viewer_strips_testnet_logs_runner_tickets_and_portfolio_history(server, root, phones, monkeypatch):
    _, _, viewer_tok = phones

    # Seed operational logs & runner tickets on disk
    (root / "state" / "testnet" / "keepalive.log").write_text("secret keepalive line\n", encoding="utf-8")
    (root / "state" / "testnet" / "loop.log").write_text("secret loop line\n", encoding="utf-8")
    (root / "state" / "hl_core_exec" / "stack_max" / "tickets.log").write_text("ORDER 1/1 PASS BTC\n", encoding="utf-8")

    # 1. Direct unit checks: non-mutating removal on /api/testnet, /api/runner, /api/portfolio
    tn_raw = {"runner": "stack_max", "keepalive": ["k1"], "loop_log": ["l1"]}
    tn_v = S.for_viewer("/api/testnet", tn_raw)
    assert "keepalive" not in tn_v and "loop_log" not in tn_v and tn_v["runner"] == "stack_max"
    assert tn_raw["keepalive"] == ["k1"] and tn_raw["loop_log"] == ["l1"]

    rn_raw = {"name": "stack_max", "tickets": ["t1", "t2"], "equity": 10040.0}
    rn_v = S.for_viewer("/api/runner", rn_raw)
    assert "tickets" not in rn_v and rn_v["equity"] == 10040.0
    assert rn_raw["tickets"] == ["t1", "t2"]

    pf_raw = {
        "accounts": [
            {"id": "testnet", "name": "Testnet", "equity": 1000.0, "history": [[1, 990.0], [2, 1000.0]]},
            {"id": "mainnet", "name": "Mainnet", "nested": {"history": [[1, 5000.0]], "ok": True}},
        ],
        "history": [[1, 100.0]],
        "plans": [],
    }
    pf_v = S.for_viewer("/api/portfolio", pf_raw)
    assert "history" not in pf_v
    assert "history" not in pf_v["accounts"][0]
    assert "history" not in pf_v["accounts"][1]["nested"]
    assert pf_v["accounts"][0]["equity"] == 1000.0 and pf_v["accounts"][1]["nested"]["ok"] is True
    assert pf_raw["accounts"][0]["history"] == [[1, 990.0], [2, 1000.0]]

    # 2. End-to-end HTTP checks comparing owner vs viewer
    monkeypatch.setattr(PF, "page", lambda: pf_raw)

    c_vo, b_vo, _ = _req(server, "/api/testnet", headers={"X-APEX-Token": viewer_tok})
    c_oo, b_oo, _ = _req(server, "/api/testnet", headers={"X-APEX-Token": TOKEN})
    assert c_vo == 200 and c_oo == 200
    assert "keepalive" not in json.loads(b_vo) and "loop_log" not in json.loads(b_vo)
    assert json.loads(b_oo)["keepalive"] == ["secret keepalive line"]
    assert json.loads(b_oo)["loop_log"] == ["secret loop line"]

    c_vr, b_vr, _ = _req(server, "/api/runner?name=stack_max", headers={"X-APEX-Token": viewer_tok})
    c_or, b_or, _ = _req(server, "/api/runner?name=stack_max", headers={"X-APEX-Token": TOKEN})
    assert c_vr == 200 and c_or == 200
    assert "tickets" not in json.loads(b_vr)
    assert json.loads(b_or)["tickets"] == ["ORDER 1/1 PASS BTC"]

    c_vp, b_vp, _ = _req(server, "/api/portfolio", headers={"X-APEX-Token": viewer_tok})
    c_op, b_op, _ = _req(server, "/api/portfolio", headers={"X-APEX-Token": TOKEN})
    assert c_vp == 200 and c_op == 200
    vp_json = json.loads(b_vp)
    assert "history" not in vp_json and "history" not in vp_json["accounts"][0] and "history" not in vp_json["accounts"][1]["nested"]
    assert json.loads(b_op)["accounts"][0]["history"] == [[1, 990.0], [2, 1000.0]]


# ------------------------------------------------------------------------------------------------ M-01: XSS Escaping (chart.js & app.js)
def test_m01_chart_js_escapes_coin_and_interval_in_dom():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = r"""
const fs = require("fs"), vm = require("vm");
const noopCtx = new Proxy({}, { get: () => () => ({ width: 20 }) });
const wrapEl = { getBoundingClientRect: () => ({ width: 640, height: 360 }) };
const hudEl = { innerHTML: "" };
const canvasEl = {
  width: 0, height: 0, style: {},
  getContext: () => noopCtx,
  addEventListener() {},
  getBoundingClientRect: () => ({ left: 0, top: 0, width: 640, height: 360 }),
};
const host = {
  innerHTML: "",
  querySelector(sel) {
    if (sel === ".tv-wrap") return wrapEl;
    if (sel === ".tv-hud") return hudEl;
    if (sel === ".tv-canvas") return canvasEl;
    return null;
  },
};
const ctx = {
  window: { devicePixelRatio: 1, addEventListener() {} },
  Math, Number, Array, Object, String, isFinite, Date, WeakMap,
};
ctx.globalThis = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const candles = [
  [1700000000000, 100, 105, 95, 102, 50],
  [1700003600000, 102, 108, 101, 107, 60],
  [1700007200000, 107, 110, 104, 106, 40],
];
ctx.window.ApexChart.mount(host, {
  candles,
  coin: 'BTC"><img src=x onerror=alert(1)>&\'',
  interval: '1h<svg/onload=alert(2)>',
});
process.stdout.write(JSON.stringify({ host: host.innerHTML, hud: hudEl.innerHTML }));
"""
    r = subprocess.run([node, "-e", script, str(V2 / "chart.js")], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    for html_str in (out["host"], out["hud"]):
        assert "<img" not in html_str and "<svg" not in html_str
        assert "&lt;img" in html_str and "&lt;svg" in html_str
        assert "&quot;" in html_str and "&amp;" in html_str and "&#39;" in html_str


def test_m01_app_js_describe_and_l02_markdown_url_restriction():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = r"""
const fs = require("fs"), vm = require("vm");
const el = () => ({ innerHTML: "", textContent: "", hidden: false, value: "", open: false, className: "", dataset: {}, style: {},
  classList: { add() {}, remove() {} }, addEventListener() {}, appendChild() {}, focus() {}, showModal() {}, close() {}, remove() {} });
const els = {};
const document = { querySelector: (s) => (s.startsWith("meta") ? { content: s.includes("token") ? "tok" : "" } : (els[s] = els[s] || el())),
  querySelectorAll: () => [], addEventListener() {}, body: el(), hidden: false, activeElement: null, title: "" };
const store = {};
const ctx = { document, window: { addEventListener() {} }, location: { hash: "#/home" }, console,
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: (k) => { delete store[k]; }, key: () => null, get length() { return 0; } },
  fetch: () => new Promise(() => {}), setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, URLSearchParams, Date, Math, JSON, Object, Array, String, Number, isFinite, encodeURIComponent };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8") + "\n;globalThis.__T = { describe, md };", ctx);
const T = ctx.__T;
const dHalt = T.describe("runner.halt", { target: 'evil<img src=x onerror=alert(1)>', value: true });
const dFlat = T.describe("runner.flatten", { target: 'x" onclick="evil()', value: true });
const out = {
  haltEffect: dHalt.effect,
  flatEffect: dFlat.effect,
  mdHttps: T.md("[docs](https://example.com/guide)"),
  mdProtoRel: T.md("[phish](//evil.example/steal)"),
  mdHttp: T.md("[clear](http://evil.example/plain)"),
  mdJs: T.md("[xss](javascript:alert(1))"),
  mdInternal: T.md("[edge](docs/HL_EDGE.md)"),
};
process.stdout.write(JSON.stringify(out));
"""
    r = subprocess.run([node, "-e", script, str(V2 / "app.js")], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)

    # M-01: describe() escapes p.target
    assert "<img" not in out["haltEffect"] and "&lt;img" in out["haltEffect"]
    assert '" onclick="' not in out["flatEffect"] and "&quot;" in out["flatEffect"]

    # L-02: markdown only renders explicit https:// as external links; zero //host, http://, or javascript: external links
    assert 'href="https://example.com/guide" target="_blank" rel="noopener noreferrer"' in out["mdHttps"]
    assert 'href="//evil.example' not in out["mdProtoRel"] and 'target="_blank"' not in out["mdProtoRel"]
    assert 'href="#/system/docs/' in out["mdProtoRel"]
    assert 'href="http://evil.example' not in out["mdHttp"] and 'target="_blank"' not in out["mdHttp"]
    assert 'href="javascript:' not in out["mdJs"] and 'target="_blank"' not in out["mdJs"]
    assert 'href="#/system/docs/docs%2FHL_EDGE.md"' in out["mdInternal"]


# ------------------------------------------------------------------------------------------------ M-02: Service Worker Cache Isolation
def test_m02_sw_never_caches_token_urls_or_auth_html_and_forgets_ignoring_search():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = r"""
const fs = require("fs"), vm = require("vm");
const swCode = fs.readFileSync(process.argv[1], "utf8");

const store = new Map();
const deleteOpts = [];
const putUrls = [];

function stripSearch(u) {
  const x = new URL(u);
  return x.origin + x.pathname;
}

const cacheObj = {
  async match(req, opts = {}) {
    const key = typeof req === "string" ? req : req.url;
    if (opts.ignoreSearch) {
      const base = stripSearch(key);
      for (const [k, v] of store.entries()) if (stripSearch(k) === base) return v;
      return undefined;
    }
    return store.get(key) || undefined;
  },
  async put(req, res) {
    const key = typeof req === "string" ? req : req.url;
    putUrls.push(key);
    store.set(key, res);
  },
  async delete(req, opts = {}) {
    const key = typeof req === "string" ? req : req.url;
    deleteOpts.push({ key, opts });
    if (opts.ignoreSearch) {
      const base = stripSearch(key);
      let removed = false;
      for (const k of [...store.keys()]) {
        if (stripSearch(k) === base) { store.delete(k); removed = true; }
      }
      return removed;
    }
    return store.delete(key);
  },
};

class FakeResponse {
  constructor(body, status = 200) {
    this.body = body;
    this.status = status;
    this.ok = status >= 200 && status < 300;
    this.redirected = false;
    this.type = "basic";
  }
  clone() { return new FakeResponse(this.body, this.status); }
  async text() { return this.body; }
}

let handler = async () => new FakeResponse("ok", 200);
const listeners = {};
const ctx = {
  URL,
  Response: FakeResponse,
  location: { origin: "https://apex.example.ts.net" },
  caches: {
    async open() { return cacheObj; },
    async keys() { return ["apex-shell-v12"]; },
    async delete() { return true; },
  },
  fetch: (req) => handler(req),
  self: {
    addEventListener(name, fn) { listeners[name] = fn; },
    skipWaiting() {},
    clients: { async claim() {}, async matchAll() { return []; } },
  },
  setTimeout,
  clearTimeout,
  Date,
  Promise,
};
vm.runInNewContext(swCode, ctx);

async function dispatch(url, mode = "navigate") {
  let out = null;
  listeners.fetch({
    request: { method: "GET", url, mode },
    respondWith(p) { out = p; },
    waitUntil() {},
  });
  return out ? await out : null;
}

(async () => {
  // Pre-seed a legacy ?t= entry to confirm forget(ignoreSearch:true) clears it
  store.set("https://apex.example.ts.net/?t=legacy_tok", new FakeResponse("legacy", 200));

  // 1. Tokenized ?t= navigation is NEVER cached and clears legacy ?t= variant
  handler = async () => new FakeResponse("<html><body>hello</body></html>", 200);
  await dispatch("https://apex.example.ts.net/?t=secret_owner_tok", "navigate");
  const afterTokenNav = [...store.keys()];

  // 2. Cookie-authed navigation carrying <meta name="apex-token"> is NEVER cached
  handler = async () => new FakeResponse('<!doctype html><meta name="apex-token" content="secret_tok"><body>app</body>', 200);
  await dispatch("https://apex.example.ts.net/v2/", "navigate");
  const afterAuthMetaNav = [...store.keys()];

  // 3. Offline ?t= navigation returns offline fallback (never a cached token page)
  handler = async () => { throw new Error("offline"); };
  const offlineTokenRes = await dispatch("https://apex.example.ts.net/?t=secret_owner_tok", "navigate");

  // 4. Plain unauthenticated navigation caches, and 401 on a ?t= variant clears it via ignoreSearch:true
  handler = async () => new FakeResponse("<html><body>public shell</body></html>", 200);
  await dispatch("https://apex.example.ts.net/public.html", "navigate");
  const cachedPublic = store.has("https://apex.example.ts.net/public.html");
  handler = async () => new FakeResponse("locked", 401);
  const res401 = await dispatch("https://apex.example.ts.net/public.html?t=revoked", "navigate");
  const after401Public = store.has("https://apex.example.ts.net/public.html");

  // 5. Static versioned /v2/ asset still caches cleanly
  handler = async () => new FakeResponse("console.log(1);", 200);
  await dispatch("https://apex.example.ts.net/v2/app.js?v=99", "cors");
  const cachedAsset = store.has("https://apex.example.ts.net/v2/app.js?v=99");

  process.stdout.write(JSON.stringify({
    afterTokenNav,
    afterAuthMetaNav,
    offlineHasNotice: /can't reach the PC/.test(offlineTokenRes.body),
    cachedPublic,
    res401Status: res401.status,
    after401Public,
    cachedAsset,
    allDeletesIgnoreSearch: deleteOpts.length > 0 && deleteOpts.every((d) => d.opts.ignoreSearch === true),
    putUrls,
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    r = subprocess.run([node, "-e", script, str(STATIC / "sw.js")], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["afterTokenNav"] == []
    assert out["afterAuthMetaNav"] == []
    assert out["offlineHasNotice"] is True
    assert out["cachedPublic"] is True
    assert out["res401Status"] == 401
    assert out["after401Public"] is False
    assert out["cachedAsset"] is True
    assert out["allDeletesIgnoreSearch"] is True
    assert not any("?t=" in u or u.endswith("/v2/") for u in out["putUrls"])


# ------------------------------------------------------------------------------------------------ M-03: Tightened CSP
def test_m03_csp_header_tightened(server):
    for path, hdrs in (
        ("/", {"Cookie": f"{S.COOKIE}={TOKEN}"}),
        ("/api/ping", {}),
        ("/v2/app.js", {}),
    ):
        code, _, h = _req(server, path, headers=hdrs)
        assert code == 200
        csp = h.get("Content-Security-Policy", "")
        assert "base-uri 'none'" in csp
        assert "object-src 'none'" in csp
        assert "form-action 'self'" in csp
        assert "default-src 'self'" in csp
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp


# ------------------------------------------------------------------------------------------------ M-07: Token 0o600 Atomic Write
def test_m07_token_and_rotate_write_atomically_with_0600(tmp_path, monkeypatch):
    tok_file = tmp_path / "token"
    monkeypatch.setattr(S, "TOKEN_FILE", tok_file)
    monkeypatch.setattr(S.D, "APP", tmp_path)

    events = []
    real_chmod = os.chmod
    real_replace = os.replace

    def spy_chmod(path, mode, *a, **k):
        events.append(("chmod", Path(path), mode))
        return real_chmod(path, mode, *a, **k)

    def spy_replace(src, dst, *a, **k):
        events.append(("replace", Path(src), Path(dst)))
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "chmod", spy_chmod)
    monkeypatch.setattr(os, "replace", spy_replace)

    # 1. Initial token creation
    t1 = S.token()
    assert len(t1) >= 32 and tok_file.read_text(encoding="utf-8") == t1
    assert len(events) == 2
    assert events[0][0] == "chmod" and events[0][2] == 0o600 and events[0][1] != tok_file
    assert events[1][0] == "replace" and events[1][1] == events[0][1] and events[1][2] == tok_file
    assert list(tmp_path.glob("*.tmp")) == []
    if os.name != "nt":
        assert (tok_file.stat().st_mode & 0o777) == 0o600

    # 2. Rotation uses the same atomic + 0o600 path
    events.clear()
    res = S.rotate_owner_token()
    t2 = tok_file.read_text(encoding="utf-8")
    assert res["rotated"] is True and t2 != t1 and len(t2) >= 32
    assert events[0][0] == "chmod" and events[0][2] == 0o600 and events[0][1] != tok_file
    assert events[1][0] == "replace" and events[1][1] == events[0][1] and events[1][2] == tok_file
    assert list(tmp_path.glob("*.tmp")) == []

    # 3. Safe OSError fallback on Windows/restricted filesystems
    def fail_chmod(*a, **k):
        raise OSError("chmod unsupported")

    monkeypatch.setattr(os, "chmod", fail_chmod)
    res2 = S.rotate_owner_token()
    t3 = tok_file.read_text(encoding="utf-8")
    assert res2["rotated"] is True and t3 != t2 and len(t3) >= 32
    assert list(tmp_path.glob("*.tmp")) == []


# ------------------------------------------------------------------------------------------------ M-08: HTTP DoS Hardening
def test_m08_handler_timeout_and_concurrency_semaphore_guard(root):
    assert S.Handler.timeout == 15

    # Default App uses BoundedSemaphore(64)
    default_srv = S.App(("127.0.0.1", 0), TOKEN)
    try:
        assert isinstance(default_srv._req_sem, threading.BoundedSemaphore)
        # Bounded at 64: releasing above initial cap raises ValueError
        with pytest.raises(ValueError):
            default_srv._req_sem.release()
        for _ in range(64):
            assert default_srv._req_sem.acquire(blocking=False) is True
        assert default_srv._req_sem.acquire(blocking=False) is False
        for _ in range(64):
            default_srv._req_sem.release()
    finally:
        default_srv.server_close()

    # Live concurrency bound: 2 in-flight requests saturate cap=2 -> 3rd gets 503 -> after release, 4th gets 200
    srv = S.App(("127.0.0.1", 0), TOKEN, max_concurrent=2)
    entered = threading.Barrier(3)
    release = threading.Event()

    def slow_route(_q):
        entered.wait(timeout=5)
        release.wait(timeout=5)
        return {"ok": True}

    srv.routes["/api/_slow_test"] = slow_route
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        results = []

        def worker():
            code, _, _ = _req(srv, "/api/_slow_test", headers={"X-APEX-Token": TOKEN})
            results.append(code)

        t1 = threading.Thread(target=worker, daemon=True)
        t2 = threading.Thread(target=worker, daemon=True)
        t1.start()
        t2.start()
        entered.wait(timeout=5)

        # Both slots held: a 3rd concurrent request is immediately shed with 503
        code_busy, body_busy, _ = _req(srv, "/api/ping")
        assert code_busy == 503 and b"busy" in body_busy

        # Release the 2 slow requests; semaphore permits must be returned in finally
        release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)
        assert results == [200, 200]

        # Subsequent request succeeds cleanly
        code_ok, _, _ = _req(srv, "/api/ping")
        assert code_ok == 200
    finally:
        release.set()
        srv.shutdown()
        srv.server_close()


# ------------------------------------------------------------------------------------------------ L-01: html.escape in _page()
def test_l01_page_escapes_who_and_token_with_html_escape(server, phones, monkeypatch):
    R, _, _ = phones
    special_name = 'Dan\'s "Desk" <img &>'
    R.add_viewer(special_name)
    R._cache.clear()
    special_tok = next(v["token"] for v in R.viewers() if v["name"] == special_name)

    expected_who = 'content="Dan&#x27;s &quot;Desk&quot; &lt;img &amp;&gt;"'
    for path in ("/", "/?classic=1"):
        code, body, _ = _req(server, path, headers={"Cookie": f"{S.COOKIE}={special_tok}"})
        html_out = body.decode("utf-8")
        assert code == 200
        assert expected_who in html_out
        assert "<img &>" not in html_out

    # Token containing HTML metacharacters is also escaped via html.escape(..., quote=True)
    tricky_tok = 'tok"onfocus="x\'<>&'
    monkeypatch.setattr(S.Handler, "_role", lambda self, t: "owner" if t == tricky_tok else None)
    code, body, _ = _req(server, "/", headers={"Cookie": f"{S.COOKIE}={tricky_tok}"})
    html_out = body.decode("utf-8")
    assert code == 200
    assert 'content="tok&quot;onfocus=&quot;x&#x27;&lt;&gt;&amp;"' in html_out
    assert tricky_tok not in html_out


# ------------------------------------------------------------------------------------------------ L-06: CSV Formula Neutralization
def test_l06_csv_formula_neutralization_unit_and_http(server, phones, monkeypatch):
    _, _, viewer_tok = phones

    # Pure finite numbers stay numeric (including negative decimals & scientific notation)
    for safe_num in ("-42.50", "-12.34", "-0.000125", "-1e-5", "0", "123.45", "+12.5"):
        assert S._csv_safe_cell(safe_num) == safe_num
    assert S._csv_safe_cell(-42.50) == -42.50
    assert S._csv_safe_cell(None) is None
    assert S._csv_safe_cell("BTC") == "BTC"

    # Leading formula triggers (=, +, -, @, \t, \r) that are not pure finite numbers get prefixed with '
    for payload in (
        "=cmd|' /C calc'!A0",
        "=SUM(A1:A2)",
        "+SUM(1,2)",
        "+cmd",
        "-1+1",
        "-cmd",
        '@HYPERLINK("http://evil.example","click")',
        "\t=1+1",
        "\t123",
        "\r=1+1",
        "-inf",
        "-nan",
        "-1_000",
        "-1e999",
    ):
        assert S._csv_safe_cell(payload) == "'" + payload, payload

    # End-to-end /export/fills.csv check
    sample_rows = [
        {"coin": "=cmd|' /C calc'!A0", "closed_pnl_usd": "-42.50", "fee_usd": -1.25, "note": "+SUM(A1:A2)"},
        {"coin": "@HYPERLINK(\"http://evil\",\"x\")", "closed_pnl_usd": "-1+1", "fee_usd": "\t=2+2", "note": "\r-cmd"},
        {"coin": "ETH", "closed_pnl_usd": "-12.34", "fee_usd": "0.05", "note": "ok"},
    ]
    monkeypatch.setattr(T, "export_rows", lambda kind, account: sample_rows)

    assert _req(server, "/export/fills.csv", headers={"Cookie": f"{S.COOKIE}={viewer_tok}"})[0] == 403
    code, body, h = _req(server, "/export/fills.csv", headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
    assert code == 200 and h["Content-Type"].startswith("text/csv")

    parsed = list(csv.DictReader(io.StringIO(body.decode("utf-8-sig"))))
    assert len(parsed) == 3
    assert parsed[0] == {
        "coin": "'=cmd|' /C calc'!A0",
        "closed_pnl_usd": "-42.50",
        "fee_usd": "-1.25",
        "note": "'+SUM(A1:A2)",
    }
    assert parsed[1] == {
        "coin": "'@HYPERLINK(\"http://evil\",\"x\")",
        "closed_pnl_usd": "'-1+1",
        "fee_usd": "'\t=2+2",
        "note": "'\r-cmd",
    }
    assert parsed[2] == {
        "coin": "ETH",
        "closed_pnl_usd": "-12.34",
        "fee_usd": "0.05",
        "note": "ok",
    }
    # Original rows were not mutated
    assert sample_rows[0]["coin"] == "=cmd|' /C calc'!A0"
