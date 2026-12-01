"""Control Center: access, controls and readers, on temporary state folders only. Nothing here touches the real state/ or the network."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from apex.app import controls as C
from apex.app import data as D
from apex.app import server as S

TOKEN = "t" * 40


@pytest.fixture()
def root(tmp_path, monkeypatch):
    """A miniature checkout: two runners (one with a testnet copy), the testnet folder and the two command-inbox books."""
    st = tmp_path / "state"
    for r in ("stack_max", "paper"):
        d = st / "hl_core_exec" / r
        d.mkdir(parents=True)
        (d / "last_run.json").write_text(json.dumps({"ran": "2026-11-16T02:00:00", "status": "traded", "margin_use": 0.5}))
        (d / "risk.json").write_text(json.dumps({"peak": 10100, "day": "2026-11-16", "day_start": 10000}))
        (d / "journal.jsonl").write_text("\n".join(json.dumps({"ran": f"2026-11-1{i}T02:00:00", "equity": 10000 + 10 * i, "status": "traded", "orders": [], "fills": []}) for i in range(5)) + "\n")
        (d / "paper_venue.json").write_text(json.dumps({"equity": 10040, "qty": {"BTC": -0.01, "ETH": 1.0}, "px": {"BTC": 60000, "ETH": 2000}}))
    tn = st / "hl_core_exec" / "stack_max" / "testnet"
    tn.mkdir()
    (tn / "journal.jsonl").write_text(json.dumps({"ran": "2026-11-15T21:00:00", "equity": 1000, "status": "traded", "marks": {"testnet": {"SOL": 70}}}) + "\n")
    (tn / "owned.json").write_text(json.dumps({"perp": {"SOL": 2.0}, "at": "2026-11-16T01:20:00"}))
    (st / "testnet").mkdir()
    (st / "testnet" / "runner.txt").write_text("stack_max\n")
    (st / "testnet" / "gear.txt").write_text("2\n")
    (st / "testnet" / "run.ps1").write_text('$env:HL_TESTNET_KEY = "0x' + "ab" * 32 + '"\n')
    for b in ("fund", "crypto_book"):
        (st / b / "control" / "commands" / "done").mkdir(parents=True)
    monkeypatch.setattr(D, "ROOT", tmp_path)
    monkeypatch.setattr(D, "STATE", st)
    monkeypatch.setattr(D, "EXEC", st / "hl_core_exec")
    monkeypatch.setattr(D, "TESTNET", st / "testnet")
    monkeypatch.setattr(D, "APP", st / "app")
    monkeypatch.setattr(D, "BOOKS", {"fund": st / "fund", "crypto_book": st / "crypto_book"})
    monkeypatch.setattr(C, "AUDIT", st / "app" / "audit.jsonl")
    monkeypatch.setattr(C, "JOBS_DIR", st / "app" / "jobs")
    monkeypatch.setattr(D, "CACHE", D.Cache())
    return tmp_path


# ------------------------------------------------------------------------------------------------ controls
def test_halt_and_flatten_write_and_remove_the_runner_flags(root):
    d = root / "state" / "hl_core_exec" / "stack_max"
    assert C.execute("runner.halt", {"target": "stack_max", "value": True})["ok"]
    assert (d / "HALT").exists()
    assert C.execute("runner.halt", {"target": "stack_max", "value": False})["ok"]
    assert not (d / "HALT").exists()
    assert C.execute("runner.flatten", {"target": "stack_max/testnet", "value": True, "confirm": "FLATTEN stack_max/testnet"})["ok"]
    assert (d / "testnet" / "FLATTEN").exists()


def test_flatten_needs_its_phrase_and_the_refusal_is_logged(root):
    res = C.execute("runner.flatten", {"target": "stack_max", "value": True, "confirm": "yes"})
    assert not res["ok"] and res["need_confirm"] == "FLATTEN stack_max"
    assert not (root / "state" / "hl_core_exec" / "stack_max" / "FLATTEN").exists()
    last = C.audit_tail(1)[0]
    assert last["action"] == "runner.flatten" and last["ok"] is False and "confirm" not in last["params"]


@pytest.mark.parametrize("target", ["../../etc", "stack_max/../paper", "stack_max/shadow", "nope", ""])
def test_runner_targets_outside_the_known_folders_are_refused(root, target):
    res = C.execute("runner.halt", {"target": target, "value": True})
    assert not res["ok"]
    assert not list(root.rglob("HALT"))


def test_flags_need_a_real_boolean(root):
    assert not C.execute("runner.halt", {"target": "paper", "value": "true"})["ok"]


@pytest.mark.parametrize("gear,ok", [(1, True), (2.5, True), (5, True), (0.5, False), (5.5, False), ("nan", False), ("x", False), (None, False)])
def test_gear_stays_inside_what_the_copy_accepts(root, gear, ok):
    res = C.execute("testnet.gear", {"value": gear})
    assert res["ok"] is ok
    assert (root / "state" / "testnet" / "gear.txt").read_text().strip() == (f"{float(gear):g}" if ok else "2")


def test_runner_switch_backs_up_the_old_choice_and_refuses_unknown_runners(root):
    assert not C.execute("testnet.runner", {"value": "mainnet", "confirm": "SWITCH mainnet"})["ok"]
    assert not C.execute("testnet.runner", {"value": "stack_c"})["ok"]             # no phrase
    assert C.execute("testnet.runner", {"value": "stack_c", "confirm": "SWITCH stack_c"})["ok"]
    t = root / "state" / "testnet"
    assert (t / "runner.txt").read_text().strip() == "stack_c"
    assert [p.read_text().strip() for p in t.glob("runner.txt.bak_*")] == ["stack_max"]


def test_force_restart_and_cancel(root):
    t = root / "state" / "testnet"
    assert C.execute("testnet.force", {})["ok"] and (t / "FORCE").exists()
    assert C.execute("testnet.restart", {})["ok"] and (t / "RESTART").exists()
    assert C.execute("testnet.cancel_flag", {"value": "FORCE"})["ok"] and not (t / "FORCE").exists()
    assert not C.execute("testnet.cancel_flag", {"value": "gear.txt"})["ok"]


def test_clearing_a_refusal_keeps_its_reason(root):
    ref = root / "state" / "hl_core_exec" / "stack_max" / "testnet" / "REFUSED"
    assert not C.execute("testnet.clear_refused", {"target": "stack_max", "confirm": "CLEAR stack_max"})["ok"]   # nothing to clear
    ref.write_text("2026-11-16 account is not what this runner left\n")
    res = C.execute("testnet.clear_refused", {"target": "stack_max", "confirm": "CLEAR stack_max"})
    assert res["ok"] and not ref.exists()
    kept = list(ref.parent.glob("REFUSED.cleared_*"))
    assert len(kept) == 1 and "not what this runner left" in kept[0].read_text()


def test_book_commands_are_validated_then_dropped_in_the_inbox(root):
    inbox = root / "state" / "fund" / "control" / "commands"
    assert C.execute("book.command", {"target": "fund", "value": {"cmd": "size_multiplier", "value": 0.5}})["ok"]
    assert C.execute("book.command", {"target": "crypto_book", "value": {"cmd": "disable_strategy", "strategy": "xs_mom"}})["ok"]
    for bad in ({"cmd": "set", "key": "risk_pct", "value": 1}, {"cmd": "kill"}, {"cmd": "size_multiplier", "value": 3},
                {"cmd": "disable_strategy", "strategy": "x"}, {"cmd": "circuit_level", "level": 9}, {"cmd": "disable_symbol", "symbol": "a b/../"}):
        assert not C.execute("book.command", {"target": "fund", "value": bad})["ok"], bad
    assert not C.execute("book.command", {"target": "desk", "value": {"cmd": "pause"}})["ok"]
    assert not C.execute("book.command", {"target": "fund", "value": {"cmd": "flatten_all"}})["ok"]           # phrase missing
    files = sorted(inbox.glob("*.json"))
    assert [json.loads(f.read_text()) for f in files] == [{"cmd": "size_multiplier", "value": 0.5}]
    assert not list(inbox.glob("*.tmp"))


def test_the_inbox_command_is_understood_by_the_runner_control(root):
    from types import SimpleNamespace
    from apex.live.control import Control
    C.execute("book.command", {"target": "fund", "value": {"cmd": "pause"}})
    C.execute("book.command", {"target": "fund", "value": {"cmd": "circuit_level", "level": 2}})
    ctl = Control(root / "state" / "fund" / "control", SimpleNamespace())
    done = ctl.poll_inbox()
    assert all(r["ok"] for r in done) and ctl.state.paused and ctl.state.level == 2


def test_commands_sent_in_one_second_run_in_the_order_sent(root):
    from types import SimpleNamespace
    from apex.live.control import Control
    for c in ({"cmd": "pause"}, {"cmd": "resume"}, {"cmd": "size_multiplier", "value": 0.25}, {"cmd": "size_multiplier", "value": 1.5},
              {"cmd": "disable_strategy", "strategy": "xs_mom"}, {"cmd": "enable_strategy", "strategy": "xs_mom"}) * 5:
        assert C.execute("book.command", {"target": "crypto_book", "value": c})["ok"]
    ctl = Control(root / "state" / "crypto_book" / "control", SimpleNamespace())
    assert len(ctl.poll_inbox()) == 30
    assert not ctl.state.paused and ctl.state.size_multiplier == 1.5 and not ctl.state.disabled_strategies


def test_unknown_actions_and_jobs_are_refused(root):
    assert not C.execute("shell", {"cmd": "rm -rf /"})["ok"]
    assert not C.execute("job.run", {"target": "anything"})["ok"]


# ------------------------------------------------------------------------------------------------ readers
def test_readers_build_from_the_files_the_system_writes(root):
    s = D.runner_summary("stack_max")
    assert s["equity"] == 10040 and s["curve"][0][1] == 10000 and s["flags"] == {"HALT": False, "FLATTEN": False, "REFUSED": False}
    det = D.runner_detail("stack_max")
    assert {p["coin"] for p in det["positions"]} == {"BTC", "ETH"}
    assert det["exposure"]["gross"] == pytest.approx(2600)
    tn = D.runner_detail("stack_max/testnet")
    assert tn["positions"][0]["coin"] == "SOL" and tn["positions"][0]["notional"] == pytest.approx(140)
    t = D.testnet()
    assert t["runner"] == "stack_max" and t["gear"] == 2.0 and t["configured"] is True


def test_the_testnet_key_never_reaches_any_reader(root):
    t = json.dumps(D.testnet(), default=str)
    assert "abab" not in t
    assert all("run.ps1" not in x["name"] for x in D.logs_list())
    with pytest.raises(KeyError):
        D.log_tail("state/testnet/run.ps1")


@pytest.mark.parametrize("name", ["../etc/passwd", "state/testnet/run.ps1", "/etc/passwd", "logs/../state/testnet/run.ps1"])
def test_logs_and_docs_are_whitelisted(root, name):
    with pytest.raises(KeyError):
        D.log_tail(name)
    with pytest.raises(KeyError):
        D.doc(name)


def test_redaction():
    line = 'HL_TESTNET_KEY="0x' + "1f" * 32 + '" and sk-abcdefghijklmnopqrstu'
    out = D.redact(line)
    assert "1f1f1f" not in out and "abcdefghijk" not in out
    assert D.redact("address 0x4638364eb43798ce22d9179580cbf83290f1f9c3 stays") .endswith("f9c3 stays")


def test_health_blocks_group_hl_status_lines():
    blocks = D.health_blocks(["Runner stack: last traded 1 h ago", "  cash: idle", "Tape lab: 10 days", "Paper scoring: ran"])
    assert [b["group"] for b in blocks] == ["runner", "tape", "books"] and blocks[0]["detail"] == ["cash: idle"]


# ------------------------------------------------------------------------------------------------ the server
@pytest.fixture()
def server(root):
    srv = S.App(("127.0.0.1", 0), TOKEN)
    srv.port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _req(srv, path, method="GET", body=None, headers=None):
    h = {"Host": f"127.0.0.1:{srv.port}", **(headers or {})}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{srv.port}{path}", data=data, method=method, headers=h)
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=5) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def test_api_needs_the_token_and_the_local_host_name(server):
    assert _req(server, "/api/testnet")[0] == 401
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": "wrong" * 8})[0] == 401
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": TOKEN})[0] == 200
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": TOKEN, "Host": "evil.example"})[0] == 421
    assert _req(server, "/")[0] == 401


def test_the_launcher_link_sets_a_strict_cookie(server):
    code, _, h = _req(server, "/?t=" + TOKEN)
    assert code == 303 and "HttpOnly" in h["Set-Cookie"] and "SameSite=Strict" in h["Set-Cookie"]
    code, body, _ = _req(server, "/", headers={"Cookie": f"{S.COOKIE}={TOKEN}"})
    assert code == 200 and TOKEN.encode() in body


def test_controls_refuse_cross_site_posts_even_with_the_cookie(server):
    body = {"action": "runner.halt", "params": {"target": "paper", "value": True}}
    ck = {"Cookie": f"{S.COOKIE}={TOKEN}", "Content-Type": "application/json"}
    assert _req(server, "/api/control", "POST", body, ck)[0] == 401
    assert _req(server, "/api/control", "POST", body, {**ck, "X-APEX-Token": TOKEN, "Origin": "https://evil.example"})[0] == 403
    assert _req(server, "/api/control", "POST", body, {"X-APEX-Token": TOKEN, "Content-Type": "text/plain"})[0] == 415
    code, out, _ = _req(server, "/api/control", "POST", body, {"X-APEX-Token": TOKEN, "Content-Type": "application/json"})
    assert code == 200 and json.loads(out)["ok"]
    assert (D.EXEC / "paper" / "HALT").exists()


def test_static_files_cannot_escape_their_folder(server):
    assert _req(server, "/static/../server.py")[0] == 404
    assert _req(server, "/static/%2e%2e/server.py")[0] == 404
    assert _req(server, "/static/app.js")[0] == 200


def test_phones_get_small_cached_files_and_the_shell_worker(server):
    """Phones were slow: 280 KB uncompressed on every visit. Versioned files are gzipped and kept; the shell worker is served from the root."""
    code, body, h = _req(server, "/static/app.js?v=1", headers={"Accept-Encoding": "gzip"})
    assert code == 200 and h["Content-Encoding"] == "gzip" and "immutable" in h["Cache-Control"]
    import gzip
    assert b"pages" in gzip.decompress(body)
    code, body, h = _req(server, "/sw.js")
    assert code == 200 and h["Service-Worker-Allowed"] == "/" and h["Cache-Control"] == "no-cache" and b"apex-shell" in body


def test_the_track_record_pack_is_served_to_the_owner_only_and_nothing_else_in_state_app(server, root, phones):
    R, v, tok = phones
    ck = {"Cookie": f"{S.COOKIE}={TOKEN}"}
    assert _req(server, "/track_record.html")[0] == 401
    assert _req(server, "/track_record.html", headers=ck)[0] == 404                       # not built yet
    (root / "state" / "app").mkdir(parents=True, exist_ok=True)
    (root / "state" / "app" / "track_record.html").write_text("<!DOCTYPE html><p>pack</p>", encoding="utf-8")
    (root / "state" / "app" / "token").write_text(TOKEN, encoding="utf-8")
    code, body, h = _req(server, "/track_record.html", headers=ck)
    assert code == 200 and b"pack" in body and h["Content-Type"].startswith("text/html")
    assert _req(server, "/track_record.html", headers={"X-APEX-Token": TOKEN})[0] == 200
    assert _req(server, "/track_record.html", headers={"Cookie": f"{S.COOKIE}={tok}"})[0] == 403      # a team link: no
    for p in ("/token", "/state/app/token", "/track_record.json", "/track_record.html/../token", "/static/../../../state/app/token"):
        code, body, _ = _req(server, p, headers=ck)
        assert code == 404 and TOKEN.encode() not in body
    assert "track_record" in C.JOBS and C.JOBS["track_record"]["level"] == C.SAFE


def test_a_fee_watch_market_is_cleared_only_when_no_book_trades_it(root, monkeypatch):
    g = root / "state" / "fund" / "hl_shadow" / "growth_seen.json"
    g.parent.mkdir(parents=True, exist_ok=True)
    g.write_text(json.dumps({"on": ["io:PRL", "xyz:GOLD", "io:NVDA", "xyz:NVDA"], "lost": ["io:PRL", "xyz:GOLD", "io:NVDA"]}))
    (g.parent / "xyz_summary.json").write_text(json.dumps({"ran": "x", "growth_lost": ["io:PRL", "xyz:GOLD", "io:NVDA"]}))
    monkeypatch.setattr(D, "GROWTH", g)
    rows = {r["market"]: r for r in D.growth_lost()}
    assert not rows["io:PRL"]["used_by_books"] and rows["xyz:GOLD"]["used_by_books"] and rows["io:NVDA"]["used_by_books"]
    assert not C.execute("alert.ack_growth", {"target": "xyz:GOLD"})["ok"]          # an xyz book market stays
    assert not C.execute("alert.ack_growth", {"target": "io:NVDA"})["ok"]           # paired with xyz:NVDA in twin_gap/dex_gap
    assert C.execute("alert.ack_growth", {"target": "io:PRL"})["ok"]
    seen = json.loads(g.read_text())
    assert seen["lost"] == ["xyz:GOLD", "io:NVDA"] and "io:PRL" not in seen["on"] and "io:PRL" in seen["acknowledged"]
    assert json.loads((g.parent / "xyz_summary.json").read_text())["growth_lost"] == ["xyz:GOLD", "io:NVDA"]
    assert not C.execute("alert.ack_growth", {"target": "io:PRL"})["ok"]            # already cleared


def test_the_last_fund_tick_reads_as_one_plain_line_per_step():
    lines = [
        "old step \"x\"",
        "--- 2026-11-16T04:06:31+00:00 fund tick",
        'stack_all_limits {"status": "watched", "trigger": null, "failed": null, "equity": null, "hedge_gap": null, "reason": null}',
        '{"approved": true, "reason": "ok", "orders": 3, "failed": 0, "equity": 101993.04}',
        'hl_xyz "not_due"',
        'stack_all {"status": "traded", "trigger": "sleeves", "failed": 0, "equity": 10000.0, "hedge_gap": -0.0, "reason": "ok"}',
        'ledger "{\\"seq\\": 188, \\"status\\": \\"written\\", \\"equity\\": {\\"a\\": 1}, \\"anchors\\": {\\"digicert\\": \\"ok\\", \\"bob\\": \\"down\\"}}"',
        'estate {"ran": "2026-11-16T04:17:41", "bars": 7184, "rules": {"superatr',          # cut by the log
        'statarb {"xa_pairs": "COLLECTING", "twin_gated": "COLLECTING"}',
        'hl_health ["stack_all testnet copy\'s latest cycle had 1 failed orders"]',
        'xyz_orb {"error": "boom"}',
    ]
    t = D.last_tick_steps(lines)
    assert t["at"] == "2026-11-16T04:06:31+00:00"
    s = {x["step"]: x for x in t["steps"]}
    assert "old" not in s
    assert s["stack_all_limits"]["label"] == "stack_all limits" and s["stack_all_limits"]["level"] == "muted"
    assert s["fund"]["summary"].startswith("3 orders, 0 failed") and s["fund"]["level"] == "ok"
    assert s["hl_xyz"]["summary"] == "not due this hour"
    assert "equity $10,000.00" in s["stack_all"]["summary"] and s["stack_all"]["label"] == "stack_all runner"
    assert "anchors not ok: bob" in s["ledger"]["summary"] and s["ledger"]["level"] == "warn"
    assert s["estate"]["summary"] == "ran 04:17 UTC"
    assert s["statarb"]["summary"] == "2 books: collecting"
    assert s["hl_health"]["level"] == "warn" and s["hl_health"]["summary"].startswith("1 item to look at")
    assert s["xyz_orb"]["level"] == "bad"
    assert D.last_tick_steps([]) == {"at": None, "steps": []}


def test_every_inline_job_imports_what_it_names():
    """The Score now job once imported hl_xyz from apex.fund, where it does not live; every -c job's imports must resolve."""
    import importlib
    import re as _re
    for name, job in C.JOBS.items():
        cmd = job["cmd"]()
        if "-c" not in cmd:
            continue
        code = cmd[cmd.index("-c") + 1]
        for stmt in code.split(";"):
            stmt = stmt.strip()
            m = _re.match(r"from ([\w.]+) import (.+)", stmt)
            if m:
                mod = importlib.import_module(m.group(1))
                for part in m.group(2).split(","):
                    attr = part.strip().split(" as ")[0]
                    assert hasattr(mod, attr) or importlib.util.find_spec(f"{m.group(1)}.{attr}"), f"{name}: {m.group(1)}.{attr}"
            elif stmt.startswith("import "):
                for part in stmt[7:].split(","):
                    importlib.import_module(part.strip().split(" as ")[0])


