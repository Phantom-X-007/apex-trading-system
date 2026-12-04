"""Server viewer hardening (Lane B): a view-only answer of /api/cockpit keeps nothing only the owner is shown of the Grand Main cockpit
(defense in depth: the data layer treats an unknown role as the owner), the monthly LP CSV pack stays owner-only and formula-safe in every
cell, the monthly LP statement renders the viewer's cockpit, and POST /api/pods/control refuses view-only links and the owner's investor
preview before the pod module is even imported."""
from __future__ import annotations

import copy
import csv
import inspect
import io
import json
import re
import sys
import types

import pytest

import apex.app as app_pkg
import apex.fund as fund_pkg
from apex.app import apex2_data as A2
from apex.app import controls as C
from apex.app import data as D
from apex.app import server as S
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401

ADDR = "0x" + "c0ffee" * 6 + "abcd"          # 40 hex digits
SENTINEL = "OWNER_ONLY_SENTINEL_7f3a"


def _keys(o):
    """Every dict key at any depth."""
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _keys(v)
    elif isinstance(o, (list, tuple)):
        for v in o:
            yield from _keys(v)


def _owner_cockpit() -> dict:
    """An owner-shaped /api/cockpit answer carrying every owner-only key, nested where the data layer puts them and deeper."""
    owner_blob = {"secret": SENTINEL, "executor_address": ADDR, "keeper_log": [f"{D.ROOT}/logs/keeper.log: sent {SENTINEL}"],
                  "wallet": ADDR, "launch_state": "ARMED_PENDING", "file_path": f"{D.ROOT}/state/x.json"}
    gm = {
        "available": True,
        "role": "owner",
        "owner_mainnet_cap_usd": 30_000.0,
        "venue_split_100k": [{"venue_id": "hyperliquid_perp", "execution_status": "LIVE at $30,000 cap", "cap_usd": 30_000.0},
                             {"venue_id": "okx", "execution_status": "PAPER", "share_pct": 10.0}],
        "internal_prop_lab": {"audience": "INTERNAL_OWNER_ONLY", "live_edge_book": copy.deepcopy(owner_blob),
                              "live_launch_hub": copy.deepcopy(owner_blob)},
        "live_edge_book": copy.deepcopy(owner_blob),
        "onchain_mev": copy.deepcopy(owner_blob),
        "bubblemap_alpha": copy.deepcopy(owner_blob),
        "wave25_extraction": {"hyperlend_keeper": copy.deepcopy(owner_blob), "available": True},
        "max_profit_blueprint": copy.deepcopy(owner_blob),
        "live_launch_hub": copy.deepcopy(owner_blob),
        "master_all_stacks": {
            "available": True, "public_metric": 1.5,
            "ambition_tiers": [{"id": "public", "audience": "LP"}, {"id": "internal", "audience": "INTERNAL_OWNER_ONLY", "note": SENTINEL}],
            "repo_strategy_census": {"n": SENTINEL}, "prop_lab_tickets_count": 9, "prop_lab_venues_active": 4,
            "prop_lab_planned_notional_usd": 1e6, "prop_lab_plan_sha16": "deadbeefdeadbeef",
        },
        "forward_tick": {"state_path": f"{D.ROOT}/state/paper/grand_main_stack", "nav_usd": 101_000.0,
                         "nested": {"live_launch_hub": {"x": SENTINEL}, "note": f"wallet {ADDR}"}},
    }
    return {"role": "owner", "default_workspace": "operator", "workspaces": [{"id": "operator", "can_control": True}],
            "panel_modes": ["operator", "investor"], "grand_main_stack": gm, "live_launch_hub": copy.deepcopy(owner_blob),
            "owner_mainnet_cap_usd": 30_000.0}


