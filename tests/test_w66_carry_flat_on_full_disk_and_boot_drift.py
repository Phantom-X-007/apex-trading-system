"""W66: the carry runner on a full disk (audit R-182 / OMS-B-2) and after boot drift (audit N-001 / NF-1).

R-182: the lock heartbeat and status.json are views, not journal lines: with EVERY write failing (journal, durable writes, renames, the
heartbeat's bytes, its modification-time stamp, the HALT file) a FLATTEN and a margin trip still close and nothing opens; the bare
PairExecutor (the testnet CLI) no longer ends a pass on a failed heartbeat or status write either. N-001: a FLATTEN that went journal-less,
then a crash before its held records landed, then a restart on the older journal: before, the replayed book re-hedged legs the venues no
longer held (141 HL orders in 12 passes, a naked 3 SOL short on a flat account). Now the boot check clamps the replayed legs to the
venues' (BOOT_DRIFT_CLAMP, replayed), the DRIFT HOLD refuses every Binance buy and HL sell, and only the owner's reconcile lifts it.
Deterministic: the two-venue simulator, injected clocks, a monkeypatched volume. No network, no keys, no live orders."""
from __future__ import annotations

import errno
import os
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex import fsutil
from apex.carry_exec import engine as E
from apex.carry_exec import executor as X
from apex.carry_exec import gate
from apex.carry_exec import live_runner as LR
from apex.live import inflight
from tests.test_wave60_b8_carry_live_runner import owner_key, passes, runner, sent_opens, world, write_armed  # noqa: F401


def _enospc(*a, **kw):
    raise OSError(errno.ENOSPC, "No space left on device")


def _volume(monkeypatch, journal_budget=0, every_write=False):
    """A switchable full volume. While full["on"]: the journal takes journal_budget more appends (a file's last page), then every journal
    append, durable write and rename fails; every_write also fails the heartbeat's bytes, its utime stamp and Path.touch (an empty HALT)."""
    full = {"on": False, "budget": journal_budget}

    def guard(real, journal=False):
        def f(*a, **kw):
            if full["on"]:
                if journal and full["budget"] > 0:
                    full["budget"] -= 1
                    return real(*a, **kw)
                _enospc()
            return real(*a, **kw)
        return f
    monkeypatch.setattr(inflight, "append_lines", guard(inflight.append_lines, journal=True))
    monkeypatch.setattr(fsutil, "write_durable", guard(fsutil.write_durable))
    monkeypatch.setattr(fsutil, "replace_retry", guard(fsutil.replace_retry))
    if every_write:
        monkeypatch.setattr(Path, "write_text", guard(Path.write_text))
        monkeypatch.setattr(Path, "touch", guard(Path.touch))
        monkeypatch.setattr(os, "utime", guard(os.utime))
    return full


def _open_pair(tmp_path, owner_key):
    clock, m, bn, hl = world()
    d = tmp_path / "prod"
    write_armed(d, owner_key, clock.wall_ms())
    a = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    try:
        passes(a, clock, 12)
    finally:
        a.stop()
    gate.reset_runtime()
    assert hl.pos["SOL"] <= D("-10") and bn.free["SOL"] >= D("10")
    return clock, bn, hl, d


def _restart(d, clock, bn, hl, n=12):
    clock.advance(120_000)                                    # past lock_stale_ms: the dead process's lock is taken over
    gate.reset_runtime()
    c = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    try:
        reps = passes(c, clock, n)
    finally:
        c.stop()
    return c, reps