def test_announce_once_each(tmp_path, monkeypatch):
    """A notice reaches the owner once; a repeat is silent, a new one goes out, and a failed send saves nothing."""
    from apex.app import data
    items = [{"kind": "candidate", "text": "a is ready"}, {"kind": "change", "major": False, "text": "minor move"}]
    monkeypatch.setattr(data, "strategies", lambda: {"notices": list(items)})
    got = []
    path = tmp_path / "sent.json"
    assert data.announce(notify=got.append, path=path) == ["a is ready"] and len(got) == 1
    assert data.announce(notify=got.append, path=path) == [] and len(got) == 1
    items.append({"kind": "change", "major": True, "text": "b cut"})
    def boom(_):
        raise OSError("no screen")
    try:
        data.announce(notify=boom, path=path)
    except OSError:
        pass
    assert data.announce(notify=got.append, path=path) == ["b cut"]


# ------------------------------------------------------------------------------------------------ phones (HL_EDGE 83)
@pytest.fixture()
def phones(server, tmp_path, monkeypatch):
    from apex.app import remote as R
    monkeypatch.setattr(R, "REMOTE", tmp_path / "remote.json")
    monkeypatch.setattr(R, "VIEWERS", tmp_path / "viewers.json")
    R._cache.clear()
    v = R.add_viewer("Dan")
    tok = R.viewers()[0]["token"]
    return R, v, tok


