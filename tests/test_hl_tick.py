"""The server loop: one step failing must not stop the limit checks, and the timing must hold across the hour."""
import importlib.util
import shutil
import subprocess
import time
from pathlib import Path

import pandas as pd
import pytest

spec = importlib.util.spec_from_file_location("hl_tick", Path("scripts/hl_tick.py"))
tick = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tick)


@pytest.mark.parametrize("now,seconds", [("2026-11-05 10:00:00", 390), ("2026-11-05 10:06:29", 1), ("2026-11-05 10:06:30", 3600), ("2026-11-05 23:59:00", 450)])
def test_next_run_is_at_six_thirty_past(now, seconds):
    assert tick.seconds_to_next(pd.Timestamp(now)) == seconds


def test_a_failed_step_does_not_stop_the_next():
    ran = []

    def bad():
        raise ConnectionError("venue down")

    assert tick.once({"a": bad, "b": lambda: ran.append(1) or "ok"}) == {"a": False, "b": True}
    assert ran == [1]


def test_limits_run_before_scoring_and_the_trade_after_it():
    order = list(tick.STEPS)
    assert order.index("hl_limits") == 0
    assert order.index("hl_limits") < order.index("hl_books") < order.index("hl_core_exec")


def test_orb_forward_scoring_follows_xyz_refresh(monkeypatch):
    order = list(tick.STEPS)
    assert order.index("hl_xyz") < order.index("xyz_orb") < order.index("hl_health")
    calls = []
    monkeypatch.setattr(tick, "limited", lambda code, *args: calls.append(code) or "ok")
    assert tick.xyz_orb() == "ok"
    assert "orb.tick(funding_fetch=hl_xyz._funding)" in calls[0]
    assert "backfill" not in calls[0] and "replay" not in calls[0]


def test_a_hung_score_is_killed_and_the_limits_are_not_stopped():
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        tick.limited("import time; time.sleep(60)", limit_s=1)
    assert time.monotonic() - started < 30


def test_a_failed_score_reports_why():
    with pytest.raises(RuntimeError, match="boom"):
        tick.limited("raise ValueError('boom')")


def test_scoring_runs_under_the_limit(monkeypatch):
    from apex.fund import hl_shadow
    seen = []
    monkeypatch.setattr(hl_shadow, "due", lambda *a, **k: True)
    monkeypatch.setattr(tick, "limited", lambda code, **k: seen.append(code) or "scored")
    assert tick.hl_books() == "scored" and "hl_shadow.run()" in seen[0]


def test_the_pc_tick_checks_limits_before_anything_that_can_fail_first():
    """fund_tick's older fund cycle can raise, which jumps past everything after it."""
    src = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    assert src.index('isolated("hl_limits"') < src.index("build_fund().cycle()")


def test_the_pc_tick_runs_the_forward_desk_last():
    """On a Kronos hour fwd_desk took past the task's 45-minute limit (2026-11-11 12:06 UTC): the scheduler ended fund_tick and
    execution_audit, testnet_gap, the committee and hl_health never ran. Nothing may wait behind it."""
    src = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    calls = [line.strip().split(",")[0] for line in src.splitlines() if line.strip().startswith('isolated("')]
    assert calls[-1] == 'isolated("fwd_desk"'
    assert calls.count('isolated("fwd_desk"') == 1


def test_the_pc_tick_runs_every_step_the_server_tick_runs():
    """outcome_taker was added to hl_tick only (2026-11-13): the PC runs fund_tick, so its first three hours waited for a hand run."""
    src = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    on_pc = {line.strip().split('"')[1] for line in src.splitlines() if line.strip().startswith('isolated("')}
    assert set(tick.STEPS) - on_pc == set()


