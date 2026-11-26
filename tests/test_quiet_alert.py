"""The quiet-loop alert (apex/live/quiet_alert.py): one alert when the armed mainnet loop stops checking limits, reminders at widening
gaps, one all-clear; nothing while mainnet is not armed; and the off-machine dead-man message, on whenever a phone topic is set (lane E1).

No test here can reach the owner: every send is a fake, and the autouse fixture below makes a real one fail the test."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
import requests

from apex import alert_config
from apex.live import quiet_alert as qa

T0 = pd.Timestamp("2026-11-18 10:00:00")
REAL = {n: getattr(qa, n) for n in ("ARMED", "HALT", "HELD", "WATCH")}      # the module's own paths, before the fixture below moves them


def at(minutes: float) -> pd.Timestamp:
    return T0 + pd.Timedelta(minutes=minutes)


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Every path under a temporary folder, and no way out: the real popup and any real HTTP call fail the test that makes them."""
    m = tmp_path / "state" / "mainnet"
    (m / "book").mkdir(parents=True)
    for name, p in (("MAINNET", m), ("ARMED", m / "ARMED"), ("HALT", m / "HALT"), ("WATCH", m / "book" / "last_watch.json"), ("HELD", m / "held.json"),
                    ("STATE", m / "quiet_alert.json"), ("LOCK", tmp_path / "state" / "locks" / "quiet_alert.lock")):
        monkeypatch.setattr(qa, name, p)
    monkeypatch.setattr(qa, "_popup", lambda text: pytest.fail(f"a real alert would have been sent: {text[:60]}"))
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("a real HTTP POST would have been made"))
    monkeypatch.setattr(requests, "delete", lambda *a, **k: pytest.fail("a real HTTP DELETE would have been made"))
    return m


def arm(when=T0, at_key=True):
    qa.ARMED.write_text(json.dumps({"at": when.tz_localize("UTC").isoformat(), "by": "owner", "cap_usd": 5000.0} if at_key else {}), encoding="utf-8")


def watched(when):
    qa.WATCH.write_text(json.dumps({"ran": when.isoformat(), "no_price": [], "margin_use": 0.4}), encoding="utf-8")     # as stack_exec.run writes it


class Phone:
    def __init__(self, fail=0):
        self.got, self.fail = [], fail

    def __call__(self, text):
        if self.fail:
            self.fail -= 1
            raise ConnectionError("no route")
        self.got.append(text)


def run(phone, minutes, **kw):
    """A look every minute over the given minutes, as the loop does."""
    out = None
    for m in minutes:
        out = qa.check(at(m), phone, **kw)
    return out


# ------------------------------------------------------------------------------------------------ the quiet alert
def test_nothing_is_sent_while_mainnet_is_not_armed():
    phone = Phone()
    watched(at(-3000))                                                       # a watch file from days ago, and no ARMED
    r = run(phone, range(0, 300))
    assert r["status"] == "off" and phone.got == []


def test_a_loop_that_keeps_watching_sends_nothing():
    phone = Phone()
    arm()
    for m in range(0, 180):
        if m % 5 == 0:
            watched(at(m))
        r = qa.check(at(m + 0.5), phone)
        assert r["status"] == "ok"
    assert phone.got == []


def test_twelve_minutes_is_not_quiet_and_thirteen_is():
    phone = Phone()
    arm(at(-60))
    watched(at(0))
    assert qa.check(at(12), phone)["status"] == "ok" and phone.got == []
    assert qa.check(at(12.5), phone)["status"] == "quiet" and len(phone.got) == 1
    assert "13 min" in phone.got[0] or "12 min" in phone.got[0]
    assert "last at 10:00 UTC" in phone.got[0] and "not being checked" in phone.got[0]