def test_a_team_link_sees_every_page_and_no_control(server, phones):
    R, v, tok = phones
    assert R.role(tok, TOKEN) == "viewer" and R.role(TOKEN, TOKEN) == "owner" and R.role("x" * 40, TOKEN) is None
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": tok})[0] == 200
    assert _req(server, "/api/phone", headers={"X-APEX-Token": tok})[0] == 403          # the links page is the owner's
    for body in ({"action": "runner.halt", "params": {"target": "paper", "value": True}}, {"action": "mainnet.arm", "params": {}}):
        code, out, _ = _req(server, "/api/control", "POST", body, {"X-APEX-Token": tok, "Content-Type": "application/json"})
        assert code == 403 and "view-only" in json.loads(out)["error"]
    assert _req(server, "/api/shutdown", "POST", {}, {"X-APEX-Token": tok, "Content-Type": "application/json"})[0] == 403
    code, body, _ = _req(server, "/", headers={"Cookie": f"{S.COOKIE}={tok}"})
    assert code == 200 and b'content="viewer"' in body and TOKEN.encode() not in body      # the page never carries the owner token


def test_a_removed_team_link_stops_at_once(server, phones):
    R, v, tok = phones
    R.remove_viewer(v["id"])
    R._cache.clear()
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": tok})[0] == 401
    assert _req(server, "/?t=" + tok)[0] == 403


