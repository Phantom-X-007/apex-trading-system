"""What a long network outage showed (2026-11-17/18): the testnet copy was alive and sent nothing for 12 hours, a FORCE and the gear
glide were used up by passes that did not trade, and the owner was told nothing. Temporary folders only; no network."""
from __future__ import annotations

import datetime as dt
import json
import os

import pandas as pd
import pytest

from apex.live import stack_testnet as tn


# ---------------------------------------------------------------- stack_testnet: last_ok and FORCE
def test_the_status_file_keeps_the_time_of_the_last_ok_pass_through_fallbacks(tmp_path):
    st = tn._status(tmp_path, {"ran": "2026-11-17T10:20:00", "status": "ok", "gear": 2.0})
    assert st["last_ok"] == "2026-11-17T10:20:00"
    for h in (11, 12, 13):
        st = tn._status(tmp_path, {"ran": f"2026-11-17T{h}:20:00", "status": "fallback_paper", "reason": "TESTNET NOT STARTED, paper only: ConnectionError: x"})
        assert st["last_ok"] == "2026-11-17T10:20:00" and st["ran"] == f"2026-11-17T{h}:20:00"
    assert json.loads((tmp_path / tn.STATUS).read_text())["last_ok"] == "2026-11-17T10:20:00"
    assert tn._status(tmp_path, {"ran": "2026-11-17T14:20:00", "status": "ok"})["last_ok"] == "2026-11-17T14:20:00"
    (tmp_path / "new").mkdir()
    assert "last_ok" not in tn._status(tmp_path / "new", {"ran": "2026-11-17T14:20:00", "status": "refused"})    # never ok: nothing invented
    (tmp_path / tn.STATUS).write_text("{not json", encoding="utf-8")
    assert tn._status(tmp_path, {"ran": "2026-11-17T15:20:00", "status": "fallback_paper"})["status"] == "fallback_paper"   # an unreadable old file is no obstacle


def test_a_run_that_cannot_start_writes_fallback_and_carries_last_ok(tmp_path):
    state = tmp_path / "stack"
    (state / tn.SUB).mkdir(parents=True)
    tn._status(state / tn.SUB, {"ran": "2026-11-17T10:20:00", "status": "ok"})

    def no_network(url, **kw):
        raise ConnectionError("no route")
    called = []
    r = tn.run_testnet("stack", {"state": state}, lambda **kw: called.append(kw) or {}, now=pd.Timestamp("2026-11-17T11:20:00"),
                       env={"HL_TESTNET_ADDRESS": "0x" + "a" * 40, "HL_TESTNET_KEY": "k"}, post=no_network, exchange=object())
    assert r["status"] == "fallback_paper" and r["last_ok"] == "2026-11-17T10:20:00" and not called