# ------------------------------------------------------------------------------------------------ for_viewer
def test_for_viewer_cockpit_keeps_no_owner_only_key_anywhere(root):
    obj = _owner_cockpit()
    before = copy.deepcopy(obj)
    v = S.for_viewer("/api/cockpit", obj)
    assert obj == before                                                   # a cached owner answer is never changed
    keys = set(_keys(v))
    for k in (*S.GM_OWNER_ONLY, "cap_usd", "file_path", "state_path", "repo_strategy_census", "prop_lab_tickets_count",
              "prop_lab_venues_active", "prop_lab_planned_notional_usd", "prop_lab_plan_sha16"):
        assert k not in keys, k
    text = json.dumps(v, ensure_ascii=False)
    assert SENTINEL not in text and ADDR not in text and str(D.ROOT) not in text
    assert v["role"] == "viewer" and v["panel_modes"] == ["investor"]
    gm = v["grand_main_stack"]
    assert [t["id"] for t in gm["master_all_stacks"]["ambition_tiers"]] == ["public"]
    assert gm["master_all_stacks"]["public_metric"] == 1.5 and gm["forward_tick"]["nav_usd"] == 101_000.0     # public parts stay
    assert gm["venue_split_100k"][0]["execution_status"] == "PAPER_SHADOW_ONLY (HL live path gated on ARMED)"
    assert gm["forward_tick"]["nested"]["note"] == f"wallet {ADDR[:6]}…{ADDR[-4:]}"


def test_the_strip_names_every_key_the_cockpit_loader_adds_for_the_owner():
    """The loader's out["..."] assignments are its owner-only additions (the shared view is built as one dict literal). A new one must be
    added to server.GM_OWNER_ONLY in the same change, or a viewer could be handed it if the data layer's role check failed open."""
    src = inspect.getsource(A2._load_grand_main_live_cockpit)
    added = set(re.findall(r'\bout\["(\w+)"\]\s*=', src))
    assert added, "the loader no longer assigns out[...]: point this test at where it adds the owner-only keys"
    assert added <= set(S.GM_OWNER_ONLY), sorted(added - set(S.GM_OWNER_ONLY))


def test_the_view_only_cockpit_over_http_keeps_no_owner_only_key(server, root, phones, monkeypatch):
    _, _, vtok = phones
    monkeypatch.setattr(A2, "cockpit", lambda *a, **k: _owner_cockpit())   # as if the data layer failed open for this role
    for hdr in ({"X-APEX-Token": vtok}, {"X-APEX-Token": TOKEN, "X-APEX-View-As": "viewer"}):
        code, body, _ = _req(server, "/api/cockpit", headers=hdr)
        assert code == 200
        v = json.loads(body)
        assert not set(_keys(v)) & set(S.GM_OWNER_ONLY)
        assert SENTINEL not in body.decode("utf-8") and ADDR not in body.decode("utf-8")
    code, body, _ = _req(server, "/api/cockpit", headers={"X-APEX-Token": TOKEN})
    assert code == 200 and "live_launch_hub" in json.loads(body)["grand_main_stack"]          # the owner's own answer is untouched


# ------------------------------------------------------------------------------------------------ /export/monthly_lp_pack.csv
@pytest.fixture()
def fake_lp(monkeypatch):
    calls = []
    rows = [{"section": "SUMMARY", "item": "=HYPERLINK(\"http://x\",\"y\")", "value": "-3.50", "note": "+1+1"},
            {"section": "RISK", "item": "@SUM(A1)", "value": "\tcmd", "note": "-cmd|' /C calc'!A0", "=evil_column": "\rx"}]
    lp = types.ModuleType("apex.app.lp_monthly_report")
    lp.build_monthly_lp_csv_rows = lambda root=None: calls.append(("csv", root)) or copy.deepcopy(rows)
    lp.render_monthly_lp_html = lambda root=None: calls.append(("html", root)) or "<!doctype html><title>LP</title>"
    monkeypatch.setitem(sys.modules, "apex.app.lp_monthly_report", lp)
    monkeypatch.setattr(app_pkg, "lp_monthly_report", lp, raising=False)
    return calls


def test_the_lp_csv_pack_is_refused_to_a_view_only_link_and_the_investor_preview(server, root, phones, fake_lp):
    _, _, vtok = phones
    assert _req(server, "/export/monthly_lp_pack.csv")[0] == 401
    for hdr, path in (({"X-APEX-Token": vtok}, "/export/monthly_lp_pack.csv"),
                      ({"Cookie": f"{S.COOKIE}={vtok}"}, "/export/monthly_lp_pack.csv"),
                      ({"X-APEX-Token": TOKEN, "X-APEX-View-As": "viewer"}, "/export/monthly_lp_pack.csv"),
                      ({"X-APEX-Token": TOKEN}, "/export/monthly_lp_pack.csv?preview=investor"),
                      ({"X-APEX-Token": vtok, "X-APEX-View-As": "owner"}, "/export/monthly_lp_pack.csv")):    # never escalates
        code, body, _ = _req(server, path, headers=hdr)
        assert code == 403 and body == b"view-only link", (hdr, path, code)
    assert fake_lp == []                                                    # refused before the rows are built