def test_one_alert_then_reminders_at_widening_gaps_then_one_all_clear():
    phone = Phone()
    arm(at(-600))
    watched(at(0))
    sent_at = []
    for m in range(1, 24 * 60):                                              # a whole day of looking every minute
        n = len(phone.got)
        qa.check(at(m), phone)
        if len(phone.got) > n:
            sent_at.append(m)
    assert sent_at == [13, 73, 193, 433, 793, 1153]                          # the alert, then +1 h, +2 h, +4 h, +6 h, +6 h: six in a day, not 288
    assert phone.got[0].startswith("APEX MAINNET LOOP IS QUIET") and all("still quiet" in x for x in phone.got[1:])
    for m in range(24 * 60, 24 * 60 + 120):                                  # the loop is back, watching every five minutes
        if m % 5 == 0:
            watched(at(m))
        r = qa.check(at(m + 0.5), phone)
        assert r["status"] == "ok" and r["episode"] is None
    assert len(phone.got) == 7 and "watching again" in phone.got[-1] and "1440 min of silence" in phone.got[-1]      # one all-clear, then nothing


def test_a_second_silence_is_a_new_episode():
    phone = Phone()
    arm(at(-600))
    watched(at(0))
    run(phone, range(1, 20))
    watched(at(20))
    run(phone, range(20, 25))
    run(phone, range(25, 40))                                                # quiet again from 10:20
    assert [x[:18] for x in phone.got] == ["APEX MAINNET LOOP ", "APEX mainnet loop ", "APEX MAINNET LOOP "]


def test_armed_and_never_started_counts_from_the_arming_not_from_an_old_watch():
    phone = Phone()
    watched(at(-5000))                                                       # left from an earlier armed run
    arm(at(0))
    assert run(phone, range(0, 13))["status"] == "ok" and phone.got == []
    assert qa.check(at(13), phone)["status"] == "quiet"
    assert len(phone.got) == 1 and "none since 10:00 UTC" in phone.got[0]


def test_an_armed_file_with_no_readable_time_counts_from_when_the_watcher_first_saw_it():
    phone = Phone()
    arm(at_key=False)
    assert run(phone, range(100, 113))["status"] == "ok"
    assert qa.check(at(113), phone)["status"] == "quiet" and len(phone.got) == 1


def test_the_loops_own_hold_reason_is_passed_on():
    phone = Phone()
    arm(at(-600))
    watched(at(0))
    qa.HELD.write_text(json.dumps({"since": str(at(1)), "why": "Mainnet account readable: ConnectionError", "alerted": False}), encoding="utf-8")
    qa.check(at(14), phone)
    assert "holding: Mainnet account readable: ConnectionError" in phone.got[0]


def test_halt_does_not_pause_the_watch():
    # Audit Y01 (2026-11-21): this test used to assert that HALT paused the watch ("under HALT the loop does not check limits, by design").
    # Since 2026-11-18 the loop checks limits under HALT and writes its sign of life every pass, and HALT leaves positions open, so a
    # silent loop under HALT is reported like any other.
    phone = Phone()
    arm(at(-600))
    watched(at(0))
    qa.HALT.write_text("owner", encoding="utf-8")
    assert run(phone, range(1, 12))["status"] == "halted" and phone.got == []
    r = run(phone, range(12, 20))
    assert r["status"] == "quiet" and len(phone.got) == 1 and "HALTED" in phone.got[0]


def test_the_all_clear_waits_for_a_real_check_not_for_halt_being_lifted():
    phone = Phone()
    arm(at(-600))
    watched(at(0))
    run(phone, range(1, 20))                                                 # alerted at 10:13
    qa.HALT.write_text("owner", encoding="utf-8")
    run(phone, range(20, 40))
    qa.HALT.unlink()
    r = run(phone, range(40, 45))                                            # HALT no longer restarts the count (audit Y01): still quiet
    assert r["status"] == "quiet" and r["episode"]["alerted"] and len(phone.got) == 1
    watched(at(45))
    r = qa.check(at(45.5), phone)
    assert r["episode"] is None and len(phone.got) == 2 and "completed at 10:45 UTC after 45 min" in phone.got[1]


def test_disarming_ends_an_episode_without_a_message():
    phone = Phone()
    arm(at(-600))
    watched(at(0))
    run(phone, range(1, 20))
    assert len(phone.got) == 1
    qa.ARMED.unlink()
    r = run(phone, range(20, 200))
    assert r["status"] == "off" and r["episode"] is None and len(phone.got) == 1


