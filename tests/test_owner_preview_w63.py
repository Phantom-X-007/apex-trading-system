"""W63 E2 (server part): the investor preview is the owner's own page in preview mode, never a viewer page that carries the owner's token.

Before: a team link opened in the owner's browser redirected to /?preview=investor and the server rendered role=viewer, who=team with the
owner's token in the page. The client's preview (Exit button, X-APEX-View-As on API calls) needs ROLE owner, so that page had no Exit
and no HALT/FLATTEN, and its API calls went out with the owner's token and no view-as header, so they were answered unmasked.
Now: the page is role=owner with <meta name="apex-preview" content="investor">; the client sends X-APEX-View-As on its reads (viewer
projection), and a risk reduction it sends from the preview goes through. Real team and licensed links are unchanged.
"""
from __future__ import annotations

import json
import re

import pytest

from apex.app import controls as C
from apex.app import server as S
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401

OWNER_CK = {"Cookie": f"{S.COOKIE}={TOKEN}"}
PREVIEW_META = '<meta name="apex-preview" content="investor">'
PROXIED = {"X-Forwarded-Proto": "https"}           # the phone path: the page is rendered in place, the link kept
HALT = {"action": "runner.halt", "params": {"target": "paper", "value": True}}
FLATTEN = {"action": "runner.flatten", "params": {"target": "paper", "value": True, "confirm": "FLATTEN paper"}}
OWNER_PREVIEW_POST = {"X-APEX-Token": TOKEN, "Content-Type": "application/json", "X-APEX-View-As": "viewer"}


def _meta(doc: str, name: str) -> str:
    m = re.search(rf'<meta name="{name}" content="([^"]*)">', doc)
    return m.group(1) if m else ""


def _assert_owner_preview_page(body: bytes) -> str:
    doc = body.decode("utf-8")
    assert _meta(doc, "apex-role") == "owner"                 # so the client's preview keeps Exit and the kill controls
    assert PREVIEW_META in doc
    assert _meta(doc, "apex-token") == TOKEN
    assert "/v2/app.js?v=" in doc                             # the unified terminal: the classic page has no preview mode
    return doc


def test_team_link_in_the_owners_browser_opens_the_owners_page_in_preview(server, phones):
    _, _, vtok = phones
    for path in (f"/?t={vtok}", f"/v2/?t={vtok}", f"/?classic=1&t={vtok}"):
        code, _, h = _req(server, path, headers=OWNER_CK)
        assert code == 303 and h.get("Set-Cookie") is None and "preview=investor" in h["Location"] and "classic" not in h["Location"]
        code, body, _ = _req(server, h["Location"], headers=OWNER_CK)
        assert code == 200
        doc = _assert_owner_preview_page(body)
        assert _meta(doc, "apex-who") == "owner"
    assert any(e.get("action") == "viewer_link.owner_session_kept" for e in C.audit_tail(50))


@pytest.mark.parametrize("path", ["/?preview=investor", "/v2/?preview=investor", "/?classic=1&preview=investor", "/v2/?view_as=x&preview=viewer"])
def test_owner_preview_query_renders_the_owner_page_in_preview(server, path):
    code, body, _ = _req(server, path, headers=OWNER_CK)
    assert code == 200
    _assert_owner_preview_page(body)


def test_owner_first_visit_on_a_phone_with_preview_renders_in_place(server):
    code, body, h = _req(server, f"/v2/?t={TOKEN}&preview=investor", headers=PROXIED)
    assert code == 200 and h["Set-Cookie"].startswith(f"{S.COOKIE}={TOKEN};")
    _assert_owner_preview_page(body)


@pytest.mark.parametrize("path", ["/v2/", "/v2/?preview=investor", "/?preview=investor"])
def test_an_edge_downgrade_by_header_still_renders_the_read_only_page(server, path):
    # A proxy (the Caddy terminal edge) adds X-APEX-View-As to every request to downgrade a session: that is not the owner's preview.
    code, body, _ = _req(server, path, headers={**OWNER_CK, "X-APEX-View-As": "viewer"})
    doc = body.decode("utf-8")
    assert code == 200 and _meta(doc, "apex-role") == "viewer" and PREVIEW_META not in doc


def test_owner_without_preview_has_no_preview_flag(server):
    code, body, _ = _req(server, "/v2/", headers=OWNER_CK)
    doc = body.decode("utf-8")
    assert code == 200 and _meta(doc, "apex-role") == "owner" and PREVIEW_META not in doc


def test_a_real_team_link_never_gets_the_preview_flag_or_more(server, phones):
    _, _, vtok = phones
    vck = {"Cookie": f"{S.COOKIE}={vtok}"}
    for path, hdrs in (("/?preview=investor", vck), ("/v2/?preview=investor", vck), ("/v2/", vck), (f"/v2/?t={vtok}&preview=investor", PROXIED)):
        code, body, _ = _req(server, path, headers=hdrs)
        doc = body.decode("utf-8")
        assert code == 200 and _meta(doc, "apex-role") == "viewer" and PREVIEW_META not in doc, path
        assert _meta(doc, "apex-token") == vtok
    vh = {"X-APEX-Token": vtok, "Cookie": f"{S.COOKIE}={vtok}"}
    for path in S.OWNER_ONLY:
        assert _req(server, path, headers=vh)[0] == 403, path
    code, out, _ = _req(server, "/api/control", "POST", HALT, {**vh, "Content-Type": "application/json", "X-APEX-View-As": "viewer"})
    assert code == 403 and "view-only" in json.loads(out)["error"]      # a team link still never acts, preview header or not


def test_the_preview_pages_reads_are_the_viewer_projection(server):
    assert _req(server, "/api/audit", headers={"X-APEX-Token": TOKEN})[0] == 200
    assert _req(server, "/api/audit", headers={"X-APEX-Token": TOKEN, "X-APEX-View-As": "viewer"})[0] == 403


@pytest.mark.parametrize("body", [HALT, FLATTEN])
def test_risk_reductions_from_the_preview_are_never_blocked(server, body):
    code, out, _ = _req(server, "/api/control", "POST", body, OWNER_PREVIEW_POST)
    assert code == 200 and json.loads(out)["ok"], out
    assert any(e.get("action") == "investor_preview.risk_reduction" for e in C.audit_tail(50))


@pytest.mark.parametrize("path, body", [
    ("/api/control", {"action": "runner.halt", "params": {"target": "paper", "value": False}}),      # resume is not a reduction
    ("/api/control", {"action": "testnet.gear", "params": {"value": 3}}),
    ("/api/control", {"action": "runner.halt", "params": {"target": "paper", "value": "true"}}),
    ("/api/pods/control", {"stack_id": "x", "halted": True}),
    ("/api/shutdown", {"restart": True}),
])
def test_everything_else_from_the_preview_stays_read_only(server, path, body):
    code, out, _ = _req(server, path, "POST", body, OWNER_PREVIEW_POST)
    assert code == 403 and "read-only" in json.loads(out)["error"]


def test_preview_risk_reduction_parser_fails_closed():
    assert S._preview_risk_reduction("/api/control", json.dumps(HALT).encode())
    assert S._preview_risk_reduction("/api/control", json.dumps({"action": "mainnet.disarm", "params": {}}).encode())
    for path, raw in (("/api/control", b"not json"), ("/api/control", b"[1]"), ("/api/control", b"\xff\xfe"),
                      ("/api/pods/control", json.dumps(HALT).encode()), ("/api/control", b"")):
        assert not S._preview_risk_reduction(path, raw), (path, raw)
