"""PR #666 review fixes (R-049 / CEIL-4, lane-b): the FULL open-notional budget is kept per symbol, keeps unresolved in-flight
openings through a venue sync, frees only venue-reported fills after every reduction is sent, reserves the slippage upper bound,
needs a dated P&L reading, and re-latches a day-loss latch whose file write failed. Every test here fails on 0503f0f8."""
from __future__ import annotations

import errno
import json
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from apex.live import universal_fleet_launcher as F

HL = "HL_UNIVERSAL_PERP_HIP3"
ENV = {F.MASTER_ARM_ENV: "1", F.venue_arm_env(HL): "1"}
T0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, dt=T0):
        self.dt = dt

    def __call__(self):
        return self.dt


class Rail:
    targets_testnet = False
    endpoints = ()

    def __init__(self, ack=None, reduce_ack=None, log=None):
        self.sent, self.reduced, self.ack, self.reduce_ack = [], [], ack, reduce_ack
        self.log = log if log is not None else []

    def submit(self, order):
        self.sent.append(order)
        self.log.append(("send", order["intent_id"]))
        return self.ack if self.ack is not None else {"ok": True}

    def reduce(self, order):
        self.reduced.append(order)
        self.log.append(("send", order["intent_id"]))
        return self.reduce_ack(order) if callable(self.reduce_ack) else self.reduce_ack

    def halt(self, reason):
        pass

    def flatten(self, reason):
        pass


def full(state, clock, rail, *, budget="300", limit="50", cap="1000"):
    fl = F.UniversalFleetLauncher(state, mode=F.MODE_LIVE_OWNER_ARMED, venue_caps_usd={HL: cap}, env=ENV, clock=clock,
                                  full_mode=True, open_budget_usd={HL: budget}, day_loss_limit_usd={HL: limit})
    fl.register_rail(HL, rail)
    feed(fl, clock)
    return fl


def feed(fl, clock, realised="0"):
    try:
        return fl.update_day_pnl(HL, realised, "0", clock())
    except TypeError:                                     # the old 3-argument signature (0503f0f8)
        return fl.update_day_pnl(HL, realised, "0")


def opening(k, symbol="BTC", notional="100", slip="0"):
    return F.StrategyIntent(intent_id=f"w66f-open-{k}", rail_id=HL, strategy_id="s66", symbol=symbol, side="BUY",
                            notional_usd=notional, proof_gate_passed=True, max_slippage_bps=slip)


def reduction(k, symbol="BTC", notional="100"):
    return F.StrategyIntent(intent_id=f"w66f-red-{k}", rail_id=HL, strategy_id="s66", symbol=symbol, side="SELL",
                            notional_usd=notional, proof_gate_passed=False, reduce_only=True)


def by_status(rep):
    return {d["intent_id"]: d for d in rep["decisions"]}


def budget_doc(state):
    return json.loads((state / F.FULL_RISK_SUBDIR / f"{HL}.json").read_text("ascii"))


def open_usd(state):
    return D(budget_doc(state)["open_notional_usd"])


def test_p1_a_reduction_frees_only_its_own_symbol_so_the_budget_cannot_be_reopened_without_bound(tmp_path):
    rail = Rail(reduce_ack=lambda o: {"rail_outcome": "VENUE_ACCEPTED", "filled_notional_usd": "200"})   # venue cut 300 to 200
    fl = full(tmp_path, Clock(), rail)
    rep = by_status(fl.run_cycle([opening(0, "BTC", "200"), opening(1, "ETH", "100")]))
    assert [d["status"] for d in rep.values()] == ["DISPATCHED", "DISPATCHED"] and open_usd(tmp_path) == D(300)
    red = fl.run_cycle([reduction(0, "BTC", "300")])["decisions"][0]
    assert red["status"] == "DISPATCHED" and red["open_budget"]["ok"] is True
    assert open_usd(tmp_path) == D(100) and budget_doc(tmp_path)["open_by_symbol"] == {"ETH": "100"}
    sol = fl.run_cycle([opening(2, "SOL", "300")])["decisions"][0]                                       # the reviewer's probe
    assert sol["status"] == "BLOCKED" and sol["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"] and len(rail.sent) == 2
    fl.run_cycle([reduction(1, "XRP", "500")])                       # a symbol never opened frees nothing anywhere
    assert open_usd(tmp_path) == D(100)
    r = fl.record_reduction(HL, "ETH", "1000")                       # capped at the symbol's own figure, never below 0
    assert r["ok"] is True and open_usd(tmp_path) == D(0) and budget_doc(tmp_path)["open_by_symbol"] == {}