def test_the_owners_lp_csv_pack_is_formula_safe_in_every_cell_and_the_header(server, root, fake_lp):
    code, body, headers = _req(server, "/export/monthly_lp_pack.csv", headers={"X-APEX-Token": TOKEN})
    assert code == 200 and fake_lp == [("csv", D.ROOT)]
    assert headers["Content-Type"].startswith("text/csv") and "attachment" in headers["Content-Disposition"]
    table = list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
    assert table[0] == ["section", "item", "value", "note", "'=evil_column"]
    for row in table:
        for cell in row:
            assert not cell or cell[0] not in S._CSV_FORMULA_PREFIXES or re.fullmatch(r"-?\d+(\.\d+)?", cell), (cell, row)
    assert table[1][2] == "-3.50"                                           # a plain number stays a number
    assert table[1][1].startswith("'=") and table[2][1] == "'@SUM(A1)" and table[2][4] == "'\rx"
    assert len(table) == 3 and table[1][4] == ""                            # a column one row lacks is empty, not a 500


# ------------------------------------------------------------------------------------------------ /reports/monthly_lp.html
def test_the_lp_statement_needs_a_link_and_is_open_to_a_view_only_one(server, root, phones, fake_lp):
    _, _, vtok = phones
    assert _req(server, "/reports/monthly_lp.html")[0] == 401
    code, body, _ = _req(server, "/reports/monthly_lp.html", headers={"Cookie": f"{S.COOKIE}={vtok}"})
    assert code == 200 and body.startswith(b"<!doctype html>") and fake_lp == [("html", D.ROOT)]


def test_the_lp_statement_renders_the_viewers_cockpit_and_no_owner_only_part(root, monkeypatch):
    LP = pytest.importorskip("apex.app.lp_monthly_report")                 # Lane A module: present once that change is merged
    seen = []

    def loader(base, role="owner", **kw):
        seen.append(role)
        gm = _owner_cockpit()["grand_main_stack"]                          # what a fail-open loader would hand back
        gm["independent_multi_stack"] = {"stacks": [{"code": "S1", "name": "Carry", "venues": ["hyperliquid"], "status": "PAPER"}]}
        return gm

    monkeypatch.setattr(A2, "_load_grand_main_live_cockpit", loader)
    html = LP.render_monthly_lp_html(root)
    rows = LP.build_monthly_lp_csv_rows(root)
    assert seen == ["viewer", "viewer"]
    text = html + json.dumps(rows, default=str)
    assert SENTINEL not in text and ADDR not in text and "Carry" in html


# ------------------------------------------------------------------------------------------------ POST /api/pods/control
@pytest.fixture()
def fake_pods(monkeypatch):
    calls = []
    pg = types.ModuleType("apex.fund.pod_governance")

    def update_pod_control(state_dir, **kw):
        calls.append((state_dir, kw))
        if kw.get("stack_id") == "BAD":
            raise ValueError("unknown stack")
        return {"ok": True, "stack_id": kw.get("stack_id"), "gate_profile": kw.get("gate_profile"), "after": {"halted": kw.get("halted")}}

    pg.update_pod_control = update_pod_control
    monkeypatch.setitem(sys.modules, "apex.fund.pod_governance", pg)
    monkeypatch.setattr(fund_pkg, "pod_governance", pg, raising=False)
    return calls


def test_pods_control_refuses_a_view_only_link_and_the_investor_preview(server, root, phones, fake_pods):
    _, _, vtok = phones
    body = {"stack_id": "S1", "halted": True}
    js = {"Content-Type": "application/json"}
    code, out, _ = _req(server, "/api/pods/control", "POST", body, {**js, "X-APEX-Token": vtok})
    assert code == 403 and json.loads(out)["ok"] is False
    code, out, _ = _req(server, "/api/pods/control", "POST", body, {**js, "X-APEX-Token": vtok, "X-APEX-View-As": "owner"})
    assert code == 403
    code, out, _ = _req(server, "/api/pods/control", "POST", body, {**js, "X-APEX-Token": TOKEN, "X-APEX-View-As": "viewer"})
    assert code == 403 and json.loads(out) == {"ok": False, "error": "Investor preview mode is read-only."}
    assert _req(server, "/api/pods/control", "POST", body, js)[0] == 401
    assert fake_pods == []                                                  # nothing reached the pod module
    actions = [e.get("action") for e in C.audit_tail(10)]
    assert "view_only.refused" in actions and "investor_preview.refused" in actions and "pod.control" not in actions


