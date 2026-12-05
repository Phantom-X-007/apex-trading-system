"""R-049 / CEIL-4: Stage 3 FULL mode gets a durable per-rail open-notional budget and a per-rail day-loss latch (lane-b).

Every test here fails on the old launcher: it had no full_mode, no budget and no latch, so ten $100 cycles under a $100 per-cycle
cap opened $1,000 (the finder's box probe BP1)."""
from __future__ import annotations

import errno
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from apex.live import mainnet_fleet_wiring as W
from apex.live import universal_fleet_launcher as F

HL = "HL_UNIVERSAL_PERP_HIP3"
CEX = "CEX_MULTI_VENUE_PERP_SPOT"
ENV = {F.MASTER_ARM_ENV: "1", F.venue_arm_env(HL): "1", F.venue_arm_env(CEX): "1"}


class Rail:
    targets_testnet = False
    endpoints = ()

    def __init__(self, ack=None, venue_open=None, pnl=None):
        self.sent, self.reduced, self.ack, self.venue_open, self.pnl = [], [], ack, venue_open, pnl

    def submit(self, order):
        self.sent.append(order)
        return self.ack if self.ack is not None else {"ok": True}

    def reduce(self, order):
        self.reduced.append(order)
        return {"ok": True, "filled_notional_usd": str(order["notional_usd"])}   # the venue reports the fill

    def halt(self, reason):
        pass

    def flatten(self, reason):
        pass


class Clock:
    def __init__(self, dt=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)):
        self.dt = dt

    def __call__(self):
        return self.dt


def full(state, clock, *, rail=None, budget="300", limit="50", cap="100", feed=True, **kw):
    fl = F.UniversalFleetLauncher(state, mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd={HL: cap}, env=ENV, clock=clock,
                                  full_mode=True, open_budget_usd={HL: budget}, day_loss_limit_usd={HL: limit}, **kw)
    fl.register_rail(HL, rail if rail is not None else Rail())
    if feed:
        assert fl.update_day_pnl(HL, "0", "0", clock())["ok"]
    return fl


def opening(k, notional="100"):
    return F.StrategyIntent(intent_id=f"w66-open-{k}", rail_id=HL, strategy_id="s66", symbol="BTC", side="BUY",
                            notional_usd=notional, proof_gate_passed=True, max_slippage_bps="0")


def reduction(k, notional="100"):
    return F.StrategyIntent(intent_id=f"w66-red-{k}", rail_id=HL, strategy_id="s66", symbol="BTC", side="SELL",
                            notional_usd=notional, proof_gate_passed=False, reduce_only=True)


def one(rep):
    (d,) = rep["decisions"]
    return d


def open_usd(state):
    return D(json.loads((state / F.FULL_RISK_SUBDIR / f"{HL}.json").read_text("ascii"))["open_notional_usd"])


def test_n_cycles_each_under_the_per_cycle_cap_stop_at_the_cumulative_budget(tmp_path):
    rail = Rail()
    fl = full(tmp_path, Clock(), rail=rail)
    rows = [one(fl.run_cycle([opening(k)])) for k in range(10)]           # the finder's BP1: ten $100 cycles under a $100 cap
    assert [d["status"] for d in rows[:3]] == ["DISPATCHED"] * 3
    assert all(d["status"] == "BLOCKED" and d["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"] for d in rows[3:])
    assert len(rail.sent) == 3 and open_usd(tmp_path) == D(300)
    restarted = full(tmp_path, Clock(), rail=rail)                        # durable: a restart does not reset the budget
    assert one(restarted.run_cycle([opening(20)]))["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"]
    assert one(restarted.run_cycle([reduction(0)]))["status"] == "DISPATCHED" and open_usd(tmp_path) == D(200)
    assert one(restarted.run_cycle([opening(21)]))["status"] == "DISPATCHED" and len(rail.sent) == 4
    assert F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["ok"]