# ================================================================================================ N-001 / NF-1
@pytest.mark.parametrize("budget", [0, 3, 9, 15, 20])
@pytest.mark.parametrize("lift_flatten", [False, True])
def test_restart_after_a_journal_less_flatten_sends_nothing_and_leaves_the_account_flat(tmp_path, owner_key, monkeypatch, budget,
                                                                                         lift_flatten):
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    full = _volume(monkeypatch, journal_budget=budget)
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    b.start()
    (d / X.FLATTEN).write_text("", encoding="utf-8")
    full["on"] = True
    passes(b, clock, 20)
    assert b.journal_down is not None and b._backlog and hl.pos.get("SOL", D(0)) == 0
    flat_bn = bn.free.get("SOL", D(0))
    b.ex._stop_ws()                                           # the process dies: no stop(), the held records never land
    full["on"] = False                                        # the owner frees space
    if lift_flatten:
        (d / X.FLATTEN).unlink()                              # incident over
    old = X.replay(X.Journal(d / X.JOURNAL).read(), E.Config())[0]["SOL"]
    assert old.spot > flat_bn + 1 and old.perp < -1          # the journal still lists the old book
    hl_sent, bn_sent = sum(hl.sends.values()), sum(bn.sends.values())
    c, reps = _restart(d, clock, bn, hl)
    assert sum(hl.sends.values()) == hl_sent and sum(bn.sends.values()) == bn_sent    # was 141 HL orders in 12 passes
    assert hl.pos.get("SOL", D(0)) == 0 and bn.free.get("SOL", D(0)) == flat_bn and hl.flip_attempts == 0   # was a naked -3 short
    assert not sent_opens(reps) and (d / X.HALT).exists() and c.drift_hold is not None
    assert c.ex.pairs["SOL"].spot == flat_bn and c.ex.pairs["SOL"].perp == 0
    recs = X.Journal(d / X.JOURNAL).read()
    clamps = [r for r in recs if r.get("event") == X.VENUE_CLAMP]
    assert len(clamps) == 1 and E.D(clamps[0]["was_spot"]) == old.spot
    again = X.replay(recs, E.Config())[0]["SOL"]             # the clamp replays: the next start agrees with the venues
    assert again.spot == flat_bn and again.perp == 0 and again.clip is None


def test_drift_hold_blocks_every_add_until_the_owner_reconciles_and_sizes_reductions_from_the_venue(tmp_path, owner_key):
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    hl.pos["SOL"] += D("5")                                   # 5 SOL of the short closed outside the journal
    gate.reset_runtime()
    pages = []
    c = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500", alert=lambda text, nid: pages.append(text))
    try:
        c.start()
        assert c.drift_hold is not None and (d / X.HALT).exists() and c.drift_hold["clamp"] is not None
        assert c.ex.pairs["SOL"].perp == D("-15")             # proposed on the first read, applied once a read a pass later agrees
        c.wait_alerts()
        assert len(pages) == 1 and "DRIFT HOLD" in pages[0]
        short0, spot0 = -hl.pos["SOL"], bn.free["SOL"]
        reps = passes(c, clock, 6)
        assert c.drift_hold["clamp"] is None and c.ex.pairs["SOL"].perp == hl.pos["SOL"]
        assert -hl.pos["SOL"] <= short0 and bn.free["SOL"] < spot0          # the excess spot is sold; the short never grows
        assert not [o for r in reps for o in r["orders"] if (o["venue"], o["side"]) in ((E.HL, E.SELL), (E.BN, E.BUY))]
        hl_sell = E.Intent("0x1", E.HL, "SOL", "SOL", E.SELL, D("1"), D("100"), None, D("10"), False, E.HEDGE, E.REPAIR, 1, 0)
        assert "drift hold" in c.clip_guard(hl_sell) and c.ex.flags().reduce_only
        passes(c, clock, 2)
        assert c.drift_hold is not None                     # clean book, but HALT is still there: the hold stands
        c.wait_alerts()
        assert len(pages) == 1                                # one page per hold, not one per pass
        (d / X.HALT).unlink()                                 # the owner reconciled and cleared HALT
        passes(c, clock, 1)
        assert c.drift_hold is None and c.boot.ok and c.clip_guard(hl_sell) == ""
    finally:
        c.stop()
    assert any(r.get("event") == "DRIFT_HOLD_CLEARED" for r in X.Journal(d / X.JOURNAL).read())


