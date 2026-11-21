"""Audit S02 and Y06 (2026-11-21): a day's targets reach the books within the hour after the UTC close, behind the owner's switch
state/fund/TARGETS_AT_CLOSE, and nothing changes without it.

The replay runs three days of the real timeline on the real code: the hourly tick at HH:06:30 asks hl_shadow.due whether to rebuild (the
build writes summary.json and the targets as hl_shadow.run does, taking its minutes), the tick's runner pass comes after the build, and the
testnet copy's loop passes at HH:20. Both runners are stack_exec.run on paper venues read back from disk each pass. Day one is normal;
on day two the PC misses the 00:06 tick and the next build takes 40 minutes; on day three the 00:06 build is killed half way (its mark
left behind, no summary) and the next tick builds again. Without the switch the same replay shows today's 1-35 h lags."""
import heapq
import json
import os
from pathlib import Path

import pandas as pd
import pytest

from apex.fund import hl_shadow
from apex.live import hl_core_exec as hx
from apex.live import mainnet
from apex.live import stack_exec as s

try:                                       # absent on the code before the fix, so this file can be run there to show the replay fails
    from apex.fund import close_timing as ct
except ImportError:                        # pragma: no cover
    ct = None

SWITCH = Path("state/fund/TARGETS_AT_CLOSE")
MIDS = {"HYPE": 50.0, "BTC": 100.0, "ETH": 10.0}
START = pd.Timestamp("2026-11-24 02:00")   # a Tuesday: no weekend fade in the replay
DAYS = ("2026-11-24", "2026-11-25", "2026-11-26")
BUILD = pd.Timedelta(minutes=14)          # 2026-11-21: summary ran 02:07:40, targets written 02:21:45 (audit Y06)


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(s, "margin_modes", lambda *a, **k: {})
    monkeypatch.setattr(s, "usdc_rates", lambda *a, **k: {"supply": 0.03, "borrow": 0.05})
    monkeypatch.setattr(s, "LOCK", tmp_path / ".lock")
    monkeypatch.chdir(tmp_path)            # every relative state path a runner might touch lands here
    monkeypatch.setattr(os, "fsync", lambda fd: None)     # 290 durable writes a replay: their flushing is tested elsewhere, the timing here


def switch(on: bool) -> None:
    p = ct.SWITCH if ct else SWITCH        # conftest points it at a test folder; before the fix, the path the owner would create
    p.parent.mkdir(parents=True, exist_ok=True)
    if on:
        p.write_text("", encoding="utf-8")
    else:
        p.unlink(missing_ok=True)


def targets(as_of: str) -> dict:
    k = (pd.Timestamp(as_of) - pd.Timestamp(DAYS[0])).days
    return {"as_of": as_of, "capital": 0, "binance_sleeve_perps": {"BTC": round(0.10 + 0.02 * k, 5), "ETH": round(-0.10 - 0.01 * k, 5)},
            "hype_sleeve": {"spot_HYPE": 0.33333, "perp_HYPE": -0.33333}}