def test_the_tailnet_name_is_answered_only_while_phone_access_is_on(server, phones):
    R, v, tok = phones
    ts = {"Host": "apex-pc.tail1234.ts.net", "X-APEX-Token": TOKEN}
    assert _req(server, "/api/testnet", headers=ts)[0] == 421
    R._save(R.REMOTE, {"on": True, "hosts": ["apex-pc.tail1234.ts.net"]})
    assert _req(server, "/api/testnet", headers=ts)[0] == 200
    code, _, h = _req(server, "/?t=" + tok, headers={"Host": "apex-pc.tail1234.ts.net"})
    assert code == 200 and "Secure" in h["Set-Cookie"]                                   # a phone keeps its link for the home screen
    body = {"action": "runner.halt", "params": {"target": "paper", "value": False}}
    assert _req(server, "/api/control", "POST", body, {**ts, "Content-Type": "application/json", "Origin": "https://apex-pc.tail1234.ts.net"})[0] == 200
    assert _req(server, "/api/control", "POST", body, {**ts, "Content-Type": "application/json", "Origin": "https://evil.ts.net"})[0] == 403
    R._save(R.REMOTE, {"on": False, "hosts": ["apex-pc.tail1234.ts.net"]})
    assert _req(server, "/api/testnet", headers=ts)[0] == 421


