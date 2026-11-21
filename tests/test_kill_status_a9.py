"""Tests for operator kill-path verification (Audit A9 — blocks mainnet) and opt-in A8 lift confirmation."""
from __future__ import annotations

import json
import os

import pandas as pd
import pytest

from apex.app import controls as C
from apex.app import data as D
from apex.app import kill_status as KS


NOW = pd.Timestamp("2026-11-21 12:15:00")


def _write_mtime(path, text: str, ts: pd.Timestamp) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    epoch = ts.tz_localize("UTC").timestamp()
    os.utime(path, (epoch, epoch))


def _seed_mainnet(root, *, armed: bool = True, alive_at=None, halt_at=None, flatten_at=None, journal_lines=()):
    mn = root / "state" / "mainnet"
    mn.mkdir(parents=True, exist_ok=True)
    if armed:
        (mn / "ARMED").write_text(json.dumps({"at": "2026-11-21T00:00:00", "by": "owner", "host": "tokyo-1"}), encoding="utf-8")
    if alive_at is not None:
        (mn / "alive.json").write_text(json.dumps({
            "at": alive_at.isoformat(), "pid": 4242, "host": "tokyo-1", "status": "watched",
        }), encoding="utf-8")
    if halt_at is not None:
        _write_mtime(mn / "HALT", "owner", halt_at)
    if flatten_at is not None:
        _write_mtime(mn / "book" / "FLATTEN", "owner", flatten_at)
    if journal_lines:
        j = mn / "book" / "journal.jsonl"
        j.parent.mkdir(parents=True, exist_ok=True)
        j.write_text("\n".join(journal_lines) + "\n", encoding="utf-8")


# ------------------------------------------------------------------------------------------------ A9: mainnet kill-path tracking
def test_a9_armed_with_dead_loop_is_critical(tmp_path):
    _seed_mainnet(tmp_path, armed=True, alive_at=NOW - pd.Timedelta(minutes=25))
    snap = KS.snapshot(tmp_path, now=NOW)
    mn = snap["mainnet"]
    assert mn["armed"] is True
    assert mn["loop_alive"] is False
    assert mn["severity"] == "critical"
    assert "loop" in mn["summary"].lower()
    assert len(snap["emergency_runbook"]) >= 3
    assert any("API" in step for step in snap["emergency_runbook"])


def test_a9_flatten_acknowledged_and_closed_all(tmp_path):
    _seed_mainnet(
        tmp_path,
        armed=True,
        alive_at=NOW - pd.Timedelta(minutes=1),
        flatten_at=NOW - pd.Timedelta(minutes=6),
        journal_lines=[
            json.dumps({"ran": (NOW - pd.Timedelta(minutes=3)).isoformat(), "status": "flattened", "trigger": "flatten", "unclosed": []}),
        ],
    )
    snap = KS.snapshot(tmp_path, now=NOW)
    mn = snap["mainnet"]
    assert mn["flatten"]["active"] is True
    assert mn["flatten"]["acknowledged"] is True
    assert mn["flatten"]["status"] == "flattened"
    assert mn["severity"] == "ok"
    assert "flattened" in mn["summary"].lower()


def test_a9_flatten_incomplete_is_critical_with_unclosed_coins(tmp_path):
    _seed_mainnet(
        tmp_path,
        armed=True,
        alive_at=NOW - pd.Timedelta(minutes=1),
        flatten_at=NOW - pd.Timedelta(minutes=6),
        journal_lines=[
            json.dumps({"ran": (NOW - pd.Timedelta(minutes=2)).isoformat(), "status": "flatten_incomplete", "trigger": "flatten", "unclosed": ["BTC", "SOL"]}),
        ],
    )
    snap = KS.snapshot(tmp_path, now=NOW)
    mn = snap["mainnet"]
    assert mn["flatten"]["status"] == "incomplete"
    assert mn["flatten"]["unclosed"] == ["BTC", "SOL"]
    assert mn["severity"] == "critical"
    assert "BTC" in mn["summary"] and "SOL" in mn["summary"]