def test_pods_control_works_for_the_owner_and_audits(server, root, fake_pods):
    js = {"Content-Type": "application/json", "X-APEX-Token": TOKEN}
    code, out, _ = _req(server, "/api/pods/control", "POST", {"stack_id": "S1", "halted": True, "reason": "test"}, js)
    assert code == 200 and json.loads(out)["stack_id"] == "S1"
    assert fake_pods[0][0] == D.ROOT / "state" / "paper" / "grand_main_stack"
    assert fake_pods[0][1]["halted"] is True and fake_pods[0][1]["scale"] is None and fake_pods[0][1]["reason"] == "test"
    code, out, _ = _req(server, "/api/pods/control", "POST", {"stack_id": "BAD"}, js)
    assert code == 400 and json.loads(out) == {"ok": False, "error": "unknown stack"}
    tail = [e for e in C.audit_tail(10) if e.get("action") == "pod.control"]
    assert [e.get("ok") for e in tail] == [False, True]                    # newest first: the refused BAD, then the S1 halt


# ------------------------------------------------------------------------------------------------ red-team #2: the kill switch under a slowloris
import socket as _socket
import threading as _threading
import time as _time

HALT = {"action": "runner.halt", "params": {"target": "paper", "value": True}}
FLATTEN = {"action": "runner.flatten", "params": {"target": "paper", "value": True, "confirm": "FLATTEN paper"}}
OWNER_POST = {"X-APEX-Token": TOKEN, "Content-Type": "application/json"}


def _wait(pred, s=5.0):
    end = _time.monotonic() + s
    while _time.monotonic() < end:
        if pred():
            return True
        _time.sleep(0.01)
    return pred()


def _open(srv, head: bytes, n: int):
    socks = []
    for _ in range(n):
        s = _socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        s.sendall(head)
        socks.append(s)
    return socks


def _cut(s, wait: float = 0.5) -> bool:
    """The server closed this connection (end of stream or reset), rather than keeping it waiting."""
    try:
        s.settimeout(wait)
        return s.recv(4096) == b""
    except TimeoutError:
        return False
    except OSError:
        return True


def test_owner_halt_and_flatten_get_through_when_every_slot_is_held_by_unfinished_headers(server):
    extra = S.KILL_SWITCH_OVERFLOW
    head = b"GET /api/ping HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nX-Slow: " % server.port   # never ends its headers
    prev_preauth = server.preauth_s
    server.preauth_s = 30.0
    drip = []
    try:
        for i in range(S.MAX_CONCURRENT_REQUESTS):
            drip.extend(_open(server, head, 1))
            assert _wait(lambda target=i + 1: len(server._conns) == target)
        for k in range(extra):
            drip.extend(_open(server, head, 1))
            assert _wait(lambda sock=drip[k]: _cut(sock, 0.05))          # more than the slots: the oldest unfinished ones were cut
        assert _wait(lambda: _cut(drip[extra - 1], 0.05))
        assert all(_cut(s) for s in drip[:extra]) and not any(_cut(s, 0.05) for s in drip[extra:extra + 4])
        assert len(server._conns) == S.MAX_CONCURRENT_REQUESTS and all(c.pre for c in server._conns.values())
        assert not server._req_sem.acquire(blocking=False)               # really full, every slot on unfinished headers
        code, out, _ = _req(server, "/api/control", "POST", HALT, OWNER_POST)
        assert code == 200 and json.loads(out)["ok"] and (D.EXEC / "paper" / "HALT").exists()
        code, out, _ = _req(server, "/api/control", "POST", FLATTEN, OWNER_POST)
        assert code == 200 and json.loads(out)["ok"] and (D.EXEC / "paper" / "FLATTEN").exists()
        assert _cut(drip[extra])                                        # the owner's request cut the next oldest to get in
    finally:
        server.preauth_s = prev_preauth
        for s in drip:
            s.close()