def test_an_alert_that_could_not_be_sent_is_tried_again_after_five_minutes_not_every_minute():
    phone = Phone(fail=2)
    arm(at(-600))
    watched(at(0))
    tries = []
    orig = phone.__call__

    def counting(text):
        tries.append(text)
        return orig(text)
    r = None
    for m in range(13, 30):
        r = qa.check(at(m), counting)
        if m == 13:
            assert r["error"].startswith("ConnectionError") and r["episode"]["alerted"] is None
    assert len(tries) == 3 and len(phone.got) == 1                           # 13 (failed), 18 (failed), 23 (sent): three tries in 17 looks
    assert r["episode"]["alerted"] == "2026-11-18T10:23:00" and r["error"] is None
    run(counting, range(30, 60))
    assert len(tries) == 3                                                   # once sent, nothing more until the reminder is due


def test_an_all_clear_that_could_not_be_sent_is_still_owed():
    phone = Phone()
    arm(at(-600))
    watched(at(0))
    run(phone, range(1, 20))
    watched(at(20))
    phone.fail = 1
    r = qa.check(at(20.5), phone)
    assert r["status"] == "ok" and r["episode"]["alerted"] and len(phone.got) == 1
    watched(at(25))
    run(phone, [26, 27])
    assert len(phone.got) == 2 and "watching again" in phone.got[1]


def test_it_reads_the_files_the_loop_writes_and_does_not_import_the_loop():
    from apex.live import mainnet
    assert REAL["ARMED"] == qa.ROOT / mainnet.ARMED and REAL["HALT"] == qa.ROOT / mainnet.HALT and REAL["HELD"] == qa.ROOT / mainnet.HELD
    assert REAL["WATCH"] == qa.ROOT / mainnet.ALIVE                     # written at the end of a completed pass (lane G), not stack_exec's last_watch
    src = (qa.ROOT / "apex" / "live" / "stack_exec.py").read_text(encoding="utf-8")
    assert 'watch = {"ran": now.isoformat()' in src and 'hx._save(state / "last_watch.json", watch)' in src
    code = "import sys; import apex.live.quiet_alert; print(sorted(m for m in sys.modules if m in ('apex.live.mainnet', 'apex.live.stack_exec', 'ccxt')))"
    assert subprocess.run([sys.executable, "-c", code], cwd=qa.ROOT, capture_output=True, text=True, check=True).stdout.strip() == "[]"


# ------------------------------------------------------------------------------------------------ one copy, and the tick's backstop
def test_only_one_copy_of_the_loop_runs(capsys):
    assert not qa.running()
    fd = qa.hold()
    try:
        assert fd is not None and qa.running() and qa.hold() is None
        assert qa.main(["--loop"]) == 3 and "another copy" in capsys.readouterr().out
    finally:
        import os
        os.close(fd)
    assert not qa.running() and not qa.running()                             # asking does not leave it taken


def test_the_tick_checks_only_while_the_watcher_loop_is_down_and_says_so_once():
    phone = Phone()
    arm(at(-600))
    watched(at(0))
    assert qa.backstop(at(60), phone, is_running=lambda: True) == {"status": "watched", "by": "the quiet_alert loop"}
    assert phone.got == [] and not qa.STATE.exists()
    r = qa.backstop(at(60), phone, is_running=lambda: False)
    assert r["status"] == "quiet" and r["watcher_down_told"] is True
    assert len(phone.got) == 2 and phone.got[0].startswith("APEX MAINNET LOOP IS QUIET") and "watcher is not running" in phone.got[1]
    qa.backstop(at(120), phone, is_running=lambda: False)
    assert len(phone.got) == 3 and "still quiet" in phone.got[2]             # the reminder is due; the watcher-down note is not repeated
    qa.check(at(121), phone)                                                 # the loop is back and looks for itself
    qa.backstop(at(180), phone, is_running=lambda: True)
    assert len(phone.got) == 3


