"""W64: a page rendered as viewer by an edge downgrade never carries a token the API accepts as owner.

Before: an owner session opened through the terminal edge (Caddy adds X-APEX-View-As: viewer to every request) got the read-only
viewer page, but its <meta name="apex-token"> held the OWNER token (probe: role=viewer, token=OWNER), so the page's source held a
credential that the non-edge path answers as the owner. Now that page carries an empty token; its reads authenticate by the HttpOnly
owner cookie together with the edge header and are answered as the viewer projection only. Every POST still needs X-APEX-Token, and
the owner's own ?preview=investor (no header) is unchanged: the owner page in preview mode, with its token.
"""
from __future__ import annotations

import re

import pytest

from apex.app import server as S
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401

OWNER_CK = {"Cookie": f"{S.COOKIE}={TOKEN}"}
EDGE = {"X-APEX-View-As": "viewer"}                       # what the Caddy terminal edge adds to every proxied request
EDGE_FULL = {**EDGE, "X-APEX-Edition": "terminal"}
PROXIED = {"X-Forwarded-Proto": "https"}
HALT = {"action": "runner.halt", "params": {"target": "paper", "value": True}}


def _meta(doc: str, name: str) -> str:
    m = re.search(rf'<meta name="{name}" content="([^"]*)">', doc)
    return m.group(1) if m else ""


def _assert_tokenless_viewer_page(body: bytes) -> None:
    doc = body.decode("utf-8")
    assert _meta(doc, "apex-role") == "viewer"
    assert _meta(doc, "apex-token") == ""                 # the page carries no credential at all
    assert TOKEN not in doc                               # and the owner's token nowhere else in it
    assert 'name="apex-preview"' not in doc


@pytest.mark.parametrize("path", ["/", "/?classic=1", "/v2/", "/v2/?preview=investor", "/?preview=investor"])
@pytest.mark.parametrize("edge", [EDGE, EDGE_FULL])
def test_edge_downgraded_owner_page_carries_no_owner_token(server, path, edge):
    code, body, _ = _req(server, path, headers={**OWNER_CK, **edge})
    assert code == 200
    _assert_tokenless_viewer_page(body)


def test_edge_downgraded_first_visit_on_a_phone_carries_no_owner_token(server):
    code, body, h = _req(server, f"/v2/?t={TOKEN}", headers={**PROXIED, **EDGE})
    assert code == 200
    assert h["Set-Cookie"].startswith(f"{S.COOKIE}={TOKEN};") and "HttpOnly" in h["Set-Cookie"]   # reads authenticate by it
    _assert_tokenless_viewer_page(body)


def test_tokenless_page_reads_authenticate_by_cookie_and_edge_header_as_viewer(server):
    # The page's fetches send an empty X-APEX-Token; the edge adds X-APEX-View-As. Answered, but only as the viewer projection.
    hdr = {**OWNER_CK, **EDGE, "X-APEX-Token": ""}
    assert _req(server, "/api/testnet", headers=hdr)[0] == 200
    assert _req(server, "/api/phone", headers=hdr)[0] == 403       # the owner's links: never through a downgraded session
    assert _req(server, "/api/audit", headers=hdr)[0] == 403       # OWNER_ONLY stays owner only
    assert _req(server, "/api/controls", headers={**OWNER_CK, **EDGE_FULL})[0] == 403   # terminal edition: licensed routes only
    assert _req(server, "/api/audit", headers={"X-APEX-Token": TOKEN})[0] == 200          # the real owner, as before


@pytest.mark.parametrize("hdr", [
    {**OWNER_CK},                                          # no edge header: a cookie alone never authenticates an API call
    {**OWNER_CK, "X-APEX-View-As": "investor"},            # only the exact edge header value qualifies
    {"Cookie": f"{S.COOKIE}={'x' * 40}", **EDGE},          # an unknown cookie
    {**EDGE},                                              # no cookie
])
def test_cookie_only_reads_need_the_owner_cookie_and_the_edge_header(server, hdr):
    assert _req(server, "/api/testnet", headers=hdr)[0] == 401


def test_view_as_query_never_stands_in_for_the_edge_header(server):
    assert _req(server, "/api/testnet?view_as=viewer&preview=investor", headers=OWNER_CK)[0] == 401


def test_team_cookie_does_not_get_the_cookie_only_fallback(server, phones):
    _, _, vtok = phones
    assert _req(server, "/api/testnet", headers={"Cookie": f"{S.COOKIE}={vtok}", **EDGE})[0] == 401


def test_post_still_needs_the_header_token(server):
    hdr = {**OWNER_CK, **EDGE, "Content-Type": "application/json"}
    assert _req(server, "/api/control", "POST", HALT, hdr)[0] == 401
    # the real owner on the non-edge path: HALT goes through as before
    code, _, _ = _req(server, "/api/control", "POST", HALT, {"X-APEX-Token": TOKEN, "Content-Type": "application/json"})
    assert code == 200


def test_owner_preview_without_edge_header_keeps_the_owner_page_and_token(server):
    code, body, _ = _req(server, "/v2/?preview=investor", headers=OWNER_CK)
    doc = body.decode("utf-8")
    assert code == 200 and _meta(doc, "apex-role") == "owner" and _meta(doc, "apex-token") == TOKEN
    assert '<meta name="apex-preview" content="investor">' in doc
    code, body, _ = _req(server, "/v2/", headers=OWNER_CK)
    assert code == 200 and _meta(body.decode("utf-8"), "apex-token") == TOKEN