@pytest.fixture()
def force(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "FORCE"
    monkeypatch.setattr(tn, "FORCE_FILE", f)
    return f


ENV = {"APEX_STACK_TESTNET": "stack_c"}


def test_a_pass_that_falls_back_to_paper_leaves_force_for_the_next_pass(force, monkeypatch):
    seen = []
    answers = [{"ran": "t", "status": "fallback_paper", "reason": "TESTNET NOT STARTED"}, {"ran": "t", "status": "refused", "reason": "x"},
               {"status": "traded", "testnet": {"status": "ok"}}, {"status": "held", "testnet": {"status": "ok"}}]
    def stub(name, kw, run_fn, **k):                             # as run_testnet: the cycle is entered only on a pass that reaches it
        seen.append(kw.get("force"))
        a = answers[len(seen) - 1]
        tn.CYCLE["entered"] = isinstance(a.get("testnet"), dict)
        return a
    monkeypatch.setattr(tn, "run_testnet", stub)
    force.write_text("x")
    tn.one_pass(ENV)
    assert force.exists()                                        # the outage's pass did not trade: the owner's request stands
    tn.one_pass(ENV)
    assert force.exists()
    tn.one_pass(ENV)
    assert not force.exists()                                    # a pass ran its cycle with it: used once
    tn.one_pass(ENV)
    assert seen == [True, True, True, None]                      # and the pass after is an ordinary one, as before


def test_a_pass_that_raises_leaves_force_and_one_written_during_the_pass_is_kept(force, monkeypatch):
    def broken(name, kw, run_fn, **k):
        raise RuntimeError("part way")
    monkeypatch.setattr(tn, "run_testnet", broken)
    force.write_text("x")
    with pytest.raises(RuntimeError):
        tn.one_pass(ENV)
    assert force.exists()

    def rewritten(name, kw, run_fn, **k):
        tn.CYCLE["entered"] = True
        force.write_text("again")
        os.utime(force, ns=(1, 1))                                # a different file from the one this pass read
        return {"status": "traded", "testnet": {"status": "ok"}}
    monkeypatch.setattr(tn, "run_testnet", rewritten)
    tn.one_pass(ENV)
    assert force.exists()                                        # asked for again while the pass ran: not yet traded


def test_without_a_force_file_a_pass_is_not_forced_and_none_appears(force, monkeypatch):
    seen = []
    monkeypatch.setattr(tn, "run_testnet", lambda name, kw, run_fn, **k: seen.append(dict(kw)) or {"status": "held", "testnet": {"status": "ok"}})
    tn.one_pass(ENV)
    assert "force" not in seen[0] and not force.exists()


# ---------------------------------------------------------------- hl_status
import gzip
import importlib.util
import subprocess
import time
from pathlib import Path

from apex import hl_status

REPO = Path(__file__).resolve().parents[1]


def _setup(tmp_path):
    """The smallest healthy system on disk, as tests/test_hl_status.py builds it."""
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    sh, ex, tp = tmp_path / "fund" / "hl_shadow", tmp_path / "ex", tmp_path / "tape"
    sh.mkdir(parents=True)
    (ex / "paper").mkdir(parents=True)
    (sh / "summary.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=1)).isoformat(), "start": "2026-11-05", "hl_core": {"verdict": "COLLECTING", "weeks": 1, "total_return": 0.01, "max_dd": 0.002}}))
    (ex / "paper" / "last_run.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=1)).isoformat(), "status": "traded", "trigger": "schedule", "hedge_gap": 0.0}))
    (ex / "paper" / "risk.json").write_text(json.dumps({"peak": 100.0}))
    d = tp / "bbo" / "2026-11-05"
    d.mkdir(parents=True)
    with gzip.open(d / "10.csv.gz", "wt") as g:
        g.write("x")
    return dict(shadow=sh, exec_dir=ex, tape=tp), now


@pytest.fixture()
def sys_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                                  # check() also reads relative paths: an empty folder keeps it hermetic
    monkeypatch.setattr(hl_status, "ALERT_LOG", tmp_path / "logs" / "a.log")
    return tmp_path


class _Ok:
    def raise_for_status(self):
        pass


def test_with_the_internet_down_the_screen_message_is_still_shown_and_both_outcomes_are_recorded(sys_dir, monkeypatch):
    monkeypatch.delenv("APEX_NO_SCREEN", raising=False)              # this test drives the screen channel itself
    import requests
    shown = []

    def offline(url, **kw):
        raise requests.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}")
    monkeypatch.setenv("APEX_ALERT_URL", "https://ntfy.invalid/secret-topic-name")
    monkeypatch.setattr(requests, "post", offline)
    monkeypatch.setattr(hl_status.sys, "platform", "win32")
    monkeypatch.setattr(hl_status.subprocess, "run", lambda cmd, **k: shown.append(cmd))
    out = hl_status.popup("recorder stopped")
    assert shown and shown[0][0] == "msg.exe" and "recorder stopped" in shown[0][-1]       # the one channel that works offline
    assert out == {"phone": "failed: ConnectionError", "screen": "sent"}
    log = (sys_dir / "logs" / "a.log").read_text()
    assert "delivery: phone failed: ConnectionError; screen sent" in log and "secret-topic-name" not in log and "ntfy.invalid" not in log


def test_popup_raises_only_when_every_channel_failed_and_never_names_the_topic(sys_dir, monkeypatch):
    monkeypatch.delenv("APEX_NO_SCREEN", raising=False)              # this test drives the screen channel itself
    import requests

    class Refused:
        status_code = 429

    def limited(url, **kw):
        e = requests.HTTPError(f"429 Client Error: Too Many Requests for url: {url}")
        e.response = Refused()
        raise e

    def no_screen(*a, **k):
        raise subprocess.CalledProcessError(1, "msg.exe")
    monkeypatch.setenv("APEX_ALERT_URL", "https://ntfy.invalid/secret-topic-name")
    monkeypatch.setattr(requests, "post", limited)
    monkeypatch.setattr(hl_status.sys, "platform", "win32")
    monkeypatch.setattr(hl_status.subprocess, "run", no_screen)
    with pytest.raises(hl_status.AlertFailed) as e:
        hl_status.popup("recorder stopped")
    assert "phone failed: HTTPError HTTP 429" in str(e.value) and "screen failed: CalledProcessError" in str(e.value)
    assert "secret-topic-name" not in str(e.value) and e.value.__cause__ is None and e.value.__suppress_context__      # nor in a traceback
    assert "secret-topic-name" not in (sys_dir / "logs" / "a.log").read_text()
    monkeypatch.setattr(requests, "post", lambda url, **kw: _Ok())
    assert hl_status.popup("recorder stopped") == {"phone": "sent", "screen": "failed: CalledProcessError"}       # one got through: no error


def test_alert_records_what_the_message_reached_and_a_failure_is_kept_without_the_topic(sys_dir, monkeypatch):
    import requests
    kw, _ = _setup(sys_dir)
    (kw["exec_dir"] / "paper" / "risk.json").write_text(json.dumps({"peak": 100.0, "tripped": "drawdown"}))
    path = sys_dir / "alerts.json"
    monkeypatch.setenv("APEX_ALERT_URL", "https://ntfy.invalid/secret-topic-name")
    monkeypatch.setattr(hl_status.sys, "platform", "linux")

    def offline(url, **k):
        raise requests.ConnectionError(f"no route to {url}")
    monkeypatch.setattr(requests, "post", offline)
    with pytest.raises(hl_status.AlertFailed):
        hl_status.alert(path=path, **kw, commit_gb=30.0)
    saved = json.loads(path.read_text())
    assert saved["problems"] == [] and saved["last_delivery"]["delivered"] is False            # not marked as told: the next hour tries again
    assert saved["last_delivery"]["channels"] == "phone failed: ConnectionError" and "secret-topic-name" not in path.read_text()
    assert any("NOT DELIVERED" in x and "ConnectionError" in x for x in hl_status.delivery_lines(path)[0])
    monkeypatch.setattr(requests, "post", lambda url, **k: _Ok())
    hl_status.alert(path=path, **kw, commit_gb=30.0)
    saved = json.loads(path.read_text())
    assert saved["problems"] and saved["last_delivery"] == {**saved["last_delivery"], "delivered": True, "channels": {"phone": "sent"}}
    calls = []
    hl_status.alert(path=path, notify=lambda t: calls.append(t), **kw, commit_gb=30.0)          # told once, as before
    assert not calls and json.loads(path.read_text())["last_delivery"]["delivered"] is True


@pytest.mark.parametrize("which", ["summary", "xyz", "estate", "runner", "watch", "fast", "testnet", "outcomes"])
def test_one_malformed_file_is_one_named_line_and_the_rest_of_the_page_still_builds(sys_dir, monkeypatch, which):
    kw, now = _setup(sys_dir)
    monkeypatch.setattr(hl_status, "SHADOW", kw["shadow"])
    sh, ex = kw["shadow"], kw["exec_dir"]
    stack = ex / "stack_max"
    (stack / "testnet").mkdir(parents=True)
    (stack / "last_run.json").write_text(json.dumps({"ran": now.isoformat(), "last_traded": now.isoformat(), "status": "traded", "hedge_gap": 0.0}))
    files = {"summary": (sh / "summary.json", {"start": "2026-11-05"}), "xyz": (sh / "xyz_summary.json", {"start": "2026-11-05"}),
             "estate": (sh.parent / "estate_shadow" / "summary.json", {"ran": "not a time", "rules": {}}),
             "runner": (ex / "paper" / "last_run.json", {"status": "traded"}), "watch": (stack / "last_run.json", {"status": "traded", "last_traded": now.isoformat()}),
             "fast": (ex / "fast_watch.json", {"ran": {"nested": 1}, "loop": True}),
             "testnet": (stack / "testnet" / "testnet_status.json", {"status": "ok", "ran": "2026-13-45T99:00"}),
             "outcomes": (sh / "outcomes" / "summary.json", {"books": 3})}
    path, body = files[which]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))
    lines, bad = hl_status.check(**kw, commit_gb=30.0)             # TypeError before: the page showed only "hl_status.check failed"
    named = [b for b in bad if path.name in b and "readable 'ran' time" in b]
    assert len(named) == 1 and str(path.parent.name) in named[0], bad
    assert any(x.startswith("Disk free") for x in lines) and any(x.startswith("Recorder") for x in lines)     # the checks after it ran