def test_a_header_drip_past_the_deadline_loses_its_slot(root):
    srv = S.App(("127.0.0.1", 0), TOKEN, max_concurrent=2, owner_reserved=1, kill_overflow=1, preauth_s=0.2)
    th = _threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    drip = _open(srv, b"GET / HTTP/1.1\r\n", 1)
    try:
        assert _wait(lambda: len(srv._conns) == 1)
        _time.sleep(0.3)
        assert _req(srv, "/api/ping")[0] == 200                         # the next connection reaps the stale one
        assert _cut(drip[0]) and _wait(lambda: len(srv._conns) == 0)
    finally:
        drip[0].close()
        srv.shutdown()
        srv.server_close()


def test_non_owners_never_take_the_owner_slots_and_the_overflow_answers_risk_reductions_only(root, phones):
    _, _, vtok = phones
    srv = S.App(("127.0.0.1", 0), TOKEN, max_concurrent=4, owner_reserved=2, kill_overflow=1)
    release = _threading.Event()
    srv.routes["/api/_slow_test"] = lambda _q: (release.wait(timeout=10), {"ok": True})[1]
    th = _threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    th.start()
    held = lambda: sum(1 for c in list(srv._conns.values()) if not c.pre)
    # two requests without the owner's token, headers in, body never sent: they hold both shared slots
    body_drip = _open(srv, b"POST /api/control HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\n"
                           b"Content-Length: 100\r\n\r\n" % srv.port, 2)
    slow = []
    def r(k, *a, **kw):                                                  # each answer's slot is back before the next connects
        assert _wait(lambda: len(srv._conns) == k)
        return _req(srv, *a, **kw)
    try:
        assert _wait(lambda: held() == 2)
        code, body, _ = r(2, "/api/testnet", headers={"X-APEX-Token": vtok})
        assert code == 503 and S.BUSY in body                            # a team link may not use an owner slot
        assert r(2, "/api/ping")[0] == 503
        assert r(2, "/api/ping", headers={"X-APEX-Token": TOKEN})[0] == 200                       # the owner's are free
        assert r(2, "/api/testnet", headers={"Cookie": f"{S.COOKIE}={TOKEN}", "X-APEX-Token": TOKEN})[0] == 200
        assert _wait(lambda: len(srv._conns) == 2)
        for _ in range(2):                                               # the owner's own slow pages take the reserved two
            t = _threading.Thread(target=lambda: _req(srv, "/api/_slow_test", headers={"X-APEX-Token": TOKEN}), daemon=True)
            t.start()
            slow.append(t)
        assert _wait(lambda: held() == 4)
        assert r(4, "/api/ping", headers={"X-APEX-Token": TOKEN})[0] == 503                       # overflow: not a risk reduction
        unhalt = {"action": "runner.halt", "params": {"target": "paper", "value": False}}
        code, out, _ = r(4, "/api/control", "POST", unhalt, OWNER_POST)
        assert code == 503 and json.loads(out)["ok"] is False
        assert r(4, "/api/control", "POST", HALT, {"X-APEX-Token": vtok, "Content-Type": "application/json"})[0] == 503
        assert not (D.EXEC / "paper" / "HALT").exists()                  # nothing a team link or a busy server did changed anything
        code, out, _ = r(4, "/api/control", "POST", HALT, OWNER_POST)
        assert code == 200 and json.loads(out)["ok"] and (D.EXEC / "paper" / "HALT").exists()
        code, out, _ = r(4, "/api/control", "POST", FLATTEN, OWNER_POST)
        assert code == 200 and json.loads(out)["ok"] and (D.EXEC / "paper" / "FLATTEN").exists()
    finally:
        release.set()
        for s in body_drip:
            s.close()
        for t in slow:
            t.join(timeout=5)
        srv.shutdown()
        srv.server_close()
    assert _wait(lambda: not srv._conns)                                 # every slot came back
    for sem, n in ((srv._req_sem, 4), (srv._shared_sem, 2), (srv._kill_sem, 1)):
        assert all(sem.acquire(blocking=False) for _ in range(n)) and not sem.acquire(blocking=False)


def test_risk_reduction_names_only_switching_halt_flatten_on_or_disarming():
    assert S._risk_reduction("mainnet.disarm", {})
    for a in S.RISK_REDUCTIONS:
        assert S._risk_reduction(a, {"value": True})
        assert not S._risk_reduction(a, {"value": False}) and not S._risk_reduction(a, {"value": "true"})
    assert not S._risk_reduction("mainnet.arm", {"value": True}) and not S._risk_reduction("runner.halt", [True])