class Replay:
    """The shadow's files as the tick writes them, two runners, and a queue of what happens when."""

    def __init__(self, root: Path, missed=(), slow=None, killed=()):
        self.shadow, self.root = root / "shadow", root
        self.shadow.mkdir(parents=True)
        self.missed, self.slow, self.killed = set(missed), dict(slow or {}), set(killed)
        self.q, self.t, self.marks = [], START, {}
        self.trades = {"tick": [], "loop": []}
        # Before the replay: today's state. The last build started 02:07:40 and wrote the day's file; both runners traded it.
        self._write_build(pd.Timestamp("2026-11-24 00:00"), START + pd.Timedelta(minutes=7, seconds=40))
        for who in ("tick", "loop"):
            self.go(who, START + pd.Timedelta(minutes=22), force=True)

    def _write_build(self, close: pd.Timestamp, ran: pd.Timestamp) -> None:
        (self.shadow / "hl_core_targets.json").write_text(json.dumps(targets(str((close - pd.Timedelta(days=1)).date()))), encoding="utf-8")
        (self.shadow / "summary.json").write_text(json.dumps({"ran": ran.isoformat(timespec="seconds")}), encoding="utf-8")

    def go(self, who: str, now: pd.Timestamp, force: bool = False) -> dict:
        path = self.root / who
        path.mkdir(exist_ok=True)
        v = s.FundedPaperVenue(path, lambda: MIDS, lambda: {c: 0.0 for c in MIDS}, now)     # read back from disk: a restart every pass
        r = s.run(path, now, built=(v, hx.PaperSpot(path)), targets_path=self.shadow / "hl_core_targets.json", force=force)
        if r.get("status") == "traded" and not force:
            self.trades[who].append((now, r["as_of"], r["trigger"]))
        return r

    def at(self, when: pd.Timestamp, what, *args) -> None:
        heapq.heappush(self.q, (when, len(self.q), what, args))

    def advance(self, to: pd.Timestamp) -> None:
        while self.q and self.q[0][0] <= to:
            when, _, what, args = heapq.heappop(self.q)
            self.t = when
            what(when, *args)
        self.t = max(self.t, to)

    # ---- the tick: limits, then hl_books (the rebuild if due), then the runner passes
    def tick(self, now: pd.Timestamp) -> None:
        if now.floor("h") in self.missed:
            return
        if hl_shadow.due(self.shadow, now):
            cm = ct.building(self.shadow, now) if ct else None
            if cm:
                cm.__enter__()
            if now.floor("h") in self.killed:                       # killed half way: no summary, no new file, the mark stays
                self.at(now + pd.Timedelta(minutes=1), lambda t: self.go("tick", t))
                return
            done = now + self.slow.get(now.floor("h"), BUILD)
            self.at(done, self.built, now, cm)
            self.at(done + pd.Timedelta(minutes=1), lambda t: self.go("tick", t))
        else:
            self.at(now + pd.Timedelta(minutes=1), lambda t: self.go("tick", t))

    def built(self, now: pd.Timestamp, ran: pd.Timestamp, cm) -> None:
        self._write_build(now.normalize(), ran)
        if cm:
            cm.__exit__(None, None, None)

    # ---- the testnet copy's loop: HH:20, after waiting for a running rebuild (switch on)
    def loop(self, now: pd.Timestamp) -> None:
        if ct:
            clock = {"t": now}

            def sleep(sec):
                clock["t"] += pd.Timedelta(seconds=sec)
                self.advance(clock["t"])
            ct.wait_for_targets(lambda: clock["t"], sleep, self.shadow)
            now = clock["t"]
        self.go("loop", now)

    def run(self, end: pd.Timestamp) -> "Replay":
        h = START + pd.Timedelta(hours=1)
        while h < end:
            self.at(h + pd.Timedelta(minutes=6, seconds=30), self.tick)
            self.at(h + pd.Timedelta(minutes=20), self.loop)
            h += pd.Timedelta(hours=1)
        self.advance(end)
        return self

    def lags(self, who: str) -> dict:
        """Hours from each day's close to the first trade of that day's targets."""
        out = {}
        for when, as_of, _ in self.trades[who]:
            out.setdefault(as_of, (when - (pd.Timestamp(as_of) + pd.Timedelta(days=1))) / pd.Timedelta(hours=1))
        return out


END = pd.Timestamp("2026-11-27 03:00")
DAY2, DAY3 = pd.Timestamp("2026-11-26 00:00"), pd.Timestamp("2026-11-27 00:00")


def replay(tmp_path) -> Replay:
    return Replay(tmp_path, missed=[DAY2], slow={DAY2 + pd.Timedelta(hours=1): pd.Timedelta(minutes=40)}, killed=[DAY3]).run(END)


def test_with_the_switch_each_days_targets_trade_within_the_hour_after_the_close_through_a_missed_tick_a_slow_build_and_a_kill(tmp_path):
    switch(True)
    r = replay(tmp_path)
    for who in ("tick", "loop"):
        lag = r.lags(who)
        assert set(lag) >= set(DAYS), (who, r.trades[who])
        assert lag["2026-11-24"] <= 0.5, (who, lag)                  # normal day: the build's 14 minutes and the pass after it
        assert lag["2026-11-25"] <= 2.0, (who, lag)                  # 00:06 tick missed, then a 40-minute build at 01:06
        assert lag["2026-11-26"] <= 1.5, (who, lag)                  # the 00:06 build killed, built again at 01:06
        per_day = [a for _, a, _ in r.trades[who]]
        assert sorted(per_day) == sorted(set(per_day)), r.trades[who]      # one trade per as_of: no extra trade on a 20-hour clock
        assert {t for _, _, t in r.trades[who]} == {"new targets"}
    assert not (r.shadow / "rebuilding.json").exists()                # the killed build's mark was replaced and removed by the next build