def test_team_link_names_are_unique_and_never_empty(server, phones):
    R, v, tok = phones
    with pytest.raises(ValueError):
        R.add_viewer("dan")
    with pytest.raises(ValueError):
        R.add_viewer("   ")


def test_a_stale_value_is_served_at_once_and_refreshed_in_the_background():
    """Phones waited 40 s+ while the desk re-read the exchange; a recent stale value now answers immediately."""
    import threading
    from apex.app import data as D
    c, calls, gate = D.Cache(), [], threading.Event()
    def slow():
        calls.append(1)
        if len(calls) > 1:
            gate.wait(2)
        return len(calls)
    assert c.get("k", 10, slow) == 1
    t, v, sig = c._d["k"]
    c._d["k"] = (t - 30, v, sig)                                 # 30 s old: past its 10 s life, inside STALE_MAX
    assert c.get("k", 10, slow) == 1                             # answered with the old value, without waiting
    gate.set()
    for _ in range(50):
        if c._d["k"][1] == 2:
            break
        threading.Event().wait(0.05)
    assert c._d["k"][1] == 2 and c.get("k", 10, slow) == 2
    c._d["k"] = (c._d["k"][0] - 10_000, 2, None)                 # far too old: the caller waits for a fresh one
    assert c.get("k", 10, slow) == 3