def test_p1_v1_file_migrates_to_one_unknown_bucket_that_only_a_venue_sync_clears(tmp_path):
    path = tmp_path / F.FULL_RISK_SUBDIR / f"{HL}.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(json.dumps({"schema": "apex.fleet.rail_open_notional.v1", "rail_id": HL, "open_notional_usd": "250",
                                 "last_op": "OPEN_RESERVED", "ts_utc": "2026-12-05T11:00:00.000000"}).encode("ascii"))
    rail = Rail(reduce_ack={"filled_notional_usd": "250"})
    fl = full(tmp_path, Clock(), rail)
    assert fl.record_reduction(HL, "BTC", "250")["ok"] is True and open_usd(tmp_path) == D(250)
    assert budget_doc(tmp_path)["unknown_usd"] == "250"
    assert fl.run_cycle([opening(0)])["decisions"][0]["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"]
    assert fl.sync_venue_open_notional(HL, {"BTC": "40"})["ok"] is True
    assert budget_doc(tmp_path)["unknown_usd"] == "0" and open_usd(tmp_path) == D(40)
    assert fl.run_cycle([opening(1)])["decisions"][0]["status"] == "DISPATCHED" and open_usd(tmp_path) == D(140)


def test_p2_1_a_venue_sync_keeps_unresolved_inflight_until_a_lookup_of_that_order_id(tmp_path):
    rail = Rail(ack={"rail_outcome": "SEND_UNCONFIRMED"})
    fl = full(tmp_path, Clock(), rail)
    first = fl.run_cycle([opening(0, notional="300")])["decisions"][0]
    assert first["status"] == "DISPATCH_ERROR_UNCONFIRMED" and open_usd(tmp_path) == D(300)
    assert fl.sync_venue_open_notional(HL, "0")["ok"] is True                # the venue does not show it (yet)
    assert open_usd(tmp_path) == D(300) and list(budget_doc(tmp_path)["inflight"]) == [first["client_id"]]
    rail.ack = None
    assert fl.run_cycle([opening(1)])["decisions"][0]["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"]
    assert fl.resolve_inflight(HL, "0x" + "0" * 32, "0")["ok"] is False      # only that order id resolves it
    assert fl.resolve_inflight(HL, first["client_id"], "120")["ok"] is True   # looked up: 120 filled at the venue
    assert budget_doc(tmp_path)["inflight"] == {} and budget_doc(tmp_path)["open_by_symbol"] == {"BTC": "120"}
    assert fl.run_cycle([opening(2)])["decisions"][0]["status"] == "DISPATCHED" and open_usd(tmp_path) == D(220)


def test_p2_1_a_handler_lookup_resolves_inflight_each_cycle_and_none_keeps_it(tmp_path):
    class LookupRail(Rail):
        answer = None

        def lookup_order_open_notional_usd(self, client_id):
            return self.answer

    rail = LookupRail(ack={"rail_outcome": "SEND_UNCONFIRMED"})
    fl = full(tmp_path, Clock(), rail)
    assert fl.run_cycle([opening(0, notional="250")])["decisions"][0]["status"] == "DISPATCH_ERROR_UNCONFIRMED"
    rail.ack = None
    assert fl.run_cycle([opening(1)])["decisions"][0]["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"]   # lookup: unknown
    rail.answer = "0"                                                         # looked up: the venue never took it
    assert fl.run_cycle([opening(2)])["decisions"][0]["status"] == "DISPATCHED" and open_usd(tmp_path) == D(100)


