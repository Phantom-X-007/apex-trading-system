"""W70: the order path's state machine (docs/OMS_STATE_MACHINE.md) checked against the real pass, with faults injected.

The REAL mainnet.one_pass -> stack_exec.run -> hl_core_exec.cycle -> Executioner -> OrderGate -> MainnetVenue -> ccxt signer, on the
stateful fake Hyperliquid (tests/fake_hyperliquid.py, through tests/test_mainnet_live_path.live). Only the network is fake, and it
is made to fail: the process dies inside a request, an answer is lost after the venue took the order, nothing arrives, a book is
too thin, the prices go stale, the loop comes back after a reboot.

The fake venue fills a repeated client id AGAIN (the real one refuses it). That makes it a detector: any blind resend shows up as
two fills under one id, which `one_fill_per_id` below never allows."""
from __future__ import annotations

import json
import os
from collections import Counter

import pytest

from apex.desk.execution import STALE_SKIP, Order
from apex.live import inflight, reconcile
from apex.live import restart_on_boot as rob
from tests import fake_hyperliquid as fakehl
from tests.test_mainnet_live_path import KEY, MN_ADDR, TARGET_W, live  # noqa: F401  (live is a fixture)


class Crash(BaseException):
    """The process is killed: nothing below it may catch this (it is not an Exception)."""


@pytest.fixture
def path(live, monkeypatch):  # noqa: F811
    """The live fixture, with ccxt's own pacing sleep off (the passes here are seconds apart on a fake venue)."""
    w, M, env, said = live
    real = M.make_exchange

    def unpaced(*a, **k):
        ex = real(*a, **k)
        ex.rateLimit = 0
        return ex
    monkeypatch.setattr(M, "make_exchange", unpaced)
    return w, M, env


def acct(w):
    return w.nets["main"].acct(MN_ADDR)


def one_fill_per_id(w, M) -> dict:
    """I2: no client id filled twice on the venue, and every fill is under an id this machine recorded BEFORE sending (I1)."""
    fills = Counter(str(f["cloid"]).lower() for f in acct(w).fills)
    assert all(n == 1 for n in fills.values()), {c: n for c, n in fills.items() if n > 1}
    assert set(fills) <= reconcile.sent_ids(M.SENT)
    return fills


def never_past_target(w, M) -> None:
    """A lost answer or a restart must never stack a second opening on the first: 5 % of the $5,000 cap a coin, with room for rounding."""
    for coin, p in acct(w).pos.items():
        assert abs(p["szi"]) * w.nets["main"].markets[coin].px <= 0.05 * 5000.0 * 1.02, coin


def restart(M) -> None:
    """What a new process does not have: the loop's exchange object and what it kept in memory about its files."""
    M.drop_exchange()
    M._SENT_INDEX.clear()
    getattr(inflight, "_TAIL", {}).clear()


def records(M) -> dict:
    return inflight.read(M.SENT)


def test_t4_the_open_line_is_on_disk_before_the_request_leaves(path, monkeypatch):
    w, M, env = path
    synced, seen = [], []
    real_fsync, real_send = os.fsync, fakehl._send

    def fsync(fd):
        real_fsync(fd)
        if M.SENT.exists() and os.path.samestat(os.fstat(fd), os.stat(M.SENT)):
            synced.append(os.fstat(fd).st_size)

    def send(self, request, **kw):
        if request.url.endswith("/exchange"):
            body = json.loads(request.body)
            on_disk = M.SENT.read_bytes()[:synced[-1]].decode() if synced else ""
            for o in body["action"].get("orders") or []:
                seen.append(o["c"].lower() in on_disk)                   # its open line, inside the bytes already fsync'd
        return real_send(self, request, **kw)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(fakehl.HTTPAdapter, "send", send)
    r = M.one_pass(env=env)
    assert r["status"] == "traded" and len(seen) == 12 and all(seen)
    assert all(v.get("outcome") == inflight.FILL for v in records(M).values()) and len(one_fill_per_id(w, M)) == 12      # T5