def test_no_source_file_is_left_out_of_git():
    """`data/` once matched apex/data too, so a clean clone could not import and a backup would have looked complete without it."""
    if not Path(".git").exists() or not shutil.which("git"):
        pytest.skip("needs a git checkout and git")
    out = subprocess.run(["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--", "apex", "scripts", "tests", "configs", "deploy", "docs"], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    missing = [x for x in out.splitlines() if "__pycache__" not in x and not x.endswith(".pyc") and not x.endswith(".env")]
    assert missing == []


def test_tick_has_no_mainnet_option():
    """The one step that names it is the quiet-loop backstop, which reads state files and can only alert (2026-11-17). Nothing here
    imports the mainnet module, reads its key or names its loop."""
    src = Path("scripts/hl_tick.py").read_text(encoding="utf-8")
    assert "mainnet" not in src.replace("There is no mainnet path", "").replace("mainnet_quiet", "")
    assert "HL_MAINNET" not in src and "live.mainnet" not in src and "import mainnet" not in src
    assert src.count("mainnet_quiet") == 4 and "return quiet_alert.backstop()" in src       # the sentence above, the step, and its entry in STEPS


def test_the_server_tick_runs_the_pilots_twin_and_the_steps_the_pc_tick_gained(monkeypatch):
    """stack_best, stack_dyn and stack_combo ran on the PC only, so on a server the mainnet readiness item "stack_combo healthy on the
    testnet" went stale within two hours (deploy/README.md, 2026-11-17)."""
    order = list(tick.STEPS)
    limits = [n for n in order if n.endswith("_limits")]
    assert {"stack_best_limits", "stack_dyn_limits", "stack_combo_limits"} <= set(limits)
    assert max(order.index(n) for n in limits) < order.index("mainnet_quiet") < order.index("unlocks") < order.index("hl_books")     # every limit check, then the backstop, before any scoring
    assert order.index("stack_max_1k") < order.index("stack_best") < order.index("stack_dyn") < order.index("stack_combo") < order.index("profit_lock") < order.index("ledger")
    assert order.index("execution_audit") < order.index("latency") < order.index("hl_health")
    from apex import profit_lock as pl
    from apex.live import quiet_alert, stack_exec
    seen = []
    monkeypatch.setattr(stack_exec, "hourly", lambda **k: seen.append(k) or {"status": "watched"})
    for name in ("stack_best", "stack_dyn", "stack_combo"):
        tick.STEPS[name + "_limits"]()
        tick.STEPS[name]()
    assert seen == [{"limits_only": True, "best": True}, {"best": True}, {"limits_only": True, "dyn": True}, {"dyn": True}, {"limits_only": True, "combo": True}, {"combo": True}]
    monkeypatch.setattr(quiet_alert, "backstop", lambda: {"status": "watched"})
    monkeypatch.setattr(pl, "tick", lambda: {"status": "before_start"})
    monkeypatch.setattr(tick, "limited", lambda code, *a: seen.append(code) or "line")
    assert tick.mainnet_quiet() == {"status": "watched"} and tick.profit_lock() == {"status": "before_start"}
    assert tick.latency() == "line" and "latency_log.record()" in seen[-1]


def test_the_pc_tick_scores_the_profit_lock_right_after_stack_combo():
    src = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    calls = [line.strip().split('"')[1] for line in src.splitlines() if line.strip().startswith('isolated("')]
    at = calls.index("stack_combo")
    assert calls[at:at + 3] == ["stack_combo", "profit_lock", "mainnet_readiness"] and calls.count("profit_lock") == 1
    assert "from apex import profit_lock as pl\n            return pl.tick()" in src
    assert len(calls) == len(set(calls))                                    # no step runs twice


def test_the_heartbeat_is_off_without_a_url_and_never_raises(monkeypatch):
    monkeypatch.delenv("APEX_HEARTBEAT_URL", raising=False)
    assert tick.heartbeat() == "off"
    sent = []

    class R:
        def raise_for_status(self):
            pass

    assert tick.heartbeat("https://hc.example/abc", get=lambda url, timeout: sent.append(url) or R()) == "sent"
    assert sent == ["https://hc.example/abc"]

    def down(url, timeout):
        raise ConnectionError("no route")

    assert tick.heartbeat("https://hc.example/abc", get=down) == "failed: ConnectionError"


fspec = importlib.util.spec_from_file_location("fund_tick_for_tests", Path("scripts/fund_tick.py"))
ft = importlib.util.module_from_spec(fspec)
fspec.loader.exec_module(ft)

SLOW = """
import json, os, subprocess, sys, time
DETACHED = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
g = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
k = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"] + EXTRA, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, creationflags=DETACHED, start_new_session=os.name != "nt")
open(PIDS, "w").write(json.dumps([os.getpid(), g.pid, k.pid]))
time.sleep(120)
"""


def _slow(pids, extra):
    return "PIDS = %r\nEXTRA = %r\n" % (str(pids), extra) + SLOW


def _wait_for(path, s=30):
    stop = time.monotonic() + s
    while not path.exists() or not path.read_text():
        assert time.monotonic() < stop
        time.sleep(0.05)
    import json
    return json.loads(path.read_text())


def _gone(pid):
    psutil = pytest.importorskip("psutil")
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.mark.parametrize("by", ["command line", "lock"])
def test_a_child_past_the_deadline_is_killed_with_its_tree_but_the_forecast_is_spared(tmp_path, monkeypatch, capsys, by):
    psutil = pytest.importorskip("psutil")
    pids = tmp_path / "pids.json"
    monkeypatch.setattr(ft, "STARTED", time.monotonic() - (ft.DEADLINE_S - 4))         # 4 seconds left
    monkeypatch.setattr(ft, "KRONOS_LOCK", tmp_path / "running.json")
    extra = ["apex.fwd_desk", "kronos"] if by == "command line" else []
    started = time.monotonic()
    import threading
    if by == "lock":                                                                       # the forecast is known by the pid fwd_desk wrote down
        threading.Thread(target=lambda: (ft.KRONOS_LOCK.write_text('{"pid": %d, "started": "x"}' % _wait_for(pids)[2]))).start()
    with pytest.raises(ft.TimedOut):
        ft.run_child("fwd_desk", _slow(pids, extra), 45 * 60)
    child, grandchild, forecast = _wait_for(pids)
    try:
        assert time.monotonic() - started < 40
        assert _gone(child) and _gone(grandchild)
        assert psutil.pid_exists(forecast) and not _gone(forecast)
        assert "fwd_desk killed at" in capsys.readouterr().out
    finally:
        try:
            psutil.Process(forecast).kill()
        except psutil.Error:
            pass


def test_isolated_marks_a_cut_step_timed_out(capsys):
    def cut():
        raise ft.TimedOut("killed after 3 s")
    ft.isolated("tape_lab", cut)
    assert "tape_lab timed out: killed after 3 s" in capsys.readouterr().out


def test_past_the_deadline_a_step_is_not_started_but_the_ledger_keeps_its_own_allowance(monkeypatch, tmp_path):
    monkeypatch.setattr(ft, "STARTED", time.monotonic() - ft.DEADLINE_S - 60)
    monkeypatch.setattr(ft, "CHILD_ERRORS", tmp_path / "child_errors")          # a test's failure must not land in the real crash folder
    with pytest.raises(ft.TimedOut, match="not started"):
        ft.run_child("tape_lab", "print('ran')", 20 * 60)
    assert ft.run_child("ledger", "print('ran')", ft.LEDGER_LIMIT_S, own_allowance=True) == "ran"
    with pytest.raises(RuntimeError, match="boom"):
        ft.run_child("ledger", "raise ValueError('boom')", ft.LEDGER_LIMIT_S, own_allowance=True)
    assert len(list((tmp_path / "child_errors").glob("ledger_*.txt"))) == 1


def test_a_step_gets_only_what_is_left_of_the_deadline(monkeypatch):
    monkeypatch.setattr(ft, "STARTED", time.monotonic() - (ft.DEADLINE_S - 2))
    started = time.monotonic()
    with pytest.raises(ft.TimedOut):
        ft.run_child("tape_lab", "import time; time.sleep(60)", 20 * 60)
    assert time.monotonic() - started < 30


def test_the_pc_tick_runs_the_ledger_early_on_its_own_allowance_and_cuts_the_rest_at_the_deadline():
    src = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    assert "subprocess.run(" not in src                                                    # every child goes through run_child
    assert src.index('isolated("ledger"') < src.index('isolated("hl_outcomes"') < src.index('isolated("tape_lab"')
    assert 'LEDGER_LIMIT_S, own_allowance=True)' in src and src.count("own_allowance=True)") == 1
    assert ft.DEADLINE_S < 45 * 60 < ft.LOCK_STALE_S