def _testnet_copy(kw, now, status):
    d = kw["exec_dir"] / "stack_max"
    (d / "testnet").mkdir(parents=True, exist_ok=True)
    (d / "last_run.json").write_text(json.dumps({"ran": now.isoformat(), "last_traded": now.isoformat(), "status": "traded", "trigger": "schedule", "hedge_gap": 0.0}))
    (d / "testnet" / "last_run.json").write_text(json.dumps({"ran": now.isoformat(), "status": "traded", "equity": 999.0}))
    (d / "testnet" / "testnet_status.json").write_text(json.dumps(status))
    return d


def test_a_copy_that_runs_every_hour_but_has_not_traded_for_hours_is_reported_with_how_long_and_why(sys_dir):
    kw, now = _setup(sys_dir)
    why = "TESTNET NOT STARTED, paper only: Refused: could not read the account's margin mode (ConnectionError)"
    _testnet_copy(kw, now, {"ran": (now - pd.Timedelta(minutes=20)).isoformat(), "status": "fallback_paper", "reason": why,
                            "last_ok": (now - pd.Timedelta(hours=12, minutes=20)).isoformat()})
    lines, bad = hl_status.check(**kw, commit_gb=30.0)
    assert not any("has not run for" in b for b in bad)            # `ran` is fresh: the old check stays silent, which was the gap
    hit = [b for b in bad if "alive but has not completed an ok pass for 12 h" in b]
    assert len(hit) == 1 and "fallback_paper" in hit[0] and "margin mode (ConnectionError)" in hit[0]
    assert any("no ok pass for 12.3 h" in x for x in lines)
    for hours, status in ((2, "fallback_paper"), (12, "ok")):      # under three hours, or ok again: nothing
        _testnet_copy(kw, now, {"ran": now.isoformat(), "status": status, "reason": why, "last_ok": (now - pd.Timedelta(hours=hours)).isoformat()})
        assert not any("alive but" in b for b in hl_status.check(**kw, commit_gb=30.0)[1])


