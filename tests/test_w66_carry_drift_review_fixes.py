"""PR #663 review fixes: an incomplete venue answer never reads as flat (P1-1), a drift clamp needs two agreeing reads (P1-1), the drift
hold lifts only after the owner removes a HALT that was seen and it survives a restart (P1-2), the bare state lock never lets a second
executor take a live folder (P1-3), and a clamp moves clip numbers past a lost backlog (P2-1). Each test fails on d51c519d.
Deterministic: the two-venue simulator, injected clocks, a monkeypatched volume. No network, no keys, no live orders."""
from __future__ import annotations

import errno
import json
import os
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from apex import fsutil
from apex.carry_exec import binance_spot as BS
from apex.carry_exec import engine as E
from apex.carry_exec import executor as X
from apex.carry_exec import gate
from apex.carry_exec import hl_perp as HP
from apex.carry_exec import live_runner as LR
from tests.test_wave60_b8_carry_live_runner import owner_key, passes, runner, sent_opens, world, write_armed  # noqa: F401


def _enospc(*a, **kw):
    raise OSError(errno.ENOSPC, "No space left on device")


def _once(real, fake):
    n = {"k": 0}

    def f(*a, **kw):
        n["k"] += 1
        return fake(*a, **kw) if n["k"] == 1 else real(*a, **kw)
    return f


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
    assert hl.pos["SOL"] == D("-15") and bn.free["SOL"] >= D("14")
    return clock, bn, hl, d


def _restart(d, clock, bn, hl, n=12, **kw):
    clock.advance(120_000)
    gate.reset_runtime()
    c = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500", **kw)
    try:
        reps = passes(c, clock, n)
    finally:
        c.stop()
    return c, reps


def _events(d, name):
    return [r for r in X.Journal(d / X.JOURNAL).read() if r.get("event") == name]


# ================================================================================================ P1-1: venue answers
def test_an_hl_answer_without_asset_positions_is_unread_never_flat():
    with pytest.raises(E.DataError):
        HP.HlPerp.positions(None, {"marginSummary": {"accountValue": "100"}})
    with pytest.raises(E.DataError):
        HP.HlPerp.positions(None, {"assetPositions": None})
    assert HP.HlPerp.positions(None, {"assetPositions": []}) == {}                  # a flat account answers with an empty list
    assert HP.HlPerp.positions(None, {"assetPositions": [{"position": {"coin": "SOL", "szi": "-15"}}]}) == {"SOL": D("-15")}


def test_a_binance_answer_without_balances_is_unread_and_an_absent_asset_holds_zero():
    acct = lambda doc: SimpleNamespace(account=lambda: doc)                         # noqa: E731
    with pytest.raises(E.DataError):
        BS.BinanceSpot.balances(acct({"canTrade": True}))
    with pytest.raises(E.DataError):
        BS.BinanceSpot.balances(acct({"balances": None}))
    free, total = BS.BinanceSpot.balances(acct({"balances": [{"asset": "USDT", "free": "10", "locked": "1"}]}))
    assert "SOL" not in total and total["USDT"] == D("11")                           # omitZeroBalances=true: absent is zero


def test_an_hl_answer_without_asset_positions_at_boot_takes_the_unread_path(tmp_path, owner_key):
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    hl.positions = _once(hl.positions, lambda st=None: HP.HlPerp.positions(hl, {"marginSummary": {}}))
    c, reps = _restart(d, clock, bn, hl, n=1)
    assert not _events(d, X.VENUE_CLAMP) and not _events(d, "BOOT_RECONCILE_DRIFT")
    assert hl.pos["SOL"] == D("-15") and bn.free["SOL"] >= D("14") and not sent_opens(reps)


@pytest.mark.parametrize("probe", ["A_hl_reads_flat_once", "B_bn_reads_no_sol_once"])
def test_one_wrong_venue_read_never_clamps_the_book_or_leaves_a_naked_leg(tmp_path, owner_key, probe):
    """Review probes A and B: on d51c519d one read of {} clamped the book permanently and the engine then sold all the spot (a naked 15
    SOL short) or bought back the whole short (a naked 15 SOL long). A clamp now needs a second read a pass later that agrees."""
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    if probe.startswith("A"):
        hl.positions = _once(hl.positions, lambda st=None: {})
    else:
        def no_sol():
            free, total = type(bn).balances(bn)
            return {k: v for k, v in free.items() if k != "SOL"}, {k: v for k, v in total.items() if k != "SOL"}
        bn.balances = _once(bn.balances, no_sol)
    spot0 = bn.free["SOL"]
    c, reps = _restart(d, clock, bn, hl)
    assert hl.pos["SOL"] == D("-15") and bn.free["SOL"] == spot0                    # was bn 0.085 / hl -15 (A), bn 14.985 / hl 0 (B)
    assert not _events(d, X.VENUE_CLAMP) and c.ex.pairs["SOL"].perp == D("-15") and c.drift_hold["clamp"] is None
    assert not sent_opens(reps) and c.drift_hold is not None                         # the wrong read still holds until the owner looks