def test_venue_clamp_only_moves_a_leg_toward_zero():
    specs = X.specs_for(("SOL", "ETH", "BTC"))
    pairs = {"SOL": E.Pair("SOL", spot=D("9"), perp=D("-9")), "ETH": E.Pair("ETH", spot=D("2"), perp=D("-2")),
             "BTC": E.Pair("BTC", spot=D("1"), perp=D("-1"))}
    pairs["BTC"].pending["0xp"] = None                        # pending: looked up first, never judged
    base = {"bn": {"SOL": D("1"), "ETH": D("0")}, "hl": {}}
    out = LR.venue_clamp(pairs, base, {"SOL": D("1.5"), "ETH": D("3"), "BTC": D("0")}, {"SOL": D("2"), "ETH": D("-5"), "BTC": D("0")},
                         specs)
    assert out == {"SOL": (D("0.5"), D("0"))}                 # spot above the baseline; an HL long on the venue never grows the book
    assert LR.venue_clamp(pairs, base, {"SOL": D("10"), "ETH": D("2")}, {"SOL": D("-9"), "ETH": D("-2")}, specs) == {}


# ================================================================================================ R-182: flat on a full disk
def test_with_every_write_failing_flatten_still_closes_and_nothing_opens(tmp_path, owner_key, monkeypatch):
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    full = _volume(monkeypatch, every_write=True)
    logs = []
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    b.log = logs.append
    b.start()
    (d / X.FLATTEN).write_text("", encoding="utf-8")
    usdt0 = bn.free["USDT"]
    full["on"] = True
    try:
        b.run(passes=20)                                      # never raises: no write is the pass's to die on
    finally:
        full["on"] = False
    assert hl.pos.get("SOL", D(0)) == 0 and bn.free.get("SOL", D(0)) * D("100") <= b.cfg.dust_usdc and hl.flip_attempts == 0
    assert bn.free["USDT"] > usdt0 and b.hl.passed > 0 and b.bn.passed > 0             # spot sold, short bought back, no buy
    assert b.journal_down is not None and any("state lock" in s for s in logs) and any("ALERT JOURNAL DOWN" in s for s in logs)


def test_with_every_write_failing_a_margin_trip_still_deleverages(tmp_path, owner_key, monkeypatch):
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    full = _volume(monkeypatch, every_write=True)
    b = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    b.start()
    short0, spot0 = -hl.pos["SOL"], bn.free["SOL"]
    full["on"] = True
    hl.liq_px_override["SOL"] = D("107")                      # BLACK
    try:
        reps = passes(b, clock, 4, step=500)
    finally:
        full["on"] = False
        b.stop()
    assert -hl.pos["SOL"] < short0 and bn.free["SOL"] <= spot0 and hl.flip_attempts == 0 and not sent_opens(reps)


def test_bare_executor_pass_survives_a_failed_heartbeat_and_status_write(tmp_path, monkeypatch):
    clock, m, bn, hl = world()
    logs = []
    ex = X.PairExecutor(tmp_path / "tn", E.Config(clip_usdc=D("300"), pair_cap_usdc=D("1500"), total_cap_usdc=D("3000")),
                        X.RunConfig(coins=("SOL",), lock_stale_ms=30_000), bn, hl, X.fixed_targets({"SOL": D("1500")}), clock.wall_ms,
                        clock.mono_ms, clock.sleep, log=logs.append)
    monkeypatch.setattr(ex.lock, "beat", _enospc)
    monkeypatch.setattr(fsutil, "write_durable", _enospc)
    try:
        for _ in range(3):
            rep = ex.run_pass()
            clock.advance(20_000)
    finally:
        monkeypatch.undo()
        ex.stop()
    assert rep["orders"] or ex.pairs["SOL"].spot > 0         # the pass traded (journal intact) despite the views failing
    assert sum(1 for s in logs if "state lock heartbeat write failed" in s) == 1
    assert sum(1 for s in logs if "executor status write failed" in s) == 1