def test_without_the_switch_the_replay_keeps_todays_20_hour_clocks_and_their_lags(tmp_path):
    switch(False)
    r = replay(tmp_path)
    for who in ("tick", "loop"):
        lag = r.lags(who)
        assert max(lag.values()) > 12, (who, lag)                    # today's gap, as the audit measured it
        assert {t for _, _, t in r.trades[who]} == {"schedule"}
        assert "as_of_traded" not in json.loads((tmp_path / who / "last_run.json").read_text(encoding="utf-8"))
        gaps = [(b - a) / pd.Timedelta(hours=1) for (a, _, _), (b, _, _) in zip(r.trades[who], r.trades[who][1:])]
        assert all(g >= hx.RUN_EVERY_H for g in gaps), gaps
    assert not (r.shadow / "rebuilding.json").exists()


def test_rebuild_due_at_the_first_tick_after_the_close_only_with_the_switch(tmp_path):
    (tmp_path / "summary.json").write_text(json.dumps({"ran": "2026-11-21T06:07:40"}), encoding="utf-8")
    tick = pd.Timestamp("2026-11-22T00:06:30")
    switch(False)
    assert not hl_shadow.due(tmp_path, tick)                          # today: not until 02:07:40
    assert hl_shadow.due(tmp_path, pd.Timestamp("2026-11-22T02:07:40"))
    switch(True)
    assert hl_shadow.due(tmp_path, tick)
    assert not hl_shadow.due(tmp_path, pd.Timestamp("2026-11-21T23:59:59"))      # no second build the same UTC day
    (tmp_path / "summary.json").write_text(json.dumps({"ran": "2026-11-22T00:06:30"}), encoding="utf-8")
    assert not hl_shadow.due(tmp_path, pd.Timestamp("2026-11-22T23:59:59"))
    assert hl_shadow.due(tmp_path, pd.Timestamp("2026-11-23T00:06:30"))


def test_a_build_marks_itself_only_with_the_switch_and_always_clears_the_mark(tmp_path, monkeypatch):
    seen = []

    def fake(state, now, fetch, get):
        seen.append((Path(state) / "rebuilding.json").exists())
        raise RuntimeError("Hyperliquid timed out")
    monkeypatch.setattr(hl_shadow, "_run", fake)
    for on in (False, True):
        switch(on)
        with pytest.raises(RuntimeError):
            hl_shadow.run(tmp_path, pd.Timestamp("2026-11-22T00:06:30"))
        assert not (tmp_path / "rebuilding.json").exists()
    assert seen == [False, True]


def test_a_loop_waits_for_a_running_build_to_hh50_at_most_and_never_without_the_switch(tmp_path):
    (tmp_path / "summary.json").write_text(json.dumps({"ran": "2026-11-21T00:06:30"}), encoding="utf-8")
    t = pd.Timestamp("2026-11-22T00:20:00", tz="UTC")                 # the loops pass tz-aware times
    switch(False)
    assert not ct.targets_pending(t, tmp_path) and ct.wait_for_targets(lambda: t, lambda s_: pytest.fail("slept"), tmp_path) == 0
    switch(True)
    assert ct.targets_pending(t, tmp_path)                            # the close's hour, the day's build not finished
    clock = {"t": t}

    def sleep(sec):
        clock["t"] += pd.Timedelta(seconds=sec)
    assert ct.wait_for_targets(lambda: clock["t"], sleep, tmp_path) == 30 * 60          # never finished: to HH:50, then the hour's pass
    assert not ct.targets_pending(pd.Timestamp("2026-11-22T02:20:00"), tmp_path)        # not the close's hour, and no build running
    (tmp_path / "rebuilding.json").write_text(json.dumps({"started": "2026-11-22T02:06:30"}), encoding="utf-8")
    assert ct.targets_pending(pd.Timestamp("2026-11-22T02:20:00"), tmp_path)            # a later tick is building it now
    assert not ct.targets_pending(pd.Timestamp("2026-11-22T02:55:00"), tmp_path)
    (tmp_path / "rebuilding.json").write_text(json.dumps({"started": "2026-11-21T23:06:30"}), encoding="utf-8")
    assert not ct.targets_pending(pd.Timestamp("2026-11-22T02:20:00"), tmp_path)        # a dead build's old mark holds nobody