def test_a9_flatten_unacknowledged_past_10_minutes_is_critical_alarm(tmp_path):
    """Owner pressed FLATTEN 12 min ago, but the latest journal pass is from 30 min ago (before the flag)."""
    _seed_mainnet(
        tmp_path,
        armed=True,
        alive_at=NOW - pd.Timedelta(minutes=15),
        flatten_at=NOW - pd.Timedelta(minutes=12),
        journal_lines=[
            json.dumps({"ran": (NOW - pd.Timedelta(minutes=30)).isoformat(), "status": "traded", "trigger": "schedule"}),
            '{"torn_json_from_power_cut',  # half-line tolerant!
        ],
    )
    snap = KS.snapshot(tmp_path, now=NOW)
    mn = snap["mainnet"]
    assert mn["flatten"]["active"] is True
    assert mn["flatten"]["acknowledged"] is False
    assert mn["flatten"]["status"] == "unacknowledged_alarm"
    assert mn["severity"] == "critical"
    assert "not picked up" in mn["summary"].lower() or "unacknowledged" in mn["summary"].lower()


def test_a9_halt_acknowledged_vs_unacknowledged_alarm(tmp_path):
    # HALT set 14 min ago, no pass since -> critical alarm
    _seed_mainnet(
        tmp_path,
        armed=True,
        alive_at=NOW - pd.Timedelta(minutes=2),
        halt_at=NOW - pd.Timedelta(minutes=14),
        journal_lines=[
            json.dumps({"ran": (NOW - pd.Timedelta(minutes=20)).isoformat(), "status": "traded", "trigger": "schedule"}),
        ],
    )
    snap = KS.snapshot(tmp_path, now=NOW)
    assert snap["mainnet"]["halt"]["status"] == "unacknowledged_alarm"
    assert snap["mainnet"]["severity"] == "critical"

    # Now loop processes a halted pass -> acknowledged & ok
    j = tmp_path / "state" / "mainnet" / "book" / "journal.jsonl"
    with j.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ran": (NOW - pd.Timedelta(minutes=1)).isoformat(), "status": "halted", "trigger": "halt"}) + "\n")
    snap2 = KS.snapshot(tmp_path, now=NOW)
    assert snap2["mainnet"]["halt"]["acknowledged"] is True
    assert snap2["mainnet"]["halt"]["status"] == "acknowledged"
    assert snap2["mainnet"]["severity"] == "ok"


def test_a9_disarmed_and_no_flags_is_ok(tmp_path):
    snap = KS.snapshot(tmp_path, now=NOW)
    assert snap["mainnet"]["armed"] is False
    assert snap["mainnet"]["severity"] == "ok"


# ------------------------------------------------------------------------------------------------ A8 opt-in confirmation
def test_a8_opt_in_requires_phrase_to_lift_mainnet_halt_and_flatten(tmp_path, monkeypatch):
    monkeypatch.setattr(D, "ROOT", tmp_path)
    monkeypatch.setattr(C, "AUDIT", tmp_path / "state" / "app" / "audit.jsonl")
    from apex.live import mainnet as M
    monkeypatch.setattr(M, "HALT", tmp_path / "state" / "mainnet" / "HALT")
    monkeypatch.setattr(M, "FLATTEN", tmp_path / "state" / "mainnet" / "book" / "FLATTEN")
    monkeypatch.setenv("APEX_A8_CONFIRM_LIFT", "1")

    # Setting HALT is still instant (no phrase required)
    assert C.execute("mainnet.halt", {"value": True}, client="test")["ok"] is True

    # Lifting HALT without phrase is refused when APEX_A8_CONFIRM_LIFT=1
    r_no = C.execute("mainnet.halt", {"value": False}, client="test")
    assert r_no["ok"] is False and r_no["need_confirm"] == "LIFT HALT MAINNET"
    assert M.HALT.exists()

    # Lifting HALT with exact phrase succeeds
    r_yes = C.execute("mainnet.halt", {"value": False, "confirm": "LIFT HALT MAINNET"}, client="test")
    assert r_yes["ok"] is True and not M.HALT.exists()

    # Same for FLATTEN lift
    assert C.execute("mainnet.flatten", {"value": True, "confirm": "FLATTEN MAINNET"}, client="test")["ok"] is True
    r_fno = C.execute("mainnet.flatten", {"value": False}, client="test")
    assert r_fno["ok"] is False and r_fno["need_confirm"] == "LIFT FLATTEN MAINNET"
    assert C.execute("mainnet.flatten", {"value": False, "confirm": "LIFT FLATTEN MAINNET"}, client="test")["ok"] is True