def test_plain_live_owner_armed_and_shadow_are_unchanged(tmp_path):
    plain = F.UniversalFleetLauncher(tmp_path / "plain", mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd={HL: "100"}, env=ENV)
    rail = Rail()
    plain.register_rail(HL, rail)
    assert [one(plain.run_cycle([opening(k)]))["status"] for k in range(4)] == ["DISPATCHED"] * 4   # per-cycle rate, as before
    assert not (tmp_path / "plain" / F.FULL_RISK_SUBDIR).exists() and plain.status()["full_mode"] is False
    shadow = F.UniversalFleetLauncher(tmp_path / "shadow", venue_caps_usd={HL: "100"}, env=ENV)
    assert one(shadow.run_cycle([opening(0)]))["status"] == "SHADOW_EVALUATED"


def test_day_loss_breach_latches_close_only_and_survives_restart_and_a_new_utc_day(tmp_path):
    clock, rail = Clock(), Rail()
    fl = full(tmp_path, clock, rail=rail)
    assert one(fl.run_cycle([opening(0)]))["status"] == "DISPATCHED"
    rep = fl.update_day_pnl(HL, "-30", "-20", clock())                  # realised + marked = -50 reaches the $50 limit
    assert rep["latched"] is True and (tmp_path / f"{F.DAY_LOSS_LATCH_PREFIX}{HL}").is_file()
    assert one(fl.run_cycle([opening(1)]))["live_block_reasons"] == ["DAY_LOSS_LATCHED_CLOSE_ONLY"]
    assert one(fl.run_cycle([reduction(0)]))["status"] == "DISPATCHED" and len(rail.reduced) == 1   # close-only, not frozen
    assert fl.update_day_pnl(HL, "10", "0", clock())["latched"] is True  # a recovery never clears it in-process
    assert one(fl.run_cycle([opening(2)]))["live_block_reasons"] == ["DAY_LOSS_LATCHED_CLOSE_ONLY"]
    clock.dt += timedelta(days=1)                                         # a new UTC day and a restart keep the latch
    again = full(tmp_path, clock, rail=rail)
    assert one(again.run_cycle([opening(3)]))["live_block_reasons"] == ["DAY_LOSS_LATCHED_CLOSE_ONLY"]
    assert again.status()["day_loss_latched"] == {HL: "DAY_LOSS_LATCH_FILE"}
    (tmp_path / f"{F.DAY_LOSS_LATCH_PREFIX}{HL}").unlink()                # the owner clears it by hand, then restarts
    cleared = full(tmp_path, clock, rail=rail)
    assert one(cleared.run_cycle([opening(4)]))["status"] == "DISPATCHED" and len(rail.sent) == 2


def test_pnl_feed_missing_stale_or_from_the_previous_utc_day_refuses_openings(tmp_path):
    clock = Clock(datetime(2026, 12, 5, 23, 59, 0, tzinfo=timezone.utc))
    fl = full(tmp_path, clock, feed=False)
    assert one(fl.run_cycle([opening(0)]))["live_block_reasons"] == ["DAY_PNL_UNKNOWN_FAIL_CLOSED"]
    fl.update_day_pnl(HL, "0", "0", clock())
    clock.dt += timedelta(seconds=90)                                     # 00:00:30 the next UTC day: yesterday's P&L is void
    assert one(fl.run_cycle([opening(1)]))["live_block_reasons"] == ["DAY_PNL_UNKNOWN_FAIL_CLOSED"]
    fl.update_day_pnl(HL, "0", "0", clock())
    clock.dt += timedelta(seconds=F.DAY_PNL_MAX_AGE_S + 1)
    assert one(fl.run_cycle([opening(2)]))["live_block_reasons"] == ["DAY_PNL_UNKNOWN_FAIL_CLOSED"]
    assert fl.update_day_pnl(HL, 1.5, "0", clock()) == {"ok": False, "code": "DAY_PNL_INVALID"}   # a float: refused, reading dropped
    assert fl.update_day_pnl(HL, "NaN", "0", clock())["ok"] is False
    assert one(fl.run_cycle([opening(3)]))["live_block_reasons"] == ["DAY_PNL_UNKNOWN_FAIL_CLOSED"]
    fl.update_day_pnl(HL, "0", "0", clock())
    assert one(fl.run_cycle([opening(4)]))["status"] == "DISPATCHED"


