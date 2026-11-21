"""Audit V03 and Y07 of 2026-11-21 (docs/audit/pending_fixes/V03.md, Y07.md): how fast a stolen API wallet key is noticed, and an ARMED
that arm() did not write. Both ship OFF: V03 behind the file state/mainnet/KEY_GUARD, Y07 behind "arm_signed" in state/mainnet/config.json.
Each test turns its switch on and fails on the code before it; a twin checks that with the switch off nothing changes."""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pandas as pd
import pytest

from apex.live import mainnet as M
from tests.test_mainnet_e2e import env_ok, ready, world  # noqa: F401  (world is a fixture)

T0 = pd.Timestamp("2026-11-25 01:00")


def _ms(t: pd.Timestamp) -> int:
    return int(t.tz_localize("UTC").timestamp() * 1000)


@pytest.fixture
def armed_here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APEX_HOST_ID", "pc-host")
    said = []
    monkeypatch.setattr(M, "_alert", lambda msg, nid=None: said.append(msg) or True)
    M._save(M.ARMED, {"at": (T0 - pd.Timedelta(hours=1)).tz_localize("UTC").isoformat(), "host": "pc-host"})
    M.STATE.mkdir(parents=True, exist_ok=True)
    M.SENT.write_text(json.dumps({"since": _ms(T0 - pd.Timedelta(hours=2))}) + "\n")
    return said


def _venue(*fills):
    return SimpleNamespace(recent_fills=lambda since: [f for f in fills if f["time"] >= since])


# ------------------------------------------------------------------------------------------------ V03 1: a fill with no client id
def test_v03_a_fill_without_cloid_while_armed_halts_under_key_guard(armed_here):
    M.KEY_GUARD.write_text("on")
    fill = {"cloid": None, "tid": 123456, "time": _ms(T0 - pd.Timedelta(minutes=10)), "coin": "SOL"}
    assert M._foreign_fills(_venue(fill), T0) == ["no-id:123456"]
    assert M.HALT.exists() and len(armed_here) == 1 and "no client id" in armed_here[0]
    assert M._foreign_fills(_venue(fill), T0 + pd.Timedelta(minutes=5)) == [] and len(armed_here) == 1      # told once


def test_v03_without_key_guard_a_fill_without_cloid_is_the_owners_as_before(armed_here):
    fill = {"cloid": None, "tid": 1, "time": _ms(T0 - pd.Timedelta(minutes=10)), "coin": "SOL"}
    assert M._foreign_fills(_venue(fill), T0) == [] and not M.HALT.exists() and armed_here == []


def test_v03_manual_flag_keeps_hand_trades_unflagged_and_expires(armed_here):
    M.KEY_GUARD.write_text("on")
    M.MANUAL.write_text("trading by hand")
    fill = {"cloid": None, "tid": 7, "time": _ms(T0 - pd.Timedelta(minutes=10)), "coin": "SOL"}
    assert M._foreign_fills(_venue(fill), T0) == [] and not M.HALT.exists()
    old = time.time() - (M.MANUAL_H + 1) * 3600
    os.utime(M.MANUAL, (old, old))                              # a MANUAL older than a day no longer counts
    assert M._foreign_fills(_venue(fill), T0) == ["no-id:7"] and M.HALT.exists()


def test_v03_a_liquidation_and_a_fill_from_before_arming_are_not_flagged(armed_here):
    M.KEY_GUARD.write_text("on")
    liq = {"cloid": None, "tid": 8, "time": _ms(T0 - pd.Timedelta(minutes=10)), "coin": "SOL", "liquidation": {"method": "market"}}
    before = {"cloid": None, "tid": 9, "time": _ms(T0 - pd.Timedelta(hours=3)), "coin": "SOL"}
    assert M._foreign_fills(_venue(liq, before), T0) == [] and not M.HALT.exists()


def test_v03_this_machines_own_fills_are_still_its_own_under_key_guard(armed_here):
    M.KEY_GUARD.write_text("on")
    mine = M.order_cloid("x", host="pc-host")
    M.record_sent(mine, now_ms=_ms(T0 - pd.Timedelta(minutes=20)))
    fill = {"cloid": mine, "tid": 10, "time": _ms(T0 - pd.Timedelta(minutes=10)), "coin": "SOL"}
    assert M._foreign_fills(_venue(fill), T0) == [] and not M.HALT.exists()