def test_the_tick_backstop_sends_nothing_while_not_armed_and_keeps_only_its_own_dead_man(monkeypatch):
    """Lane E1: while the quiet_alert loop is down the tick keeps a dead-man message of its own (apex-deadman-tick, 150 min), never the loop's."""
    phone, n = Phone(), Ntfy()
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc", "deadman": True})
    r = qa.backstop(at(0), phone, is_running=lambda: False, post=n.post, delete=n.delete)
    assert r["status"] == "off" and phone.got == []
    assert [u for u, _, _ in n.posts] == ["https://ntfy.example/apex-abc/apex-deadman-tick"] and n.posts[0][2]["X-Delay"] == "150m"
    assert "no hourly tick since" in n.posts[0][1] and "ARMED" not in n.posts[0][1]
    arm(at(-600))
    watched(at(0))
    qa.backstop(at(1), phone, is_running=lambda: False, post=n.post, delete=n.delete)
    st = json.loads(qa.STATE.read_text(encoding="utf-8"))
    assert st["deadman"] == {} and st["tick_deadman"]["status"] == "scheduled" and "ARMED" in n.posts[-1][1]
    qa.check(at(2), phone, post=n.post, delete=n.delete)                     # the loop runs again: the tick's waiting message is deleted
    assert n.deletes == ["https://ntfy.example/apex-abc/apex-deadman-tick"]


def test_the_hourly_tick_runs_the_backstop_before_the_step_that_can_end_it():
    src = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    assert src.index('isolated("mainnet_quiet", mainnet_quiet)') < src.index("rec = build_fund().cycle()")
    assert "quiet_alert.backstop()" in src


# ------------------------------------------------------------------------------------------------ the off-machine dead-man message
class Ntfy:
    def __init__(self):
        self.posts, self.deletes, self.down = [], [], False

    def _answer(self):
        if self.down:
            raise ConnectionError("no route")

        class R:
            status_code = 200

            def raise_for_status(self):
                return None
        return R()

    def post(self, url, data=None, headers=None, timeout=None):
        self.posts.append((url, data.decode("utf-8"), headers))
        return self._answer()

    def delete(self, url, timeout=None):
        self.deletes.append(url)
        return self._answer()


def test_the_dead_man_is_on_with_a_topic_unless_switched_off_and_never_built_from_the_env_address(monkeypatch):
    """Lane E1: on by default whenever a phone topic is set (it was off unless "deadman": true, and only while armed)."""
    phone, n = Phone(), Ntfy()
    assert alert_config.deadman_url() == ""                                                    # no topic: nothing to schedule
    monkeypatch.setenv("APEX_ALERT_URL", "https://hooks.example/not-ntfy")
    alert_config.save({"deadman": True})                                                       # the switch without a topic
    assert alert_config.deadman_url() == "" and alert_config.deadman_url(even_if_off=True) == ""
    qa.check(at(0), phone, deadman=True, post=n.post, delete=n.delete)
    assert n.posts == []
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc", "deadman": False})   # switched off by the owner
    assert alert_config.deadman_url() == "" and not alert_config.deadman_on()
    for m in range(1, 30):
        r = qa.check(at(m), phone, deadman=True, post=n.post, delete=n.delete)
    assert n.posts == [] and n.deletes == [] and r["deadman"] == {"status": "off"}
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc"})                 # phone alerts set up, the switch not set: on
    assert alert_config.deadman_url() == "https://ntfy.example/apex-abc/apex-deadman" and alert_config.deadman_on()
    r = qa.check(at(30), phone, deadman=True, post=n.post, delete=n.delete)                    # not armed: the testnet and paper loops need it too
    assert [u for u, _, _ in n.posts] == ["https://ntfy.example/apex-abc/apex-deadman"] and r["deadman"]["status"] == "scheduled"
    assert "ARMED" not in n.posts[0][1] and "check the PC is on and online" in n.posts[0][1] and phone.got == []


def test_while_armed_one_delayed_message_is_kept_waiting_and_replaced_every_fifteen_minutes():
    phone, n = Phone(), Ntfy()
    alert_config.save({"server": "https://ntfy.example/", "topic": "apex-abc", "deadman": True})
    arm(at(-600))
    for m in range(0, 61):
        watched(at(m))
        r = qa.check(at(m), phone, deadman=True, post=n.post, delete=n.delete)
    assert [u for u, _, _ in n.posts] == ["https://ntfy.example/apex-abc/apex-deadman"] * 5    # 10:00, :15, :30, :45, 11:00: one id, so each replaces the last
    assert all(h["X-Delay"] == "35m" and h["Title"] == "APEX" for _, _, h in n.posts)
    assert "went quiet after 11:00 UTC with mainnet ARMED" in n.posts[-1][1]
    assert r["deadman"] == {"status": "scheduled", "sent": "2026-11-18T11:00:00", "delivers": "2026-11-18T11:35:00"}
    assert phone.got == [] and n.deletes == []
    assert qa.DEADMAN_AFTER_MIN >= 2 * qa.DEADMAN_EVERY_MIN + 5                                # one lost refresh raises no false alarm
    assert 24 * 60 / qa.DEADMAN_EVERY_MIN <= 100                                               # well inside ntfy.sh's 250 messages a day