def test_full_without_budget_or_day_loss_limit_refuses_to_start(tmp_path):
    def make(**kw):
        return F.UniversalFleetLauncher(tmp_path, mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd={HL: "100"}, env=ENV, **kw)

    for kw in ({}, {"open_budget_usd": {HL: "300"}}, {"day_loss_limit_usd": {HL: "50"}},
               {"open_budget_usd": {CEX: "300"}, "day_loss_limit_usd": {CEX: "50"}}):
        with pytest.raises(ValueError, match="FULL_MODE_REFUSES_TO_START"):
            make(full_mode=True, **kw)
    for bad in ("0", "-1", 300.0, "NaN", True):
        with pytest.raises(ValueError):
            make(full_mode=True, open_budget_usd={HL: bad}, day_loss_limit_usd={HL: "50"})
    with pytest.raises(ValueError):
        make(open_budget_usd={HL: "300"}, day_loss_limit_usd={HL: "50"})   # not silently ignored outside FULL
    with pytest.raises(ValueError):
        F.UniversalFleetLauncher(tmp_path, full_mode=True)               # FULL is a live mode only
    with pytest.raises(ValueError):
        make(full_mode=1)
    nocap = F.UniversalFleetLauncher(tmp_path / "halt", mode=F.MODE_LIVE_OWNER_ARMED, full_mode=True)   # can open nothing
    assert nocap.emergency_global_halt("owner")["halt_latched"] is True   # so the halt CLI still constructs and halts
    with pytest.raises(ValueError, match="FULL_MODE_REFUSES_TO_START"):  # the mainnet runtime's FULL mode is the same wall
        W.MainnetFleetRuntime(tmp_path / "rt", mode=W.MODE_LIVE_MAINNET_FULL, owner_caps_usd={HL: "1000"}, env={})
    rt = W.MainnetFleetRuntime(tmp_path / "rt2", mode=W.MODE_LIVE_MAINNET_FULL, owner_caps_usd={HL: "1000"}, env={},
                               owner_open_budgets_usd={HL: "5000"}, owner_day_loss_limits_usd={HL: "250"})
    assert rt.launcher.full_mode is True and rt.launcher.status()["open_budget_usd"] == {HL: "5000"}
    canary = W.MainnetFleetRuntime(tmp_path / "rt3", mode=W.MODE_LIVE_MAINNET_CANARY, owner_caps_usd={HL: "1000"}, env={})
    assert canary.launcher.full_mode is False                             # canary keeps its own durable counter, unchanged


def test_reductions_still_go_out_when_the_budget_file_cannot_be_written(tmp_path, monkeypatch):
    rail = Rail()
    fl = full(tmp_path, Clock(), rail=rail)
    assert one(fl.run_cycle([opening(0)]))["status"] == "DISPATCHED"
    real = F.write_durable

    def disk_full(path, *a, **kw):
        if F.FULL_RISK_SUBDIR in str(path):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, *a, **kw)

    monkeypatch.setattr(F, "write_durable", disk_full)
    d = one(fl.run_cycle([opening(1)]))
    assert d["status"] == "BLOCKED" and d["live_block_reasons"] == [
        "OPEN_BUDGET_UNAVAILABLE_CLOSE_ONLY:OPEN_BUDGET_WRITE_FAILED:OSError"]
    r = one(fl.run_cycle([reduction(0)]))
    assert r["status"] == "DISPATCHED" and len(rail.reduced) == 1 and len(rail.sent) == 1
    assert r["open_budget"] == {"ok": False, "code": "OPEN_BUDGET_WRITE_FAILED:OSError"}   # stays over-counted: the safe side
    assert open_usd(tmp_path) == D(100)
    monkeypatch.setattr(F, "write_durable", real)
    (tmp_path / F.FULL_RISK_SUBDIR / f"{HL}.json").write_bytes(b"{not json")                # corrupt -> close-only
    assert one(fl.run_cycle([opening(2)]))["live_block_reasons"] == [
        "OPEN_BUDGET_UNAVAILABLE_CLOSE_ONLY:OPEN_BUDGET_STATE_CORRUPT"]
    assert one(fl.run_cycle([reduction(1)]))["status"] == "DISPATCHED" and len(rail.reduced) == 2
    assert fl.emergency_global_halt("disk")["rails"][HL] == {"halt": "DISPATCHED", "flatten": "DISPATCHED"}


