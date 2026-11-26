"""Unit & signer tests for Hyperliquid `scheduleCancel` dead-man's switch (apex/live/deadman.py)."""
from __future__ import annotations

import time
import pytest

from apex.live import deadman as DM
from apex.live import mainnet as M

ADDR = "0x" + "1" * 40
AGENT = "0x" + "2" * 40


class _FakeEx:
    urls = {"api": {"public": M.MAINNET_API, "private": M.MAINNET_API}}
    options = {"sandboxMode": False}

    def __init__(self):
        self.sent = []

    def privatePostExchange(self, req):
        self.sent.append(req)
        return {"status": "ok"}


@pytest.fixture()
def isolated_mainnet(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    st = tmp_path / "state" / "mainnet"
    monkeypatch.setattr(M, "STATE", st)
    monkeypatch.setattr(M, "BOOK", st / "book")
    monkeypatch.setattr(M, "CONFIG", st / "config.json")
    monkeypatch.setattr(M, "ARMED", st / "ARMED")
    return st


def test_set_config_enforces_hard_mutual_exclusion_with_exch_stops(isolated_mainnet):
    M.set_config({"address": ADDR, "agent_address": AGENT, "exch_stops": True})
    with pytest.raises(ValueError, match="mutually exclusive"):
        M.set_config({"schedule_cancel": True})

    M.set_config({"exch_stops": False, "schedule_cancel": True})
    assert M.config()["schedule_cancel"] is True
    with pytest.raises(ValueError, match="mutually exclusive"):
        M.set_config({"exch_stops": True})

    with pytest.raises(ValueError, match="true or false"):
        M.set_config({"schedule_cancel": "true"})


def test_signer_refuses_schedule_cancel_by_default_and_whenever_exch_stops_on(isolated_mainnet):
    fake = _FakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: fake)
    M._save(M.ARMED, {"at": "now"})
    future_ms = int(time.time() * 1000) + 60_000

    # Default config: schedule_cancel is OFF -> refused.
    with pytest.raises(RuntimeError, match="refusing.*schedule_cancel is off"):
        ex.privatePostExchange({"action": {"type": "scheduleCancel", "time": future_ms}})

    # Even if config is hand-edited with both True -> hard interlock refuses!
    M._save(M.CONFIG, {**M.DEFAULTS, "exch_stops": True, "schedule_cancel": True})
    with pytest.raises(RuntimeError, match="refusing.*exch_stops is enabled"):
        ex.privatePostExchange({"action": {"type": "scheduleCancel", "time": future_ms}})
    assert fake.sent == []

    # With exch_stops=False and schedule_cancel=True -> valid action passes; bad fields/lead/vault refused.
    M._save(M.CONFIG, {**M.DEFAULTS, "exch_stops": False, "schedule_cancel": True})
    with pytest.raises(RuntimeError, match="refusing.*5000 ms"):
        ex.privatePostExchange({"action": {"type": "scheduleCancel", "time": int(time.time() * 1000) + 1000}})
    with pytest.raises(RuntimeError, match="refusing.*unexpected fields"):
        ex.privatePostExchange({"action": {"type": "scheduleCancel", "time": future_ms, "orders": []}})
    with pytest.raises(RuntimeError, match="refusing.*vault"):
        ex.privatePostExchange({"action": {"type": "scheduleCancel", "time": future_ms}, "vaultAddress": "0x" + "3" * 40})

    ex.privatePostExchange({"action": {"type": "scheduleCancel", "time": future_ms}})
    ex.privatePostExchange({"action": {"type": "scheduleCancel"}})
    assert len(fake.sent) == 2

    # Disarmed -> refused even with schedule_cancel=True.
    M.disarm("test")
    with pytest.raises(RuntimeError, match="not armed"):
        ex.privatePostExchange({"action": {"type": "scheduleCancel", "time": future_ms}})


def test_deadman_daily_trigger_budget_and_utc_rollover(isolated_mainnet):
    fake = _FakeEx()
    ex = M.make_exchange(ADDR, "key", factory=lambda cfg: fake)
    M._save(M.ARMED, {"at": "now"})
    M.set_config({"exch_stops": False, "schedule_cancel": True})
    cfg = M.config()
    st_path = isolated_mainnet / DM.STATE_FILE

    # Simulate arm -> expire -> arm -> expire up to MAX_DAILY_TRIGGERS within one UTC day.
    base_ms = 1_800_000_000_000  # 2027-01-15T08:00:00Z
    now = base_ms
    # Monkeypatch signer clock check by passing real future timestamps? No, arm_or_refresh uses `now_ms`,
    # while signer checks wall-clock time. Use real wall-clock aligned to UTC morning if needed, or test
    # can_arm/record_trigger_if_expired directly for arbitrary simulated clocks + arm_or_refresh with wall clock.
    for i in range(DM.MAX_DAILY_TRIGGERS):
        ok, why = DM.can_arm(cfg, st_path, now_ms=now, lead_ms=60_000)
        assert ok, f"arm {i} should succeed: {why}"
        DM.save_state(st_path, {**DM.load_state(st_path), "armed_until_ms": now + 60_000})
        now += 120_000  # deadline expires without clear -> counts 1 trigger

    ok, why = DM.can_arm(cfg, st_path, now_ms=now, lead_ms=60_000)
    assert not ok and "budget exhausted" in why

    # Next UTC day (+24h): budget resets cleanly.
    next_day = now + 24 * 3600 * 1000
    ok2, why2 = DM.can_arm(cfg, st_path, now_ms=next_day, lead_ms=60_000)
    assert ok2, why2

    # Live wall-clock arm_or_refresh + clear end-to-end through mainnet signer.
    live_now = int(time.time() * 1000)
    live_st_path = isolated_mainnet / "deadman_live.json"
    st = DM.arm_or_refresh(ex, cfg, live_st_path, now_ms=live_now, lead_ms=120_000)
    assert st["armed_until_ms"] == live_now + 120_000
    st2 = DM.clear(ex, live_st_path, now_ms=live_now + 10_000)
    assert st2["armed_until_ms"] is None
    assert len(fake.sent) == 2