def test_the_gear_glides_to_its_target_one_step_an_hour(root):
    """A jump from 5x to 2x would sweep thin testnet books in one pass; the glide trades a fifth of the book or less each hour."""
    import datetime as dt
    (D.TESTNET).mkdir(parents=True, exist_ok=True)
    (D.TESTNET / "gear.txt").write_text("5\n", encoding="utf-8")
    res = C.execute("testnet.gear_glide", {"value": 2})
    assert res["ok"] and D._first_line(D.TESTNET / "gear.txt") == "4"            # the first step at once
    assert (D.TESTNET / "FORCE").exists()                                         # and a pass that trades it: a new gear alone moves nothing
    t0 = dt.datetime.fromisoformat(D.jload(D.TESTNET / C.GEAR_GLIDE)["at"])
    at = lambda h, m: (t0 + dt.timedelta(hours=h)).replace(minute=m)
    (D.TESTNET / C.GEAR_GLIDE).write_text(json.dumps({"at": at(0, 5).isoformat()}), encoding="utf-8")
    def ok_pass(when):                                                            # what the testnet loop leaves after a pass that ended ok and traded
        (D.TESTNET / "FORCE").unlink(missing_ok=True)
        (D.EXEC / "stack_max" / "testnet" / "testnet_status.json").write_text(json.dumps(
            {"ran": when.isoformat(), "status": "ok", "last_ok": when.isoformat(), "gear": float(D._first_line(D.TESTNET / "gear.txt"))}), encoding="utf-8")
        (D.EXEC / "stack_max" / "testnet" / "gear_traded.json").write_text(json.dumps({"at": when.isoformat(), "gear": float(D._first_line(D.TESTNET / "gear.txt"))}), encoding="utf-8")
    ok_pass(at(0, 20))
    assert C.gear_glide_tick(at(0, 20)) is None                                   # too soon after the last step
    assert C.gear_glide_tick(at(1, 10)) is None                                   # an hour on, but outside :30 to :50
    assert C.gear_glide_tick(at(1, 35))["to"] == 3 and D._first_line(D.TESTNET / "gear.txt") == "3"
    assert C.gear_glide_tick(at(1, 45)) is None
    ok_pass(at(2, 20))
    assert C.gear_glide_tick(at(2, 40))["to"] == 2 and not (D.TESTNET / C.GEAR_TARGET).exists()   # arrived: the target is cleared
    assert C.gear_glide_tick(at(3, 40)) is None and D._first_line(D.TESTNET / "gear.txt") == "2"
    C.execute("testnet.gear_glide", {"value": 4})
    C.execute("testnet.gear", {"value": 2.5})                                    # setting it outright ends a glide
    assert not (D.TESTNET / C.GEAR_TARGET).exists() and D._first_line(D.TESTNET / "gear.txt") == "2.5"
    assert not C.execute("testnet.gear_glide", {"value": 9})["ok"]