# ------------------------------------------------------------------------------------------------ V03 2: money above the cap
def _armed_book(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    M.one_pass(env=env_ok(), post=world.post)
    assert world.pos


def test_v03_over_cap_while_armed_is_told_once_under_key_guard(world, monkeypatch):
    """within_cap was checked at arming only. A deposit after arming stays reachable by the API key. Under KEY_GUARD the owner is told
    once; the loop goes on (a HALT would not take any of that money out of the key's reach, and profits may carry the account past
    the cap, which the readiness code says must not stop it)."""
    _armed_book(world, monkeypatch)
    M.KEY_GUARD.write_text("on")
    world.equity = 9000.0
    n = len(world.said)
    out = M.one_pass(env=env_ok(), post=world.post)
    told = [m for m in world.said[n:] if "more than the cap" in m]
    assert len(told) == 1 and "$9,000.00" in told[0] and out["status"] != "disarmed" and not M.HALT.exists()
    M.one_pass(env=env_ok(), post=world.post)
    assert len([m for m in world.said[n:] if "more than the cap" in m]) == 1                  # once
    world.equity = 5000.0
    M.one_pass(env=env_ok(), post=world.post)
    world.equity = 9000.0
    M.one_pass(env=env_ok(), post=world.post)
    assert len([m for m in world.said[n:] if "more than the cap" in m]) == 2                  # a new episode is told again


def test_v03_over_cap_without_key_guard_says_nothing_as_before(world, monkeypatch):
    _armed_book(world, monkeypatch)
    world.equity = 9000.0
    n = len(world.said)
    M.one_pass(env=env_ok(), post=world.post)
    assert not [m for m in world.said[n:] if "more than the cap" in m]


# ------------------------------------------------------------------------------------------------ Y07: an ARMED arm() did not write
def _hand_written():
    M.STATE.mkdir(parents=True, exist_ok=True)
    M.ARMED.write_text(json.dumps({"at": "2026-11-21T03:00:00+00:00", "by": "owner", "cap_usd": 5000, "host": M.host_id()}))


def test_y07_an_armed_file_written_by_hand_is_not_armed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    M.set_config({"arm_signed": True})
    _hand_written()
    assert M.armed() is None


def test_y07_without_the_switch_a_hand_written_armed_counts_as_before(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _hand_written()
    assert M.armed() is not None


def _arm(monkeypatch):
    ok = {"items": [{"key": "x", "ok": True, "label": "x"}]}
    return M.arm(M.arm_phrase(), check=lambda **k: ok)


def test_y07_an_arm_by_the_app_counts_and_any_edit_of_it_does_not(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rec = _arm(monkeypatch)                                     # signed while the switch is off, so turning it on needs no new arming
    assert "mac" in rec and (M.STATE / M.ARM_KEY).exists()
    M.set_config({"arm_signed": True})
    assert M.armed() == rec
    edited = {**rec, "host": "another-machine"}
    M.ARMED.write_text(json.dumps(edited))
    assert M.armed() is None
    M.ARMED.write_text(json.dumps(rec))
    (M.STATE / M.ARM_KEY).unlink()                              # no key: nothing verifies, so nothing counts
    assert M.armed() is None


def test_y07_the_loop_does_not_trade_on_a_hand_written_armed_and_says_so_once(world, monkeypatch):
    ready(world, monkeypatch)
    monkeypatch.setattr(M, "make_exchange", lambda a, k: world)
    M.set_config({"arm_signed": True})                          # the world fixture's ARMED was written by hand
    for _ in range(2):
        assert M.one_pass(env=env_ok(), post=world.post)["status"] == "off"
    assert world.sent == [] and world.pos == {}
    assert len([m for m in world.said if "arm() did not write it" in m]) == 1


def test_y07_the_switch_is_set_only_as_true_or_false(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in M.SWITCHES:
        with pytest.raises(ValueError):
            M.set_config({k: "true"})
        assert M.set_config({k: True})[k] is True and M.switch_on(k)
    M._save(M.CONFIG, {**M.config(), "arm_signed": "true"})        # typed by hand as a string: off
    assert not M.switch_on("arm_signed")



def test_y07_a_disarmed_record_copied_back_does_not_count(tmp_path, monkeypatch):
    """Review: disarm() keeps the signed record as ARMED.disarmed_*; copied back to ARMED it must not arm the loop again."""
    monkeypatch.chdir(tmp_path)
    M.set_config({"arm_signed": True})
    rec = _arm(monkeypatch)
    assert M.armed() == rec and M.disarm("owner")
    M.ARMED.write_text(json.dumps(rec))
    assert M.armed() is None
    again = _arm(monkeypatch)                                   # arming again makes a new secret: the old record still does not count
    M.ARMED.write_text(json.dumps(rec))
    assert again["mac"] != rec["mac"] and M.armed() is None