def test_missing_budget_file_with_journal_history_is_close_only_until_the_venue_sync(tmp_path):
    rail = Rail()
    fl = full(tmp_path, Clock(), rail=rail)
    assert one(fl.run_cycle([opening(0)]))["status"] == "DISPATCHED"
    (tmp_path / F.FULL_RISK_SUBDIR / f"{HL}.json").unlink()               # wiped, or a dir that ran openings outside FULL
    again = full(tmp_path, Clock(), rail=rail)
    assert one(again.run_cycle([opening(1)]))["live_block_reasons"] == [
        "OPEN_BUDGET_UNAVAILABLE_CLOSE_ONLY:OPEN_BUDGET_STATE_MISSING_RECONCILE_FROM_VENUE"]
    assert again.sync_venue_open_notional(HL, "250") == {"ok": True, "open_notional_usd": "250"}
    assert one(again.run_cycle([opening(2)]))["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"]   # 250 + 100 > 300
    assert one(again.run_cycle([opening(3, "50")]))["status"] == "DISPATCHED" and open_usd(tmp_path) == D(300)
    assert again.sync_venue_open_notional(HL, 1.0)["ok"] is False and open_usd(tmp_path) == D(300)


def test_venue_truth_is_read_each_cycle_and_a_failed_read_refuses_openings(tmp_path):
    class VenueRail(Rail):
        def venue_open_notional_usd(self):
            if isinstance(self.venue_open, Exception):
                raise self.venue_open
            return self.venue_open

        def day_pnl_usd(self):
            return (*self.pnl, Clock()())                                 # (realised, marked, as_of_utc)

    rail = VenueRail(venue_open="280", pnl=("0", "0"))
    fl = full(tmp_path, Clock(), rail=rail, feed=False)
    assert one(fl.run_cycle([opening(0)]))["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"]   # venue says 280 open
    rail.venue_open = "0"                                                  # the owner closed by hand at the venue
    assert one(fl.run_cycle([opening(1)]))["status"] == "DISPATCHED"
    rail.venue_open = TimeoutError("venue down")
    d = one(fl.run_cycle([opening(2)]))
    assert d["live_block_reasons"] == ["OPEN_NOTIONAL_UNKNOWN_FAIL_CLOSED:VENUE_READ_ERROR:TimeoutError"]
    rail.venue_open, rail.pnl = "0", ("-60", "0")                          # the handler's own P&L feed latches the rail
    assert one(fl.run_cycle([opening(3)]))["live_block_reasons"] == ["DAY_LOSS_LATCHED_CLOSE_ONLY"]
    assert len(rail.sent) == 1


def test_a_refused_or_halted_opening_gives_its_reservation_back(tmp_path):
    rail = Rail(ack={"sent": False, "detail": ["VENUE_SPEC_REFUSED"]})
    fl = full(tmp_path, Clock(), rail=rail)
    for k in range(5):
        assert one(fl.run_cycle([opening(k)]))["live_block_reasons"][0] == "BLOCKED_AT_HANDLER"
    assert open_usd(tmp_path) == D(0)
    rail.ack = {"rail_outcome": "SEND_UNCONFIRMED"}                        # unknown outcome: counted as open
    assert one(fl.run_cycle([opening(9)]))["status"] == "DISPATCH_ERROR_UNCONFIRMED" and open_usd(tmp_path) == D(100)
    fl.emergency_global_halt("owner")
    assert one(fl.run_cycle([opening(10)]))["status"] == "BLOCKED" and open_usd(tmp_path) == D(100)
