"""Wave 44-E (Lane B): the owner-only seat issuance endpoint POST /api/viewer/add, controls.a_phone's role / edition pass-through, and the
two read-only frontier refresh tasks in scripts/install_all_tasks.ps1.

The endpoint sits behind every check of Handler._post (host, Origin, token, same session, owner only, no investor preview, JSON only), is
refused on a kill-switch overflow slot, validates its body before viewers.json is touched, and never answers or audits the new link's
token or URL (the Seat Manager reads the URL from the owner's GET /api/phone).
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from apex import alert_config as AC
from apex.app import controls as C
from apex.app import data as D
from apex.app import remote as R
from apex.app import server as S
from tests.test_app import TOKEN, _req, root, server  # noqa: F401

OWNER_POST = {"X-APEX-Token": TOKEN, "Content-Type": "application/json"}
ADDR = "0x" + "cd34" * 10
HALT = {"action": "runner.halt", "params": {"target": "paper", "value": True}}
FLATTEN = {"action": "runner.flatten", "params": {"target": "paper", "value": True, "confirm": "FLATTEN paper"}}
TASKS = Path("scripts/install_all_tasks.ps1")
INSTALL = TASKS.read_text(encoding="utf-8")


@pytest.fixture()
def seats(server, tmp_path, monkeypatch):
    """viewers.json and remote.json in the test folder (never the PC's own), Tailscale and the alert topic stubbed for GET /api/phone."""
    monkeypatch.setattr(R, "REMOTE", tmp_path / "remote.json")
    monkeypatch.setattr(R, "VIEWERS", tmp_path / "viewers.json")
    monkeypatch.setattr(R, "tailscale", lambda: {"installed": False, "state": None, "dns": None, "user": None, "serving": False})
    monkeypatch.setattr(AC, "load", lambda *a, **k: {})
    monkeypatch.setattr(AC, "alert_url", lambda *a, **k: "")
    monkeypatch.delenv("APEX_ALERT_URL", raising=False)
    R._cache.clear()
    return R


def _add(srv, body, headers=None):
    code, out, _ = _req(srv, "/api/viewer/add", "POST", body, headers or OWNER_POST)
    return code, json.loads(out), out


def _audit() -> list:
    p = Path(C.AUDIT)
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()] if p.exists() else []


def _audit_raw() -> str:
    p = Path(C.AUDIT)
    return p.read_text(encoding="utf-8") if p.exists() else ""


def _snapshot() -> bytes:
    return R.VIEWERS.read_bytes() if R.VIEWERS.exists() else b"<absent>"


def _token_of(seat_id: str) -> str:
    R._cache.clear()
    return next(v["token"] for v in R.viewers() if v["id"] == seat_id)


def _issue(name: str, **kw) -> str:
    return _token_of(R.add_viewer(name, **kw)["id"])


# ------------------------------------------------------------------------------------------------ who may issue a seat
def test_without_a_valid_token_it_is_401_and_nothing_is_written(server, seats):
    before = _snapshot()
    for headers in ({"Content-Type": "application/json"}, {"X-APEX-Token": "x" * 40, "Content-Type": "application/json"}):
        code, body, _ = _add(server, {"name": "Mallory"}, headers)
        assert code == 401 and body == {"ok": False, "error": "unauthorized"}
    assert _snapshot() == before and not any(a.get("action") == "viewer.add" for a in _audit())


def test_a_team_link_is_refused_and_audited_as_view_only(server, seats):
    tok = _issue("Dan")
    before = _snapshot()
    code, body, _ = _add(server, {"name": "Mallory", "role": "licensed", "edition": "terminal"},
                         {"X-APEX-Token": tok, "Content-Type": "application/json"})
    assert code == 403 and "view-only" in body["error"] and body["ok"] is False
    assert _snapshot() == before
    refused = [a for a in _audit() if a.get("action") == "view_only.refused"]
    assert len(refused) == 1 and refused[0]["path"] == "/api/viewer/add"
    assert tok not in _audit_raw()


def test_a_licensed_seat_is_refused_and_audited_as_licensed(server, seats):
    tok = _issue("Acme Fund", role="licensed")
    before = _snapshot()
    code, body, _ = _add(server, {"name": "Mallory"}, {"X-APEX-Token": tok, "Content-Type": "application/json"})
    assert code == 403 and body == {"ok": False, "error": "licensed edition is read-only"}
    assert _snapshot() == before
    refused = [a for a in _audit() if a.get("action") == "licensed.refused"]
    assert len(refused) == 1 and refused[0]["path"] == "/api/viewer/add"
    assert tok not in _audit_raw()


