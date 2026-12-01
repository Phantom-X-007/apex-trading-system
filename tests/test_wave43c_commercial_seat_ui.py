"""Commercial seat UI and public edge contract regressions."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex.app.server import LICENSED_ALLOWED_GET_PATHS

ROOT = Path(__file__).resolve().parents[1]
ADMIN = ROOT / "apex/app/static/v2/admin_console.js"
CADDY = ROOT / "deploy/caddy_apex_terminal.Caddyfile"


def run_node(script: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    result = subprocess.run(
        [node, "-", str(ADMIN)],
        input=script, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stderr


VM = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const window = {};
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, URL });
const admin = window.ApexAdminConsole;
"""


def test_seat_html_escapes_names_and_fails_closed():
    run_node(VM + r"""
const payload = {
  links: [
    { id: 'a" onclick="alert(1)', name: '<script>alert("seat")</script>', role: "licensed", token: "never-print-token" },
    { id: "team", name: "Sam & Ana", url: "never-print-existing-url" },
  ]
};
const html = admin.renderCommercialSeatManagerHtml(payload, { role: "owner" });
assert.match(html, /Commercial APEX TERMINAL Seat Manager/);
assert.match(html, /7 public routes only · keep-list scrubbed · read-only 403 on all POSTs · zero alpha\/MM\/fusion\/ledger keys/);
assert.match(html, /Issue Commercial Terminal Seat/);
assert.match(html, /<option value="licensed" selected>APEX TERMINAL/);
assert.match(html, /COMMERCIAL TERMINAL/);
assert.match(html, /TEAM VIEWER/);
assert.match(html, /&lt;script&gt;alert\(&quot;seat&quot;\)&lt;\/script&gt;/);
assert.match(html, /Sam &amp; Ana/);
assert.match(html, /data-acp-seat-revoke="a&quot; onclick=&quot;alert\(1\)"/);
assert.doesNotMatch(html, /<script>|\bonclick="|never-print|data-act=|https?:\/\//i);
for (const opts of [{}, { role: "viewer" }, { role: "licensed" }, { role: "owner", viewer: true }, { role: "owner", edition: "terminal" }]) {
  assert.equal(admin.renderCommercialSeatManagerHtml(payload, opts), "");
}
assert.doesNotMatch(admin.renderAdminConsole({ owner_only: true }, { role: "licensed" }), /data-acp-seat|<button\b/);
""")