def test_an_unconfirmed_clamp_refuses_a_reduction_beyond_the_last_read(tmp_path, owner_key):
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    hl.pos["SOL"] = D("-4")                                                          # 11 SOL of the short closed outside the journal
    gate.reset_runtime()
    c = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    try:
        c.start()
        assert c.drift_hold["clamp"]["legs"]["SOL"][1] == D("-4")
        big = E.Intent("0x1", E.HL, "SOL", "SOL", E.BUY, D("5"), D("100"), None, D("10"), True, E.HEDGE, E.CLOSE, 1, 0)
        small = E.Intent("0x2", E.HL, "SOL", "SOL", E.BUY, D("4"), D("100"), None, D("10"), True, E.HEDGE, E.CLOSE, 1, 0)
        assert "drift clamp unconfirmed" in c.clip_guard(big) and c.clip_guard(small) == ""
    finally:
        c.stop()


# ================================================================================================ P1-2: HALT under the hold
def test_a_hold_whose_halt_could_not_be_written_never_lifts_by_itself(tmp_path, owner_key, monkeypatch):
    """Review probe C: on d51c519d a HALT the full volume refused counted as "HALT removed", the hold lifted once the clamped book
    matched, and 4 OPEN orders went after the disk freed. Now HALT is retried every pass and the hold lifts only after the owner
    removes a HALT that was seen."""
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    hl.pos["SOL"] += D("5")
    full = {"on": True}

    def guard(real):
        def f(*a, **kw):
            if full["on"]:
                _enospc()
            return real(*a, **kw)
        return f
    monkeypatch.setattr(fsutil, "write_durable", guard(fsutil.write_durable))
    monkeypatch.setattr(Path, "touch", guard(Path.touch))
    gate.reset_runtime()
    c = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    try:
        reps = passes(c, clock, 6)
        assert not (d / X.HALT).exists() and c.drift_hold is not None and c.drift_hold["halt_seen"] is False
        full["on"] = False                                                           # the disk frees; the owner did nothing
        reps += passes(c, clock, 12)
        assert (d / X.HALT).exists() and c.drift_hold is not None and c.drift_hold["halt_seen"] is True
        assert not sent_opens(reps)                                                  # was 4 OPEN orders
        (d / X.HALT).unlink()                                                        # the owner reconciles
        passes(c, clock, 1)
        assert c.drift_hold is None and _events(d, "DRIFT_HOLD_CLEARED")
    finally:
        c.stop()


def test_the_drift_hold_survives_a_restart_until_the_owner_lifts_it(tmp_path, owner_key):
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    hl.pos["SOL"] += D("5")
    c, _ = _restart(d, clock, bn, hl, n=4)
    assert c.drift_hold is not None and _events(d, X.VENUE_CLAMP) and (d / X.HALT).exists()
    (d / X.HALT).unlink()                                                            # removed while the runner was down
    gate.reset_runtime()
    r = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    try:
        r.start()
        assert r.drift_hold is not None and r.drift_hold.get("rebuilt") and (d / X.HALT).exists()   # rebuilt, HALT written again
        reps = passes(r, clock, 4)
        assert not sent_opens(reps) and r.drift_hold is not None
        (d / X.HALT).unlink()
        passes(r, clock, 1)
        assert r.drift_hold is None
    finally:
        r.stop()
    gate.reset_runtime()
    again = runner(LR.LIVE_MAINNET_CANARY, d, clock, bn, hl, target="1500")
    try:
        again.start()
        assert again.drift_hold is None                                              # DRIFT_HOLD_CLEARED ends it for good
    finally:
        again.stop()