def test_disarming_keeps_the_message_waiting_and_a_failed_cancel_after_switching_off_is_retried():
    phone, n = Phone(), Ntfy()
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc", "deadman": True})
    arm(at(-600))
    watched(at(0))
    qa.check(at(0), phone, deadman=True, post=n.post, delete=n.delete)
    qa.ARMED.unlink()
    r = run(phone, range(1, 16), deadman=True, post=n.post, delete=n.delete)
    assert n.deletes == [] and len(n.posts) == 2 and r["deadman"]["status"] == "scheduled" and "ARMED" not in n.posts[-1][1]
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc", "deadman": False})
    n.down = True
    r = run(phone, range(16, 20), deadman=True, post=n.post, delete=n.delete)
    assert len(n.deletes) == 1 and r["deadman"]["error"].startswith("ConnectionError") and r["deadman"]["sent"]       # one try, then wait five minutes
    n.down = False
    r = run(phone, range(20, 22), deadman=True, post=n.post, delete=n.delete)
    assert n.deletes == ["https://ntfy.example/apex-abc/apex-deadman"] * 2 and r["deadman"]["status"] == "cancelled"
    r = run(phone, range(22, 120), deadman=True, post=n.post, delete=n.delete)
    assert len(n.deletes) == 2 and len(n.posts) == 2 and r["deadman"]["status"] == "off" and phone.got == []


def test_switching_it_off_while_a_message_waits_cancels_that_message():
    phone, n = Phone(), Ntfy()
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc", "deadman": True})
    arm(at(-600))
    watched(at(0))
    qa.check(at(0), phone, deadman=True, post=n.post, delete=n.delete)
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc", "deadman": False})
    watched(at(1))
    r = qa.check(at(1), phone, deadman=True, post=n.post, delete=n.delete)
    assert n.deletes == ["https://ntfy.example/apex-abc/apex-deadman"] and r["deadman"]["status"] == "cancelled"


def test_a_refresh_that_fails_is_retried_and_the_owner_hears_when_reports_resume_after_a_delivery():
    phone, n = Phone(), Ntfy()
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc", "deadman": True})
    arm(at(-600))
    for m in range(0, 16):
        watched(at(m))
        n.down = m >= 15
        qa.check(at(m), phone, deadman=True, post=n.post, delete=n.delete)
    assert len(n.posts) == 2                                                 # 10:00 worked, 10:15 did not
    for m in range(16, 22):
        watched(at(m))
        n.down = m < 20
        r = qa.check(at(m), phone, deadman=True, post=n.post, delete=n.delete)
    assert len(n.posts) == 3 and r["deadman"]["sent"] == "2026-11-18T10:20:00" and phone.got == []     # retried at 10:20, in time: nothing was delivered
    # the PC is off from 10:21 to 12:00: the message waiting since 10:20 was delivered at 10:55
    watched(at(120))
    r = qa.check(at(120), phone, deadman=True, post=n.post, delete=n.delete)
    assert len(n.posts) == 4 and r["deadman"]["status"] == "scheduled"
    assert len(phone.got) == 1 and "reporting again after 100 min" in phone.got[0]


def test_a_dead_man_fault_never_stops_the_quiet_check():
    phone = Phone()
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc", "deadman": True})
    arm(at(-600))
    watched(at(0))

    def broken(*a, **k):
        raise RuntimeError("anything")
    r = qa.check(at(14), phone, deadman=True, post=broken, delete=broken)
    assert r["status"] == "quiet" and len(phone.got) == 1 and r["deadman"]["error"].startswith("RuntimeError")


# ------------------------------------------------------------------------------------------------ review fixes, 2026-11-18
def arm_on(host, when=T0):
    qa.ARMED.write_text(json.dumps({"at": when.tz_localize("UTC").isoformat(), "by": "owner", "cap_usd": 5000.0, "host": host}), encoding="utf-8")


