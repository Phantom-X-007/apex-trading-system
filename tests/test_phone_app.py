"""Offline tests for phone PWA service worker (/v2/ caching), v2 manifest link, and phone_diag redaction."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from apex.app import phone_diag as PD

STATIC = Path(__file__).resolve().parents[1] / "apex" / "app" / "static"
SW = STATIC / "sw.js"
V2_HTML = STATIC / "v2" / "index.html"


def test_sw_caches_v2_assets_and_evicts_old_shell():
    from apex.app import version as V
    parts = V.VERSION.split(".")
    maj, mn = parts[0], parts[1]          # the static shell follows apex/app/version.py
    patch = parts[2] if len(parts) > 2 else "0"
    expected_shell = f"apex-shell-v{maj}-{mn}" if patch == "0" else f"apex-shell-v{maj}-{mn}-{patch}"
    info = PD.check_sw_v2_support(SW)
    assert info["ok"] is True
    assert info["caches_v2"] is True
    assert info["shell"] == expected_shell == V.SHELL


def test_v2_index_manifest_sets_start_v2():
    html = V2_HTML.read_text(encoding="utf-8")
    assert '/manifest.webmanifest?start=v2' in html
    assert 'crossorigin="use-credentials"' in html


def test_sw_node_v2_caching_behavior():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    script = r"""
const fs = require("fs");
const vm = require("vm");
const swCode = fs.readFileSync(process.argv[1], "utf8");

const store = new Map();
const cacheObj = {
  async match(req) {
    const key = typeof req === "string" ? req : req.url;
    return store.get(key) || undefined;
  },
  async put(req, res) {
    const key = typeof req === "string" ? req : req.url;
    store.set(key, res);
  },
  async delete(req) {
    const key = typeof req === "string" ? req : req.url;
    return store.delete(key);
  },
};

let online = true;
let netVersion = 1;
const listeners = {};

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