def test_drift_hold_from_journal_needs_a_drift_record_without_a_later_clear():
    drift = {"k": "event", "event": "BOOT_RECONCILE_DRIFT", "findings": ["x"], "wall": 5}
    clamp = {"k": "event", "event": X.VENUE_CLAMP, "coin": "SOL", "wall": 6}
    clear = {"k": "event", "event": "DRIFT_HOLD_CLEARED", "wall": 7}
    assert LR.drift_hold_from_journal([]) is None
    assert LR.drift_hold_from_journal([drift, clamp, clear]) is None
    h = LR.drift_hold_from_journal([drift, clear, clamp])
    assert h is not None and h["since_wall_ms"] == 6 and h["halt_seen"] is False
    assert LR.drift_hold_from_journal([drift])["findings"] == ["x"]


# ================================================================================================ P2-1: client ids after a clamp
def test_a_clamp_moves_clip_numbers_past_any_a_lost_backlog_could_use(tmp_path, owner_key):
    clock, bn, hl, d = _open_pair(tmp_path, owner_key)
    seq0 = X.replay(X.Journal(d / X.JOURNAL).read(), E.Config())[0]["SOL"].seq
    hl.pos["SOL"] += D("5")
    c, _ = _restart(d, clock, bn, hl, n=3)
    (rec,) = _events(d, X.VENUE_CLAMP)
    assert int(rec["seq"]) == seq0 + X.CLAMP_SEQ_GAP and c.ex.pairs["SOL"].seq >= seq0 + X.CLAMP_SEQ_GAP
    assert X.replay(X.Journal(d / X.JOURNAL).read(), E.Config())[0]["SOL"].seq >= seq0 + X.CLAMP_SEQ_GAP


# ================================================================================================ P1-3: the bare state lock
def _bare(d, clock, bn, hl):
    return X.PairExecutor(d, E.Config(clip_usdc=D("300"), pair_cap_usdc=D("1500"), total_cap_usdc=D("3000")),
                          X.RunConfig(coins=("SOL",), lock_stale_ms=30_000), bn, hl, X.fixed_targets({"SOL": D("1500")}), clock.wall_ms,
                          clock.mono_ms, clock.sleep, log=lambda s: None)


def _fail_lock_bytes(monkeypatch):
    real = Path.write_text

    def wt(self, *a, **kw):
        if self.name.endswith(".tmp") and ".lock." in self.name:
            _enospc()
        return real(self, *a, **kw)
    monkeypatch.setattr(Path, "write_text", wt)


def test_a_heartbeat_whose_bytes_fail_is_stamped_and_no_second_executor_takes_the_folder(tmp_path, monkeypatch):
    """Review probe E: on d51c519d the failed byte write skipped the stamp, the lock went stale while A traded, and B took the folder."""
    clock, m, bn, hl = world()
    a = _bare(tmp_path / "tn", clock, bn, hl)
    a.run_pass()
    _fail_lock_bytes(monkeypatch)
    for _ in range(4):                                                               # 80 s > lock_stale_ms, A still trading
        clock.advance(20_000)
        a.run_pass()
    monkeypatch.undo()
    b = _bare(tmp_path / "tn", clock, bn, hl)
    try:
        with pytest.raises(gate.GateRefused, match="another executor holds"):
            b.start()
    finally:
        a.stop()


def test_a_heartbeat_that_can_be_neither_written_nor_stamped_stops_the_executor(tmp_path, monkeypatch):
    clock, m, bn, hl = world()
    a = _bare(tmp_path / "tn", clock, bn, hl)
    a.run_pass()
    _fail_lock_bytes(monkeypatch)
    monkeypatch.setattr(os, "utime", _enospc)
    clock.advance(20_000)
    try:
        with pytest.raises(gate.GateRefused, match="unstamped"):
            a.run(passes=1)                                                          # run() re-raises GateRefused: the loop stops
    finally:
        monkeypatch.undo()
        a.stop()


def test_a_bare_executor_never_overwrites_another_executors_lock(tmp_path):
    clock, m, bn, hl = world()
    a = _bare(tmp_path / "tn", clock, bn, hl)
    a.run_pass()
    lock = tmp_path / "tn" / ".lock"
    other = json.dumps({"token": "someone-else", "pid": 1, "beat_ms": clock.wall_ms()})
    lock.write_text(other, encoding="utf-8")                                         # another executor took the folder
    try:
        with pytest.raises(gate.GateRefused, match="held by another executor"):
            a.lock.beat()
        assert lock.read_text(encoding="utf-8") == other and a.lock.held is False
    finally:
        a.stop()
    assert lock.exists()                                                             # release never unlinks the other's lock
