"""oms_switches.DAY_STOP_ACROSS_GAP: the day stop judges the loss across a PC outage that spans midnight UTC (review, 2026-11-23).

On d4ba6e7e hl_core_exec.check_halt took the first reading of a new UTC day as that day's start, so a fall while the PC was off (about
13:00-01:30 UTC most nights: ledger gaps of 10.9-16.5 h on five of six nights, 17-23 Nov) was never counted: $5,000 on the last pass of
22 Nov and $4,700 on the first of 23 Nov (6 % in 12.5 h) did not trip the 3 % day stop. Offline: fakes only.
"""
from __future__ import annotations

import pandas as pd
import pytest

from apex.live import hl_core_exec as hx
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from apex.risk_guardrails import adjust_risk_for_transfers

LAST_22 = pd.Timestamp("2026-11-22 13:00")              # the last pass before the PC went off
FIRST_23 = pd.Timestamp("2026-11-23 01:30")             # the first pass after it came back: 12.5 h later


class Fake:
    """A venue whose account reads eq: the book sees min(eq, cap), the limits the whole account (as MainnetVenue)."""
    name = "fake"

    def __init__(self, eq: float, cap: float = 1e12):
        self.eq, self.cap = eq, cap

    def account(self):
        return min(self.eq, self.cap), {"BTC": 0.01}

    def limit_equity(self):
        return self.eq

    def mids(self):
        return {"HYPE": 30.0, "BTC": 100000.0}

    def refresh(self):
        pass


def halt(v, st, now, **k):
    return hx.confirmed_halt(v, M.NoSpot(M.BOOK), 30.0, st, str(now.date()), pause=lambda s: None, max_dd=0.10, max_day=0.03, at=now, **k)


@pytest.fixture(autouse=True)
def _here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", True)     # the gap rule acts only with transfers adjusted (review of #122)


def test_the_switch_ships_on():
    """Owner launch sign-off 2026-12-01 (runbook 2.1, row 17); TRANSFER_ADJUST ships on with it (tests/test_sprint8_live_wiring.py)."""
    assert sw.DAY_STOP_ACROSS_GAP is True and sw.DAY_GAP_MAX_H == 24.0


@pytest.mark.parametrize("enabled", [False, True])
def test_a_6pc_fall_across_the_nights_outage_trips_the_day_stop_only_with_the_switch(monkeypatch, enabled):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", enabled)
    st: dict = {}
    assert halt(Fake(5000.0), st, LAST_22) is None
    why = halt(Fake(4700.0), st, FIRST_23)
    if enabled:
        assert why == "day loss 6.0% across a 12.5 h gap" and st["tripped"] == why
    else:
        assert why is None and not st.get("tripped")
        assert st["day"] == "2026-11-23" and st["day_start"] == 4700.0 and "last" not in st and "last_at" not in st


@pytest.mark.parametrize("enabled", [False, True])
def test_the_same_fall_inside_one_day_trips_as_before(monkeypatch, enabled):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", enabled)
    st: dict = {}
    halt(Fake(5000.0), st, pd.Timestamp("2026-11-23 01:30"))
    assert halt(Fake(4700.0), st, pd.Timestamp("2026-11-23 14:00")) == "day loss 6.0%"


def test_on_a_normal_day_change_does_not_trip(monkeypatch):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    st: dict = {}
    halt(Fake(5000.0), st, pd.Timestamp("2026-11-22 00:10"))
    halt(Fake(4900.0), st, pd.Timestamp("2026-11-22 23:55"))     # -2 % on the 22nd: under the limit
    assert halt(Fake(4880.0), st, pd.Timestamp("2026-11-23 00:00")) is None     # midnight, 5 min on, -0.4 %
    assert st["day"] == "2026-11-23" and st["day_start"] == 4880.0
    assert st["last"] == 4880.0 and st["last_at"] == "2026-11-23T00:00:00"
    assert halt(Fake(4800.0), st, pd.Timestamp("2026-11-23 06:00")) is None     # -1.6 % today


def test_on_a_gap_under_the_limit_does_not_trip_and_the_new_day_starts_at_the_first_reading(monkeypatch):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    st: dict = {}
    halt(Fake(5000.0), st, LAST_22)
    assert halt(Fake(4900.0), st, FIRST_23) is None              # -2 % across the gap
    assert st["day_start"] == 4900.0
    assert halt(Fake(4800.0), st, pd.Timestamp("2026-11-23 10:00")) is None     # -2.0 % today: the gap is not counted twice


def test_on_a_reading_24h_or_more_old_is_not_a_day(monkeypatch):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    st: dict = {}
    halt(Fake(5000.0), st, LAST_22)
    assert halt(Fake(4700.0), st, LAST_22 + pd.Timedelta(hours=24)) is None    # 24 h on: no single day it can be pinned to
    st2: dict = {}
    halt(Fake(5000.0), st2, LAST_22)
    assert halt(Fake(4700.0), st2, LAST_22 + pd.Timedelta(hours=23, minutes=59)) == "day loss 6.0% across a 24.0 h gap"


