"""Lane E1 (2026-11-18): alerting and state durability. Regression tests for each finding of the ops audit.

C1 the phone hears when the PC is off or a loop is quiet; C3 mainnet notices go through a durable outbox; H1 an alert is delivered only
when the phone took it, with cleared messages and daily reminders; H2 sending comes before logging; H4 durable writes and safe reads,
risk.json failing closed; M1 clock skew; M4 no test writes the owner's state/; L2 redaction of bare keys and the alert topic.
No test here reaches the network: every send is a fake."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import pytest
import requests

from apex import alert_config, fsutil, hl_status as H


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                      # every relative state path lands in this test's own folder
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("a real HTTP POST would have been made"))
    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("a real HTTP GET would have been made"))
    monkeypatch.setattr(H, "ALERT_LOG", tmp_path / "logs" / "hl_alerts.log")
    return tmp_path


class Resp:
    status_code = 200

    def raise_for_status(self):
        return None


# ------------------------------------------------------------------------------------------------ H4 fsutil
def test_write_durable_fsyncs_before_the_rename_keeps_the_newest_version_as_bak_and_leaves_no_temp(tmp_path, monkeypatch):
    """The .bak holds the NEW bytes, written first (review of lane E1): a fallback is never older than the last write."""
    p = tmp_path / "risk.json"
    synced = []
    real = os.fsync
    monkeypatch.setattr(fsutil.os, "fsync", lambda fd: synced.append(fd) or real(fd))
    fsutil.write_durable(p, {"peak": 1.0})
    assert json.loads(p.read_text()) == {"peak": 1.0} == json.loads((tmp_path / "risk.json.bak").read_text()) and synced
    fsutil.write_durable(p, {"peak": 2.0})
    assert json.loads((tmp_path / "risk.json.bak").read_text()) == {"peak": 2.0}
    p.write_bytes(b"\x00" * 120)                     # NTFS after a power cut: the rename kept, the data lost
    assert fsutil.read_json_safe(p, {}, notify=lambda m: None) == {"peak": 2.0}
    fsutil.write_durable(p, {"peak": 3.0})
    assert json.loads((tmp_path / "risk.json.bak").read_text()) == {"peak": 3.0}
    assert sorted(x.name for x in tmp_path.iterdir() if not x.name.endswith(".corrupt")) == ["risk.json", "risk.json.bak"]     # no temp left
    fsutil.write_durable(tmp_path / "raw.bin", b"\x01\x02")
    assert (tmp_path / "raw.bin").read_bytes() == b"\x01\x02"


def test_read_json_safe_falls_back_to_the_bak_and_tells_the_owner_once(tmp_path):
    p, told = tmp_path / "s.json", []
    assert fsutil.read_json_safe(p, {"x": 1}) == {"x": 1}                    # no file: the default, without a word
    fsutil.write_durable(p, {"v": 1})
    fsutil.write_durable(p, {"v": 2})
    p.write_bytes(b"\x00" * 50)
    st = {}
    for _ in range(3):
        assert fsutil.read_json_safe(p, {}, notify=told.append, status=st) == {"v": 2} and st["source"] == "bak"
    assert len(told) == 1 and ".bak" in told[0]
    (tmp_path / "s.json.bak").write_bytes(b"{half")
    with pytest.raises(fsutil.CorruptFile):
        fsutil.read_json_safe(p, {}, strict=True, notify=told.append)
    assert isinstance(fsutil.CorruptFile("x"), ValueError)
    assert fsutil.read_json_safe(p, {"d": 0}, notify=told.append) == {"d": 0}
    fsutil.write_durable(p, {"v": 3})
    assert fsutil.read_json_safe(p, {}) == {"v": 3} and not (tmp_path / "s.json.corrupt").exists()
    assert not fsutil.is_corrupt(tmp_path / "s.json.bak") and not fsutil.is_corrupt(p)       # the write repaired both and not fsutil.is_corrupt(tmp_path / "none.json")


def test_a_runner_file_torn_by_a_power_cut_reads_its_bak_instead_of_failing_every_hour(tmp_path, monkeypatch):
    from apex.live import hl_core_exec as hx, order_gate as og
    monkeypatch.setattr(fsutil, "_tell_corrupt", lambda *a: None)
    for load, save in ((hx._load, hx._save), (og._load, og._save)):
        p = tmp_path / f"{load.__module__.split('.')[-1]}_state.json"
        save(p, {"peak": 100.0})
        save(p, {"peak": 110.0})
        p.write_bytes(b"\x00" * 120)
        assert load(p) == {"peak": 110.0}
        (p.with_name(p.name + ".bak")).unlink()
        with pytest.raises(ValueError):              # neither readable: it still stops, as before (never a silent reset)
            load(p)


def test_hl_core_exec_keeps_its_mixed_line_endings():
    raw = Path(__file__).resolve().parents[1].joinpath("apex", "live", "hl_core_exec.py").read_bytes()
    assert raw.count(b"\r\n") > 400 and raw.count(b"\n") - raw.count(b"\r\n") > 0
    assert b"        return read_json_safe(p, {}, strict=True)\r\n" in raw


# ------------------------------------------------------------------------------------------------ H4 mainnet risk.json fails closed
def test_an_unreadable_mainnet_risk_json_reads_as_tripped_never_as_clear(tmp_path):
    from apex.live import mainnet as M
    assert M.risk_tripped() == ""
    M.BOOK.mkdir(parents=True)
    M.RISK.write_bytes(b"\x00" * 120)
    assert M.risk_tripped() == M.RISK_UNREADABLE and M._load(M.RISK) == {"tripped": M.RISK_UNREADABLE}
    M._save(M.RISK, {"peak": 5000.0, "tripped": "drawdown 10.2%"})
    assert M.risk_tripped() == "drawdown 10.2%"


def test_the_armed_pass_holds_under_halt_and_tells_the_owner_when_risk_json_is_unreadable(monkeypatch):
    from tests.test_mainnet import ENV, armed_pass
    from apex.live import mainnet as M
    ex, post, events, said = armed_pass(monkeypatch, {"BTC": 0.01})
    seen = []
    from apex.live import stack_exec as se
    monkeypatch.setattr(se, "run", lambda **k: seen.append(k["limits_only"]) or {"status": "watched"})
    M.BOOK.mkdir(parents=True, exist_ok=True)
    M.RISK.write_bytes(b"\x00" * 64)
    r = M.one_pass(env=ENV, post=post, exchange=ex)                          # the first look holds: a file held by a scanner is not damaged
    assert r["status"] == "held" and not M.HALT.exists() and seen == [] and said == []
    M.one_pass(env=ENV, post=post, exchange=ex)
    assert M.HALT.exists() and seen == [True]                                # limits only: nothing opens, nothing is flattened on a guess
    assert len(said) == 1 and "HALTED" in said[0] and "risk.json" in said[0] and "FLATTEN" in said[0]
    M.one_pass(env=ENV, post=post, exchange=ex)
    assert len(said) == 1                                                    # told once


# ------------------------------------------------------------------------------------------------ C3 the mainnet outbox
def test_a_mainnet_notice_that_cannot_be_sent_is_kept_and_retried_until_the_phone_takes_it(monkeypatch):
    from apex.live import mainnet as M
    got, down = [], [True]

    def send(text, screen):
        if down[0]:
            e = H.AlertFailed("the phone did not take it")
            e.channels = {"phone": "failed: ConnectionError", "screen": "sent" if screen else "-"}
            raise e
        got.append((text, screen))
    t0 = pd.Timestamp("2026-11-18 10:00", tz="UTC")
    M.notice("APEX MAINNET DISARMED: x", now=t0)
    M.notice("APEX MAINNET DISARMED: x", now=t0)                             # the same notice while it waits: deduplicated
    assert len(M.outbox_rows()) == 1
    r = M.flush_outbox(t0, send)
    row = M.outbox_rows()[0]
    assert r["failed"] == 1 and row["tries"] == 1 and row["shown"] and not row.get("sent")
    assert M.flush_outbox(t0 + pd.Timedelta(seconds=30), send)["failed"] == 0      # backoff: not due yet
    M.flush_outbox(t0 + pd.Timedelta(minutes=1), send)
    assert M.outbox_rows()[0]["tries"] == 2 and M.outbox_rows()[0]["next"] == (t0 + pd.Timedelta(minutes=3)).isoformat()
    down[0] = False
    assert M.flush_outbox(t0 + pd.Timedelta(minutes=3), send)["sent"] == 1
    assert got == [("(from 10:00 UTC) APEX MAINNET DISARMED: x", False)] and M.outbox_rows()[0]["sent"]      # the phone only; late, so dated
    assert M.flush_outbox(t0 + pd.Timedelta(minutes=10), send)["sent"] == 0 and len(got) == 1          # never twice


def test_a_notice_past_its_retries_is_kept_and_reported_never_dropped(monkeypatch):
    from apex.live import mainnet as M
    monkeypatch.setattr(M, "OUTBOX_MAX_TRIES", 2)

    def send(text, screen):
        raise ConnectionError("down")
    t0 = pd.Timestamp("2026-11-18 10:00", tz="UTC")
    M.notice("APEX MAINNET: a limit tripped", now=t0)
    M.flush_outbox(t0, send)
    M.flush_outbox(t0 + pd.Timedelta(minutes=5), send)
    row = M.outbox_rows()[0]
    assert row["gave_up"] and row["tries"] == 2
    lines, bad = H.mainnet_lines(pd.Timestamp("2026-11-18 10:30"))
    assert any("have not reached the phone" in b and "limit tripped" in b for b in bad) and "past their retries" in lines[0]


def test_tell_once_does_not_record_a_notice_as_told_when_it_could_not_even_be_queued(monkeypatch):
    from apex.live import mainnet as M
    monkeypatch.setattr(M, "notice", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    monkeypatch.setattr(H, "popup", lambda *a, **k: (_ for _ in ()).throw(H.AlertFailed("offline")))
    M._tell_once("host", "bad name", "APEX MAINNET IS NOT RUNNING")
    assert M._load(M.TOLD).get("host") is None                               # tried again at the next pass
    monkeypatch.setattr(H, "popup", lambda *a, **k: {"phone": "sent"})
    M._tell_once("host", "bad name", "APEX MAINNET IS NOT RUNNING")
    assert M._load(M.TOLD)["host"] == "bad name"


def test_the_disarmed_notice_goes_through_the_outbox_and_the_hourly_tick_retries_it(monkeypatch):
    from apex.live import mainnet as M
    calls = []

    def popup(text, screen=True, strict=False):
        calls.append(text)
        raise H.AlertFailed("offline")
    monkeypatch.setattr(H, "popup", popup)
    assert M._alert("APEX MAINNET DISARMED: readiness failed") is True      # queued, so the told-record may be written
    assert len(M.outbox_rows()) == 1 and calls == ["APEX MAINNET DISARMED: readiness failed"]
    monkeypatch.setattr(H, "popup", lambda text, screen=True, strict=False: calls.append(("phone", text)) or {"phone": "sent"})
    M._save(M.OUTBOX.with_name("x.json"), {})
    rows = M.outbox_rows()
    rows[0]["next"] = "2026-01-01T00:00:00+00:00"
    M._outbox_write(rows)
    H._flush_mainnet_outbox()                                                # what hl_status.alert does each hour
    assert calls[-1][0] == "phone" and calls[-1][1].endswith(") APEX MAINNET DISARMED: readiness failed") and M.outbox_rows()[0]["sent"]


def test_hl_status_reports_mainnet_disarmed_with_positions_and_a_trip(tmp_path):
    from apex.live import mainnet as M
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    M.STATE.mkdir(parents=True)
    (M.STATE / "ARMED.disarmed_20261118T100000").write_text("{}")
    M._save(M.READY, {"ran": now.isoformat(), "account": {"positions": {"BTC": 0.01, "ETH": -1.0}}})
    M._save(M.RISK, {"tripped": "real account drawdown 10.4%"})
    lines, bad = H.mainnet_lines(now)
    assert any("DISARMED with 2 position(s) open (BTC, ETH)" in b for b in bad)
    assert any("mainnet is flat after a limit: real account drawdown 10.4%" in b for b in bad)
    M._save(M.ARMED, {"at": "now"})
    M.RISK.write_bytes(b"")
    lines, bad = H.mainnet_lines(now)
    assert len(bad) == 1 and "counts as TRIPPED" in bad[0]
    assert H.mainnet_lines(now, tmp_path / "none") == ([], [])


# ------------------------------------------------------------------------------------------------ H1 / H2 delivery
def test_with_a_topic_the_screen_alone_is_not_delivery_and_the_phone_is_retried_next_hour_without_the_screen(monkeypatch):
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc"})
    seen = []

    def notify(text, screen=True):
        seen.append(screen)
        return {"phone": "failed: ConnectionError", "screen": "sent"} if len(seen) == 1 else {"phone": "sent"}
    monkeypatch.setattr(H, "popup", notify)
    monkeypatch.setattr(H, "check", lambda **kw: ([], ["the market recorder has stopped: last write 15 min ago"]))
    p = Path("alerts.json")
    H.alert(path=p, notify=notify)
    saved = json.loads(p.read_text())
    assert saved["problems"] == [] and saved["last_delivery"]["delivered"] is False and saved["screen_only"]
    monkeypatch.setattr(H, "check", lambda **kw: ([], ["the market recorder has stopped: last write 75 min ago"]))
    H.alert(path=p, notify=notify)
    assert seen == [True, False] and json.loads(p.read_text())["last_delivery"]["delivered"] is True
    H.alert(path=p, notify=notify)
    assert len(seen) == 2


def test_popup_sends_first_and_a_log_that_cannot_be_written_does_not_stop_it(monkeypatch, tmp_path):
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc"})
    order = []
    monkeypatch.setattr(requests, "post", lambda url, **k: order.append("post") or Resp())
    (tmp_path / "logs").mkdir()
    blocked = tmp_path / "logs" / "dir"
    blocked.mkdir()
    monkeypatch.setattr(H, "ALERT_LOG", blocked)                              # open() of a directory fails: as a full disk would
    out = H.popup("APEX test")                                                     # on Windows the screen message is sent too
    assert out.get("phone") == "sent" and order[0] == "post"
    monkeypatch.setattr(requests, "post", lambda url, **k: (_ for _ in ()).throw(requests.ConnectionError("x")))
    with pytest.raises(H.AlertFailed):
        H.popup("APEX test")
    assert H.phone_taken({"phone": "failed: X", "screen": "sent"}) is False and H.phone_taken({"screen": "sent"}) and H.phone_taken(None)


def test_fund_tick_survives_a_log_it_cannot_open():
    src = Path(__file__).resolve().parents[1].joinpath("scripts", "fund_tick.py").read_text(encoding="utf-8")
    i = src.index('log = open(LOG, "a"')
    assert src.rfind("try:", 0, i) > src.rfind("\n\n", 0, i) and "log = open(os.devnull" in src[i:i + 300]


def test_kind_keeps_names_with_numbers_apart_and_folds_measures_and_times():
    k = H._kind
    assert k("multi_fade_25 has FAILED its forward rule") != k("multi_fade_50 has FAILED its forward rule")
    assert k("pm_core_10 x") != k("pm_core_15 x") and k("XYZ100 a") != k("XYZ200 a")
    assert k("recorder stopped: last write 12 min ago") == k("recorder stopped: last write 72 min ago")
    for a, b in (("drawdown 10.2%", "drawdown 9.1%"), ("hedge gap +1.50% of equity", "hedge gap -2.00% of equity"), ("$1,234.50 left", "$99 left"),
                 ("slippage 12 bp", "slippage 30 bp"), ("not run for 3 h", "not run for 14 h"), ("use 2.1x", "use 3x"), ("30 s", "45 s"),
                 ("failed at 2026-11-18T06:00 UTC", "failed at 2026-11-18T07:00 UTC"), ("for 3 hours in a row", "for 4 hours in a row"),
                 ("object at 0x7f00aa", "object at 0x7f00bb")):
        assert k(a) == k(b), (a, b)


def test_a_cleared_problem_is_said_and_the_no_outside_watch_problem_is_repeated_daily(monkeypatch):
    sent = []
    now = [pd.Timestamp("2026-11-18 10:00", tz="UTC")]
    monkeypatch.setattr(H.pd.Timestamp, "now", staticmethod(lambda tz=None: now[0]))
    probs = [["the market recorder has stopped: last write 15 min ago"]]
    monkeypatch.setattr(H, "check", lambda **kw: ([], H.heartbeat_lines()[1] + probs[0]))
    p = Path("alerts.json")
    H.alert(path=p, notify=sent.append)
    assert len(sent) == 1 and "nothing outside this PC notices" in sent[0] and "recorder" in sent[0]
    probs[0] = []
    now[0] += pd.Timedelta(hours=1)
    H.alert(path=p, notify=sent.append)
    assert len(sent) == 2 and sent[1] == "APEX: Cleared: the market recorder has stopped: last write 15 min ago"
    for h in range(2, 24):
        now[0] = pd.Timestamp("2026-11-18 10:00", tz="UTC") + pd.Timedelta(hours=h)
        H.alert(path=p, notify=sent.append)
    assert len(sent) == 2
    now[0] = pd.Timestamp("2026-11-19 10:00", tz="UTC")
    H.alert(path=p, notify=sent.append)
    assert len(sent) == 3 and "nothing outside this PC notices" in sent[2]                    # once a day until it is set
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc"})                # a topic: the dead-man is on by default
    assert H.heartbeat_lines()[1] == []
    assert H.open_problems(p) and "nothing outside" in H.open_problems(p)[0]


def test_the_daily_summary_reminds_of_open_problems():
    from apex.app import daily
    desk = {"active": "live", "live": {"ok": True, "equity": 100.0, "windows": {}}}
    t = daily.text(desk, [], ["the fast watch has not run for 40 min", "b", "c", "d"])
    assert "Still open (4): the fast watch has not run for 40 min | b | c | ..." in t
    assert "Still open" not in daily.text(desk, [], [])


# ------------------------------------------------------------------------------------------------ C1 heartbeat, dead-man, loops
def test_the_heartbeat_address_is_registered_from_settings_and_pinged_with_each_beat(tmp_path):
    with pytest.raises(ValueError):
        alert_config.register_heartbeat("http://hc-ping.example/abc")
    alert_config.register_heartbeat("https://hc-ping.example/abc")
    assert alert_config.heartbeat_url() == "https://hc-ping.example/abc"
    got = []
    assert alert_config.beat("testnet", get=lambda url, timeout: got.append(url) or Resp()) == "sent" and got == ["https://hc-ping.example/abc"]
    assert alert_config.last_beat("testnet")
    assert alert_config.beat("tick", get=lambda url, timeout: (_ for _ in ()).throw(requests.ConnectionError("x"))) == "failed: ConnectionError"
    alert_config.register_heartbeat("")
    assert alert_config.beat("tick") == "off" and alert_config.last_beat("tick")


def test_the_testnet_loop_and_both_hourly_ticks_beat():
    root = Path(__file__).resolve().parents[1]
    assert 'beat("testnet")' in (root / "apex" / "live" / "stack_testnet.py").read_text(encoding="utf-8")
    ft = (root / "scripts" / "fund_tick.py").read_text(encoding="utf-8")
    assert ft.index('isolated("beat", beat)') < ft.index('isolated("hl_limits", hl_limits)') and 'isolated("heartbeat", heartbeat)' in ft
    assert 'beat("tick"' in (root / "scripts" / "hl_tick.py").read_text(encoding="utf-8")


def _qa_sandbox(tmp_path, monkeypatch):
    from apex.live import quiet_alert as qa
    m = tmp_path / "state" / "mainnet"
    (m / "book").mkdir(parents=True, exist_ok=True)
    for name, p in (("MAINNET", m), ("ARMED", m / "ARMED"), ("HALT", m / "HALT"), ("WATCH", m / "book" / "last_watch.json"), ("HELD", m / "held.json"),
                    ("STATE", m / "quiet_alert.json"), ("LOCK", tmp_path / "state" / "locks" / "quiet_alert.lock")):
        monkeypatch.setattr(qa, name, p)
    monkeypatch.setattr(qa, "_popup", lambda text: pytest.fail("a real alert"))
    return qa


def test_the_watcher_says_when_the_hourly_tick_goes_quiet_and_when_it_is_back(tmp_path, monkeypatch):
    qa = _qa_sandbox(tmp_path, monkeypatch)
    got = []
    t0 = pd.Timestamp("2026-11-18 10:00")
    bp = alert_config.beat_path("tick")
    bp.write_text(json.dumps({"at": "2026-11-18T10:00:00+00:00"}))
    for m in range(0, 200):                                                  # the loop looks every minute; no tick after 10:00
        qa.check(t0 + pd.Timedelta(minutes=m), got.append)
    assert len(got) == 1 and got[0].startswith("APEX: the hourly tick") and "has not run for 2 h 31 m" in got[0]
    bp.write_text(json.dumps({"at": "2026-11-18T13:12:00+00:00"}))
    qa.check(t0 + pd.Timedelta(minutes=200), got.append)
    assert len(got) == 2 and got[1] == "APEX: the hourly tick is running again after 3 h 12 m."
    qa.check(t0 + pd.Timedelta(minutes=201), got.append)
    assert len(got) == 2


def test_after_the_pc_slept_the_loops_get_their_time_again(tmp_path, monkeypatch):
    qa = _qa_sandbox(tmp_path, monkeypatch)
    got = []
    t0 = pd.Timestamp("2026-11-18 10:00")
    alert_config.beat_path("testnet").write_text(json.dumps({"at": "2026-11-18T10:00:00+00:00"}))
    qa.check(t0, got.append)
    qa.check(t0 + pd.Timedelta(hours=5), got.append)                          # woke after five hours
    assert got == []


def test_the_dead_man_says_pc_back_online_after_a_delivered_message(tmp_path, monkeypatch):
    qa = _qa_sandbox(tmp_path, monkeypatch)
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc"})
    posts, got = [], []
    post = lambda url, data=None, headers=None, timeout=None: posts.append(url) or Resp()
    t0 = pd.Timestamp("2026-11-18 10:00")
    qa.check(t0, got.append, deadman=True, post=post)
    r = qa.check(t0 + pd.Timedelta(minutes=192), got.append, deadman=True, post=post)        # off from 10:00 to 13:12
    assert got == ["APEX: PC back online after 3 h 12 m of silence (reporting again after 192 min)."] and r["deadman"]["status"] == "scheduled"


def test_a_failed_all_clear_is_owed_and_sent_later(tmp_path, monkeypatch):
    qa = _qa_sandbox(tmp_path, monkeypatch)
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc"})
    post = lambda url, data=None, headers=None, timeout=None: Resp()
    fail = [True]
    got = []

    def phone(text):
        if fail[0]:
            raise ConnectionError("x")
        got.append(text)
    t0 = pd.Timestamp("2026-11-18 10:00")
    qa.check(t0, phone, deadman=True, post=post)
    r = qa.check(t0 + pd.Timedelta(minutes=100), phone, deadman=True, post=post)
    assert r["deadman"]["owed"].startswith("APEX: PC back online after 1 h 40 m")
    fail[0] = False
    qa.check(t0 + pd.Timedelta(minutes=106), phone, deadman=True, post=post)
    assert got and got[0].startswith("APEX: PC back online after 1 h 40 m")


# ------------------------------------------------------------------------------------------------ M1 clock
def test_the_clock_is_measured_from_the_date_header_and_a_skew_over_five_seconds_alerts(tmp_path):
    from apex import http_keepalive as hk

    class R:
        headers = {"Date": "Wed, 18 Nov 2026 10:00:00 GMT"}
    hk._note("https://api.hyperliquid.xyz/info", R())
    assert hk.server_clock() is not None and hk.date_of(R()) == pd.Timestamp("2026-11-18 10:00", tz="UTC").timestamp()
    health = tmp_path / "health.json"
    health.write_text(json.dumps({"last_ok": "x"}))
    srv = pd.Timestamp("2026-11-18 10:00", tz="UTC").timestamp()
    rec = H.record_clock(fetch=lambda: srv, health=health, local=lambda: srv + 7.5)
    assert rec["skew_s"] == 7.5 and json.loads(health.read_text())["last_ok"] == "x"
    lines, bad = H.clock_lines(health, pd.Timestamp("2026-11-18 10:30"))
    assert "+7.5 s" in lines[0] and bad == []                                # one reading over 5 s: not yet (review of lane E1)
    H.record_clock(fetch=lambda: srv, health=health, local=lambda: srv + 7.5)
    lines, bad = H.clock_lines(health, pd.Timestamp("2026-11-18 10:30"))
    assert len(bad) == 1 and "8 s ahead of" in bad[0]                        # two in a row
    H.record_clock(fetch=lambda: srv, health=health, local=lambda: srv - 2.0)
    H.record_clock(fetch=lambda: srv, health=health, local=lambda: srv - 12.0)
    assert "12 s behind" in H.clock_lines(health, pd.Timestamp("2026-11-18 10:30"))[1][0]      # one over 10 s is enough
    H.record_clock(fetch=lambda: srv, health=health, local=lambda: srv - 2.0)
    assert H.clock_lines(health, pd.Timestamp("2026-11-18 10:30"))[1] == []
    assert H.record_clock(fetch=lambda: None, health=health)["status"] == "no server time"
    assert H.record_clock(fetch=lambda: 1 / 0, health=health)["status"].startswith("failed")


# ------------------------------------------------------------------------------------------------ M4 the state/ guard
def test_the_guard_sees_a_write_under_the_real_state_folder_and_honours_the_allowlist(monkeypatch):
    from tests import conftest as C
    target = os.path.join(C.REAL_STATE, "fund", "health.json")
    before = list(C._GUARD["hits"])
    C._audit("open", (target, "r", 0))
    C._audit("open", (os.path.join(C.REAL_STATE, "..", "elsewhere.json"), "w", 0))
    assert C._GUARD["hits"] == before
    C._audit("open", (target, "w", 0))
    C._audit("os.rename", ("/tmp/x.tmp", target, None, None))
    assert len(C._GUARD["hits"]) == len(before) + 2
    del C._GUARD["hits"][len(before):]                                        # this test's own probes are not a failure
    monkeypatch.setattr(C, "STATE_WRITE_ALLOW", (os.path.join(C.REAL_STATE, "fund"),))
    C._audit("open", (target, "a", 0))
    assert C._GUARD["hits"] == before


# ------------------------------------------------------------------------------------------------ L2 redaction
def test_redact_masks_a_bare_64_hex_key_and_the_alert_topic(monkeypatch):
    from apex.app import data as D
    alert_config.save({"server": "https://ntfy.sh", "topic": "apex-secretname123"})
    monkeypatch.setenv("APEX_ALERT_URL", "https://ntfy.example/other-topic-9")
    key = "ab" * 32
    out = D.redact(f"key {key} posted to https://ntfy.sh/apex-secretname123 and https://ntfy.example/other-topic-9; commit {'c' * 40}")
    assert key not in out and "apex-secretname123" not in out and "other-topic-9" not in out and "c" * 40 in out
    assert "0x[redacted-64-hex]" in D.redact("0x" + key)