def test_a_failed_hourly_step_is_reported_until_it_next_succeeds(sys_dir, monkeypatch):
    kw, _ = _setup(sys_dir)
    spec = importlib.util.spec_from_file_location("fund_tick_for_steps", REPO / "scripts" / "fund_tick.py")
    ft = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ft)
    monkeypatch.chdir(sys_dir)                                    # the script moves to the checkout when loaded
    health = kw["shadow"].parent / "health.json"
    monkeypatch.setattr(ft, "HEALTH", health)

    def good():
        return {"ok": 1}

    def broken():
        raise ConnectionError("https://example.invalid/secret could not be reached")

    def slow():
        raise ft.TimedOut("killed after 60 s")
    ft.isolated("stack", good)
    assert not health.exists()                                     # nothing failing: the tick writes nothing new
    health.write_text(json.dumps({"last_ok": "2026-11-18T01:06:40+00:00", "consecutive_errors": 0}))
    ft.isolated("stack", good)
    assert json.loads(health.read_text()) == {"last_ok": "2026-11-18T01:06:40+00:00", "consecutive_errors": 0}
    ft.isolated("stack_combo", broken)
    ft.isolated("fwd_desk", slow)
    ft.isolated("stack_combo", broken)
    h = json.loads(health.read_text())
    assert h["last_ok"] == "2026-11-18T01:06:40+00:00"             # the tick's own health figures are kept
    assert h["failed_steps"]["stack_combo"]["type"] == "ConnectionError" and h["failed_steps"]["stack_combo"]["count"] == 2
    assert h["failed_steps"]["fwd_desk"]["type"] == "TimedOut" and "secret" not in health.read_text()
    ft.write_health(True, {"reason": "ok"})                        # the tick's own write keeps them
    assert set(json.loads(health.read_text())["failed_steps"]) == {"stack_combo", "fwd_desk"}
    bad = hl_status.check(**kw, commit_gb=30.0)[1]
    at = h["failed_steps"]["stack_combo"]["at"][:16]
    # 2026-11-19: a step the internet failed is part of the one internet line, a problem while the PC is offline or from the third
    # failing pass in a row (hl_status.fold_internet); a step that failed for another reason keeps its own line
    assert h["failed_steps"]["stack_combo"]["net"] is True and "net" not in h["failed_steps"]["fwd_desk"]
    assert any(b.startswith("hourly step fwd_desk failed at") and "(TimedOut)" in b for b in bad)
    assert not any("hourly step stack_combo" in b for b in bad)
    ft.isolated("stack_combo", broken)                            # a third pass in a row
    assert any(b.startswith("no internet: ") and "3 hourly passes in a row" in b for b in hl_status.check(**kw, commit_gb=30.0)[1])
    ft.isolated("stack_combo", good)
    bad = hl_status.check(**kw, commit_gb=30.0)[1]
    assert not any("stack_combo" in b for b in bad) and any("fwd_desk" in b for b in bad)
    ft.isolated("fwd_desk", good)
    assert json.loads(health.read_text())["failed_steps"] == {} and not any("hourly step" in b for b in hl_status.check(**kw, commit_gb=30.0)[1])


def test_the_tick_script_keeps_its_windows_line_endings():
    raw = (REPO / "scripts" / "fund_tick.py").read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n") > 400


def _old(p: Path, minutes: float):
    t = time.time() - minutes * 60
    os.utime(p, (t, t))


def test_a_flag_nothing_has_acted_on_for_ninety_minutes_is_an_alert(sys_dir, monkeypatch):
    kw, now = _setup(sys_dir)
    flags = sys_dir / "state" / "testnet"
    flags.mkdir(parents=True)
    for name in ("RESTART", "FORCE", "gear_target.txt"):
        (flags / name).write_text("x")
        _old(flags / name, 60)
    assert not any("pending" in b for b in hl_status.check(**kw, commit_gb=30.0)[1])           # an hour is the ordinary wait
    for name in ("RESTART", "FORCE", "gear_target.txt"):
        _old(flags / name, 200)
    bad = [b for b in hl_status.check(**kw, commit_gb=30.0)[1] if "pending for 3.3 h" in b]
    assert len(bad) == 3 and {b.split(" has been")[0].replace("\\", "/").rsplit("/", 1)[-1] for b in bad} == {"RESTART", "FORCE", "gear_target.txt"}
    (flags / "gear_glide.json").write_text("{}")                   # the glide took a step just now: a target on its way is not stuck
    assert sum("pending" in b for b in hl_status.check(**kw, commit_gb=30.0)[1]) == 2
    for name in ("RESTART", "FORCE", "gear_target.txt"):
        (flags / name).unlink()
    assert not any("pending" in b for b in hl_status.check(**kw, commit_gb=30.0)[1])