def test_the_leverage_switch_is_a_file_only_the_owner_sets(root):
    assert not C.execute("testnet.leverage_auto", {"value": "yes"})["ok"]
    assert C.execute("testnet.leverage_auto", {"value": True})["ok"] and (D.TESTNET / "LEVERAGE_AUTO").exists()
    assert D.testnet()["flags"]["LEVERAGE_AUTO"] is True
    assert C.execute("testnet.leverage_auto", {"value": False})["ok"] and not (D.TESTNET / "LEVERAGE_AUTO").exists()


# ------------------------------------------------------------------------------------------------ mainnet readiness in the owner's words
OLD_READY = {"ran": "2026-11-17T10:00:00", "ready": False, "items": [                  # saved before items carried who/todo
    {"key": "limits", "ok": True, "label": "Limits set", "detail": "cap $5,000, flatten at 10% drawdown or a 3% day"},
    {"key": "address", "ok": False, "label": "Account address entered", "detail": "enter the mainnet account's address in the app"},
    {"key": "testnet", "ok": False, "label": "stack_combo healthy on the testnet", "detail": "testnet copy fallback_paper 2.4 h ago"},
    {"key": "armed", "ok": False, "label": "Armed by the owner", "detail": "type ARM MAINNET $5,000 once everything above is green"},
    {"key": "halt", "ok": True, "label": "No HALT or FLATTEN", "detail": ""},
    {"key": "later_check", "ok": False, "label": "A check this app does not know yet", "detail": "its own words"}]}


