"""Audit Y01: the quiet-loop watcher must keep watching the armed mainnet loop under HALT.

Since the review of 2026-11-18 (apex/live/mainnet.py one_pass docstring: "HALT: no opening order is sent; the limits are still checked
every pass") the loop keeps checking its 10 % / 3 % stops under HALT and writes state/mainnet/alive.json at the end of every pass. HALT
leaves every position open. The watcher (apex/live/quiet_alert.py) still treated HALT as "the loop does not check limits, by design" and
sent nothing, so a loop that died while HALTed (HALT is written automatically on a foreign fill or a damaged risk.json, exactly the hours
something is wrong) left open real-money positions unwatched with no alert at all.

No test here can reach the owner: every send is a fake (the shared sandbox fixture of tests/test_quiet_alert.py)."""
from __future__ import annotations

import json

import pandas as pd
import pytest
import requests

from apex.live import quiet_alert as qa

T0 = pd.Timestamp("2026-11-18 10:00:00")


def at(minutes: float) -> pd.Timestamp:
    return T0 + pd.Timedelta(minutes=minutes)


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    m = tmp_path / "state" / "mainnet"
    (m / "book").mkdir(parents=True)
    for name, p in (("MAINNET", m), ("ARMED", m / "ARMED"), ("HALT", m / "HALT"), ("WATCH", m / "alive.json"), ("HELD", m / "held.json"),
                    ("STATE", m / "quiet_alert.json"), ("LOCK", tmp_path / "state" / "locks" / "quiet_alert.lock")):
        monkeypatch.setattr(qa, name, p)
    monkeypatch.setattr(qa, "BEATS", tmp_path / "state" / "app")
    monkeypatch.setattr(qa, "_popup", lambda text: pytest.fail(f"a real alert would have been sent: {text[:60]}"))
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("a real HTTP POST would have been made"))
    monkeypatch.setattr(requests, "delete", lambda *a, **k: pytest.fail("a real HTTP DELETE would have been made"))
    return m


class Phone:
    def __init__(self):
        self.got = []

    def __call__(self, text):
        self.got.append(text)


def arm(when):
    qa.ARMED.write_text(json.dumps({"at": when.tz_localize("UTC").isoformat(), "by": "owner", "cap_usd": 5000.0}), encoding="utf-8")


def alive(when):
    qa.WATCH.write_text(json.dumps({"ran": when.isoformat(), "status": "halted", "full": False}), encoding="utf-8")


def test_a_dead_loop_under_halt_is_reported():
    phone = Phone()
    arm(at(-600))
    alive(at(0))
    qa.HALT.write_text("2026-11-18T10:00:00Z another loop's orders on this account\n", encoding="utf-8")
    r = None
    for m in range(1, 30):                       # the loop died at 10:00 with HALT in place; nothing completes a pass after it
        r = qa.check(at(m), phone)
    assert r["status"] == "quiet"
    assert len(phone.got) == 1 and "HALT" in phone.got[0]


def test_a_live_loop_under_halt_is_quiet_free_and_says_halted():
    phone = Phone()
    arm(at(-600))
    qa.HALT.write_text("owner", encoding="utf-8")
    r = None
    for m in range(0, 60):                       # the loop keeps checking limits under HALT and writes alive.json every 5 minutes
        if m % 5 == 0:
            alive(at(m))
        r = qa.check(at(m), phone)
    assert r["status"] == "halted" and phone.got == []