def test_p2_2_every_reduction_is_sent_before_any_budget_lock_or_venue_read(tmp_path):
    log = []
    rail = Rail(reduce_ack={"rail_outcome": "VENUE_ACCEPTED", "filled_notional_usd": "50"}, log=log)
    fl = full(tmp_path, Clock(), rail)
    fl.run_cycle([opening(0, notional="200")])
    real = fl._rail_lock

    def spy(rail_id, timeout_s):
        log.append(("budget_lock", rail_id))
        return real(rail_id, timeout_s)

    fl._rail_lock = spy
    del log[:]
    fl.run_cycle([opening("a1", notional="10"), reduction("b1", notional="50"), reduction("b2", notional="50")])
    sends = [i for i, e in enumerate(log) if e == ("send", "w66f-red-b1") or e == ("send", "w66f-red-b2")]
    locks = [i for i, e in enumerate(log) if e[0] == "budget_lock"]
    assert len(sends) == 2 and locks and max(sends) < min(locks)              # both reductions before any budget lock
    assert open_usd(tmp_path) == D(110)                                       # 200 - 50 - 50 + 10


def test_p2_2_a_held_budget_lock_never_delays_a_reduction_send(tmp_path, monkeypatch):
    stamps = []

    def ack(order):
        stamps.append(time.monotonic())
        return {"rail_outcome": "VENUE_ACCEPTED", "filled_notional_usd": "10"}

    rail = Rail(reduce_ack=ack)
    fl = full(tmp_path, Clock(), rail)
    fl.run_cycle([opening(0, notional="100")])
    monkeypatch.setattr(F, "JOURNAL_LOCK_TIMEOUT_S", 1)
    assert fl._risk_lock.acquire()                    # another thread holds the budget lock for the whole cycle
    try:
        rep = by_status(fl.run_cycle([reduction(k, notional="10") for k in range(3)]))
    finally:
        fl._risk_lock.release()
    assert len(rail.reduced) == 3 and all(d["status"] == "DISPATCHED" for d in rep.values())
    assert stamps[-1] - stamps[0] < 0.5               # no reduction waited on the budget lock (0503f0f8: >= 1 s each)
    assert all(d["open_budget"] == {"ok": False, "code": "OPEN_BUDGET_BUSY"} for d in rep.values())
    assert open_usd(tmp_path) == D(100)               # nothing freed: over-counted, the safe side


def test_p2_3_day_pnl_needs_an_aware_as_of_that_is_fresh_and_today(tmp_path):
    clock = Clock(datetime(2026, 12, 5, 23, 59, 50, tzinfo=timezone.utc))
    rail = Rail()
    fl = full(tmp_path, clock, rail)
    assert fl.update_day_pnl(HL, "0", "0", clock() - timedelta(seconds=F.DAY_PNL_MAX_AGE_S + 1))["ok"] is True
    assert fl.run_cycle([opening(0)])["decisions"][0]["live_block_reasons"] == ["DAY_PNL_UNKNOWN_FAIL_CLOSED"]   # old cache
    assert fl.update_day_pnl(HL, "0", "0", datetime(2026, 12, 5, 23, 59, 50))["code"] == "DAY_PNL_INVALID"     # naive
    assert fl.update_day_pnl(HL, "0", "0", "2026-12-05T23:59:50Z")["code"] == "DAY_PNL_INVALID"
    assert fl.update_day_pnl(HL, "0", "0", clock() + timedelta(seconds=5))["ok"] is True                        # future
    assert fl.run_cycle([opening(1)])["decisions"][0]["live_block_reasons"] == ["DAY_PNL_UNKNOWN_FAIL_CLOSED"]
    assert fl.update_day_pnl(HL, "0", "0", clock())["ok"] is True
    clock.dt += timedelta(seconds=20)                                         # 00:00:10 next day: yesterday's reading is void
    assert fl.run_cycle([opening(2)])["decisions"][0]["live_block_reasons"] == ["DAY_PNL_UNKNOWN_FAIL_CLOSED"]
    assert fl.update_day_pnl(HL, "-60", "0", clock() - timedelta(hours=2))["latched"] is True   # an old loss still latches
    assert fl.run_cycle([opening(3)])["decisions"][0]["live_block_reasons"] == ["DAY_LOSS_LATCHED_CLOSE_ONLY"]