def _old_ready_file(root, monkeypatch):
    monkeypatch.chdir(root)                          # the mainnet module's state paths are relative
    from apex.live import mainnet as mn
    mn.READY.parent.mkdir(parents=True, exist_ok=True)
    mn.READY.write_text(json.dumps(OLD_READY), encoding="utf-8")
    return mn


def test_an_old_readiness_file_is_shown_with_who_acts_and_its_details_unchanged(root, monkeypatch):
    mn = _old_ready_file(root, monkeypatch)
    rd = D.mainnet()["readiness"]
    by = {i["key"]: i for i in rd["items"]}
    for old in OLD_READY["items"]:                   # every saved field is kept as it was, an empty detail included
        assert {k: by[old["key"]][k] for k in old} == old
    assert by["address"]["who"] == "owner" and "Save" in by["address"]["todo"]
    assert by["testnet"]["who"] == "system" and by["armed"]["who"] == "owner" and "ARM MAINNET $5,000" in by["armed"]["todo"]
    assert "who" not in by["later_check"] and "todo" not in by["later_check"]       # unknown: shown with its detail alone
    assert json.loads(mn.READY.read_text(encoding="utf-8")) == OLD_READY             # display only: the file is not rewritten
    assert D.readiness_brief() == {"ran": "2026-11-17T10:00:00", "ready": False, "green": 2, "total": 6, "need_you": 2}
    mn.READY.unlink()
    assert D.readiness_brief() is None and D.mainnet()["readiness"] == {}


def _run_ready_js(script: str) -> dict:
    import re
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    src = (Path(__file__).resolve().parents[1] / "apex" / "app" / "static" / "app.js").read_text(encoding="utf-8")
    esc = re.search(r"^const esc = .*$", src, re.M).group(0)
    block = src[src.index("/* ready-helpers"):src.index("/* /ready-helpers */")]
    out = subprocess.run([node, "-e", esc + "\n" + block + "\n" + script], capture_output=True, text=True, encoding="utf-8", timeout=30)   # node writes UTF-8; Windows would decode as cp1252
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_go_live_checklist_and_the_desk_chip_render_old_and_new_files():
    new = [dict(OLD_READY["items"][1], who="owner", todo="Paste your address <b>"), dict(OLD_READY["items"][2], who="system", todo="Nothing to do."),
           dict(OLD_READY["items"][0], who="owner", todo="never shown: green")]
    r = _run_ready_js(f"""const OLD = {json.dumps(OLD_READY["items"])}, NEW = {json.dumps(new)};
      console.log(JSON.stringify({{oldSum: readySum(OLD), newSum: readySum(NEW), oldWho: OLD.map(readyWho), oldDetail: OLD.map(readyDetail),
        newWho: NEW.map(readyWho), newDetail: NEW.map(readyDetail),
        chip: readyChip({{green: 10, total: 16, need_you: 5, ran: "2026-11-18T09:25:00"}}), chip1: readyChip({{green: 15, total: 16, need_you: 1}}),
        none: [readyChip(null), readyChip({{total: 0}})]}}));""")
    assert r["oldSum"] == "2 of 6 checks green"                                   # no who in the file: no count of what needs the owner
    assert r["oldWho"][1] == "" and "done" in r["oldWho"][0]
    assert r["oldDetail"][1] == '<span class="small">enter the mainnet account&#39;s address in the app</span>' and "What to do" not in "".join(r["oldDetail"])
    assert r["newSum"] == "1 of 3 checks green · 1 needs you"
    assert ">You<" in r["newWho"][0] and ">Automatic<" in r["newWho"][1] and "done" in r["newWho"][2]
    assert "What to do:</b> Paste your address &lt;b&gt;" in r["newDetail"][0] and "never shown" not in r["newDetail"][2]
    assert 'href="#/golive"' in r["chip"] and ">Mainnet readiness: 10 of 16 · 5 need you<" in r["chip"]
    assert "15 of 16 · 1 needs you" in r["chip1"] and r["none"] == ["", ""]
