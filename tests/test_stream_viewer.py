"""The live event stream for a view-only (team) link: masked exactly as /api/stream?once=1 is, and ended once the link is removed.

Audit 2026-11-21, finding A2: server.py sent every stream the poller's shared frame, so a team link's event stream carried full addresses
(a health line, a notice or an account error can name one) that ?once=1 and every other route shorten, and a removed link kept its open
stream for up to STREAM_MAX_S (10 minutes). Every read is a fake: nothing touches the network.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request

import pytest

from apex.app import stream as ST
from tests.test_app import TOKEN, phones, root, server  # noqa: F401  (fixtures)
from tests.test_stream import Fake, _poller

ADDR = "0x" + "ab12" * 10


class AddrFake(Fake):
    def overview(self):
        o = super().overview()
        o["health"]["bad"] = [f"wallet {ADDR} moved 2 % of open interest"]
        return o


@pytest.fixture()
def addr_poller(monkeypatch):
    p = _poller(AddrFake(), None, poll_s=0.05, mids_min_s=0.2, idle_stop_s=0.3, stream_max_s=0.6, keepalive_s=0.2)
    monkeypatch.setattr(ST, "POLLER", p)
    yield p


def _stream(srv, tok: str, timeout: float = 8.0) -> str:
    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}/api/stream", headers={"Host": f"127.0.0.1:{srv.port}", "X-APEX-Token": tok})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        assert r.status == 200
        return r.read().decode()


def test_a_team_links_stream_is_masked_like_once(server, phones, addr_poller):
    R, v, tok = phones
    short = ADDR[:6] + "…" + ADDR[-4:]
    owner = _stream(server, TOKEN)
    owner_frames = [f for f in owner.split("\n\n") if "event: tick" in f]
    assert owner_frames, owner[:300]
    # Wave 40-D (#383): alert text is scrubbed where it is built (stream.alerts -> D._safe_telemetry_str), for every role, so the
    # owner's frame carries the shortened address too; the full address must reach neither stream.
    assert ADDR not in owner, "the event stream handed the owner a full address in alert text"
    owner_snap = json.loads(owner_frames[-1].split("data: ", 1)[1])
    assert any(short in a["text"] for a in owner_snap["alerts"])     # the fixture carries an address: it must still be there, shortened
    team = _stream(server, tok)
    frames = [f for f in team.split("\n\n") if "event: tick" in f]
    assert frames, team[:300]
    assert ADDR not in team, "the event stream handed a team link a full address"
    snap = json.loads(frames[-1].split("data: ", 1)[1])
    assert any(short in a["text"] for a in snap["alerts"])     # shortened, as /api/stream?once=1 shows it


def test_a_removed_team_link_loses_its_open_stream(server, phones, addr_poller):
    R, v, tok = phones
    addr_poller.stream_max_s = 30
    got: dict = {}

    def watch():
        t0 = time.monotonic()
        try:
            got["body"] = _stream(server, tok, timeout=40)
        finally:
            got["took"] = time.monotonic() - t0

    th = threading.Thread(target=watch, daemon=True)
    th.start()
    time.sleep(0.5)
    R.remove_viewer(v["id"])
    R._cache.clear()
    th.join(10)
    assert "took" in got and got["took"] < 10, "a removed link kept streaming"


# ------------------------------------------------------------------------------------------------ A3: a page from another link
def test_a_page_whose_token_is_not_the_browsers_link_cannot_read_or_act(server, phones):
    """Audit 2026-11-21, A3: a kept owner page (service worker, or a tab left open) in a browser that has since opened a team link."""
    R, v, tok = phones
    from tests.test_app import _req
    from apex.app import server as S
    stale_owner = {"X-APEX-Token": TOKEN, "Cookie": f"{S.COOKIE}={tok}"}
    assert _req(server, "/api/testnet", headers=stale_owner)[0] == 401
    body = {"action": "runner.halt", "params": {"target": "paper", "value": True}}
    code, out, _ = _req(server, "/api/control", "POST", body, {**stale_owner, "Content-Type": "application/json"})
    assert code == 401
    assert not (S.D.EXEC / "paper" / "HALT").exists()
    # the same link in header and cookie, or a header alone (scripts, tests), work as before
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": TOKEN, "Cookie": f"{S.COOKIE}={TOKEN}"})[0] == 200
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": tok, "Cookie": f"{S.COOKIE}={tok}"})[0] == 200
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": TOKEN})[0] == 200