def test_a_halt_under_the_testnet_folder_the_evidence_copy_and_the_heartbeat_each_get_a_line_and_no_alert(sys_dir, monkeypatch):
    from apex import alert_config
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc"})       # the phone dead-man covers the PC: no heartbeat alert (lane E1)
    kw, now = _setup(sys_dir)
    base = hl_status.check(**kw, commit_gb=30.0)
    text = "\n".join(base[0])
    assert "Evidence backup: no run on record" in text and "Outside heartbeat: not set" in text
    d = _testnet_copy(kw, now, {"ran": now.isoformat(), "status": "ok", "last_ok": now.isoformat()})
    (d / "testnet" / "HALT").write_text("x")
    ev = sys_dir / "reports" / "evidence"
    ev.mkdir(parents=True)
    (ev / "2026-11-17.txt").write_text("120 files\nCommitted 3 changed files.\npush failed: fatal: unable to access\n")
    monkeypatch.setenv("APEX_HEARTBEAT_URL", "https://hc.invalid/ping/secret-id")
    lines, bad = hl_status.check(**kw, commit_gb=30.0)
    text = "\n".join(lines)
    assert "stack_max testnet copy has an operator HALT file in place" in text
    assert "Evidence backup: PUSH FAILED" in text and "Outside heartbeat: set" in text and "secret-id" not in text
    assert bad == base[1]                                          # lines only: none of the three is an alert
    (ev / "2026-11-18.txt").write_text("120 files\nPushed to origin evidence.\n")
    assert "Evidence backup: pushed 0.0 h ago" in "\n".join(hl_status.check(**kw, commit_gb=30.0)[0])
    _old(ev / "2026-11-18.txt", 27 * 60)
    assert "Evidence backup: DID NOT RUN in the last 26 h" in "\n".join(hl_status.check(**kw, commit_gb=30.0)[0])


# ---------------------------------------------------------------- the gear glide waits for a pass that traded
from apex.app import controls as C
from apex.app import data as D


@pytest.fixture()
def app_root(tmp_path, monkeypatch):
    st = tmp_path / "state"
    (st / "hl_core_exec" / "stack_max" / "testnet").mkdir(parents=True)
    (st / "hl_core_exec" / "stack_max" / "last_run.json").write_text(json.dumps({"ran": "2026-11-16T02:00:00", "status": "traded"}))
    (st / "testnet").mkdir()
    (st / "testnet" / "runner.txt").write_text("stack_max\n")
    (st / "app").mkdir()
    monkeypatch.setattr(D, "ROOT", tmp_path)
    monkeypatch.setattr(D, "STATE", st)
    monkeypatch.setattr(D, "EXEC", st / "hl_core_exec")
    monkeypatch.setattr(D, "TESTNET", st / "testnet")
    monkeypatch.setattr(D, "APP", st / "app")
    monkeypatch.setattr(D, "BOOKS", {})
    monkeypatch.setattr(C, "AUDIT", st / "app" / "audit.jsonl")
    monkeypatch.setattr(C, "JOBS_DIR", st / "app" / "jobs")
    monkeypatch.setattr(D, "SERVER_LOG", st / "app" / "server.log", raising=False)
    D.CACHE._d.clear()
    return tmp_path


def test_the_glide_does_not_step_through_an_outage_so_the_first_good_pass_takes_one_step_not_the_jump(app_root):
    status = D.EXEC / "stack_max" / "testnet" / "testnet_status.json"
    gear = lambda: D._first_line(D.TESTNET / "gear.txt")
    (D.TESTNET / "gear.txt").write_text("5\n")
    assert C.execute("testnet.gear_glide", {"value": 1})["ok"] and gear() == "4"       # the first step at once, as before
    t0 = dt.datetime.fromisoformat(D.jload(D.TESTNET / C.GEAR_GLIDE)["at"]).replace(minute=35)
    (D.TESTNET / C.GEAR_GLIDE).write_text(json.dumps({"at": t0.isoformat()}))
    at = lambda h, m: (t0 + dt.timedelta(hours=h)).replace(minute=m)
    naive = lambda t: t.replace(tzinfo=None).isoformat()                               # the loop writes UTC without a zone
    status.write_text(json.dumps({"ran": naive(at(-1, 20)), "status": "ok", "last_ok": naive(at(-1, 20)), "gear": 5.0}))
    for h in range(1, 13):                                                             # twelve hours of passes that fall back to paper
        status.write_text(json.dumps({"ran": naive(at(h, 20)), "status": "fallback_paper", "reason": "ConnectionError", "last_ok": naive(at(-1, 20)), "gear": 5.0}))
        assert C.gear_glide_tick(at(h, 40)) is None
    assert gear() == "4" and (D.TESTNET / "FORCE").exists() and (D.TESTNET / C.GEAR_TARGET).exists()      # one step waiting, not four
    assert "has not run ok yet" in D.testnet()["gear_wait"]
    (D.TESTNET / "FORCE").unlink()                                                     # the loop removes it after an ok pass...
    status.write_text(json.dumps({"ran": naive(at(13, 20)), "status": "ok", "last_ok": naive(at(13, 20)), "gear": 5.0}))
    assert C.gear_glide_tick(at(13, 40)) is None and "ran at gear 5.0, not the current 4" in D.glide_wait()   # ...but only one at this gear counts
    status.write_text(json.dumps({"ran": naive(at(13, 20)), "status": "unsnapshotted", "last_ok": naive(at(13, 20)), "gear": 4.0}))
    assert C.gear_glide_tick(at(13, 40)) is None
    status.write_text(json.dumps({"ran": naive(at(13, 20)), "status": "ok", "last_ok": naive(at(13, 20)), "gear": 4.0}))
    assert "has not traded since the last step" in D.glide_wait()                   # ok, at this gear, but a pass that only watched (lane A 8)
    (status.parent / "gear_traded.json").write_text(json.dumps({"at": naive(at(13, 20)), "gear": 4.0}))
    assert D.glide_wait() is None
    assert C.gear_glide_tick(at(13, 40))["to"] == 3 and gear() == "3"
    assert C.gear_glide_tick(at(14, 40)) is None and gear() == "3"                     # and again it waits for its pass
    r = C.execute("testnet.gear_glide", {"value": 2})                                  # a new glide on top of an untraded step takes no step now
    assert r["ok"] and gear() == "3" and "waits" in r["result"]["note"]


