"""The status view must say when something has quietly stopped, as that is what it is for."""
import gzip
import json
import os
import time

import pandas as pd
import pytest

from apex import hl_status
from apex.hl_status import MemoryWatch, alert, check, tape_coverage


@pytest.fixture(autouse=True)
def _no_live_state(tmp_path, monkeypatch):
    """check() also reads relative live paths (state/ledger, the outcomes summary, data/hl/outcomes). The hourly jobs write
    those, e.g. a ledger line waits seconds for its outside time-stamp, so run from an empty folder to keep these tests hermetic."""
    monkeypatch.chdir(tmp_path)


def setup(tmp_path, ran_h=1.0, verdict="COLLECTING", run_h=1.0, risk=None, gap=0.0, tape_age_s=30):
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    sh, ex, tp = tmp_path / "sh", tmp_path / "ex", tmp_path / "tape"
    sh.mkdir()
    (ex / "paper").mkdir(parents=True)
    (sh / "summary.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=ran_h)).isoformat(), "start": "2026-11-05", "hl_core": {"verdict": verdict, "weeks": 1, "total_return": 0.01, "max_dd": 0.002}}))
    (ex / "paper" / "last_run.json").write_text(json.dumps({"ran": (now - pd.Timedelta(hours=run_h)).isoformat(), "status": "traded", "trigger": "schedule", "hedge_gap": gap}))
    (ex / "paper" / "risk.json").write_text(json.dumps(risk or {"peak": 100.0}))
    d = tp / "bbo" / "2026-11-05"
    d.mkdir(parents=True)
    f = d / "10.csv.gz"
    with gzip.open(f, "wt") as g:
        g.write("x")
    os.utime(f, (time.time() - tape_age_s, time.time() - tape_age_s))
    return dict(shadow=sh, exec_dir=ex, tape=tp)


def test_healthy(tmp_path):
    from apex import alert_config
    alert_config.save({"server": "https://ntfy.example", "topic": "apex-abc"})       # phone alerts set up: the dead-man is on by default
    bad = check(**setup(tmp_path), commit_gb=30.0)[1]
    assert all("disk" in x for x in bad)


def _problems(tmp_path, **kw):
    return " ".join(check(**setup(tmp_path, **kw))[1])


def test_stale_scoring_is_reported(tmp_path):
    assert "paper scoring is stale" in _problems(tmp_path, ran_h=48)


def test_failed_book_is_reported(tmp_path):
    assert "hl_core has FAILED" in _problems(tmp_path, verdict="FAILED")


def test_stopped_runner_is_reported(tmp_path):
    assert "has not traded" in _problems(tmp_path, run_h=48)


def test_tripped_limit_is_reported(tmp_path):
    assert "drawdown 11" in _problems(tmp_path, risk={"peak": 100.0, "tripped": "drawdown 11.0%"})


def test_hedge_gap_is_reported(tmp_path):
    assert "hedge gap" in _problems(tmp_path, gap=0.05)


def test_hedge_gap_suppressed_when_hedge_sleeve_is_false(tmp_path):
    """Unhedged books (e.g. stack_core, hedge=False) record hedge_sleeve=False and must not emit a false hedge gap alert."""
    d_paper = tmp_path / "paper_case"
    d_paper.mkdir()
    kw = setup(d_paper, gap=0.05)
    p = d_paper / "ex" / "paper" / "last_run.json"
    rec = json.loads(p.read_text())
    rec["hedge_sleeve"] = False
    p.write_text(json.dumps(rec))
    assert not any("hedge gap" in b for b in check(**kw, commit_gb=30.0)[1])

    _, bad = _stack(tmp_path / "stack_case", {"hedge_gap": -0.05, "hedge_sleeve": False, "margin_use": 0.4})
    assert not any("hedge gap" in b for b in bad)


def test_hedge_gap_reported_when_hedge_sleeve_is_true(tmp_path):
    d_paper = tmp_path / "paper_case"
    d_paper.mkdir()
    kw = setup(d_paper, gap=0.05)
    p = d_paper / "ex" / "paper" / "last_run.json"
    rec = json.loads(p.read_text())
    rec["hedge_sleeve"] = True
    p.write_text(json.dumps(rec))
    bad_paper = check(**kw, commit_gb=30.0)[1]
    assert any("paper hedge gap +5.00% of equity" in b for b in bad_paper)

    _, bad_stack = _stack(tmp_path / "stack_case", {"hedge_gap": -0.05, "hedge_sleeve": True, "margin_use": 0.4})
    assert any("stack_lab hedge gap -5.00% of equity" in b for b in bad_stack)


def test_hedge_gap_reported_for_legacy_record_without_hedge_sleeve(tmp_path):
    """Legacy last_run.json records without hedge_sleeve (or with null) keep the existing hedge gap warning."""
    _, bad_missing = _stack(tmp_path / "missing_key", {"hedge_gap": 0.05, "margin_use": 0.4})
    assert any("stack_lab hedge gap +5.00% of equity" in b for b in bad_missing)

    _, bad_none = _stack(tmp_path / "none_val", {"hedge_gap": 0.05, "hedge_sleeve": None, "margin_use": 0.4})
    assert any("stack_lab hedge gap +5.00% of equity" in b for b in bad_none)


def test_stopped_recorder_is_reported(tmp_path):
    assert "recorder has stopped" in _problems(tmp_path, tape_age_s=3600)


def test_low_memory_is_reported(tmp_path):
    bad = " ".join(check(**setup(tmp_path), commit_gb=0.3)[1])
    assert "memory is nearly gone" in bad


def test_enough_memory_is_not_reported(tmp_path):
    assert not any("memory" in x for x in check(**setup(tmp_path), commit_gb=30.0)[1])


def test_owner_is_told_once_and_again_only_if_it_returns(tmp_path):
    sent = []
    kw = dict(path=tmp_path / "alerts.json", notify=sent.append, commit_gb=30.0)
    dirs = setup(tmp_path, tape_age_s=3600)
    alert(**kw, **dirs)
    assert len(sent) == 1 and "recorder has stopped" in sent[0]
    os.utime(next((tmp_path / "tape").rglob("*.gz")), (time.time() - 7200, time.time() - 7200))
    alert(**kw, **dirs)                                                # same problem, a different number of minutes
    assert len(sent) == 1
    os.utime(next((tmp_path / "tape").rglob("*.gz")))
    alert(**kw, **dirs)                                                # cleared: one message saying so (lane E1)
    assert len(sent) == 2 and sent[1].startswith("APEX: Cleared: the market recorder has stopped")
    os.utime(next((tmp_path / "tape").rglob("*.gz")), (time.time() - 3600, time.time() - 3600))
    alert(**kw, **dirs)                                                # back again
    assert len(sent) == 3 and "recorder has stopped" in sent[2]


def test_a_failed_message_is_tried_again_next_hour(tmp_path):
    def fail(_):
        raise OSError("no session")
    p = tmp_path / "alerts.json"
    dirs = setup(tmp_path, tape_age_s=3600)
    try:
        alert(path=p, notify=fail, commit_gb=30.0, **dirs)
    except OSError:
        pass
    sent = []
    alert(path=p, notify=sent.append, commit_gb=30.0, **dirs)
    assert len(sent) == 1


def _watch(levels, sent):
    it = iter(levels)
    return MemoryWatch(read=lambda: next(it), notify=sent.append, warn_gb=15.0, every_s=60.0)


def test_memory_watch_warns_once_per_episode():
    sent = []
    w = _watch([30.0, 10.0, 5.0, 40.0, 10.0], sent)
    fired = [w.tick(1000.0 + 60 * k) for k in range(5)]
    assert fired == [False, True, False, False, True] and len(sent) == 2 and "10 GB left" in sent[0]


def test_memory_watch_looks_only_once_a_minute():
    calls = []
    w = MemoryWatch(read=lambda: calls.append(1) or 30.0, notify=print, every_s=60.0)
    for t in (1000.0, 1001.0, 1059.0, 1060.0):
        w.tick(t)
    assert len(calls) == 2


def test_memory_watch_failure_never_stops_the_recording():
    def boom():
        raise MemoryError
    assert MemoryWatch(read=boom, notify=print).tick(1000.0) is False


def test_limits_not_being_checked_is_reported(tmp_path):
    d = setup(tmp_path)
    (tmp_path / "ex" / "paper" / "last_watch.json").write_text(json.dumps({"ran": (pd.Timestamp.now(tz="UTC").tz_localize(None) - pd.Timedelta(hours=6)).isoformat()}))
    assert "limits have not been checked" in " ".join(check(**d, commit_gb=30.0)[1])


def test_held_runner_counts_from_its_last_trade_not_its_last_attempt(tmp_path):
    d = setup(tmp_path)
    p = tmp_path / "ex" / "paper" / "last_run.json"
    x = json.loads(p.read_text())
    x["last_traded"] = (pd.Timestamp.now(tz="UTC").tz_localize(None) - pd.Timedelta(hours=40)).isoformat()
    p.write_text(json.dumps(x))
    assert "has not traded" in " ".join(check(**d, commit_gb=30.0)[1])


def test_failed_orders_and_a_broken_cycle_are_reported(tmp_path):
    d = setup(tmp_path)
    p = tmp_path / "ex" / "paper" / "last_run.json"
    x = json.loads(p.read_text())
    x.update(failed=2, status="error")
    p.write_text(json.dumps(x))
    bad = " ".join(check(**d, commit_gb=30.0)[1])
    assert "2 failed orders" in bad and "stopped part way" in bad


def test_tape_coverage_counts_hours_since_the_first():
    now = pd.Timestamp("2026-11-05 05:30:00")
    assert tape_coverage({"2026-11-05/02", "2026-11-05/03", "2026-11-05/05"}, now) == 0.75
    assert tape_coverage(set(), now) is None


def test_patchy_tape_is_reported_only_after_a_day(tmp_path):
    d = setup(tmp_path)
    assert not any("tape covers" in x for x in check(**d, commit_gb=30.0)[1])
    bbo = tmp_path / "tape" / "bbo"
    start = pd.Timestamp.now(tz="UTC").tz_localize(None).floor("h") - pd.Timedelta(hours=99)
    for k in range(0, 60):
        t = start + pd.Timedelta(hours=k)
        f = bbo / t.strftime("%Y-%m-%d") / f"{t.strftime('%H')}.csv.gz"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x")
    assert any("tape covers" in x for x in check(**d, commit_gb=30.0)[1])


def test_alert_goes_to_the_webhook_when_one_is_set(tmp_path, monkeypatch):
    import requests
    sent = {}

    class Ok:
        def raise_for_status(self):
            pass

    monkeypatch.setenv("APEX_ALERT_URL", "https://example.invalid/topic")
    monkeypatch.setattr(requests, "post", lambda url, data, timeout, **kw: sent.update(url=url, data=data) or Ok())
    monkeypatch.setattr(hl_status, "ALERT_LOG", tmp_path / "a.log")
    monkeypatch.setattr(hl_status.sys, "platform", "linux")
    hl_status.popup("recorder stopped")
    assert sent["data"] == b"recorder stopped" and "recorder stopped" in (tmp_path / "a.log").read_text()


def test_a_screen_message_that_cannot_be_shown_fails_only_when_no_push_went_out(tmp_path, monkeypatch):
    monkeypatch.delenv("APEX_NO_SCREEN", raising=False)              # this test drives the screen channel itself
    import subprocess
    import requests

    class Ok:
        def raise_for_status(self):
            pass

    def no_screen(*a, **k):
        raise subprocess.CalledProcessError(1, "msg.exe")

    monkeypatch.setattr(hl_status, "ALERT_LOG", tmp_path / "a.log")
    monkeypatch.setattr(hl_status.sys, "platform", "win32")
    monkeypatch.setattr(hl_status.subprocess, "run", no_screen)
    monkeypatch.delenv("APEX_ALERT_URL", raising=False)
    with pytest.raises(subprocess.CalledProcessError):        # nothing reached anyone: the hour must try again
        hl_status.popup("recorder stopped")
    monkeypatch.setenv("APEX_ALERT_URL", "https://example.invalid/topic")
    monkeypatch.setattr(requests, "post", lambda url, data, timeout, **kw: Ok())
    hl_status.popup("recorder stopped")                       # the push went out: no error


def test_nothing_on_disk_is_not_healthy(tmp_path):
    bad = " ".join(check(shadow=tmp_path / "a", exec_dir=tmp_path / "b", tape=tmp_path / "c")[1])
    assert "never run" in bad and "recorded nothing" in bad


def _estate(tmp_path, rules, **extra):
    tmp_path.mkdir()
    d = setup(tmp_path)
    est = tmp_path / "estate_shadow"
    est.mkdir()
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    (est / "summary.json").write_text(json.dumps({"ran": now.isoformat(), "rules": rules, **extra}))
    return " ".join(check(**d, commit_gb=30.0)[1])


def test_bayes_band_funding_gaps_and_a_failed_estate_rule_are_reported(tmp_path):
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    fresh = {"bayes_band": {"verdict": "COLLECTING", "no_funding": [], "funding_through": str(now - pd.Timedelta(hours=2))}}
    assert "bayes_band" not in _estate(tmp_path / "a", fresh)
    bad = _estate(tmp_path / "b", {"bayes_band": {"verdict": "COLLECTING", "no_funding": ["XLM"], "funding_through": str(now - pd.Timedelta(hours=20))},
                                   "chassis_refined_gold": {"verdict": "FAILED"}}, funding_errors=["XLM: KeyError"])
    assert "no funding feed for XLM" in bad and "funding feed stops 20 h ago" in bad
    assert "could not read funding for XLM" in bad and "chassis_refined_gold has FAILED" in bad


def _stack(tmp_path, run, venue=None):
    tmp_path.mkdir()
    d = setup(tmp_path)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    s = tmp_path / "ex" / "stack_lab"
    s.mkdir()
    (s / "last_run.json").write_text(json.dumps({"ran": now.isoformat(), "status": "traded", "trigger": "schedule", **run}))
    if venue is not None:
        (s / "paper_venue.json").write_text(json.dumps(venue))
    return check(**d, commit_gb=30.0)


def test_stack_funding_is_read_from_the_paper_account_and_unmeasured_margin_is_reported(tmp_path):
    lines, bad = _stack(tmp_path / "a", {"margin_use": 0.4, "funding_paid": 0.0}, {"qty": {"BTC": 0.1}, "funding_paid": -9.23})
    assert any("funding received 9.23" in x for x in lines) and not any("margin use could not" in x for x in bad)
    lines, _ = _stack(tmp_path / "b", {"margin_use": 0.4, "funding_paid": -1.5})
    assert any("funding received 1.50" in x for x in lines)                       # no paper account file: last_run.json's copy
    _, bad = _stack(tmp_path / "c", {"margin_use": None}, {"qty": {"BTC": 0.1}})
    assert any("stack_lab book holds legs but its margin use could not be measured" in x for x in bad)
    _, bad = _stack(tmp_path / "d", {"margin_use": None}, {"qty": {}})
    assert not any("margin use could not" in x for x in bad)


def test_a_stack_runner_testnet_copy_shows_its_slippage_and_its_refusals(tmp_path):
    kw = setup(tmp_path)
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    d = kw["exec_dir"] / "stack_max"
    (d / "testnet").mkdir(parents=True)
    (d / "last_run.json").write_text(json.dumps({"ran": now.isoformat(), "last_traded": now.isoformat(), "status": "traded", "trigger": "schedule", "hedge_gap": 0.0}))
    (d / "testnet" / "last_run.json").write_text(json.dumps({"ran": now.isoformat(), "status": "traded", "equity": 999.0}))
    (d / "testnet" / "testnet_status.json").write_text(json.dumps({"ran": now.isoformat(), "status": "ok", "real_legs": ["BTC", "HYPE"], "shadow_legs": ["xyz:SP500"], "spot": "testnet"}))
    fills = [{"ok": True, "slippage_bp": 3.0, "fee_bp": 4.5}, {"ok": True, "slippage_bp": 5.0, "fee_bp": 4.5}, {"ok": False, "slippage_bp": None}]
    (d / "testnet_fills.jsonl").write_text("".join(json.dumps(f) + "\n" for f in fills))
    lines, bad = check(**kw, commit_gb=30.0)
    text = " ".join(lines)
    assert "Runner stack_max TESTNET: ok" in text and "average slippage +4.0 bp over 2 real fills against 2.0 bp assumed on paper" in text
    assert "paper shadow legs (no testnet market) xyz:SP500" in text and not any("testnet" in b for b in bad)
    (d / "testnet" / "testnet_status.json").write_text(json.dumps({"ran": now.isoformat(), "status": "refused", "reason": "TESTNET REFUSED, paper only: BTC held 0.5"}))
    assert any(b.startswith("stack_max testnet copy: TESTNET REFUSED") for b in check(**kw, commit_gb=30.0)[1])
    (tmp_path / "plain").mkdir()
    assert not any("TESTNET" in x for x in check(**setup(tmp_path / "plain"), commit_gb=30.0)[0])        # never switched on: no line


def test_status_shows_funding_stopped_coins_and_alerts_on_one_still_held(tmp_path):
    now = pd.Timestamp("2026-11-10 12:00")
    d = tmp_path / "stack_max"
    d.mkdir()
    assert hl_status.funding_stop_lines(d, now) == ([], [])
    (d / "funding_stop.json").write_text(json.dumps({"stopped": {"INIT": {"side": -1, "since": "2026-11-10T10:00:00", "rate": -0.0022,
                                                                           "calm_since": "2026-11-10T11:00:00"}}}), encoding="utf-8")
    lines, bad = hl_status.funding_stop_lines(d, now, {"INIT": 0.0})
    assert lines == ["  funding stopped (held out): INIT short at -0.22 %/h, 2 h ago, calm 1 of 24 h"] and bad == []
    lines, bad = hl_status.funding_stop_lines(d, now, {"INIT": -569.0}, label="stack_max runner: ")
    assert bad == ["stack_max runner: funding-stopped INIT is still held 2.0 h after its stop"]


def test_stale_execution_attribution_is_reported(tmp_path):
    target = tmp_path / "state" / "execution_audit" / "stack_max.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"built_at": "2000-01-01T00:00:00Z", "summary": {}, "mainnet_replay": {}}), encoding="utf-8")
    problems = check(**setup(tmp_path))[1]
    assert any("execution attribution is stale" in p for p in problems)


def test_outcome_taker_missing_from_the_tick_is_an_alert(tmp_path):
    """2026-11-13: the step was in hl_tick but not the PC's fund_tick, and the line stayed hidden because no state was ever written."""
    (tmp_path / "data" / "hl" / "outcomes").mkdir(parents=True)
    bad = check(**setup(tmp_path), commit_gb=30.0)[1]
    assert any("outcome_taker" in x for x in bad)


def test_a_failed_testnet_order_is_named_with_its_reason_and_streak(tmp_path):
    """SPX, 2026-11-13: one close failed every hour for a day and the alert said only '1 failed orders'."""
    err = "InvalidOrder: Order could not immediately match against any resting orders. asset=146"
    rows = [{"ran": f"t{i}", "fills": [{"coin": "SPX", "ok": False, "error": err}, {"coin": "BTC", "ok": True, "error": ""}]} for i in range(3)]
    rows.insert(0, {"ran": "t", "fills": [{"coin": "SPX", "ok": True, "error": ""}]})
    j = tmp_path / "journal.jsonl"
    j.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    d = hl_status.failed_detail(j)
    assert "SPX: no resting order inside the price band" in d and "3 cycles in a row" in d and "BTC" not in d
    assert hl_status.failed_detail(tmp_path / "missing.jsonl") == ""


def test_a_small_stuck_close_is_a_line_but_a_failed_open_or_a_large_close_alerts(tmp_path):
    err = "Order could not immediately match against any resting orders."
    def write(orders, fills):
        j = tmp_path / "journal.jsonl"
        j.write_text(json.dumps({"ran": "t", "orders": orders, "fills": fills}), encoding="utf-8")
        return j
    spx = {"coin": "SPX", "qty": 64.1, "mid": 0.37, "reduce_only": True}
    assert hl_status.stuck_closes_only(write([spx], [{"coin": "SPX", "ok": False, "error": err}]), 980.0)          # $24 of $980
    assert not hl_status.stuck_closes_only(write([{**spx, "reduce_only": False}], [{"coin": "SPX", "ok": False, "error": err}]), 980.0)
    assert not hl_status.stuck_closes_only(write([{**spx, "qty": 640.0}], [{"coin": "SPX", "ok": False, "error": err}]), 980.0)
    assert not hl_status.stuck_closes_only(write([spx], [{"coin": "SPX", "ok": False, "error": "Insufficient margin"}]), 980.0)
    assert not hl_status.stuck_closes_only(tmp_path / "none.jsonl", 980.0)


def test_an_internet_outage_is_one_line_not_one_per_step(tmp_path):
    import json
    from apex import hl_status as hs
    steps = {f"stack_{i}_limits": {"at": f"2026-11-19T04:{10 + i}:00+00:00", "type": "ConnectionError", "count": 1} for i in range(8)}
    steps["ledger"] = {"at": "2026-11-19T04:21:00+00:00", "type": "RuntimeError", "count": 1}
    (tmp_path / "health.json").write_text(json.dumps({"failed_steps": steps}))
    _, bad = hs.step_lines(tmp_path / "health.json")
    assert len(bad) == 2 and bad[0].startswith("no internet: 8 hourly steps") and "ledger" in bad[1]


def test_thin_book_exits_are_a_status_line_until_one_waits_a_day():
    import re
    from apex import hl_status as hs
    assert hs.STUCK_ALERT_PASSES == 24
    src = open(hs.__file__, encoding="utf-8").read()
    assert "a status line, not an alert, until one is stuck a day" in src and re.search(r"longest >= STUCK_ALERT_PASSES", src)


def test_an_outage_that_is_over_is_a_status_line_and_one_still_on_is_one_problem(tmp_path):
    """Owner, 2026-11-19: six 'needs a look' items after a 20-minute drop ("this should always be clean"). Everything the drop caused
    is one line; it is a problem only while the PC is offline or the same steps keep failing."""
    import json
    from apex import hl_status as hs
    health = tmp_path / "health.json"
    health.write_text(json.dumps({"failed_steps": {
        "hl_core_exec": {"at": "2026-11-19T07:21:00+00:00", "type": "RuntimeError", "count": 1, "net": True},
        "hl_limits": {"at": "2026-11-19T07:07:00+00:00", "type": "RuntimeError", "count": 1, "net": True}}}))
    _, step_bad = hs.step_lines(health)
    assert len(step_bad) == 1 and step_bad[0].startswith("no internet: 2 hourly steps")
    bad = step_bad + [
        "estate shadow rule superatr_breadth is missing coins this hour: ADA: not read (no answer (URLError)),BTC: not read (no answer (URLError))",
        "stack_max testnet copy: TESTNET NOT STARTED, paper only: RuntimeError: refusing to start: could not read the account's margin mode (ConnectionError)",
        "stack_max testnet copy's shadow-only pass error: ConnectionError: HTTPSConnectionPool(host='api.hyperliquid.xyz', port=443): Max retries exceeded",
        "disk is low: 12 GB free, and the recorder stops at 20"]
    nolog = tmp_path / "no_watch.log"                                           # without the five-minute watch: the recorder decides
    lines, left = hs.fold_internet(bad, health, tape_min=0.4, watch_log=nolog)  # the recorder is writing: the PC is back online
    assert left == ["disk is low: 12 GB free, and the recorder stops at 20"]
    assert len(lines) == 1 and lines[0].startswith("Internet: the PC lost its connection") and "2 hourly steps" in lines[0]
    lines, left = hs.fold_internet(bad, health, tape_min=45.0, watch_log=nolog)  # the recorder is silent too: still offline
    assert lines == [] and len(left) == 2 and left[1].startswith("no internet: 2 hourly steps") and "recorder is not writing" in left[1]
    steps = json.loads(health.read_text())
    steps["failed_steps"]["hl_limits"]["count"] = hs.NET_ALERT_PASSES                # online, but the same step keeps failing
    health.write_text(json.dumps(steps))
    lines, left = hs.fold_internet(bad, health, tape_min=0.4, watch_log=nolog)
    assert lines == [] and "3 hourly passes in a row" in left[-1]
    assert hs.fold_internet(["disk is low"], health, 0.4, watch_log=nolog) == ([], ["disk is low"])


def test_a_step_that_failed_for_the_internet_says_so_without_its_text():
    from apex.netcause import net_caused
    assert net_caused(ConnectionError("x"))
    assert net_caused(RuntimeError("paper: ConnectionError: HTTPSConnectionPool(... Max retries exceeded"))     # hl_limits gathers its faults
    try:
        try:
            raise OSError("[Errno 11001] getaddrinfo failed")
        except OSError:
            raise RuntimeError("refusing to start: could not read the account's margin mode")
    except RuntimeError as e:
        assert net_caused(e)                                                         # through the chain
    assert not net_caused(RuntimeError("Insufficient margin")) and not net_caused(KeyError("XLM"))


def test_an_outage_is_judged_by_whether_the_five_minute_watch_reads_the_exchange(tmp_path):
    """Owner, 2026-11-19 17:55: two items after the PC came back ("no internet ... 3 hourly passes in a row" and the paper runner's limits
    unchecked for 4 h): the steps had failed at 09:07 to 09:26 while the watch also failed, and the watch read the exchange from 09:30.
    That is an outage that ended: one status line. A step failing while the watch reads fine is something else, and alerts."""
    import json
    import pandas as pd
    from apex import hl_status as hs
    health, log = tmp_path / "health.json", tmp_path / "fast_watch.log"
    now = pd.Timestamp.now(tz="UTC").tz_localize(None).floor("min")
    at = lambda m: (now - pd.Timedelta(minutes=m))
    steps = {"hl_limits": {"at": at(40).isoformat() + "+00:00", "type": "RuntimeError", "count": 3, "net": True},
             "stack_max": {"at": at(30).isoformat() + "+00:00", "type": "ConnectionError", "count": 3, "net": True}}
    health.write_text(json.dumps({"failed_steps": steps}))
    bad = ["no internet: 2 hourly steps could not reach the exchange (last at x UTC)",
           "paper runner's limits have not been checked for 4 h, so a loss would go unseen", "disk is low: 12 GB free"]
    log.write_text("\n".join(f"{at(m).isoformat()} {s} " for m, s in ((45, "error"), (40, "skipped:"), (35, "skipped:"), (25, "ok"), (20, "ok"))))
    lines, left = hs.fold_internet(bad, health, tape_min=None, watch_log=log)
    assert left == ["disk is low: 12 GB free"] and lines[0].startswith("Internet: the PC lost its connection") and "2 times since" in lines[0]
    log.write_text("\n".join(f"{at(m).isoformat()} {s} " for m, s in ((33, "ok"), (25, "ok"))))       # the watch read fine just before
    lines, left = hs.fold_internet(bad, health, tape_min=None, watch_log=log)
    assert lines == [] and left[-1].startswith("exchange reads failing: 2 hourly steps") and "3 hourly passes" in left[-1]
    for k in steps:                                                                                    # the same, failing on the PC's DNS
        steps[k]["dns"] = True
    health.write_text(json.dumps({"failed_steps": steps}))
    lines, left = hs.fold_internet(bad, health, tape_min=None, watch_log=log)
    assert "could not look up the exchange's name (DNS)" in left[-1] and "check your network/ISP or use the server" in left[-1]
    assert not any(w in left[-1] for w in ("1.1.1.1", "8.8.8.8", "VPN", "proxy", "DNS over HTTPS"))   # audit V01: no circumvention advice
    for k in steps:
        steps[k].pop("dns")
    health.write_text(json.dumps({"failed_steps": steps}))
    log.write_text(f"{at(50).isoformat()} ok \n{at(29).isoformat()} error ")                         # no answer since: still down
    lines, left = hs.fold_internet(bad, health, tape_min=None, watch_log=log)
    assert lines == [] and left[-1].startswith("no internet: 2 hourly steps") and "has not answered since" in left[-1]
    steps["stack_max"]["at"] = at(3).isoformat() + "+00:00"                                          # minutes old: wait for the watch
    health.write_text(json.dumps({"failed_steps": steps}))
    lines, left = hs.fold_internet(bad, health, tape_min=None, watch_log=log)
    assert left == ["disk is low: 12 GB free"] and "Waiting for it" in lines[0]
    health.write_text(json.dumps({"failed_steps": {"fund": {"at": at(30).isoformat() + "+00:00", "type": "KeyError", "count": 1}}}))
    lines, left = hs.fold_internet(bad, health, tape_min=None, watch_log=log)                        # limits not failed by the internet
    assert "paper runner's limits have not been checked for 4 h, so a loss would go unseen" in left