def test_another_machines_armed_file_is_not_watched_and_its_dead_man_is_neither_refreshed_nor_cancelled(monkeypatch):
    """A copy of the trading machine's state/ carries its ARMED and its quiet_alert.json. The watcher on the copy alarmed for ever, and
    with the dead-man on its refresh replaced the real machine's waiting message (one id), so that one could never be delivered. Treating
    the copy as "not armed" instead would DELETE that message whenever the copied file said one was still waiting."""
    monkeypatch.setenv("APEX_HOST_ID", "this-pc")
    phone, n = Phone(), Ntfy()
    alert_config.save({"server": "https://ntfy.example/", "topic": "apex-abc", "deadman": True})
    arm_on("tokyo-1", at(-600))
    watched(at(-300))                                                # no check here for five hours: on the arming machine this is an alarm
    waiting = {"status": "scheduled", "sent": at(-5).isoformat(timespec="seconds"), "delivers": at(30).isoformat(timespec="seconds")}
    qa.STATE.write_text(json.dumps({"deadman": waiting}), encoding="utf-8")      # as copied: the other machine refreshed it five minutes ago
    r = run(phone, range(0, 90), deadman=True, post=n.post, delete=n.delete)
    assert phone.got == [] and n.posts == [] and n.deletes == []
    assert r["status"] == "off" and r["deadman"]["sent"] == waiting["sent"] and "left alone" in r["deadman"]["status"] and "tokyo-1" in r["deadman"]["status"]
    arm_on("this-pc", at(-600))                                      # the same files on the machine that armed: watched, and its message kept alive
    r = run(phone, range(90, 92), deadman=True, post=n.post, delete=n.delete)
    assert "QUIET" in phone.got[0].upper() and len(n.posts) == 1 and n.deletes == []       # watched again, and its own message scheduled
    assert all("QUIET" in t.upper() or "reporting again" in t for t in phone.got)          # (the copied one was 95 minutes old: delivered, and said so)


def test_the_watcher_and_the_loop_agree_on_which_machine_armed(monkeypatch, tmp_path):
    """quiet_alert keeps its own copy of the rule so that it does not import the trading module. The two must not drift."""
    from apex.live import mainnet as M                              # the record is handed over: mainnet.armed() binds its path at import
    for rec in ({"at": "x"}, {"at": "x", "host": ""}, {"at": "x", "host": "  "}, {"at": "x", "host": "pc"}, {"at": "x", "host": " pc "}, {"at": "x", "host": "tokyo-1"}, {"at": "x", "host": 7}):
        qa.ARMED.write_text(json.dumps(rec), encoding="utf-8")
        for env in ({}, {"APEX_HOST_ID": "pc"}, {"APEX_HOST_ID": " tokyo-1 "}, {"APEX_HOST_ID": ""}):
            assert qa.armed_elsewhere(env) == M.armed_elsewhere(rec, env), (rec, env)
    qa.ARMED.write_text("{not json", encoding="utf-8")
    assert qa.armed_elsewhere({}) is None                           # unreadable: watched as this machine's, a false alarm rather than none


def test_a_failed_alert_records_what_failed_without_the_topic():
    """The text of a failed request carries its URL, and the URL is the owner's private ntfy topic."""
    arm(at(-600))
    watched(at(0))

    class Refused(requests.HTTPError):
        def __init__(self):
            super().__init__("429 Client Error: Too Many Requests for url: https://ntfy.example/apex-SECRET-TOPIC")
            self.response = type("R", (), {"status_code": 429})()

    def phone(text):
        raise Refused()
    r = run(phone, range(0, 20))
    assert r["error"] == "Refused (HTTP 429)" and "SECRET" not in qa.STATE.read_text(encoding="utf-8")
    alert_config.save({"server": "https://ntfy.example/", "topic": "apex-SECRET-TOPIC", "deadman": True})

    def down(url, **k):
        raise requests.ConnectionError(f"HTTPSConnectionPool(host='ntfy.example'): Max retries exceeded with url: /apex-SECRET-TOPIC/apex-deadman")
    r = qa.check(at(40), Phone(), deadman=True, post=down, delete=down)
    assert r["deadman"]["error"] == "ConnectionError" and "SECRET" not in qa.STATE.read_text(encoding="utf-8")