def test_params_that_are_not_an_object_are_refused_and_logged(app_root):
    for bad in ([1, 2], "halt everything", 5):
        r = C.execute("testnet.force", bad, client="test")
        assert r == {"ok": False, "error": "params must be an object"}
    lines = [json.loads(x) for x in C.AUDIT.read_text().splitlines()]
    assert len(lines) == 3 and all(x["ok"] is False and x["action"] == "testnet.force" for x in lines) and not (D.TESTNET / "FORCE").exists()
    assert C.execute("testnet.force", None)["ok"] and C.execute("testnet.force", {})["ok"]      # no params at all is still an empty object


# ---------------------------------------------------------------- the app: its own failures, its loops, and what a view-only link may read
import threading
import urllib.error
import urllib.request

from apex import singleton
from apex.app import server as S

TOKEN = "t" * 40


@pytest.fixture()
def srv(app_root, monkeypatch):
    from apex.app import remote as R
    monkeypatch.setattr(R, "REMOTE", app_root / "remote.json")
    monkeypatch.setattr(R, "VIEWERS", app_root / "viewers.json")
    R._cache.clear()
    R.add_viewer("Dan")
    monkeypatch.setattr(D, "PROCESS", {"started": "2026-11-18T00:00:00", "warm_last_ok": None, "last_error": None})
    D._ERRORS_SEEN.clear()
    s = S.App(("127.0.0.1", 0), TOKEN)
    s.port = s.server_address[1]
    s.viewer = R.viewers()[0]["token"]
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


def _get(s, path, tok=None, method="GET", body=None, cookie=None):
    h = {"Host": f"127.0.0.1:{s.port}"}
    if tok:
        h["X-APEX-Token"] = tok
    if cookie:
        h["Cookie"] = f"{S.COOKIE}={cookie}"
    if body is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{s.port}{path}", data=json.dumps(body).encode() if body is not None else None, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_a_failure_in_the_background_is_logged_once_per_distinct_error_and_the_log_stays_bounded(app_root, monkeypatch):
    monkeypatch.setattr(D, "PROCESS", {"started": "x", "warm_last_ok": None, "last_error": None})
    D._ERRORS_SEEN.clear()
    log = D.APP / "server.log"
    for i in range(50):
        D.note_error("warm:desk", ConnectionError(f"attempt {i}: HL_TESTNET_KEY=0x{'ab' * 32} refused"))
    D.note_error("warm:desk", TimeoutError("read timed out"))
    text = log.read_text()
    assert text.count("\n") == 2 and "warm:desk: ConnectionError" in text and "TimeoutError" in text and "abab" not in text    # once each, and redacted
    assert D.PROCESS["last_error"]["type"] == "TimeoutError"
    monkeypatch.setattr(D, "SERVER_LOG_MAX", 200)
    for i in range(30):
        D.note_error(f"cache:k{'x' * i}", ValueError("z" * 100))
    assert log.stat().st_size < 600 and (D.APP / "server.log.1").exists()

    c, gate = D.Cache(), threading.Event()
    def fails_second_time(calls=[]):
        calls.append(1)
        if len(calls) > 1:
            gate.set()
            raise KeyError("gone")
        return 1
    assert c.get("k", 10, fails_second_time) == 1
    t, v, sig = c._d["k"]
    c._d["k"] = (t - 30, v, sig)
    assert c.get("k", 10, fails_second_time) == 1 and gate.wait(2)                    # the stale value still answers
    for _ in range(50):
        if D.PROCESS["last_error"]["where"] == "cache:k" and "k" not in c._busy:
            break
        time.sleep(0.02)
    assert D.PROCESS["last_error"] == {**D.PROCESS["last_error"], "type": "KeyError", "where": "cache:k"}    # and its refresh's failure is on record