def test_the_owner_in_investor_preview_is_refused(server, seats):
    _issue("Dan")
    before = _snapshot()
    code, body, _ = _add(server, {"name": "Mallory"}, {**OWNER_POST, "X-APEX-View-As": "viewer"})
    assert code == 403 and body == {"ok": False, "error": "Investor preview mode is read-only."}
    assert _snapshot() == before
    assert [a["path"] for a in _audit() if a.get("action") == "investor_preview.refused"] == ["/api/viewer/add"]


def test_a_cross_origin_post_or_a_wrong_host_is_refused(server, seats):
    _issue("Dan")
    before = _snapshot()
    code, body, _ = _add(server, {"name": "Mallory"}, {**OWNER_POST, "Origin": "https://evil.example"})
    assert code == 403 and body == {"ok": False, "error": "cross-origin request refused"}
    code, out, _ = _req(server, "/api/viewer/add", "POST", {"name": "Mallory"}, {**OWNER_POST, "Host": "evil.example"})
    assert code == 421 and out == b"wrong host"
    assert _snapshot() == before


def test_json_only_and_an_object_only(server, seats):
    _issue("Dan")
    before = _snapshot()
    code, out, _ = _req(server, "/api/viewer/add", "POST", {"name": "Eve"}, {"X-APEX-Token": TOKEN, "Content-Type": "text/plain"})
    assert code == 415 and json.loads(out)["error"] == "json only"
    code, out, _ = _req(server, "/api/viewer/add", "POST", ["Eve"], OWNER_POST)
    assert code == 400 and json.loads(out)["error"] == "bad json"
    assert _snapshot() == before


def test_a_kill_switch_overflow_slot_refuses_issuance_but_never_halt_or_flatten(server, seats, monkeypatch):
    """The overflow slot answers risk reductions only. In production only POST /api/control is ever given one; the endpoint refuses it
    anyway (defence in depth). Forced here for every request, the same slot still lets HALT and FLATTEN through."""
    orig = server.after_headers
    monkeypatch.setattr(server, "after_headers", lambda sock, owner, kill_ok: (orig(sock, owner, kill_ok), "kill")[1])
    before = _snapshot()
    code, body, _ = _add(server, {"name": "Fund Desk A", "role": "licensed", "edition": "terminal"})
    assert code == 503 and body == {"ok": False, "error": "server busy: only HALT, FLATTEN and disarm get through right now"}
    assert _snapshot() == before and not any(a.get("action") == "viewer.add" for a in _audit())
    code, out, _ = _req(server, "/api/control", "POST", {"action": "testnet.gear", "params": {"value": 3}}, OWNER_POST)
    assert code == 503                                                   # the slot really is the kill slot
    for cmd, flag in ((HALT, "HALT"), (FLATTEN, "FLATTEN")):
        code, out, _ = _req(server, "/api/control", "POST", cmd, OWNER_POST)
        assert code == 200 and json.loads(out)["ok"] and (D.EXEC / "paper" / flag).exists(), flag


# ------------------------------------------------------------------------------------------------ what the owner may send
BAD_BODIES = (
    {},
    {"name": ""},
    {"name": "   "},
    {"name": None},
    {"name": 7},
    {"name": ["Eve"]},
    {"name": {"x": 1}},
    {"name": True},
    {"name": "Eve", "role": "owner"},
    {"name": "Eve", "role": "admin"},
    {"name": "Eve", "role": ""},
    {"name": "Eve", "role": None},
    {"name": "Eve", "role": 1},
    {"name": "Eve", "role": ["licensed"]},
    {"name": "Eve", "role": "licensed", "edition": "prime"},
    {"name": "Eve", "edition": "gold"},
    {"name": "Eve", "edition": ""},
    {"name": "Eve", "edition": 5},
    {"name": "Eve", "edition": ["terminal"]},
    {"name": "Eve", "edition": {"terminal": True}},
)


def test_every_invalid_body_is_400_audited_and_writes_nothing(server, seats):
    _issue("Dan")
    before = _snapshot()
    for b in BAD_BODIES:
        code, body, _ = _add(server, b)
        assert code == 400 and body["ok"] is False and isinstance(body["error"], str) and body["error"], b
        assert set(body) == {"ok", "error"}, b
    assert _snapshot() == before
    refused = [a for a in _audit() if a.get("action") == "viewer.add"]
    assert len(refused) == len(BAD_BODIES) and all(a["ok"] is False and a["error"] and a["client"] for a in refused)
    assert all(set(a) == {"t", "action", "ok", "error", "client"} for a in refused)
    assert _token_of(R.viewers()[0]["id"]) not in _audit_raw()