def test_t3_an_order_is_refused_before_anything_is_signed(path):
    """Not armed; an id already recorded (I2); an opening on a coin with an unanswered order (I3); HALT for an opening and not for a
    reduction (I4)."""
    w, M, env = path
    v = M.MainnetVenue(M.make_exchange(MN_ADDR, KEY), MN_ADDR, 5000.0)
    v.real_account()
    buy = Order("BTC", 1, 0.001, False, 100000.0, "0x" + "1" * 32)
    before = len(w.log_actions)
    M.record_sent(M.order_cloid("0x" + "9" * 32), order={"coin": "ETH", "side": 1, "qty": 0.01})      # in flight, never answered
    assert "unresolved order on ETH" in v.submit(Order("ETH", 1, 0.01, False, 3500.0, "0x" + "8" * 32)).error
    assert v.submit(Order("ETH", 1, 0.01, False, 3500.0, "0x" + "9" * 32)).error == M.DUPLICATE_SKIP
    assert v.submit(buy).ok and v.submit(buy).error == M.DUPLICATE_SKIP                                   # the same id never goes twice
    M.HALT.write_text("", encoding="utf-8")
    assert "HALT" in v.submit(Order("SOL", 1, 0.1, False, 180.0, "0x" + "2" * 32)).error
    assert v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x" + "3" * 32)).ok                           # a reduction goes under HALT
    M.HALT.unlink()
    armed = M.ARMED.read_bytes()
    M.ARMED.unlink()
    assert v.submit(Order("SOL", 1, 0.1, False, 180.0, "0x" + "4" * 32)).error == "not armed"
    M.ARMED.write_bytes(armed)
    assert len(w.log_actions) == before + 2 and len(one_fill_per_id(w, M)) == 2 and "BTC" not in acct(w).pos


def test_fault_disconnect_after_the_venue_took_the_order_leaves_it_open_and_nothing_is_sent_again(path):
    """T6: the order executes and its answer is lost. The record stays OPEN, the pass does not retry, and the next pass works from
    the positions actually held."""
    w, M, env = path
    w.ambiguous_after = 3
    r = M.one_pass(env=env)
    assert r["failed"] == 9 and len(acct(w).fills) == 12                 # the venue took all twelve; nine answers never came
    recs = records(M)
    assert sum(1 for v in recs.values() if v.get("outcome") == inflight.FILL) == 3 and sum(1 for v in recs.values() if not v.get("outcome")) == 9
    w.ambiguous_after = None
    sent = len(w.log_actions)
    for _ in range(2):
        M.one_pass(env=env)
    assert len(w.log_actions) == sent and len(one_fill_per_id(w, M)) == 12                                 # nothing sent again
    never_past_target(w, M)
    open_ids = [c for c, v in recs.items() if not v.get("outcome")]
    out = reconcile.mainnet_readiness(MN_ADDR, M.INFO_POST, {c: p["szi"] for c, p in acct(w).pos.items()}, state=M.STATE,
                                      now_ms=max(int(v["t"]) for v in recs.values()) + 200_000)
    assert out["counts"].get(reconcile.INFLIGHT_RESOLVED) == 9 and all(out["resolved"][c]["outcome"] == inflight.FILL for c in open_ids)      # T7


def test_fault_nothing_arrives_the_order_is_never_sent_again_under_its_id_and_its_coin_does_not_open_until_resolved(path):
    """T6 then T7 to ABSENT: the connection drops before the venue sees the order. I2 and I3 hold until reconcile has asked the venue."""
    w, M, env = path
    w.fail_after = 3
    try:
        M.one_pass(env=env)
    except Exception:                                    # the pass may stop on the dead connection: the owner is told, nothing is lost
        pass
    assert len(acct(w).fills) == 3
    w.fail_after = None
    recs = records(M)
    lost = {c: v for c, v in recs.items() if not v.get("outcome")}
    assert lost and all(v["coin"] not in acct(w).pos for v in lost.values())
    sent = len(w.log_actions)
    r = M.one_pass(env=env)                                # the same hour: the same ids, and every one of them is already recorded
    assert len(w.log_actions) == sent and len(one_fill_per_id(w, M)) == 3
    held_back = [f["error"] for f in r.get("fills") or [] if not f.get("ok")]
    assert held_back and all(e == M.DUPLICATE_SKIP or "unresolved order" in e for e in held_back)
    coin = next(iter(lost.values()))["coin"]
    assert "unresolved order" in M.lookup_first(coin, "0x" + "f" * 32, False)                              # I3: not under a new id either
    assert M.lookup_first(coin, "0x" + "f" * 32, True) == ""                                               # I4: a reduction is never held
    out = reconcile.mainnet_readiness(MN_ADDR, M.INFO_POST, {c: p["szi"] for c, p in acct(w).pos.items()}, state=M.STATE,
                                      now_ms=max(int(v["t"]) for v in recs.values()) + 200_000)
    assert all(out["resolved"][c]["outcome"] == inflight.ABSENT for c in lost) and out["counts"][reconcile.LOST_INTENT] == len(lost)
    assert M.lookup_first(coin, "0x" + "f" * 32, False) == ""                                              # resolved: a new id may open it
    assert M.lookup_first(coin, next(iter(lost)), False) == M.DUPLICATE_SKIP                               # the old id, never