def test_the_warm_round_records_its_failures_and_ping_says_what_this_process_is(srv, monkeypatch):
    monkeypatch.setattr(S.T, "desk", lambda: (_ for _ in ()).throw(ConnectionError("https://api.invalid/secret unreachable")))
    monkeypatch.setattr(S.PF, "page", lambda: {})
    monkeypatch.setattr(D, "strategies", lambda: {})
    monkeypatch.setattr(D, "overview", lambda: {})
    ticks = []
    monkeypatch.setattr(C, "gear_glide_tick", lambda: ticks.append(1))
    assert S.warm_once() is False and ticks == [1]                 # one page failing does not stop the others or the glide
    code, body = _get(srv, "/api/ping")                            # no token: it is the launcher's "is it running" probe
    p = json.loads(body)
    assert code == 200 and p["app"] == "apex-control-center" and p["started"] == "2026-11-18T00:00:00"
    assert p["warm_last_ok"] is None and p["last_error"] == "ConnectionError" and "secret" not in body.decode()
    assert isinstance(p["app_build"], int) and p["app_build"] == S.APP_BUILD > 1_600_000_000 and p["code_changed_since_start"] is False
    assert "warm:desk: ConnectionError" in (D.APP / "server.log").read_text()
    monkeypatch.setattr(S.T, "desk", lambda: {})
    assert S.warm_once() is True
    monkeypatch.setattr(S, "app_build", lambda: S.APP_BUILD + 60)  # the files on disk are newer than the running code
    p = json.loads(_get(srv, "/api/ping")[1])
    assert p["warm_last_ok"] and p["code_changed_since_start"] is True and p["app_build"] == S.APP_BUILD


def test_the_overview_says_when_the_equity_is_the_runners_and_not_the_exchanges(app_root, monkeypatch):
    monkeypatch.setattr(D, "overview", lambda: {"testnet": {"equity": 990.0, "day_pnl": 1.0}})
    monkeypatch.setattr(S.T, "live_account", lambda: {"ok": True, "equity": 1001.5, "windows": {"1d": {"total_pnl": 4.0}}})
    assert S._overview()["testnet"] == {"equity": 1001.5, "day_pnl": 4.0, "equity_source": "exchange"}           # no outage: as before, and labelled
    monkeypatch.setattr(S.T, "live_account", lambda: {"ok": False, "error": "ConnectionError: no route"})
    assert S._overview()["testnet"] == {"equity": 990.0, "day_pnl": 1.0, "equity_source": "runner", "equity_error": "ConnectionError: no route"}
    monkeypatch.setattr(S.T, "live_account", lambda: (_ for _ in ()).throw(TimeoutError("x")))
    assert S._overview()["testnet"]["equity_source"] == "runner" and S._overview()["testnet"]["equity_error"] == "TimeoutError"


def test_the_app_reads_who_runs_a_loop_without_taking_its_lock(app_root, monkeypatch):
    taken = []
    monkeypatch.setattr(singleton, "held", lambda *a, **k: taken.append(a) or False)
    monkeypatch.setattr(singleton, "_take", lambda *a, **k: taken.append(a))
    by = lambda: {x["name"]: x for x in D.loops()}
    assert set(by()) == {"stack_testnet", "fast_watch", "hl_outcomes_trades", "hl_outcomes_record", "quiet_alert", "fullrate", "twin_exec", "mainnet"}
    l = by()
    assert l["fast_watch"]["running"] is False and l["fast_watch"]["note"] == "never started on this PC"
    for name in ("fullrate", "twin_exec", "mainnet"):               # nobody asked for these: not "stopped"
        assert l[name]["running"] is None and "not started: opt-in" in l[name]["label"]
    locks = D.STATE / "locks"
    locks.mkdir()
    (locks / "fast_watch.pid").write_text(f"{os.getpid()}\n")        # a live python process that wrote its PID after it started
    (locks / "stack_testnet.pid").write_text("999999999\n")          # a process that is gone
    (locks / "quiet_alert.lock").write_text("")                      # a lock file with nothing to say whose
    (D.STATE / "fullrate").mkdir()
    (D.STATE / "fullrate" / "RUN").write_text("")
    (D.STATE / "twin_exec").mkdir()
    (D.STATE / "twin_exec" / "status.json").write_text("{}")
    l = by()
    assert l["fast_watch"]["running"] is True and l["fast_watch"]["pid"] == os.getpid() and l["fast_watch"]["proc"]["alive"]
    assert l["stack_testnet"]["running"] is False and "gone" in l["stack_testnet"]["note"]
    assert l["quiet_alert"]["running"] is None and l["fullrate"]["running"] is False and l["fullrate"]["label"] == "Full-rate quote recorder"
    assert l["twin_exec"]["running"] is True                         # no PID file of its own: its 5-second status file is fresh
    (locks / "hl_outcomes_trades.pid").write_text(f"{os.getpid()}\n")
    _old(locks / "hl_outcomes_trades.pid", 60 * 24 * 400)            # written long before this process began: a reused PID, not the loop
    assert by()["hl_outcomes_trades"]["running"] is False
    assert not taken                                                 # and nothing ever touched a lock


def test_a_loop_can_start_while_the_app_is_looking(app_root, monkeypatch):
    """The old probe took the lock: a loop's own hold() in that instant returned None and the loop exited. The window is narrow, so this
    alone would not catch the old code every time; the test above is the one that shows no lock is touched."""
    stop, failed = threading.Event(), []

    def look():
        while not stop.is_set():
            D.loops()
    th = threading.Thread(target=look, daemon=True)
    th.start()
    try:
        for _ in range(200):
            h = singleton.hold("fast_watch", D.ROOT)
            if h is None:
                failed.append(1)
            else:
                h.release()
    finally:
        stop.set()
        th.join(5)
    assert not failed