def test_the_owner_issues_a_commercial_seat_and_neither_the_answer_nor_the_audit_carries_its_token(server, seats):
    code, body, raw = _add(server, {"name": "Fund Desk A", "role": "licensed", "edition": "terminal"})
    assert code == 200
    assert set(body) == {"ok", "id", "name", "role", "edition"}
    assert body["ok"] is True and re.fullmatch(r"[0-9a-f]{8}", body["id"])
    assert (body["name"], body["role"], body["edition"]) == ("Fund Desk A", "licensed", "terminal")
    tok = _token_of(body["id"])
    assert tok.encode() not in raw and TOKEN.encode() not in raw and b"?t=" not in raw
    rec = next(v for v in R.viewers() if v["id"] == body["id"])
    assert (rec["role"], rec["edition"], rec["name"]) == ("licensed", "terminal", "Fund Desk A")
    log = _audit_raw()
    assert tok not in log and TOKEN not in log and "?t=" not in log
    issued = [a for a in _audit() if a.get("action") == "viewer.add" and a.get("ok")]
    assert len(issued) == 1
    assert set(issued[0]) == {"t", "action", "id", "name", "role", "edition", "ok", "client"}
    assert (issued[0]["id"], issued[0]["role"], issued[0]["edition"]) == (body["id"], "licensed", "terminal")


def test_a_duplicate_name_is_refused_without_a_second_record(server, seats):
    code, first, _ = _add(server, {"name": "Fund Desk A", "role": "licensed", "edition": "terminal"})
    assert code == 200
    before = _snapshot()
    for again in ({"name": "Fund Desk A", "role": "licensed", "edition": "terminal"}, {"name": "fund desk a"},
                  {"name": "  Fund   Desk A ", "role": "viewer", "edition": "prime"}):
        code, body, _ = _add(server, again)
        assert code == 400 and "already has a link" in body["error"], again
    assert _snapshot() == before
    R._cache.clear()
    assert [v["id"] for v in R.viewers()] == [first["id"]]
    assert json.loads(R.VIEWERS.read_text(encoding="utf-8"))["viewers"][0]["token"] == _token_of(first["id"])


def test_an_issued_commercial_seat_obeys_the_wire_firewall_at_once_and_revocation_ends_it_on_the_next_request(server, root, seats):
    server.routes["/api/overview"] = lambda q: {
        "now": "2026-12-01T00:00:00+00:00", "runners": [{"name": "stack_max", "equity": 10040}],
        "mainnet": {"armed": False, "address": ADDR}, "machine": {"root": str(root)}, "internal_prop_lab": {"x": 1}}
    code, body, _ = _add(server, {"name": "Fund Desk A", "role": "licensed", "edition": "terminal"})
    assert code == 200
    seat_id, tok = body["id"], _token_of(body["id"])
    get = {"X-APEX-Token": tok}
    code, out, _ = _req(server, "/api/overview", headers=get)
    ov = json.loads(out)
    assert code == 200 and ov["edition"] == "terminal" and set(ov) <= {"now", "version", "edition", "usd_rate_map"}
    assert ADDR not in out.decode() and str(root) not in out.decode() and "internal_prop_lab" not in ov
    code, out, _ = _req(server, "/api/desk", headers=get)
    assert code == 403 and json.loads(out)["error"] == "endpoint restricted in APEX TERMINAL licensed edition"
    assert _req(server, "/api/phone", headers=get)[0] == 403
    post = {"X-APEX-Token": tok, "Content-Type": "application/json"}
    for path, b in (("/api/control", HALT), ("/api/viewer/add", {"name": "Mallory"})):
        code, out, _ = _req(server, path, "POST", b, post)
        assert code == 403 and json.loads(out) == {"ok": False, "error": "licensed edition is read-only"}, path
    assert not (D.EXEC / "paper" / "HALT").exists() and [v["name"] for v in R.viewers()] == ["Fund Desk A"]
    code, out, _ = _req(server, "/api/control", "POST", {"action": "phone", "params": {"value": "remove", "target": seat_id}}, OWNER_POST)
    assert code == 200 and json.loads(out)["ok"] and json.loads(out)["result"]["removed"] == seat_id
    assert _req(server, "/api/overview", headers=get)[0] == 401
    assert _req(server, "/api/viewer/add", "POST", {"name": "Mallory"}, post)[0] == 401
    assert R.viewers() == []
    assert tok not in _audit_raw()