@pytest.mark.parametrize("taken", [False, True])
@pytest.mark.parametrize("at", [1, 5, 12])
def test_fault_crash_mid_send_then_restart_on_boot_recovers_from_disk_without_a_second_send(path, monkeypatch, taken, at):
    """The process dies inside its `at`-th order request, before or after the venue took it. Its open line is on disk (I1). The loop
    comes back through restart_on_boot under HALT, sends nothing, and reconcile says what became of the order (T7)."""
    w, M, env = path
    n, real_send = [0], fakehl._send

    def send(self, request, **kw):
        if request.url.endswith("/exchange"):
            n[0] += 1
            if n[0] == at:
                if taken:
                    real_send(self, request, **kw)
                raise Crash(f"killed inside order request {at}")
        return real_send(self, request, **kw)
    monkeypatch.setattr(fakehl.HTTPAdapter, "send", send)
    with pytest.raises(Crash):
        M.one_pass(env=env)
    fills = len(acct(w).fills)
    assert fills == (at if taken else at - 1)
    recs = records(M)
    open_now = [c for c, v in recs.items() if not v.get("outcome")]
    assert len(recs) == at and len(open_now) == 1                        # every order that left has its line; only the last has no outcome
    monkeypatch.setattr(fakehl.HTTPAdapter, "send", real_send)
    restart(M)
    told = []
    assert rob.on_restart(env={**env, rob.RESTART_ENV: "1"}, tell=lambda *a: told.append(a)) is True and M.HALT.exists() and told
    sent = len(w.log_actions)
    r = M.one_pass(env=env)
    assert len(w.log_actions) == sent and not [f for f in r.get("fills") or [] if f.get("ok")] and "HALT" in r.get("halt", "")     # I10: nothing opens
    M.HALT.unlink()                                                      # the owner lifts HALT inside the same hour: the same ids
    restart(M)
    M.one_pass(env=env)
    one_fill_per_id(w, M)
    never_past_target(w, M)
    coin = recs[open_now[0]]["coin"]
    assert (coin in acct(w).pos) is taken                                # the crashed order's coin: held if the venue took it, and never opened twice
    out = reconcile.mainnet_readiness(MN_ADDR, M.INFO_POST, {c: p["szi"] for c, p in acct(w).pos.items()}, state=M.STATE,
                                      now_ms=int(recs[open_now[0]]["t"]) + 200_000)
    assert out["resolved"][open_now[0]]["outcome"] == (inflight.FILL if taken else inflight.ABSENT)


def test_fault_partial_fill_the_fill_carries_what_traded_and_the_next_pass_trades_only_the_rest(path):
    w, M, env = path
    btc = w.nets["main"].markets["BTC"]
    deep, btc.depth_usd = btc.depth_usd, 10.0                            # ten levels of $10 inside the 50 bp the order may pay: $100 of $250
    r = M.one_pass(env=env)
    f = next(x for o, x in zip(r["orders"], r["fills"]) if o["coin"] == "BTC")
    o = next(x for x in r["orders"] if x["coin"] == "BTC")
    held = acct(w).pos["BTC"]["szi"]
    assert f["ok"] and 0 < f["filled_qty"] < 0.5 * o["qty"] and abs(held - f["filled_qty"]) < 1e-9
    btc.depth_usd = deep
    last = M._load(M.BOOK / "last_run.json")
    M._save(M.BOOK / "last_run.json", {**last, "last_traded": None})     # the next scheduled pass
    restart(M)
    r2 = M.one_pass(env=env)
    again = [x for x in r2.get("orders") or [] if x["coin"] == "BTC"]
    assert len(again) <= 1 and all(abs(x["qty"] - (o["qty"] - held)) <= 0.02 * o["qty"] for x in again)      # the rest only
    one_fill_per_id(w, M)
    never_past_target(w, M)


def test_fault_stale_book_an_opening_waits_for_a_price_and_a_reduction_goes_at_the_one_it_has(path):
    w, M, env = path
    v = M.MainnetVenue(M.make_exchange(MN_ADDR, KEY), MN_ADDR, 5000.0)
    t = [1000.0]
    v.clock = lambda: t[0]
    v.real_account()
    assert v.submit(Order("BTC", 1, 0.002, False, v.mids()["BTC"], "0x" + "1" * 32)).ok
    from apex.live import oms_switches as sw
    t[0] += sw.MID_MAX_AGE_S + 1.0                                       # the prices are now too old
    w.fail_types.add("allMids")                                          # and no new ones can be read
    sent = len(w.log_actions)
    f = v.submit(Order("ETH", 1, 0.01, False, 3500.0, "0x" + "2" * 32))
    assert not f.ok and f.error.startswith(STALE_SKIP) and len(w.log_actions) == sent      # fail closed: no opening off an old price
    g = v.submit(Order("BTC", -1, 0.001, True, 100000.0, "0x" + "3" * 32))
    assert g.ok and len(w.log_actions) == sent + 1                       # a close never waits on a read
    one_fill_per_id(w, M)