# ------------------------------------------------------------------------------------------------ red-team #6: a team link keeps the owner's session
def test_a_team_link_opened_in_the_owners_browser_keeps_the_owner_cookie(server, phones):
    _, _, vtok = phones
    owner_ck = {"Cookie": f"{S.COOKIE}={TOKEN}"}
    for path, where in (("/?t=", "/?preview=investor"), ("/v2/?t=", "/v2/?preview=investor"),
                        ("/?classic=1&t=", "/?preview=investor")):              # W63 E2: the preview lives in the unified terminal
        code, _, h = _req(server, path + vtok, headers=owner_ck)
        assert code == 303 and h.get("Set-Cookie") is None and h["Location"] == where
    code, body, _ = _req(server, "/?preview=investor", headers=owner_ck)       # the read-only view of that link, the owner's cookie kept
    assert code == 200 and b'<meta name="apex-preview" content="investor">' in body and b'<meta name="apex-role" content="owner">' in body
    code, out, _ = _req(server, "/api/control", "POST", HALT, {**owner_ck, **OWNER_POST})
    assert code == 200 and json.loads(out)["ok"]                                # the kill switch still works in that browser
    assert any(e.get("action") == "viewer_link.owner_session_kept" for e in C.audit_tail(50))
    code, _, h = _req(server, "/?t=" + vtok)                                     # a fresh browser still takes the team link
    assert code == 303 and h["Set-Cookie"].startswith(f"{S.COOKIE}={vtok};")
    code, _, h = _req(server, "/?t=" + vtok, headers={"Cookie": f"{S.COOKIE}=stale" + "x" * 36})
    assert code == 303 and h["Set-Cookie"].startswith(f"{S.COOKIE}={vtok};")      # a dead cookie is no owner session
    code, _, h = _req(server, "/?t=" + TOKEN, headers={"Cookie": f"{S.COOKIE}={vtok}"})
    assert code == 303 and h["Set-Cookie"].startswith(f"{S.COOKIE}={TOKEN};")     # the owner's link still replaces a team cookie


def test_team_links_stay_view_only_after_the_hardening(server, phones):
    _, _, vtok = phones
    vh = {"X-APEX-Token": vtok, "Cookie": f"{S.COOKIE}={vtok}"}
    for path in S.OWNER_ONLY:
        assert _req(server, path, headers=vh)[0] == 403, path
    for body in (HALT, FLATTEN, {"action": "mainnet.disarm", "params": {}}):
        assert _req(server, "/api/control", "POST", body, {**vh, "Content-Type": "application/json"})[0] == 403
    assert not (D.EXEC / "paper" / "HALT").exists() and not (D.EXEC / "paper" / "FLATTEN").exists()


# ------------------------------------------------------------------------------------------------ red-team #7: Tailscale-User-Login is a claim on loopback
def _handler(host: str, login: str):
    h = S.Handler.__new__(S.Handler)
    h.client_address = ("127.0.0.1", 50000)
    h.server = types.SimpleNamespace(port=8765)
    h.headers = {"Host": host, "Tailscale-User-Login": login}
    return h


def test_who_trusts_the_tailscale_login_only_under_the_tailnet_name(monkeypatch):
    monkeypatch.setattr(S.R, "hosts", lambda: ["apex-pc.tailtest.ts.net"])
    assert _handler("apex-pc.tailtest.ts.net", "boss@example.com")._who() == "127.0.0.1 boss@example.com"
    assert _handler("127.0.0.1:8765", "boss@example.com")._who() == "127.0.0.1 unverified:boss@example.com"
    assert _handler("localhost:8765", "boss@example.com")._who() == "127.0.0.1 unverified:boss@example.com"
    assert _handler("evil.example", "boss@example.com")._who() == "127.0.0.1 unverified:boss@example.com"
    forged = _handler("127.0.0.1:8765", 'x"}\n{"action":"mainnet.arm","ok":true')._who()
    assert "\n" not in forged and '"' not in forged and forged.startswith("127.0.0.1 unverified:")
    assert _handler("127.0.0.1:8765", "")._who() == "127.0.0.1"


def test_a_spoofed_tailscale_login_on_a_direct_call_is_audited_as_unverified(server):
    code, _, _ = _req(server, "/api/control", "POST", HALT, {**OWNER_POST, "Tailscale-User-Login": "ceo@corp.example"})
    assert code == 200
    e = next(e for e in C.audit_tail(20) if e.get("action") == "runner.halt")
    assert e["client"] == "127.0.0.1 unverified:ceo@corp.example"
