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
    info = PD.check_sw_v2_support(SW)
    assert info["ok"] is True
    assert info["caches_v2"] is True
    assert info["shell"] == "apex-shell-v7"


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