def test_a_view_only_link_cannot_read_logs_the_audit_trail_raw_account_data_exports_or_tracebacks(srv, monkeypatch):
    v = srv.viewer
    (D.ROOT / "logs").mkdir()
    (D.ROOT / "logs" / "fund_tick.log").write_text("line\n")
    monkeypatch.setattr(S.T, "live_account", lambda *a, **k: {"ok": True, "raw": {"x": 1}})
    monkeypatch.setattr(S.T, "export_rows", lambda kind, account: [{"t": 1, "px": 2}])
    for path in ("/api/log?name=logs/fund_tick.log", "/api/audit", "/api/account/raw"):
        assert _get(srv, path, v)[0] == 403, path
        assert _get(srv, path, TOKEN)[0] == 200, path                # the owner reads them as before
    assert _get(srv, "/export/fills.csv", cookie=v)[0] == 403 and _get(srv, "/export/fills.csv")[0] == 401
    code, body = _get(srv, "/export/fills.csv", cookie=TOKEN)
    assert code == 200 and b"px" in body
    assert _get(srv, "/api/testnet", v)[0] == 200                    # the pages a team link is for still open

    def boom(q):
        raise RuntimeError("secret detail at C:\\\\Users\\\\User\\\\apex")
    srv.routes["/api/testnet"] = boom
    code, body = _get(srv, "/api/testnet", v)
    assert code == 500 and json.loads(body) == {"error": "server error (RuntimeError)"}
    code, body = _get(srv, "/api/testnet", TOKEN)
    assert code == 500 and "trace" in json.loads(body) and "secret detail" in json.loads(body)["error"]


def test_an_exception_outside_the_api_answers_500_and_bad_params_answer_400_with_an_audit_line(srv, monkeypatch):
    monkeypatch.setattr(S.T, "export_rows", lambda kind, account: (_ for _ in ()).throw(ConnectionError("exchange unreachable")))
    code, body = _get(srv, "/export/fills.csv", cookie=TOKEN)        # the connection used to drop with no answer
    assert code == 500 and body == b"server error"
    assert "GET /export/fills.csv: ConnectionError" in (D.APP / "server.log").read_text()
    for bad in ([1], "x", 7):
        code, body = _get(srv, "/api/control", TOKEN, "POST", {"action": "testnet.force", "params": bad})
        assert code == 400 and json.loads(body)["error"] == "params must be an object"
    audit = [json.loads(x) for x in C.AUDIT.read_text().splitlines()]
    assert sum(1 for a in audit if a.get("action") == "testnet.force" and a["ok"] is False) == 3 and not (D.TESTNET / "FORCE").exists()
    assert _get(srv, "/api/control", TOKEN, "POST", {"action": "testnet.force"})[0] == 200 and (D.TESTNET / "FORCE").exists()
    monkeypatch.setattr(C, "execute", lambda *a, **k: (_ for _ in ()).throw(ZeroDivisionError("x")))
    code, body = _get(srv, "/api/control", TOKEN, "POST", {"action": "testnet.force", "params": {}})
    assert code == 500 and json.loads(body) == {"ok": False, "error": "server error (ZeroDivisionError)"}


def test_force_is_used_up_once_the_cycle_was_entered_even_if_it_raised(tmp_path, monkeypatch):
    """Review, 2026-11-18: a forced pass whose cycle raised after orders went out kept FORCE, so every following hour was forced."""
    from apex.live import stack_testnet as tn
    from apex.live import stack_exec as se
    import contextlib
    force = tmp_path / "FORCE"
    force.write_text("x", encoding="utf-8")
    monkeypatch.setattr(tn, "FORCE_FILE", force)
    monkeypatch.setattr(tn, "runner", lambda env=None: "stack_combo")
    monkeypatch.setattr(se, "state_lock", contextlib.nullcontext)
    monkeypatch.setattr(se, "runner_args", lambda n: {})

    def boom(*a, **k):
        tn.CYCLE["entered"] = True
        raise RuntimeError("sharing violation after the orders")
    monkeypatch.setattr(tn, "run_testnet", boom)
    for n in range(1, tn.FORCE_TRIES + 1):                                          # lane G: a lost connection keeps it, for FORCE_TRIES passes
        with pytest.raises(RuntimeError):
            tn.one_pass(env={})
        assert force.exists() == (n < tn.FORCE_TRIES)
    assert json.loads((tmp_path / "FORCE.tries").read_text())["dropped"]
    force.write_text("x", encoding="utf-8")

    def refused(*a, **k):                                                           # never reached the cycle: kept for the next pass
        return {"status": "fallback_paper", "testnet": None}
    monkeypatch.setattr(tn, "run_testnet", refused)
    tn.one_pass(env={})
    assert force.exists()


def test_a_dead_loop_that_was_started_reads_stopped_not_opt_in(tmp_path, monkeypatch):
    from apex.app import data as D
    monkeypatch.setattr(D, "STATE", tmp_path)
    (tmp_path / "locks").mkdir()
    (tmp_path / "locks" / "mainnet.pid").write_text("999999", encoding="utf-8")
    monkeypatch.setattr(D, "_proc_info", lambda pid: None)
    running, pid, info, note = D._loop_state("mainnet")
    assert running is False and "stopped" in note
