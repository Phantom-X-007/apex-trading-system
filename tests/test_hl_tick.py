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


def test_no_source_file_is_left_out_of_git():
    """`data/` once matched apex/data too, so a clean clone could not import and a backup would have looked complete without it."""
    if not Path(".git").exists() or not shutil.which("git"):
        pytest.skip("needs a git checkout and git")
    out = subprocess.run(["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--", "apex", "scripts", "tests", "configs", "deploy", "docs"], capture_output=True, text=True, encoding="utf-8", check=True).stdout
    missing = [x for x in out.splitlines() if "__pycache__" not in x and not x.endswith(".pyc") and not x.endswith(".env")]
    assert missing == []


def test_tick_has_no_mainnet_option():
    src = Path("scripts/hl_tick.py").read_text(encoding="utf-8")
    assert "mainnet" not in src.replace("There is no mainnet path", "")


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