def test_the_mainnet_full_pass_waits_for_the_days_build_only_with_the_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(mainnet, "FULL_PASS", tmp_path / "full_pass.json")
    monkeypatch.setattr(hl_shadow, "STATE", tmp_path)
    (tmp_path / "summary.json").write_text(json.dumps({"ran": "2026-11-21T00:06:30"}), encoding="utf-8")
    t = pd.Timestamp("2026-11-22T00:25:00", tz="UTC")
    switch(False)
    assert mainnet.full_due(t)
    switch(True)
    assert not mainnet.full_due(t) and mainnet.full_due(pd.Timestamp("2026-11-22T00:50:00", tz="UTC"))
    (tmp_path / "summary.json").write_text(json.dumps({"ran": "2026-11-22T00:06:30"}), encoding="utf-8")
    assert mainnet.full_due(t)


def test_hl_core_exec_trades_a_new_as_of_at_the_next_pass_with_the_switch_and_keeps_its_schedule_without(tmp_path, monkeypatch):
    tp = tmp_path / "targets.json"
    monkeypatch.setattr(hx, "TARGETS", tp)
    monkeypatch.setattr(hx, "build", lambda testnet, state: (hx.PaperVenue(state, lambda: MIDS, equity=hx.PAPER_EQUITY), hx.PaperSpot(state)))
    monkeypatch.setattr(hx, "read_targets", lambda path=None: json.loads(tp.read_text(encoding="utf-8")))
    for on in (False, True):
        switch(on)
        st = tmp_path / ("on" if on else "off")
        tp.write_text(json.dumps(targets("2026-11-24")), encoding="utf-8")
        assert hx.run(state=st, now=pd.Timestamp("2026-11-25 05:20"), force=True)["status"] == "traded"
        tp.write_text(json.dumps(targets("2026-11-25")), encoding="utf-8")
        r = hx.run(state=st, now=pd.Timestamp("2026-11-26 00:22"))
        last = json.loads((st / "last_run.json").read_text(encoding="utf-8"))
        if on:
            assert r["status"] == "traded" and r["trigger"] == "new targets" and last["as_of_traded"] == "2026-11-25"
            assert hx.run(state=st, now=pd.Timestamp("2026-11-26 22:22"))["status"] == "watched"     # no second trade of the same as_of
        else:
            assert r["status"] == "watched" and "as_of_traded" not in last                            # 19 h after the last trade; at the schedule later
            assert hx.run(state=st, now=pd.Timestamp("2026-11-26 22:22"))["trigger"] == "schedule"


def test_the_testnet_loop_waits_before_its_pass_and_a_single_pass_never_does(monkeypatch):
    from apex import runtime_release, singleton
    from apex.live import stack_testnet as tn
    order = []
    monkeypatch.setattr(runtime_release, "record", lambda *a, **k: None)
    monkeypatch.setattr(singleton, "hold_or_exit", lambda name: object())
    monkeypatch.setattr(ct, "wait_for_targets", lambda *a, **k: order.append("wait") or 0.0)

    def once(**kw):
        order.append("pass")
        raise KeyboardInterrupt
    monkeypatch.setattr(tn, "one_pass", once)
    with pytest.raises(KeyboardInterrupt):
        tn.main(["--loop"])
    assert order == ["wait", "pass"]
    order.clear()
    monkeypatch.setattr(tn, "one_pass", lambda **kw: order.append("pass") or {"status": "watched"})
    assert tn.main([]) == 0 and order == ["pass"]                     # the owner's one-off run: never held


def test_switching_on_does_not_trade_again_the_targets_already_traded_after_their_close(tmp_path):
    r = Replay(tmp_path)                                              # traded as_of 2026-11-23 at 02:22 with the switch off
    switch(True)
    assert r.go("tick", START + pd.Timedelta(hours=1, minutes=22))["status"] == "watched"
    assert json.loads((tmp_path / "tick" / "last_run.json").read_text(encoding="utf-8")).get("as_of_traded", "2026-11-23") == "2026-11-23"
    (r.shadow / "hl_core_targets.json").write_text(json.dumps(targets("2026-11-24")), encoding="utf-8")
    assert r.go("tick", START + pd.Timedelta(hours=2, minutes=22))["trigger"] == "new targets"