def test_a_team_seat_and_the_phone_page_lists_both_seats_with_their_role_and_edition(server, seats):
    code, lic, _ = _add(server, {"name": "Fund Desk A", "role": "licensed", "edition": "terminal"})
    assert code == 200
    code, team, raw = _add(server, {"name": "Analyst B", "role": "viewer", "edition": "prime"})
    assert code == 200 and team == {"ok": True, "id": team["id"], "name": "Analyst B", "role": "viewer", "edition": None}
    code, plain, _ = _add(server, {"name": "Plain C"})                       # role and edition left out: a team link, as before
    assert code == 200 and (plain["role"], plain["edition"]) == ("viewer", None)
    rec = next(v for v in R.viewers() if v["id"] == team["id"])
    assert set(rec) == {"id", "name", "token", "created"}                   # a team seat's record is exactly the old shape
    team_tok = _token_of(team["id"])
    assert team_tok.encode() not in raw
    assert _req(server, "/api/testnet", headers={"X-APEX-Token": team_tok})[0] == 200
    code, out, _ = _add(server, {"name": "Mallory"}, {"X-APEX-Token": team_tok, "Content-Type": "application/json"})
    assert code == 403
    code, out, _ = _req(server, "/api/phone", headers={"X-APEX-Token": TOKEN})
    listed = {v["id"]: v for v in json.loads(out)["viewers"]}
    assert code == 200 and set(listed) == {lic["id"], team["id"], plain["id"]}
    assert (listed[lic["id"]]["name"], listed[lic["id"]]["role"], listed[lic["id"]]["edition"]) == ("Fund Desk A", "licensed", "terminal")
    assert (listed[team["id"]]["name"], listed[team["id"]]["role"], listed[team["id"]]["edition"]) == ("Analyst B", "viewer", None)
    assert (listed[plain["id"]]["role"], listed[plain["id"]]["edition"]) == ("viewer", None)
    assert _req(server, "/api/phone", headers={"X-APEX-Token": team_tok})[0] == 403
    assert team_tok not in _audit_raw()


# ------------------------------------------------------------------------------------------------ controls.a_phone
def test_a_phone_add_passes_role_and_edition_and_the_default_is_unchanged(seats):
    lic = C.a_phone({"value": "add", "target": "Lic D", "role": "licensed", "edition": "terminal"})
    assert set(lic) == {"id", "name", "role", "edition", "note"} and (lic["role"], lic["edition"]) == ("licensed", "terminal")
    team = C.a_phone({"value": "add", "target": "Team E", "role": "viewer", "edition": "prime"})
    plain = C.a_phone({"value": "add", "target": "Plain F"})
    for r, name in ((team, "Team E"), (plain, "Plain F")):                   # the result the app showed before Wave 44-E, key for key
        assert set(r) == {"id", "name", "note"} and r["name"] == name and r["note"] == f"view-only link made for {name}"
    R._cache.clear()
    recs = {v["name"]: v for v in R.viewers()}
    assert set(recs["Plain F"]) == set(recs["Team E"]) == {"id", "name", "token", "created"}
    assert (recs["Lic D"]["role"], recs["Lic D"]["edition"]) == ("licensed", "terminal")
    before = _snapshot()
    for p in ({"value": "add", "target": "Bad G", "role": "owner"}, {"value": "add", "target": "Bad H", "role": "licensed", "edition": "prime"},
              {"value": "add", "target": "Bad I", "edition": 5}, {"value": "add", "target": "Bad J", "role": None}):
        with pytest.raises(C.Refusal):
            C.a_phone(p)
    assert _snapshot() == before


def test_the_phone_control_audits_an_issued_seat_without_its_token(seats):
    res = C.execute("phone", {"value": "add", "target": "Lic K", "role": "licensed", "edition": "terminal"}, client="test")
    assert res["ok"] and res["result"]["role"] == "licensed"
    tok = _token_of(res["result"]["id"])
    assert tok not in json.dumps(res) and tok not in _audit_raw()


# ------------------------------------------------------------------------------------------------ the two read-only frontier refresh tasks
def _task_block(name: str) -> str:
    """From the task's action line through its Install-Task call."""
    end = INSTALL.index(f'Install-Task "{name}"')
    start = INSTALL.rindex("New-ScheduledTaskAction", 0, end)
    start = INSTALL.rindex("\n", 0, start)
    return INSTALL[start:INSTALL.index("\n\n", end) if "\n\n" in INSTALL[end:] else len(INSTALL)].replace("\r\n", "\n")


def _shell():
    return shutil.which("pwsh") or shutil.which("powershell")