const ctx = {
  URL,
  Response: FakeResponse,
  location: { origin: "https://apex.example.ts.net" },
  caches: {
    async open() { return cacheObj; },
    async keys() { return ["apex-shell-v6", "apex-shell-v7"]; },
    async delete() { return true; },
  },
  fetch: async (req) => {
    if (!online) throw new Error("offline");
    return new FakeResponse("net-v" + netVersion + ":" + req.url, 200);
  },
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

async function dispatch(url, mode = "cors") {
  let out = null;
  const ev = {
    request: { method: "GET", url, mode },
    respondWith(p) { out = p; },
    waitUntil() {},
  };
  listeners.fetch(ev);
  return out ? await out : null;
}

(async () => {
  // 1. Versioned /v2/app.js?v=123 fetched online, then served from cache offline
  const r1 = await dispatch("https://apex.example.ts.net/v2/app.js?v=123");
  if (!r1 || !r1.body.includes("net-v1")) throw new Error("expected online v1");
  online = false;
  const r2 = await dispatch("https://apex.example.ts.net/v2/app.js?v=123");
  if (!r2 || !r2.body.includes("net-v1")) throw new Error("expected cached v2/app.js offline");

  // 2. Versioned /v2/fonts/inter.woff2?v=5.3.0 cached offline
  online = true;
  const f1 = await dispatch("https://apex.example.ts.net/v2/fonts/inter.woff2?v=5.3.0");
  if (!f1 || !f1.ok) throw new Error("expected font online");
  online = false;
  const f2 = await dispatch("https://apex.example.ts.net/v2/fonts/inter.woff2?v=5.3.0");
  if (!f2 || !f2.ok) throw new Error("expected cached font offline");

  // 3. Unversioned /v2/app.js prefers network when online, falls back to cache when offline
  online = true;
  netVersion = 1;
  await dispatch("https://apex.example.ts.net/v2/app.js");
  netVersion = 2;
  const u2 = await dispatch("https://apex.example.ts.net/v2/app.js");
  if (!u2.body.includes("net-v2")) throw new Error("unversioned /v2/app.js must prefer network");
  online = false;
  const u3 = await dispatch("https://apex.example.ts.net/v2/app.js");
  if (!u3.body.includes("net-v2")) throw new Error("unversioned /v2/app.js must fall back to cache offline");

  console.log("SW_V2_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    r = subprocess.run([node, "-e", script, str(SW)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, f"node failed: {r.stderr}"
    assert "SW_V2_OK" in r.stdout


def test_phone_diag_redacts_secrets_and_summarizes_peers():
    raw = "https://my-pc.tail9999.ts.net/?t=SuperSecretToken_12345 user@example.com 0x1234567890abcdef1234567890abcdef12345678"
    cleaned = PD.redact(raw)
    assert "SuperSecretToken" not in cleaned
    assert "tail9999.ts.net" not in cleaned
    assert "user@example.com" not in cleaned
    assert "1234567890abcdef" not in cleaned
    assert "<TAILNET_HOST>" in cleaned
    assert "REDACTED" in cleaned

    peers = PD.summarize_peers({
        "Peer": {
            "k1": {"HostName": "secret-iphone", "DNSName": "iphone.tail9999.ts.net.", "OS": "iOS", "Online": False, "Active": False, "LastSeen": "2026-11-18T01:02:22Z"},
            "k2": {"HostName": "secret-mac", "DNSName": "mac.tail9999.ts.net.", "OS": "macOS", "Online": True, "Active": True, "LastSeen": "0001-01-01T00:00:00Z"},
        }
    })
    dumped = json.dumps(peers)
    assert "secret-iphone" not in dumped and "tail9999" not in dumped
    assert peers[0]["os"] == "macOS" and peers[0]["online"] is True
    assert peers[1]["os"] == "iOS" and peers[1]["online"] is False
    assert peers[1]["last_seen"] == "2026-11-18T01:02:22Z"


def test_v2_app_js_syntax_and_sw_registration():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    v2_js = STATIC / "v2" / "app.js"
    r = subprocess.run([node, "--check", str(v2_js)], capture_output=True, text=True, timeout=15)
    assert r.returncode == 0, r.stderr
    txt = v2_js.read_text(encoding="utf-8")
    assert 'navigator.serviceWorker.register("/sw.js"' in txt
    assert '"/api/kill_status"' in txt
    assert "Open legs without a recorded stop (A17)" in txt
    classic_js = STATIC / "app.js"
    r2 = subprocess.run([node, "--check", str(classic_js)], capture_output=True, text=True, timeout=15)
    assert r2.returncode == 0, r2.stderr
    assert 'location.replace("/v2/"' in classic_js.read_text(encoding="utf-8")


def test_server_phone_v2_token_samesite_lax_manifest_kill_status_and_a11_a12(monkeypatch, tmp_path):
    import threading
    import urllib.request
    import urllib.error
    from apex.app import server as S, remote as R, data as D

    tok = "a" * 40
    monkeypatch.setattr(R, "hosts", lambda: ["apex-pc.tailtest.ts.net"])
    srv = S.App(("127.0.0.1", 0), tok)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    try:
        # 1. Phone visit to /?t=<tok> AND /v2/?t=<tok> BOTH render Control Center 2.0 + SameSite=Lax; Secure cookie
        for path in (f"/?t={tok}", f"/v2/?t={tok}"):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Host": "apex-pc.tailtest.ts.net"})
            with urllib.request.urlopen(req, timeout=5) as r:
                body = r.read().decode("utf-8")
                cookie = r.headers.get("Set-Cookie", "")
                assert r.status == 200
                assert "APEX Terminal" in body
                assert "SameSite=Lax" in cookie and "Secure" in cookie

        # 1b. Phone visit to /?classic=1 explicitly opens Classic view; remote links_url targets /v2/?t=
        req_cl = urllib.request.Request(f"http://127.0.0.1:{port}/?classic=1", headers={"Host": "apex-pc.tailtest.ts.net", "Cookie": f"{S.COOKIE}={tok}"})
        with urllib.request.urlopen(req_cl, timeout=5) as r:
            body = r.read().decode("utf-8")
            assert r.status == 200 and "/static/app.js?v=" in body and "APEX Terminal" not in body
        assert R.links_url(tok) == f"https://apex-pc.tailtest.ts.net/v2/?t={tok}"

        # 1c. Remote /manifest.webmanifest defaults start_url to /v2/, never with the token (W63 E8)
        req_mr = urllib.request.Request(f"http://127.0.0.1:{port}/manifest.webmanifest", headers={"Host": "apex-pc.tailtest.ts.net", "Cookie": f"{S.COOKIE}={tok}"})
        with urllib.request.urlopen(req_mr, timeout=5) as r:
            assert json.loads(r.read().decode("utf-8"))["start_url"] == "/v2/"

        # 2. Local visit to /v2/?t=<tok> returns 303 redirect to /v2/
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        opener = urllib.request.build_opener(NoRedirect())
        with pytest.raises(urllib.error.HTTPError) as ei:
            opener.open(f"http://127.0.0.1:{port}/v2/?t={tok}", timeout=5)
        assert ei.value.code == 303
        assert ei.value.headers.get("Location") == "/v2/"

        # 3. /manifest.webmanifest?start=v2 sets start_url to /v2/ (no token)
        req_m = urllib.request.Request(f"http://127.0.0.1:{port}/manifest.webmanifest?start=v2", headers={"Cookie": f"{S.COOKIE}={tok}"})
        with urllib.request.urlopen(req_m, timeout=5) as r:
            man = json.loads(r.read().decode("utf-8"))
            assert man["start_url"] == "/v2/" and tok not in json.dumps(man)

        # 4. Audit A11: /static/v2/DATA_MAP.md is refused (404)
        with pytest.raises(urllib.error.HTTPError) as e_md:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/static/v2/DATA_MAP.md", timeout=5)
        assert e_md.value.code == 404

        # 5. Audit A9: /api/kill_status returns structured kill-path snapshot
        req_ks = urllib.request.Request(f"http://127.0.0.1:{port}/api/kill_status", headers={"X-APEX-Token": tok})
        with urllib.request.urlopen(req_ks, timeout=5) as r:
            ks = json.loads(r.read().decode("utf-8"))
            assert "mainnet" in ks and "testnet" in ks and "emergency_runbook" in ks
            assert len(ks["emergency_runbook"]) >= 2
    finally:
        srv.shutdown()
        srv.server_close()

    # 6. Audit A12: for_viewer scrubs D.ROOT paths
    masked = S.for_viewer("/api/research", {"trace": f"File {D.ROOT}/apex/foo.py failed"})
    assert str(D.ROOT) not in masked["trace"]
    assert "<apex>" in masked["trace"]


def test_controls_audits_a13_a14_a19(monkeypatch, tmp_path):
    from apex.app import controls as C
    audit_file = tmp_path / "audit.jsonl"
    monkeypatch.setattr(C, "AUDIT", audit_file)

    # A14: string "false" must be refused on mainnet.halt
    r1 = C.execute("mainnet.halt", {"value": "false"})
    assert r1["ok"] is False and "true or false" in r1["error"]

    # A13: unexpected RuntimeError in a control action is caught and audited
    monkeypatch.setitem(C.ACTIONS, "_test_boom", {"fn": lambda p: (_ for _ in ()).throw(RuntimeError("boom")), "level": lambda p: C.SAFE, "confirm": None})
    r2 = C.execute("_test_boom", {})
    assert r2["ok"] is False and r2["error"] == "RuntimeError"

    # A19: heartbeat URL is scrubbed from audit.jsonl
    from apex import alert_config as AC
    monkeypatch.setattr(AC, "load", lambda: {})
    monkeypatch.setattr(AC, "save", lambda cfg: None)
    secret_hb = "https://hc-ping.com/super-secret-uuid-9999"
    r3 = C.execute("alerts", {"value": "heartbeat", "target": secret_hb})
    assert r3["ok"] is True
    log_txt = audit_file.read_text(encoding="utf-8")
    assert "super-secret-uuid-9999" not in log_txt
    assert "(kept out of the audit)" in log_txt
    assert "_test_boom" in log_txt

