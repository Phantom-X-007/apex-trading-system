"""The five-minute watch: it looks, and runs the limit pass only on a breach or a large move. No network."""
import json
import os
import time

import pandas as pd
import pytest

from apex import hl_status as hs
from apex.live import fast_watch as fw
from apex.live import stack_exec as se

NOW = pd.Timestamp("2026-11-04 10:15:20")         # a Wednesday: no weekend legs
SUN = pd.Timestamp("2026-11-08 21:15:20")         # inside the weekend fade's holding window
MIDS = {"BTC": 100.0, "HYPE": 50.0}


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    """Never the live state: the runners' folders are relative paths, so run from an empty folder."""
    monkeypatch.chdir(tmp_path)
    for k in ("APEX_STACK_TESTNET", "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(se, "LOCK", tmp_path / ".lock")
    monkeypatch.setattr(se, "STATE", tmp_path / "stack")


def book(d, qty=None, peak=10_000.0, day_start=10_000.0, day="2026-11-04", px=None):
    """Equity 10,000: perps 10,000 on the venue, 100 HYPE spot bought for 5,000 on cash, hedged by a 100 HYPE short."""
    d.mkdir(parents=True, exist_ok=True)
    (d / "last_run.json").write_text("{}", encoding="utf-8")
    (d / "paper_venue.json").write_text(json.dumps({"equity": 10_000.0, "qty": {"BTC": 10.0, "HYPE": -100.0} if qty is None else qty, "px": px or dict(MIDS)}), encoding="utf-8")
    (d / "paper_spot.json").write_text(json.dumps({"qty": 100.0, "cash": -5_000.0}), encoding="utf-8")
    (d / "risk.json").write_text(json.dumps({"peak": peak, "day": day, "day_start": day_start}), encoding="utf-8")
    return d


def look(d, mids, now=NOW, **kw):
    calls = []
    kw.setdefault("rates_fn", lambda: {})                     # never the venue: each pass now reads funding for the funding stop
    r = fw.check("stack", now, dict(mids), state=d, act=lambda *a: calls.append(a) or {"status": "traded", "trigger": "x"}, modes={}, **kw)
    return r, calls


def test_no_trade_when_within_limits(tmp_path):
    d = book(tmp_path / "s")
    before = (d / "paper_venue.json").read_text(encoding="utf-8")
    r, calls = look(d, {"BTC": 103.0, "HYPE": 51.0})
    assert calls == [] and r["status"] == "ok" and not r.get("fired") and r["reasons"] == [] and r["moves"] == []
    assert r["equity"] == pytest.approx(10_030.0) and 0 < r["margin_use"] < se.MARGIN_CAP
    assert (d / "paper_venue.json").read_text(encoding="utf-8") == before                   # the hourly marks are left alone
    assert json.loads((d / fw.LAST).read_text(encoding="utf-8"))["status"] == "ok"


@pytest.mark.parametrize("kw,why", [({"peak": 14_000.0}, "drawdown"), ({"day_start": 11_000.0}, "day loss")])
def test_a_drawdown_or_day_loss_breach_runs_the_limit_pass(tmp_path, kw, why):
    d = book(tmp_path / "s", **kw)
    r, calls = look(d, MIDS)
    assert len(calls) == 1 and calls[0][:4] == ("stack", False, NOW, None) and r["fired"] and r["reasons"][0].startswith(why)
    assert r["result"]["status"] == "traded"


def test_yesterdays_day_start_is_not_a_day_loss(tmp_path):
    d = book(tmp_path / "s", day_start=11_000.0, day="2026-11-03")
    assert look(d, MIDS)[1] == []


def test_held_margin_past_the_cap_runs_the_limit_pass(tmp_path):
    d = book(tmp_path / "s", qty={"BTC": 150.0, "HYPE": -100.0})          # 1.5 of equity in BTC on 0.5 of HYPE: about 1.08 of the room
    r, calls = look(d, MIDS)
    assert len(calls) == 1 and r["reasons"][0].startswith(se.MARGIN_PREFIX) and r["margin_use"] > se.MARGIN_CAP


def test_an_8_pct_move_since_the_hourly_mark_runs_the_limit_pass(tmp_path):
    d = book(tmp_path / "s")
    assert look(d, {"BTC": 107.9, "HYPE": 50.0})[1] == []
    r, calls = look(d, {"BTC": 108.0, "HYPE": 50.0})
    assert len(calls) == 1 and r["reasons"] == [] and r["moves"] == ["BTC +8.0%"]
    r, calls = look(d, {"BTC": 100.0, "HYPE": 45.9})                    # the hedge's coin counts too, from its spot
    assert len(calls) == 1 and r["moves"] == ["HYPE -8.2%"]


def test_a_weekend_leg_paying_the_emergency_rate_runs_the_pass_with_the_rates(tmp_path):
    d = book(tmp_path / "s", qty={"BTC": 10.0, "HYPE": -100.0, "xyz:AAA": 10.0}, px={**MIDS, "xyz:AAA": 100.0}, day="2026-11-08")
    (d / "fade_legs.json").write_text(json.dumps({"sunday": "2026-11-08", "targets": {"xyz:AAA": 0.1}}), encoding="utf-8")
    mids = {**MIDS, "xyz:AAA": 100.0}
    assert look(d, mids, now=SUN, rates_fn=lambda: {"xyz:AAA": 0.0039})[1] == []
    r, calls = look(d, mids, now=SUN, rates_fn=lambda: {"xyz:AAA": 0.005})
    assert len(calls) == 1 and calls[0][3] == {"xyz:AAA": 0.005} and "emergency" in r["reasons"][0]
    r, calls = look(d, mids, now=SUN, rates_fn=lambda: {"xyz:AAA": 0.02})
    assert len(calls) == 1 and calls[0][3] == {"xyz:AAA": 0.02} and "emergency" in r["reasons"][0]
    assert look(d, mids, now=SUN, rates_fn=lambda: {"xyz:AAA": -0.02})[1] == []      # a long is paid by a negative rate
    seen = []
    r, calls = look(d, mids, now=NOW, rates_fn=lambda: seen.append(1) or {"xyz:AAA": 0.02})   # no weekend: one read, for the funding stop only
    assert seen == [1] and calls == [] and not any("emergency" in x for x in r["reasons"])


def test_a_flat_or_never_run_runner_is_not_acted_on(tmp_path):
    d = book(tmp_path / "s", qty={})
    (d / "paper_spot.json").write_text(json.dumps({"qty": 0.0, "cash": 0.0}), encoding="utf-8")
    assert look(d, MIDS)[0]["status"] == "flat"
    assert look(tmp_path / "never", MIDS)[0]["status"] == "not_running"


def _no_rates(*a, **k):
    """The funding read the pass makes for the funding stop: offline here, as the default requests.post reached api.hyperliquid.xyz (lane G)."""
    import requests
    raise requests.ConnectionError("offline in tests")


def test_one_price_read_covers_every_runner_and_the_heartbeat_is_written(tmp_path, monkeypatch):
    book(se.STATE)
    monkeypatch.setattr(se, "STATE_C", book(tmp_path / "stack_c", peak=14_000.0))
    reads, acts = [], []
    hb = tmp_path / "fast_watch.json"
    out = fw.run_pass(NOW, env={}, act=lambda *a: acts.append(a[0]) or {"status": "flattened"}, runners=("stack", "stack_c", "stack_n"),
                      mids_fn=lambda: reads.append(1) or dict(MIDS), loop=True, heartbeat=hb, post=_no_rates)
    assert reads == [1] and acts == ["stack_c"] and out["status"] == "ok"
    beat = json.loads(hb.read_text(encoding="utf-8"))
    assert beat["loop"] and beat["runners"]["stack_c"]["fired"] and "fired" not in beat["runners"]["stack"] and "stack_n" not in beat["runners"]
    assert not se.LOCK.exists()


def test_the_lock_keeps_the_fast_watch_out_while_the_hourly_pass_writes(tmp_path):
    book(se.STATE, peak=14_000.0)
    acts, hb = [], tmp_path / "fast_watch.json"
    with se.state_lock():
        out = fw.run_pass(NOW, env={}, act=lambda *a: acts.append(a) or {}, runners=("stack",), mids_fn=lambda: dict(MIDS), loop=True, heartbeat=hb, post=_no_rates)
        with pytest.raises(se.Locked):
            with se.state_lock(wait_s=0):
                pass
    assert acts == [] and out["status"].startswith("skipped") and json.loads(hb.read_text(encoding="utf-8"))["status"].startswith("skipped")
    assert fw.run_pass(NOW, env={}, act=lambda *a: acts.append(a) or {}, runners=("stack",), mids_fn=lambda: dict(MIDS), heartbeat=hb, post=_offline_post)["status"] == "ok"
    assert len(acts) == 1


def test_a_lock_left_by_a_dead_process_is_taken_over(tmp_path):
    se.LOCK.write_text("999 0", encoding="utf-8")
    old = time.time() - se.LOCK_STALE_S - 60
    os.utime(se.LOCK, (old, old))
    with se.state_lock(wait_s=0):
        assert se.LOCK.read_text(encoding="utf-8").startswith(str(os.getpid()))
    assert not se.LOCK.exists()


def test_the_testnet_copy_is_looked_at_only_with_its_switch_and_keys(tmp_path):
    assert fw.testnet_on({"APEX_STACK_TESTNET": "stack_max"}) is None
    assert fw.testnet_on({"APEX_STACK_TESTNET": "stack_max", "HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "k"}) == "stack_max"
    assert fw.testnet_on({"APEX_STACK_TESTNET": "mainnet", "HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "k"}) is None


def test_the_testnet_copy_is_marked_from_its_clearinghouse_and_its_shadow(tmp_path):
    base = tmp_path / "s"
    t = base / "testnet"
    t.mkdir(parents=True)
    (t / "last_run.json").write_text("{}", encoding="utf-8")
    book(t / "shadow", qty={"HYPE": -100.0})                       # the hedge stays on the paper shadow
    sh = json.loads((t / "shadow" / "paper_venue.json").read_text(encoding="utf-8"))
    sh["equity"] = 0.0                                             # a shadow starts at 0, so its equity is its P&L
    (t / "shadow" / "paper_venue.json").write_text(json.dumps(sh), encoding="utf-8")
    (t / "shadow" / "paper_spot.json").write_text(json.dumps({"qty": 100.0, "cash": -5_000.0}), encoding="utf-8")
    (t / "risk.json").write_text(json.dumps({"peak": 1_000.0, "day": "2026-11-04", "day_start": 1_000.0}), encoding="utf-8")
    bodies = []

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"marginSummary": {"accountValue": "1000"}, "assetPositions": [{"position": {"coin": "BTC", "szi": "1.0", "positionValue": "101"}}]}
    post = lambda url, json, timeout: bodies.append((url, json)) or R()
    env = {"HL_TESTNET_ADDRESS": "0xabc"}
    calls = []
    r = fw.check("stack_max", NOW, dict(MIDS), testnet=True, env=env, act=lambda *a: calls.append(a) or {}, post=post, state=base, modes={}, rates_fn=lambda: {})
    assert calls == [] and r["status"] == "ok" and r["equity"] == pytest.approx(1_000.0)        # 1,000 on the testnet, the hedge nets to 0
    assert bodies and all("testnet" in u for u, _ in bodies) and [b["type"] for _, b in bodies[:2]] == ["userAbstraction", "clearinghouseState"]
    r = fw.check("stack_max", NOW, {"BTC": 109.0, "HYPE": 50.0}, testnet=True, env=env, act=lambda *a: calls.append(a) or {}, post=post, state=base, modes={}, rates_fn=lambda: {})
    assert len(calls) == 1 and calls[0][1] is True and r["moves"] == ["BTC +9.0%"]               # mainnet BTC against the shadow's hourly mark
    (t / "REFUSED").write_text("x", encoding="utf-8")
    assert fw.check("stack_max", NOW, dict(MIDS), testnet=True, env=env, post=post, state=base)["status"] == "held"


def test_the_loop_stays_out_of_the_hourly_ticks_minutes():
    assert fw.next_wake(pd.Timestamp("2026-11-04 10:01:00")) == pd.Timestamp("2026-11-04 10:10:20")
    assert fw.next_wake(pd.Timestamp("2026-11-04 10:10:20")) == pd.Timestamp("2026-11-04 10:15:20")
    assert fw.next_wake(pd.Timestamp("2026-11-04 10:57:00")) == pd.Timestamp("2026-11-04 11:00:20")
    assert all(fw.next_wake(pd.Timestamp("2026-11-04 10:00") + pd.Timedelta(minutes=m)).minute not in fw.SKIP_MINUTES for m in range(60))


def test_hl_status_shows_the_fast_watch_and_alerts_only_on_a_stale_running_loop(tmp_path):
    now = pd.Timestamp("2026-11-04 12:00")
    hb = tmp_path / "fast_watch.json"
    lines, bad = hs.fast_watch_lines(tmp_path, now)
    assert "not started" in lines[0] and bad == []
    hb.write_text(json.dumps({"ran": (now - pd.Timedelta(minutes=7)).isoformat(), "loop": True, "status": "ok",
                              "runners": {"stack_max": {"fired": True, "moves": ["BTC +9.0%"]}}}), encoding="utf-8")
    lines, bad = hs.fast_watch_lines(tmp_path, now)
    assert lines[0].startswith("fast watch: last ran 7m ago") and "stack_max (BTC +9.0%)" in lines[0] and bad == []
    hb.write_text(json.dumps({"ran": (now - pd.Timedelta(minutes=25)).isoformat(), "loop": True, "status": "ok"}), encoding="utf-8")
    assert "25 min" in hs.fast_watch_lines(tmp_path, now)[1][0]
    hb.write_text(json.dumps({"ran": (now - pd.Timedelta(minutes=25)).isoformat(), "loop": False, "status": "ok"}), encoding="utf-8")
    assert hs.fast_watch_lines(tmp_path, now)[1] == []                                          # a one-off pass is not a loop
    hb.write_text(json.dumps({"ran": (now - pd.Timedelta(hours=5)).isoformat(), "loop": False, "stopped": (now - pd.Timedelta(hours=5)).isoformat()}), encoding="utf-8")
    assert hs.fast_watch_lines(tmp_path, now)[1] == []                                          # stopped by hand


def test_a_new_funding_stop_runs_the_limit_pass_within_the_hour(tmp_path):
    d = book(tmp_path / "s", qty={"BTC": 10.0, "HYPE": -100.0})
    rates = lambda: {"BTC": 0.0015, "HYPE": -0.01}                                      # BTC is long and pays; the hedge is never stopped
    h0 = NOW - pd.Timedelta(hours=1)
    assert look(d, MIDS, now=h0, rates_fn=rates)[1] == []                               # one print
    assert look(d, MIDS, now=h0 + pd.Timedelta(minutes=5), rates_fn=rates)[1] == []    # the same hour's print again
    r, calls = look(d, MIDS, now=NOW, rates_fn=rates)
    assert len(calls) == 1 and calls[0][3] == rates() and r["fired"] and r["funding_stopped"] == ["BTC"]
    assert r["reasons"] == ["funding stop: BTC at 0.15 %/h"] and set(se.funding_stopped(d)) == {"BTC"}
    r, calls = look(d, MIDS, now=NOW + pd.Timedelta(minutes=5), rates_fn=lambda: {"BTC": 0.0})
    assert len(calls) == 1 and "still held" in r["reasons"][0]                         # until the limit pass has cut it
    (d / "paper_venue.json").write_text(json.dumps({"equity": 10_000.0, "qty": {"HYPE": -100.0}, "px": dict(MIDS)}), encoding="utf-8")
    assert look(d, MIDS, now=NOW + pd.Timedelta(minutes=10), rates_fn=lambda: {"BTC": 0.0})[1] == []


def test_the_testnet_copy_funding_stops_its_real_and_shadow_legs(tmp_path):
    base = tmp_path / "s"
    t = base / "testnet"
    t.mkdir(parents=True)
    (t / "last_run.json").write_text("{}", encoding="utf-8")
    book(t / "shadow", qty={"HYPE": -100.0, "ETH": -50.0}, px={**MIDS, "ETH": 10.0})
    (t / "risk.json").write_text(json.dumps({"peak": 1e9, "day": "2026-11-03", "day_start": 1.0}), encoding="utf-8")

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"marginSummary": {"accountValue": "1000"}, "assetPositions": [{"position": {"coin": "BTC", "szi": "1.0", "positionValue": "100"}}]}
    post = lambda url, json, timeout: R()
    rates = lambda: {"BTC": 0.002, "ETH": -0.002, "HYPE": -0.01}
    calls = []
    kw = dict(testnet=True, env={"HL_TESTNET_ADDRESS": "0xabc"}, act=lambda *a: calls.append(a) or {}, post=post, state=base, modes={}, rates_fn=rates)
    fw.check("stack_max", NOW - pd.Timedelta(hours=1), {**MIDS, "ETH": 10.0}, **kw)
    n0 = len(calls)
    r = fw.check("stack_max", NOW, {**MIDS, "ETH": 10.0}, **kw)
    assert len(calls) == n0 + 1 and calls[-1][1] is True and r["funding_stopped"] == ["BTC", "ETH"]      # the testnet's BTC and the shadow's ETH
    assert any(x.startswith("funding stop: BTC") for x in r["reasons"])
    assert set(se.funding_stopped(t)) == {"BTC", "ETH"} and not (base / se.FUNDING_STOP).exists()       # the copy keeps its own record


def test_a_unified_account_is_valued_by_its_spot_dollars_never_the_perp_part():
    """Measured on the testnet 2026-11-17: perp accountValue 811.68, spot USDC 1,063.13, the account 1,063.13."""
    from apex.live import stack_testnet as tn

    class R:
        def __init__(self, v):
            self.v = v
        def raise_for_status(self):
            pass
        def json(self):
            return self.v

    def post(url, json=None, timeout=None):
        return R({"clearinghouseState": {"marginSummary": {"accountValue": "811.68", "totalMarginUsed": "801.3"}, "assetPositions": []},
                  "userAbstraction": "unifiedAccount",
                  "spotClearinghouseState": {"balances": [{"coin": "USDC", "total": "1063.13"}, {"coin": "HYPE", "total": "1225"}]}}[json["type"]])
    v, used, _ = tn.account_value(post, "0xabc", mode="unifiedAccount")
    assert v == 1063.13 and used == 801.3                         # faucet HYPE is left out
    assert tn.account_value(post, "0xabc", mode="default")[0] == 811.68
    assert tn.account_mode(post, "0xabc") == "unifiedAccount"

    def short(url, json=None, timeout=None):
        r = post(url, json, timeout)
        return R({"balances": [{"coin": "USDC", "total": "500"}]}) if json["type"] == "spotClearinghouseState" else r
    with pytest.raises(RuntimeError, match="refusing to guess"):
        tn.account_value(short, "0xabc", mode="unifiedAccount")


def _offline_post(*a, **k):
    import requests
    raise requests.ConnectionError("no network in tests")


def test_the_testnet_copy_is_looked_at_without_its_paper_twins_record(tmp_path, monkeypatch):
    """Lane G 10: run_pass looked at the testnet copy only beside a paper last_run.json; without it the heartbeat said ok, checking nothing."""
    monkeypatch.setattr(se, "STATE_COMBO", tmp_path / "stack_combo")
    t = book(tmp_path / "stack_combo" / "testnet")                     # the copy's own record; the paper twin has none
    assert not (tmp_path / "stack_combo" / "last_run.json").exists()
    seen = []
    monkeypatch.setattr(fw, "mark_testnet", lambda d, *a, **k: seen.append(d) or fw.mark_paper(d, dict(MIDS)))
    env = {"APEX_STACK_TESTNET": "stack_combo", "HL_TESTNET_ADDRESS": "0xabc", "HL_TESTNET_KEY": "k"}
    beat = fw.run_pass(NOW, env=env, act=lambda *a: {}, runners=("stack_combo",), mids_fn=lambda: dict(MIDS), heartbeat=tmp_path / "hb.json",
                       post=_offline_post)
    assert seen == [t] and beat["runners"]["stack_combo/testnet"]["status"] == "ok" and "stack_combo" not in beat["runners"]


def test_one_runner_raising_does_not_stop_the_others_or_the_heartbeat(tmp_path, monkeypatch):
    """Lane G 11: any exception in one runner's look is that runner's error line; the rest are looked at and the heartbeat is written."""
    monkeypatch.setattr(se, "STATE_C", tmp_path / "stack_c")
    book(se.STATE)
    book(tmp_path / "stack_c")
    real = fw.check

    def check(n, *a, **k):
        if n == "stack":
            raise KeyError("a damaged paper_venue.json")
        return real(n, *a, **k)
    monkeypatch.setattr(fw, "check", check)
    hb = tmp_path / "hb.json"
    beat = fw.run_pass(NOW, env={}, act=lambda *a: {}, runners=("stack", "stack_c"), mids_fn=lambda: dict(MIDS), heartbeat=hb, post=_offline_post)
    assert beat["runners"]["stack"]["status"] == "error" and "KeyError" in beat["runners"]["stack"]["reason"]
    assert beat["runners"]["stack_c"]["status"] == "ok" and json.loads(hb.read_text())["runners"]["stack"]["status"] == "error"
    monkeypatch.setattr(fw, "mark_paper", lambda *a, **k: (_ for _ in ()).throw(ZeroDivisionError("bad mark")))
    monkeypatch.setattr(fw, "check", real)
    beat = fw.run_pass(NOW, env={}, act=lambda *a: {}, runners=("stack",), mids_fn=lambda: dict(MIDS), heartbeat=hb, post=_offline_post)
    assert beat["runners"]["stack"]["status"] == "error" and "ZeroDivisionError" in beat["runners"]["stack"]["reason"]


def test_a_holder_that_keeps_the_lock_is_alerted_not_taken_over(tmp_path):
    """Review of lane A, round 4, 2: the OS lock is never taken over, so a hung holder must be seen. The fast watch keeps the time it
    first found the lock held; hl_status alerts once that is past LOCK_HELD_MIN."""
    book(se.STATE, peak=14_000.0)
    hb = tmp_path / "fast_watch.json"
    with se.state_lock():
        first = fw.run_pass(NOW, env={}, act=lambda *a: {}, runners=("stack",), mids_fn=lambda: dict(MIDS), loop=True, heartbeat=hb)
        later = fw.run_pass(NOW + pd.Timedelta(minutes=30), env={}, act=lambda *a: {}, runners=("stack",), mids_fn=lambda: dict(MIDS),
                            loop=True, heartbeat=hb)
    assert first["skipped_since"] == later["skipped_since"] == NOW.isoformat()
    hb.rename(tmp_path / "x.json")
    exec_dir = tmp_path / "exec"
    exec_dir.mkdir()
    (tmp_path / "x.json").rename(exec_dir / "fast_watch.json")
    _, bad = hs.fast_watch_lines(exec_dir, NOW + pd.Timedelta(minutes=31))
    assert any("lock has been held" in b for b in bad)