@pytest.mark.skipif(not _shell(), reason="no PowerShell here; the installer is checked as text below")
def test_the_installer_parses_and_its_ast_registers_both_frontier_tasks_and_never_the_mainnet_loop():
    path = "'" + str(TASKS.resolve()).replace("'", "''") + "'"
    cmd = (f"$e=$null; $a=[System.Management.Automation.Language.Parser]::ParseFile({path}, [ref]$null, [ref]$e); "
           "if ($e) { $e | ForEach-Object { $_.ToString() }; exit 1 }; "
           "$a.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'Install-Task' }, $true) "
           "| ForEach-Object { 'TASK=' + $_.CommandElements[1].Value }")
    r = subprocess.run([_shell(), "-NoProfile", "-NonInteractive", "-Command", cmd], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    names = [line[5:].strip() for line in r.stdout.splitlines() if line.startswith("TASK=")]
    assert names.count("APEX frontier refresh fast") == 1 and names.count("APEX frontier refresh daily") == 1
    assert "APEX edge scanner" in names and "APEX multi-venue feeds" in names
    assert not any("mainnet" in n.lower() for n in names)


def test_the_fast_frontier_task_is_public_read_only_every_30_minutes_and_bounded():
    b = _task_block("APEX frontier refresh fast")
    assert '-Argument "-B -X specialize=0 -m scripts.refresh_live_master_app --fast-public-only" -WorkingDirectory $root' in b
    assert "-Execute $pyw" in b and "@(Every 30 $now.AddMinutes(4)) $frontierFastSet" in b
    assert "-MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10)" in b
    assert "-RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 2)" in b
    assert "-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries" in b and "-WakeToRun" not in b


def test_the_daily_frontier_task_runs_at_00_45_utc_read_only_and_bounded():
    b = _task_block("APEX frontier refresh daily")
    assert '-Argument "-B -X specialize=0 -m scripts.refresh_live_master_app" -WorkingDirectory $root' in b
    assert "-Execute $pyw" in b and "@(New-ScheduledTaskTrigger -Daily -At $utcFrontierAt) $frontierDailySet" in b
    assert "-StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -WakeToRun" in b
    assert "-MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)" in b
    assert "-RestartCount 1 -RestartInterval (New-TimeSpan -Minutes 5)" in b
    at = INSTALL.index("$utcFrontierAt = ")
    assert "[DateTime]::SpecifyKind($now.ToUniversalTime().Date.AddMinutes(45), [DateTimeKind]::Utc).ToLocalTime()" in INSTALL[at:at + 200]
    assert ".AddMinutes(25)" in INSTALL[INSTALL.index("$utcFeedAt = "):at]             # 20 minutes after the multi-venue feeds


@pytest.mark.parametrize("name", ["APEX frontier refresh fast", "APEX frontier refresh daily"])
def test_each_frontier_task_holds_no_key_places_no_order_and_sits_with_the_read_only_feeds(name):
    b = _task_block(name).lower()
    for word in ("mainnet", "apex.live", "testnet", "key", "secret", "--run-master-ab-full", "-system", "keepalive", "fund_tick"):
        assert word not in b.replace("zero keys", ""), (name, word)
    assert INSTALL.count(f'Install-Task "{name}"') == 1
    i = INSTALL.index("if (-not $handedOver) {")
    j = INSTALL.index("} else {", i)
    k = INSTALL.index('Install-Task "APEX edge scanner"')
    assert not i < INSTALL.index(f'Install-Task "{name}"') < j                # like the feeds and the scanner: not a trading task
    assert k < INSTALL.index(f'Install-Task "{name}"') < INSTALL.index("# The Control Center, on its own")
    head = INSTALL[:INSTALL.index("param(")]
    assert f"#           {name}" in head


def test_the_real_money_loop_is_still_never_scheduled():
    assert 'Install-Task "APEX Mainnet"' not in INSTALL and 'Row "APEX Mainnet" "NOT scheduled' in INSTALL
    for line in INSTALL.splitlines():
        if "New-ScheduledTaskAction" in line or line.lstrip().startswith("-Argument"):
            assert "mainnet" not in line.lower(), line
    assert INSTALL.isascii()


def test_the_scheduled_module_has_the_fast_flag_and_imports_nothing_from_apex_live():
    src = Path("scripts/refresh_live_master_app.py").read_text(encoding="utf-8")
    assert '"--fast-public-only"' in src
    mods = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            mods.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
            mods.update(f"{node.module}.{a.name}" for a in node.names)
    assert not any(m == "apex.live" or m.startswith("apex.live.") for m in mods), sorted(mods)
