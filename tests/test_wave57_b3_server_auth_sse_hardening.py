"""Wave 57 Batch B3 (Pure Lane B) regressions for Control Center server hardening:

1. Team viewer /api/mainnet redaction (strips config.cap_usd, arm_phrase, armed.mac/cap_usd, dry_run.cap_usd, book.journal).
2. Owner SSE stream revocation immediately on rotate_owner_token() via live still_ok check.
3. Fresh licensed seat HTML bootstrap lock (<meta name="apex-edition-lock" content="terminal"> +
   <body data-edition="terminal" data-edition-lock="terminal">) with zero inline <script> and strict CSP 'self'.
4. Public-edge / Caddy proxied HTTPS or terminal requests emit Secure cookies even when upstream Host is 127.0.0.1:<port>,
   while direct loopback desktop HTTP stays non-Secure SameSite=Strict and Tailscale-User-Login spoofing stays unverified.
5. Dynamic regex versioning of every /v2/ (and /static/) .js/.css asset in _page() (including atelier_os.css & atelier_gallery.js)
   with mtime and VERSION fallback.
6. Truncation of view_only.refused audit path to self.path[:200] so 60 KB query spam cannot evict owner mainnet.arm from /api/audit.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
import types
import urllib.request
from pathlib import Path

import pytest

from apex import security_audit as SA
from apex.app import controls as C
from apex.app import server as S
from apex.app import stream as ST
from scripts import check_lane_guard as LG
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401
from tests.test_stream import Fake, _poller

REPO = Path(__file__).resolve().parents[1]
ADDR_MAIN = "0x" + "1234" * 10
ADDR_AGENT = "0x" + "abcd" * 10


def _all_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _all_keys(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _all_keys(v)


def _sample_mainnet_payload() -> dict:
    return {
        "config": {
            "address": ADDR_MAIN,
            "agent_address": ADDR_AGENT,
            "cap_usd": 30_000.0,
            "max_dd": 0.10,
            "max_day": 0.03,
            "runner": "stack_combo",
            "hedge": False,
        },
        "hard_cap": 250_000.0,
        "arm_phrase": "ARM MAINNET $30,000",
        "armed": {
            "arm_id": "a" * 32,
            "at": "2026-12-01T00:00:00+00:00",
            "by": "owner",
            "cap_usd": 30_000.0,
            "runner": "stack_combo",
            "host": "apex-prod-01",
            "mac": "deadbeef" * 8,
        },
        "halt": False,
        "flatten": False,
        "launcher": True,
        "host": "apex-prod-01",
        "armed_elsewhere": None,
        "readiness": {
            "ran": "2026-12-01T00:00:00",
            "ready": False,
            "account": {
                "agent_valid_until": {ADDR_AGENT: 1_799_999_999},
            },
            "items": [
                {"key": "limits", "ok": True, "label": "Limits set", "detail": "cap $30,000, flatten at 10% drawdown", "who": "owner", "todo": "Set cap"},
                {"key": "funds", "ok": True, "label": "Funds in the account", "detail": "$25,000; uses up to $30,000", "who": "owner", "todo": "Send up to $30,000"},
                {"key": "within_cap", "ok": True, "label": "No more than the cap", "detail": "$25,000 against a $30,000 cap", "who": "owner", "todo": "Move above $30,000"},
                {"key": "dry_run", "ok": False, "label": "Recent dry run", "detail": "ran without recorded cap (current cap $30,000): run it again", "who": "owner", "todo": "Press Dry run"},
                {"key": "armed", "ok": False, "label": "Armed by the owner", "detail": "type ARM MAINNET $30,000 once green", "who": "owner", "todo": "type ARM MAINNET $30,000 in the Arm box"},
                {"key": "stale_note", "ok": True, "label": "Stale note", "detail": "old phrase ARM MAINNET $5,000 stays scrubbed", "todo": "never leak ARM MAINNET $5,000.50"},
                {"key": "clock", "ok": True, "label": "PC clock agrees with Hyperliquid's", "detail": "offset 12 ms", "who": "system"},
            ],
        },
        "dry_run": {
            "ran": "2026-12-01T00:00:00",
            "ok": True,
            "preview": False,
            "status": "traded",
            "orders": 4,
            "gross": 1.42,
            "failed": 0,
            "equity": 30_000.0,
            "cap_usd": 30_000.0,
            "legs": [{"coin": "BTC", "side": 1, "usd": 1_500.0}],
            "exch_stops": {"on": True, "stops": [{"coin": "BTC", "usd": 1_500.0, "trigger": 54_000.0}]},
            "spot_leg": {"share": 0.1, "spot_orders": [{"coin": "HYPE", "usd": 3_000.0}]},
            "notes": ["internal note"],
        },
        "book": {
            "last_run": {"ran": "2026-12-01T00:25:00", "status": "traded"},
            "journal": [
                {"ran": "2026-12-01T00:25:00", "status": "traded", "equity": 30_123.45, "orders": [{"coin": "BTC", "usd": 1200}]},
            ],
        },
    }


def _issue_licensed(R, name: str = "Commercial Desk") -> str:
    R.add_viewer(name, role="licensed")
    return next(v["token"] for v in R.viewers() if v.get("name") == name)


# --------------------------------------------------------------------------- 1. /api/mainnet redaction for team viewers
def test_for_viewer_mainnet_strips_owner_only_fields_without_mutating_source(root):
    src = _sample_mainnet_payload()
    before = copy.deepcopy(src)

    out = S.for_viewer("/api/mainnet", src)

    assert src == before
    keys = set(_all_keys(out))
    assert "cap_usd" not in keys
    assert "arm_phrase" not in keys
    assert "journal" not in keys
    assert "mac" not in keys

    wire = json.dumps(out, ensure_ascii=False)
    assert "ARM MAINNET" not in wire
    assert "30,000" not in wire and "30000" not in wire
    assert "1500" not in wire and "54000" not in wire
    assert "30123.45" not in wire
    assert "deadbeef" not in wire
    assert ADDR_MAIN not in wire and ADDR_AGENT not in wire
    assert ADDR_MAIN[:6] + "…" + ADDR_MAIN[-4:] in wire
    # Dict-key 0x addresses (e.g. readiness.account.agent_valid_until) are masked too
    short_agent = ADDR_AGENT[:6] + "…" + ADDR_AGENT[-4:]
    assert out["readiness"]["account"]["agent_valid_until"] == {short_agent: 1_799_999_999}
    assert S.mask_addresses({ADDR_MAIN: {ADDR_AGENT: "ok"}}) == {ADDR_MAIN[:6] + "…" + ADDR_MAIN[-4:]: {short_agent: "ok"}}

    # Viewer-safe read-only status stays intact
    assert out["armed"]["runner"] == "stack_combo" and out["armed"]["at"] == "2026-12-01T00:00:00+00:00"
    assert out["halt"] is False and out["flatten"] is False and out["hard_cap"] == 250_000.0
    assert out["config"]["max_dd"] == 0.10 and out["config"]["max_day"] == 0.03 and out["config"]["runner"] == "stack_combo"
    assert out["book"] == {"last_run": {"ran": "2026-12-01T00:25:00", "status": "traded"}}
    # dry_run keeps only viewer-safe summary keys (no equity, legs, exch_stops, spot_leg, cap_usd)
    assert out["dry_run"] == {
        "ran": "2026-12-01T00:00:00",
        "ok": True,
        "preview": False,
        "status": "traded",
        "orders": 4,
        "gross": 1.42,
        "failed": 0,
    }
    by_key = {i["key"]: i for i in out["readiness"]["items"]}
    assert by_key["clock"]["detail"] == "offset 12 ms" and by_key["armed"]["ok"] is False
    assert by_key["armed"]["detail"] == "" and "todo" not in by_key["armed"]
    assert by_key["dry_run"]["detail"] == "" and "todo" not in by_key["dry_run"]
    assert by_key["stale_note"]["detail"] == "old phrase [owner-only] stays scrubbed"
    assert by_key["stale_note"]["todo"] == "never leak [owner-only]"
    # Stale ARM MAINNET $... is still scrubbed even if arm_phrase key is absent
    no_phrase = {**src, "arm_phrase": None}
    np_out = S.for_viewer("/api/mainnet", no_phrase)
    assert "ARM MAINNET" not in json.dumps(np_out)
    # Idempotent
    assert S.for_viewer("/api/mainnet", out) == out


def test_http_mainnet_redacts_for_team_and_preview_but_keeps_owner_full(server, phones):
    R, _, vtok = phones
    ltok = _issue_licensed(R, "Lic Mainnet")
    payload = _sample_mainnet_payload()
    server.routes["/api/mainnet"] = lambda _q: payload

    # Team viewer and owner investor-preview both get redacted /api/mainnet
    for hdrs in ({"X-APEX-Token": vtok}, {"X-APEX-Token": TOKEN, "X-APEX-View-As": "viewer"}):
        code, body, _ = _req(server, "/api/mainnet", headers=hdrs)
        assert code == 200
        data = json.loads(body)
        assert "cap_usd" not in data["config"]
        assert "arm_phrase" not in data
        assert "journal" not in data["book"]
        assert data["book"]["last_run"]["status"] == "traded"
        assert "ARM MAINNET" not in body.decode("utf-8")

    # Owner retains full fields
    code, body, _ = _req(server, "/api/mainnet", headers={"X-APEX-Token": TOKEN})
    assert code == 200
    owner_data = json.loads(body)
    assert owner_data["config"]["cap_usd"] == 30_000.0
    assert owner_data["arm_phrase"] == "ARM MAINNET $30,000"
    assert owner_data["dry_run"]["equity"] == 30_000.0 and len(owner_data["dry_run"]["legs"]) == 1
    assert len(owner_data["book"]["journal"]) == 1

    # Licensed seat remains 403; OWNER_ONLY stays 403 for team viewer
    assert _req(server, "/api/mainnet", headers={"X-APEX-Token": ltok})[0] == 403
    for path in S.OWNER_ONLY:
        assert _req(server, path, headers={"X-APEX-Token": vtok})[0] == 403


# --------------------------------------------------------------------------- 2. Owner SSE revocation on token rotation
def test_owner_sse_closes_immediately_on_rotate_owner_token(server, tmp_path, monkeypatch):
    monkeypatch.setattr(S, "TOKEN_FILE", tmp_path / "token")
    p = _poller(Fake(), None, poll_s=0.05, mids_min_s=0.2, idle_stop_s=0.3, stream_max_s=30.0, keepalive_s=0.2)
    monkeypatch.setattr(ST, "POLLER", p)
    old_tok = server.token
    got: dict = {}

    def watch():
        t0 = time.monotonic()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/api/stream",
                headers={"Host": f"127.0.0.1:{server.port}", "X-APEX-Token": old_tok},
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                got["status"] = r.status
                got["body"] = r.read().decode("utf-8")
        finally:
            got["took"] = time.monotonic() - t0

    th = threading.Thread(target=watch, daemon=True)
    th.start()
    try:
        time.sleep(0.4)
        res = S.rotate_owner_token()
        th.join(10)
    finally:
        p.idle_stop_s = -1.0
        poller_th = p.thread
        if poller_th is not None:
            poller_th.join(timeout=3)

    assert res["rotated"] is True
    assert server.token != old_tok
    assert got.get("status") == 200
    assert "event: tick" in got.get("body", "")
    assert "took" in got and got["took"] < 10.0, f"rotated owner SSE stream did not close promptly ({got.get('took')}s)"
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": old_tok})[0] == 401
    assert _req(server, "/api/stream?once=1", headers={"X-APEX-Token": old_tok})[0] == 401
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": server.token})[0] == 200


def test_owner_sse_passes_live_still_ok_callback(server, tmp_path, monkeypatch):
    monkeypatch.setattr(S, "TOKEN_FILE", tmp_path / "token")
    captured = []

    def fake_serve(h, poller=None, view=None, still_ok=None, role="owner", *, topics=None, last_event_id=None):
        captured.append({"role": role, "still_ok": still_ok})
        h.send_response(200)
        h.send_header("Content-Length", "0")
        h.end_headers()

    monkeypatch.setattr(ST, "serve", fake_serve)
    assert _req(server, "/api/stream", headers={"X-APEX-Token": TOKEN})[0] == 200
    assert len(captured) == 1 and captured[0]["role"] == "owner"
    still_ok = captured[0]["still_ok"]
    assert callable(still_ok) and still_ok() is True
    S.rotate_owner_token()
    assert still_ok() is False


# --------------------------------------------------------------------------- 3. Fresh licensed seat bootstrap lock
def test_licensed_html_bootstrap_locks_edition_without_inline_script(server, phones):
    R, _, vtok = phones
    ltok = _issue_licensed(R, "Acme Terminal")

    # Cookie-authenticated licensed seat on /v2/ and /
    for path in ("/v2/", "/"):
        code, body, hdrs = _req(server, path, headers={"Cookie": f"{S.COOKIE}={ltok}"})
        html_doc = body.decode("utf-8")
        assert code == 200
        assert '<meta name="apex-role" content="viewer">' in html_doc
        assert '<meta name="apex-edition-lock" content="terminal">' in html_doc
        assert '<body data-edition="terminal" data-edition-lock="terminal">' in html_doc
        assert TOKEN not in html_doc and 'content="owner"' not in html_doc
        # Strict CSP 'self' and zero inline <script>
        csp = hdrs.get("Content-Security-Policy", "")
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src", 1)[1].split(";", 1)[0]
        for m in re.finditer(r"<script\b([^>]*)>([\s\S]*?)</script>", html_doc, re.IGNORECASE):
            assert re.search(r"\bsrc\s*=", m.group(1), re.IGNORECASE) and not m.group(2).strip()

    # Fresh Caddy/proxied link redemption /v2/?t=<licensed>
    code, body, hdrs = _req(
        server,
        f"/v2/?t={ltok}",
        headers={"X-Forwarded-Proto": "https", "X-APEX-Edition": "terminal", "X-APEX-View-As": "viewer"},
    )
    html_doc = body.decode("utf-8")
    assert code == 200
    assert '<meta name="apex-edition-lock" content="terminal">' in html_doc
    assert '<body data-edition="terminal" data-edition-lock="terminal">' in html_doc
    assert "Secure" in hdrs.get("Set-Cookie", "")

    # Caddy terminal edge downgrading even a viewer/owner session locks bootstrap to terminal
    for hdrs in (
        {"Cookie": f"{S.COOKIE}={vtok}", "X-APEX-Edition": "terminal"},
        {"Cookie": f"{S.COOKIE}={TOKEN}", "X-APEX-Edition": "terminal", "X-APEX-View-As": "viewer"},
    ):
        code, body, _ = _req(server, "/v2/", headers=hdrs)
        html_doc = body.decode("utf-8")
        assert code == 200
        assert '<meta name="apex-role" content="viewer">' in html_doc
        assert '<meta name="apex-edition-lock" content="terminal">' in html_doc
        assert '<body data-edition="terminal" data-edition-lock="terminal">' in html_doc

    # Owner and plain team viewer without terminal request do NOT get locked
    for tok, want_role in ((TOKEN, "owner"), (vtok, "viewer")):
        code, body, _ = _req(server, "/v2/", headers={"Cookie": f"{S.COOKIE}={tok}"})
        html_doc = body.decode("utf-8")
        assert code == 200 and f'<meta name="apex-role" content="{want_role}">' in html_doc
        assert "apex-edition-lock" not in html_doc and "data-edition-lock" not in html_doc


# --------------------------------------------------------------------------- 4. Public-edge / Caddy Secure cookie vs loopback HTTP
@pytest.mark.parametrize(
    "proxy_headers",
    [
        {"X-Forwarded-Proto": "https"},
        {"X-Forwarded-Proto": "https, http"},
        {"Forwarded": "for=203.0.113.9;proto=https;host=terminal.example.com"},
        {"Forwarded": 'for=203.0.113.9;proto="https"'},
        {"X-APEX-Edition": "terminal"},
        {"X-Forwarded-Host": "terminal.example.com"},
        {"X-Forwarded-Proto": "https", "X-APEX-Edition": "terminal", "X-APEX-View-As": "viewer"},
    ],
)
def test_proxied_https_or_terminal_on_loopback_host_emits_secure_cookie(server, phones, proxy_headers):
    R, _, _ = phones
    ltok = _issue_licensed(R, "Edge Seat")
    code, body, hdrs = _req(server, f"/v2/?t={ltok}", headers=proxy_headers)
    assert code == 200
    cookie = hdrs.get("Set-Cookie", "")
    assert cookie.startswith(f"{S.COOKIE}={ltok};")
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Secure" in cookie
    assert '<meta name="apex-edition-lock" content="terminal">' in body.decode("utf-8")


def test_direct_loopback_http_stays_non_secure_and_tailscale_header_cannot_be_spoofed(server, phones):
    _, _, vtok = phones
    # Direct desktop HTTP: 303 redirect, SameSite=Strict, NO Secure
    for path in (f"/?t={TOKEN}", f"/v2/?t={vtok}"):
        code, _, hdrs = _req(server, path)
        cookie = hdrs.get("Set-Cookie", "")
        assert code == 303
        assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Secure" not in cookie

    # Loopback 303 link redemption preserves ?edition=terminal
    for path, want_loc in (
        (f"/?t={TOKEN}&edition=terminal", "/?edition=terminal"),
        (f"/v2/?t={vtok}&edition=terminal", "/v2/?edition=terminal"),
        (f"/v2/?t={TOKEN}&preview=investor&edition=terminal", "/v2/?preview=investor&edition=terminal"),
        (f"/?classic=1&t={TOKEN}&edition=terminal", "/?classic=1&edition=terminal"),
    ):
        code, _, hdrs = _req(server, path)
        cookie = hdrs.get("Set-Cookie", "")
        assert code == 303 and hdrs.get("Location") == want_loc
        assert "SameSite=Strict" in cookie and "Secure" not in cookie

    # Owner opening a licensed link (or ?edition=terminal viewer link) keeps owner cookie and preserves edition=terminal
    R, _, _ = phones
    ltok = _issue_licensed(R, "Owner Opened Lic")
    owner_ck = {"Cookie": f"{S.COOKIE}={TOKEN}"}
    for path, want_loc in (
        (f"/?t={vtok}", "/?preview=investor"),
        (f"/?t={ltok}", "/?preview=investor&edition=terminal"),
        (f"/v2/?t={ltok}", "/v2/?preview=investor&edition=terminal"),
        (f"/v2/?t={vtok}&edition=terminal", "/v2/?preview=investor&edition=terminal"),
    ):
        code, _, hdrs = _req(server, path, headers=owner_ck)
        assert code == 303 and hdrs.get("Set-Cookie") is None and hdrs.get("Location") == want_loc
    code, body, _ = _req(server, "/v2/?preview=investor&edition=terminal", headers=owner_ck)
    html_doc = body.decode("utf-8")
    assert code == 200 and '<meta name="apex-role" content="owner">' in html_doc         # W63 E2: the owner's page in preview mode
    assert '<meta name="apex-preview" content="investor">' in html_doc
    assert '<meta name="apex-edition-lock" content="terminal">' in html_doc
    assert '<body data-edition="terminal" data-edition-lock="terminal">' in html_doc

    # Explicit plain HTTP proxy header on loopback stays local (no Secure)
    code, _, hdrs = _req(server, f"/v2/?t={TOKEN}", headers={"X-Forwarded-Proto": "http", "X-Forwarded-Host": "localhost:8765"})
    assert code == 303 and "Secure" not in hdrs.get("Set-Cookie", "")

    # Red-team #7 preserved: adding X-Forwarded-Proto: https on loopback never makes Tailscale-User-Login trusted
    h = S.Handler.__new__(S.Handler)
    h.client_address = ("127.0.0.1", 50000)
    h.server = types.SimpleNamespace(port=server.port)
    h.headers = {
        "Host": f"127.0.0.1:{server.port}",
        "X-Forwarded-Proto": "https",
        "Tailscale-User-Login": "boss@example.com",
    }
    assert h._host_ok() is True and h._local() is False
    assert h._who() == "127.0.0.1 unverified:boss@example.com"


# --------------------------------------------------------------------------- 5. Dynamic /v2/ asset versioning
def test_dynamic_asset_versioning_covers_atelier_and_future_or_missing_assets(server, phones, tmp_path, monkeypatch):
    R, _, _ = phones
    code, body, _ = _req(server, "/v2/", headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
    page = body.decode("utf-8")
    assert code == 200
    for asset in ("atelier_os.css", "atelier_gallery.js", "app.js", "app.css", "edition_studio.js"):
        mtime = int((S.STATIC / "v2" / asset).stat().st_mtime)
        assert f'/v2/{asset}?v={mtime}"' in page, asset

    # Verify fallback to VERSION for a missing asset, non-double-versioning, and non-matching of meta content
    fake_static = tmp_path / "static"
    v2 = fake_static / "v2"
    v2.mkdir(parents=True)
    (v2 / "present_future.js").write_text("console.log(1);\n", encoding="utf-8")
    (v2 / "index.html").write_text(
        '<!doctype html><html><head>'
        '<meta name="apex-token" content="{{TOKEN}}">'
        '<meta name="apex-role" content="{{ROLE}}">'
        '<meta name="apex-who" content="{{WHO}}">'
        '<link rel="stylesheet" href="/v2/missing_future.css">'
        '<link rel="stylesheet" href="/v2/already.css?v=99">'
        '<script src="/v2/present_future.js"></script>'
        '</head><body><div data-src="/v2/present_future.js" data-href="/v2/missing_future.css"></div></body></html>',
        encoding="utf-8",
    )
    R.add_viewer("/v2/present_future.js")
    weird_tok = next(v["token"] for v in R.viewers() if v.get("name") == "/v2/present_future.js")
    monkeypatch.setattr(S, "STATIC", fake_static)
    code, body, _ = _req(server, "/v2/", headers={"Cookie": f"{S.COOKIE}={weird_tok}"})
    html_doc = body.decode("utf-8")
    assert code == 200
    present_mtime = int((v2 / "present_future.js").stat().st_mtime)
    assert f'src="/v2/present_future.js?v={present_mtime}"' in html_doc
    assert f'href="/v2/missing_future.css?v={S.VERSION}"' in html_doc
    assert 'href="/v2/already.css?v=99"' in html_doc and "?v=99?v=" not in html_doc
    assert 'data-src="/v2/present_future.js"' in html_doc
    assert 'data-href="/v2/missing_future.css"' in html_doc
    assert '<meta name="apex-who" content="/v2/present_future.js">' in html_doc


# --------------------------------------------------------------------------- 6. Truncate view_only.refused audit path
def test_view_only_refused_truncates_60kb_query_spam_keeping_mainnet_arm_visible(server, phones):
    _, _, vtok = phones
    C.audit({"action": "mainnet.arm", "ok": True, "cap_usd": 5000, "client": "127.0.0.1"})

    spam_path = "/api/control?q=" + ("a" * 60_000)
    hdrs = {"X-APEX-Token": vtok, "Content-Type": "application/json"}
    for _ in range(40):
        code, _, _ = _req(server, spam_path, "POST", {"action": "mainnet.disarm", "params": {}}, hdrs)
        assert code == 403

    # Audit file stays tiny (< 100 KB vs > 2.4 MB if untruncated) and every refused path is <= 200 chars
    assert C.AUDIT.stat().st_size < 100_000
    entries = [json.loads(line) for line in C.AUDIT.read_text(encoding="utf-8").splitlines() if line.strip()]
    refused = [e for e in entries if e.get("action") == "view_only.refused"]
    assert len(refused) == 40
    assert all(isinstance(e.get("path"), str) and len(e["path"]) <= 200 for e in refused)

    # Owner's GET /api/audit?n=300 still sees the earlier mainnet.arm record
    code, body, _ = _req(server, "/api/audit?n=300", headers={"X-APEX-Token": TOKEN})
    assert code == 200
    audit_rows = json.loads(body)["audit"]
    assert any(r.get("action") == "mainnet.arm" and r.get("ok") is True for r in audit_rows)


# --------------------------------------------------------------------------- 7. Security audit & pure Lane B guard
def test_wave57_b3_security_audit_7_of_7_and_pure_lane_b():
    report = SA.run_audit(REPO)
    assert report["ok"] is True and len(report["findings"]) == 0, report["findings"][:5]
    assert len(report["checks"]) == 7 and all(v["passed"] for v in report["checks"].values())
    verdict = LG.evaluate_paths(["apex/app/server.py", "tests/test_wave57_b3_server_auth_sse_hardening.py"])
    assert verdict["verdict"] == "PASS_LANE_B" and verdict["lane_a_files"] == []