def test_owner_mount_issues_and_revokes_with_existing_shell_transport():
    run_node(VM + r"""
const calls = [];
const issued = { id: "new", name: "Fund A", role: "licensed", url: "https://private.invalid/v2/?t=fixture" };
let seats = [{ id: "old", name: "Team", role: "viewer" }];
window.api = async (path) => {
  calls.push([path]);
  return { viewers: seats };
};
window.post = async (path, body) => {
  calls.push([path, JSON.parse(JSON.stringify(body))]);
  if (path === "/api/viewer/add") {
    if (body.name === "Unavailable") return { ok: false, error: "not found" };
    const seat = body.name === "Fund A" ? issued : {
      id: "team-new", name: body.name, role: "viewer", url: "https://private.invalid/v2/?t=team-fixture",
    };
    seats = [...seats, seat];
    return { ok: true, ...seat };
  }
  seats = seats.filter((seat) => seat.id !== body.params.target);
  return { ok: true };
};
const listeners = {};
const box = {
  addEventListener(name, fn) { listeners[name] = fn; },
  removeEventListener(name) { delete listeners[name]; },
};
const attr = (attrName, value) => ({ getAttribute: (name) => name === attrName ? value : null });
const event = (target) => ({ target, preventDefault() {} });
const flush = () => new Promise(setImmediate);
function submit(name, role = "licensed") {
  return listeners.submit(event({
    ...attr("data-acp-seat-form", "1"),
    elements: { name: { value: name }, role: { value: role }, host: { value: "terminal.invalid" } },
  }));
}
(async () => {
  const payload = { owner_only: true };
  window.document = { querySelector: () => ({ content: "owner" }) };
  const viewer = admin.mountAdminConsole(box, payload, { role: "viewer" });
  assert.doesNotMatch(box.innerHTML, /data-acp-seat/);
  assert.equal(calls.length, 0);
  viewer.destroy();

  const ctrl = admin.mountAdminConsole(box, payload);
  await flush();
  assert.match(box.innerHTML, /TEAM VIEWER/);
  assert.deepEqual(calls.shift(), ["/api/phone"]);
  await submit("Unavailable");
  assert.match(box.innerHTML, /Seat issuance is unavailable/);
  await submit("  Fund A  ");
  assert.deepEqual(calls.filter(([path]) => path === "/api/viewer/add").at(-1), [
    "/api/viewer/add", { name: "Fund A", role: "licensed", edition: "terminal" },
  ]);
  assert.match(box.innerHTML, /COMMERCIAL TERMINAL/);
  assert.match(box.innerHTML, /data-copy="https:\/\/terminal\.invalid\/v2\/\?t=fixture#\/licensed"/);
  await listeners.click(event(attr("data-acp-seat-revoke", "new")));
  assert.deepEqual(calls.find(([path]) => path === "/api/control"), [
    "/api/control", { action: "phone", params: { value: "remove", target: "new" } },
  ]);
  assert.doesNotMatch(box.innerHTML, /t=fixture|COMMERCIAL TERMINAL/);
  await submit("Unexpected downgrade");
  assert.match(box.innerHTML, /did not confirm the requested role/);
  assert.doesNotMatch(box.innerHTML, /t=team-fixture/);
  await submit("Team New", "viewer");
  assert.deepEqual(calls.filter(([path]) => path === "/api/viewer/add").at(-1), [
    "/api/viewer/add", { name: "Team New", role: "viewer", edition: "prime" },
  ]);
  assert.match(box.innerHTML, /data-copy="https:\/\/private\.invalid\/v2\/\?t=team-fixture"/);
  ctrl.setState({ role: "licensed" });
  await submit("Blocked");
  assert.doesNotMatch(box.innerHTML, /data-acp-seat|<button\b|t=team-fixture/);
  assert.equal(calls.filter(([path]) => path === "/api/viewer/add").length, 4);
  ctrl.destroy();
  assert.deepEqual(Object.keys(listeners), []);
})().catch((error) => { console.error(error); process.exitCode = 1; });
""")


def test_caddy_allowlist_matches_server_and_blocks_owner_paths_before_proxy():
    config = CADDY.read_text(encoding="utf-8")
    api = re.search(r"@public_api path (.+)", config)
    assert api and set(api.group(1).split()) == LICENSED_ALLOWED_GET_PATHS
    assert "@stream path /api/stream\n" in config
    assets = re.search(r"@assets path (.+)", config)
    assert assets and set(assets.group(1).split()) == {"/v2/*", "/favicon*", "/manifest*"}
    denied = re.search(r"@private path (.+)", config)
    assert denied and set(denied.group(1).split()) >= {
        "/api/admin", "/api/admin/*", "/api/controls", "/api/control",
        "/api/mainnet*", "/api/account*", "/api/logs*", "/api/audit*",
        "/api/services", "/api/shutdown", "/api/viewer", "/api/viewer/*",
        "/api/phone", "/reports", "/reports/*", "/tearsheet.html",
    }
    assert re.search(r"@write\s*\{\s*not method GET", config)
    assert config.index("respond @write 403") < config.index("reverse_proxy")
    assert config.index("respond @private 403") < config.index("reverse_proxy")
    assert re.search(r"reverse_proxy @stream [^\n]+\{\s*import terminal_upstream\s*flush_interval -1", config)
    assert re.search(r"reverse_proxy @public_api [^\n]+\{\s*import terminal_upstream", config)
    assert "respond 403" in config
    assert "header_up X-APEX-Edition terminal" in config
    assert "header_up X-APEX-View-As viewer" in config
    assert "header_up Host {$APEX_TERMINAL_ORIGIN_HOST}" in config
    assert "header_up -Tailscale-User-*" in config
    assert "Strict-Transport-Security \"max-age=63072000; includeSubDomains\"" in config
    assert "default-src 'self'" in config and "script-src 'self'" in config
    assert "X-Content-Type-Options nosniff" in config and "X-Frame-Options DENY" in config
    assert "{$APEX_TERMINAL_DOMAIN}" in config and "{$APEX_TERMINAL_UPSTREAM}" in config
    assert not re.search(r"https?://|\b(?:\d{1,3}\.){3}\d{1,3}\b|\b\w+\.(?:com|net|org)\b", config)
    assert not re.search(r"(?i)basic_auth|bearer\s+|header_up\s+x-apex-token|[?&]t=", config)
