"""apex/app/kill_status.py (A9, 1b57aa0) against the files as the loop really writes them. tests/test_kill_status_a9.py seeds
alive.json with "at" and the journal with "unclosed" as a list; mainnet.one_pass writes "ran", and hl_core_exec.cycle journals
"unclosed" as a count with the coins in "flatten_left". Both tests here fail on feat/agent-desk 978958b."""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from apex.app import kill_status as KS
from apex.live import mainnet as M

ADDR = "0x" + "a" * 40
AGENT = "0x" + "b" * 40
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_an_armed_loop_whose_pass_just_completed_reads_alive(tmp_path, monkeypatch):
    """The sign of life written by the real one_pass, not a hand-made one."""
    from apex.live import stack_exec as se
    M.set_config({"address": ADDR, "agent_address": AGENT})
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_text("owner's", encoding="utf-8")
    M._save(M.ARMED, {"at": "2026-11-21T08:00:00+00:00", "by": "owner", "cap_usd": 5000.0, "host": M.host_id()})
    monkeypatch.setattr(M, "_alert", lambda m, nid=None: True)
    monkeypatch.setattr(M, "MainnetVenue", lambda ex, addr, cap, post, builder=None: object())
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": []})
    monkeypatch.setattr(se, "run", lambda **k: {"status": "watched"})
    M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "k"}, exchange=object())
    assert M.ALIVE.exists()
    mn = KS.snapshot(tmp_path)["mainnet"]
    assert mn["armed"] and mn["loop_alive"] is True and mn["loop_age_s"] < 60
    assert "heartbeat is dead" not in mn["summary"] and mn["severity"] == "ok"


def test_an_incomplete_flatten_as_the_cycle_journals_it_is_critical_and_names_the_coins(tmp_path):
    src = (REPO / "apex" / "live" / "hl_core_exec.py").read_text(encoding="utf-8")
    assert 'rec["flatten_left"] = left' in src and 'rec["status"], rec["unclosed"] = "flatten_incomplete", len(left)' in src   # the writer's shape
    now = pd.Timestamp("2026-11-21 12:00:00")
    mn = tmp_path / "state" / "mainnet"
    (mn / "book").mkdir(parents=True)
    (mn / "ARMED").write_text(json.dumps({"at": "x", "host": "h"}), encoding="utf-8")
    (mn / "alive.json").write_text(json.dumps({"ran": (now - pd.Timedelta(minutes=1)).isoformat()}), encoding="utf-8")
    flag = mn / "book" / "FLATTEN"
    flag.write_text("owner", encoding="utf-8")
    import os
    t = (now - pd.Timedelta(minutes=8)).tz_localize("UTC").timestamp()
    os.utime(flag, (t, t))
    rec = {"cycle": "c", "ran": (now - pd.Timedelta(minutes=2)).isoformat(), "status": "flatten_incomplete", "unclosed": 2, "flatten_left": ["BTC", "SOL"]}
    (mn / "book" / "journal.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    snap = KS.snapshot(tmp_path, now=now)["mainnet"]
    assert snap["flatten"]["status"] == "incomplete" and snap["flatten"]["unclosed"] == ["BTC", "SOL"]
    assert snap["severity"] == "critical" and "still open: BTC, SOL" in snap["summary"]
    lines, bad = KS.status_lines(tmp_path, now=now)
    assert bad == [snap["summary"]]


def test_a_halt_the_loop_is_obeying_is_acknowledged_without_a_journal_record(tmp_path, monkeypatch):
    """Under HALT a pass with nothing to close returns "watched" and journals nothing (stack_exec.run), so the journal alone left every
    HALT as an ALARM after 10 minutes while the loop obeyed it: after every restart under HALT (audit Y13). The real one_pass's sign of
    life says which flags its pass read."""
    from apex.live import stack_exec as se
    import os
    M.set_config({"address": ADDR, "agent_address": AGENT})
    M.LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    M.LAUNCHER.write_text("owner's", encoding="utf-8")
    M._save(M.ARMED, {"at": "2026-11-21T08:00:00+00:00", "by": "owner", "cap_usd": 5000.0, "host": M.host_id()})
    M.HALT.write_text("owner", encoding="utf-8")
    t = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=15)).timestamp()
    os.utime(M.HALT, (t, t))                         # HALT 15 minutes old, the last journal record (none) older
    monkeypatch.setattr(M, "_alert", lambda m, nid=None: True)
    monkeypatch.setattr(M, "MainnetVenue", lambda ex, addr, cap, post, builder=None: object())
    monkeypatch.setattr(M, "readiness", lambda now, post, cfg: {"items": []})
    monkeypatch.setattr(se, "run", lambda **k: {"status": "watched"})
    M.one_pass(env={"HL_MAINNET_ADDRESS": ADDR, "HL_MAINNET_AGENT_KEY": "k"}, exchange=object())
    mn = KS.snapshot(tmp_path)["mainnet"]
    assert mn["halt"]["status"] == "acknowledged" and mn["severity"] == "ok" and "not picked up" not in mn["summary"]
    assert KS.status_lines(tmp_path)[1] == []


def test_a_halt_no_pass_has_read_still_alarms_after_ten_minutes(tmp_path):
    now = pd.Timestamp("2026-11-21 12:00:00")
    import os
    mn = tmp_path / "state" / "mainnet"
    (mn / "book").mkdir(parents=True)
    (mn / "ARMED").write_text(json.dumps({"at": "x", "host": "h"}), encoding="utf-8")
    (mn / "alive.json").write_text(json.dumps({"ran": (now - pd.Timedelta(minutes=1)).isoformat(), "started": (now - pd.Timedelta(minutes=13)).isoformat(),
                                               "halt": False}), encoding="utf-8")       # alive, but its pass began before HALT
    (mn / "HALT").write_text("owner", encoding="utf-8")
    t = (now - pd.Timedelta(minutes=12)).tz_localize("UTC").timestamp()
    os.utime(mn / "HALT", (t, t))
    snap = KS.snapshot(tmp_path, now=now)["mainnet"]
    assert snap["halt"]["status"] == "unacknowledged_alarm" and snap["severity"] == "critical"


def test_a_pass_that_started_before_halt_does_not_acknowledge_it_even_if_an_older_halt_was_read(tmp_path):
    """The start-time clause on its own: an alive.json from a pass under an earlier HALT says "halt": true, and its pass began before
    the HALT now in force was written (lifted and set again): not acknowledged."""
    now = pd.Timestamp("2026-11-21 12:00:00")
    import os
    mn = tmp_path / "state" / "mainnet"
    (mn / "book").mkdir(parents=True)
    (mn / "ARMED").write_text(json.dumps({"at": "x", "host": "h"}), encoding="utf-8")
    (mn / "alive.json").write_text(json.dumps({"ran": (now - pd.Timedelta(minutes=1)).isoformat(), "started": (now - pd.Timedelta(minutes=17)).isoformat(),
                                               "halt": True}), encoding="utf-8")
    (mn / "HALT").write_text("owner", encoding="utf-8")
    t = (now - pd.Timedelta(minutes=12)).tz_localize("UTC").timestamp()
    os.utime(mn / "HALT", (t, t))
    snap = KS.snapshot(tmp_path, now=now)["mainnet"]
    assert snap["halt"]["status"] == "unacknowledged_alarm" and snap["severity"] == "critical"