def test_p2_4_budget_is_freed_only_for_the_venue_reported_fill(tmp_path):
    rail = Rail()
    fl = full(tmp_path, Clock(), rail)
    fl.run_cycle([opening(0, notional="300")])
    for k, ack in enumerate(["ok", None, {"rail_outcome": None}, {"rail_outcome": "VENUE_ACCEPTED"},
                             {"rail_outcome": "VENUE_ACCEPTED", "status": "resting", "filled_qty": "0"},
                             {"rail_outcome": "VENUE_ACCEPTED", "filled_notional_usd": "0"},
                             {"rail_outcome": "VENUE_ACCEPTED", "filled_notional_usd": 50.0}]):
        rail.reduce_ack = ack
        d = fl.run_cycle([reduction(k, notional="300")])["decisions"][0]
        assert d["status"] == "DISPATCHED" and "open_budget" not in d, ack
        assert open_usd(tmp_path) == D(300), ack
    rail.reduce_ack = {"rail_outcome": "PARTIAL_FILL_ANOMALY", "filled_notional_usd": "120"}
    fl.run_cycle([reduction(9, notional="300")])
    assert open_usd(tmp_path) == D(180)


def test_p2_5_full_reserves_the_slippage_upper_bound(tmp_path):
    rail = Rail()
    fl = full(tmp_path, Clock(), rail)
    first = fl.run_cycle([opening(0, notional="100", slip="10000")])["decisions"][0]   # payload may be up to 2 x 100
    assert first["status"] == "DISPATCHED" and open_usd(tmp_path) == D(200)
    second = fl.run_cycle([opening(1, notional="100", slip="10000")])["decisions"][0]
    assert second["live_block_reasons"] == ["OPEN_BUDGET_EXCEEDED"] and len(rail.sent) == 1
    assert fl.run_cycle([opening(2, notional="99.5", slip="50")])["decisions"][0]["status"] == "DISPATCHED"
    assert open_usd(tmp_path) == D("299.9975")


def test_p3_a_latch_whose_file_write_failed_is_read_back_from_the_journal_on_restart(tmp_path, monkeypatch):
    clock, rail = Clock(), Rail()
    fl = full(tmp_path, clock, rail)
    real = F.write_durable
    latch = tmp_path / f"{F.DAY_LOSS_LATCH_PREFIX}{HL}"

    def disk_full(path, *a, **kw):
        if str(path) == str(latch):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, *a, **kw)

    monkeypatch.setattr(F, "write_durable", disk_full)
    assert feed(fl, clock, "-80")["latched"] is True and not latch.exists()
    monkeypatch.setattr(F, "write_durable", real)
    again = full(tmp_path, clock, rail)                                       # restart: the latch file never got written
    assert again.run_cycle([opening(0)])["decisions"][0]["live_block_reasons"] == ["DAY_LOSS_LATCHED_CLOSE_ONLY"]
    assert latch.is_file()                                                    # written now, so the owner can clear it
    third = full(tmp_path, clock, rail)
    assert third.run_cycle([opening(1)])["decisions"][0]["live_block_reasons"] == ["DAY_LOSS_LATCHED_CLOSE_ONLY"]
    latch.unlink()                                                            # the owner clears it by hand, then restarts
    cleared = full(tmp_path, clock, rail)
    assert cleared.run_cycle([opening(2)])["decisions"][0]["status"] == "DISPATCHED"
    assert F.verify_fleet_journal(tmp_path / F.JOURNAL_NAME)["ok"]