def test_on_the_account_record_trips_across_the_gap_when_the_capped_book_does_not_move(monkeypatch):
    """The mainnet book is min(equity, cap): a fall in money above the cap is seen only by the account's own record (st["real"])."""
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    st: dict = {}
    halt(Fake(10000.0, cap=5000.0), st, LAST_22)
    why = halt(Fake(9400.0, cap=5000.0), st, FIRST_23)
    assert why == "real account day loss 6.0% across a 12.5 h gap"


def test_on_the_trip_is_confirmed_on_a_second_read(monkeypatch):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    st: dict = {}
    halt(Fake(5000.0), st, LAST_22)
    v = Fake(4700.0)
    v.refresh = lambda: setattr(v, "eq", 4990.0)            # a bad print: the second look reads the account at -0.2 %
    assert halt(v, st, FIRST_23) is None and not st.get("tripped")


def test_on_no_time_given_and_a_damaged_record_fall_back_to_the_old_rule(monkeypatch):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    st = {"peak": 5000.0, "day": "2026-11-22", "day_start": 5000.0, "last": 5000.0, "last_at": "not a time"}
    assert hx.check_halt(4700.0, dict(st), "2026-11-23", 0.10, 0.03) is None             # no at: other callers unchanged
    assert hx.check_halt(4700.0, st, "2026-11-23", 0.10, 0.03, at=FIRST_23) is None     # unreadable last_at: the old rule
    assert st["last_at"] == FIRST_23.isoformat()


def test_on_watch_runs_the_rule_on_the_runners_own_clock(monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    monkeypatch.setattr(hx, "CONFIRM_S", 0)
    state = tmp_path / "book"
    state.mkdir()
    hx._save(state / "risk.json", {})
    spot = M.NoSpot(state)
    assert hx.watch(Fake(5000.0), spot, state, LAST_22, 0.10, 0.03)[0] is None
    assert hx.watch(Fake(4700.0), spot, state, FIRST_23, 0.10, 0.03)[0] == "day loss 6.0% across a 12.5 h gap"
    assert hx._load(state / "risk.json")["tripped"] == "day loss 6.0% across a 12.5 h gap"


# ------------------------------------------------------------------------------------------------ adjust_risk_for_transfers keeps "last"
def _ms(t: pd.Timestamp) -> int:
    return int(t.tz_localize("UTC").timestamp() * 1000)


def test_a_withdrawal_during_the_gap_moves_the_last_reading_so_it_is_not_a_loss(monkeypatch):
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    st: dict = {}
    halt(Fake(5000.0), st, LAST_22)
    wd = [{"time": _ms(LAST_22 + pd.Timedelta(hours=3)), "hash": "0xw", "delta": {"type": "withdraw", "usdc": "500"}}]
    kw = {"last_transfer_ms": _ms(LAST_22) - 1, "day_start_ms": _ms(LAST_22.floor("D"))}
    real, _, _ = adjust_risk_for_transfers(st["real"], wd, **kw)     # as mainnet._adjust_risk_for_transfers does, both records
    st, net, _ = adjust_risk_for_transfers(st, wd, **kw)
    st["real"] = real
    assert net == -500.0 and st["last"] == 4500.0 and st["day_start"] == 4500.0 and real["last"] == 4500.0
    assert halt(Fake(4450.0), st, FIRST_23) is None           # -1.1 % of trading across the gap: no trip


def test_a_transfer_before_the_last_reading_does_not_move_it():
    st = {"peak": 5000.0, "day": "2026-11-22", "day_start": 5000.0, "last": 4500.0, "last_at": LAST_22.isoformat()}
    wd = [{"time": _ms(LAST_22 - pd.Timedelta(minutes=30)), "hash": "0xw", "delta": {"type": "withdraw", "usdc": "500"}}]
    out, net, _ = adjust_risk_for_transfers(st, wd, last_transfer_ms=0, day_start_ms=_ms(LAST_22.floor("D")))
    assert net == -500.0 and out["last"] == 4500.0            # the reading at 13:00 already had the money out


def test_without_a_last_reading_adjust_is_unchanged():
    st = {"peak": 5000.0, "day": "2026-11-22", "day_start": 5000.0}
    wd = [{"time": _ms(LAST_22), "hash": "0xw", "delta": {"type": "withdraw", "usdc": "500"}}]
    out, _, _ = adjust_risk_for_transfers(st, wd, last_transfer_ms=0, day_start_ms=_ms(LAST_22.floor("D")))
    assert out == {"peak": 4500.0, "day": "2026-11-22", "day_start": 4500.0, "transfer_hashes": ["0xw"]}


def test_on_without_transfer_adjust_the_gap_rule_does_nothing(monkeypatch):
    """Review of #122: with TRANSFER_ADJUST off a $250 withdrawal while the PC was off would read as a 5 % loss across the gap and trip
    the whole book. The rule therefore acts only with TRANSFER_ADJUST on; without it the day stop is as it was."""
    monkeypatch.setattr(sw, "DAY_STOP_ACROSS_GAP", True)
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", False)
    st: dict = {}
    assert halt(Fake(5000.0), st, LAST_22) is None
    assert halt(Fake(4750.0), st, FIRST_23) is None and not st.get("tripped")
    assert st["day"] == "2026-11-23" and st["day_start"] == 4750.0
