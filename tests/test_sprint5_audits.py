"""Sprint 5 audit regression tests: A6 testnet runner baseline alignment, A8/A10/A16/A18 UI hardening,
A9 off-machine kill runbook, Control Center job hygiene (Y05/system.md), and recorder LAB_COINS coverage.
"""
from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from apex import hl_recorder as hr
from apex.app import controls as C
from apex.app import data as D
from apex.fund import estate_shadow as es

ROOT = Path(__file__).resolve().parents[1]


# ------------------------------------------------------------------------------------------------ A6: testnet runner baseline alignment
def test_a6_testnet_runner_uses_account_plus_shadow_baseline_across_lineage(tmp_path, monkeypatch):
    """Audit A6: testnet runner equity = account + shadow perp + shadow spot. Comparing against
    account-only baseline turned a real loss into a fake gain when pre-reset shadow P&L was positive."""
    exec_root = tmp_path / "state" / "hl_core_exec"
    tn_root = tmp_path / "state" / "testnet"
    app_root = tmp_path / "state" / "app"
    for p in (exec_root / "stack_combo" / "testnet", exec_root / "stack_core" / "testnet", tn_root, app_root):
        p.mkdir(parents=True)

    # Handover from stack_combo -> stack_core after the owner's reset
    (exec_root / "stack_core" / "testnet" / "handover.json").write_text(
        json.dumps({"t": "2026-11-20T05:52:40", "from": "stack_combo", "to": "stack_core"}),
        encoding="utf-8",
    )
    # Combined runner equity (account 191,413 + shadow 9,890 = 201,303)
    (exec_root / "stack_core" / "testnet" / "last_fast.json").write_text(
        json.dumps({"equity": 201303.0, "ran": "2026-11-21T03:00:00Z"}),
        encoding="utf-8",
    )
    (exec_root / "stack_core" / "testnet" / "testnet_status.json").write_text(
        json.dumps({"status": "ok", "account": {"equity": 191413.0}}),
        encoding="utf-8",
    )
    # Owner reset: account was 200,120; shadow perp was +15,230 and spot_net was -4,450 (+10,780 net shadow)
    # Combined start = 200,120 + 15,230 - 4,450 = 210,900 -> real combined return is NEGATIVE (-4.55%), NOT positive!
    (app_root / "desk.json").write_text(
        json.dumps({
            "testnet_since": "2026-11-18T02:11:30Z",
            "testnet_baseline_equity": 200120.0,
            "testnet_baseline_shadow": {
                "runner": "stack_combo",
                "equity": 15230.0,
                "spot_net": -4450.0,
            },
        }),
        encoding="utf-8",
    )
    (tn_root / "runner.txt").write_text("stack_core\n", encoding="utf-8")

    monkeypatch.setattr(D, "STATE", tmp_path / "state")
    monkeypatch.setattr(D, "EXEC", exec_root)
    monkeypatch.setattr(D, "TESTNET", tn_root)
    monkeypatch.setattr(D, "APP", app_root)

    s = D.runner_summary("stack_core/testnet")
    assert s["equity_kind"] == "account_plus_shadow"
    assert s["shadow_start_equity"] == pytest.approx(10780.0)
    assert s["start_equity"] == pytest.approx(210900.0)
    assert s["return"] == pytest.approx(201303.0 / 210900.0 - 1.0)
    assert s["return"] < 0.0
    assert s["drawdown"] == pytest.approx(1.0 - 201303.0 / 210900.0)
    assert s["account_equity"] == pytest.approx(191413.0)
    assert s["account_start_equity"] == pytest.approx(200120.0)
    assert s["account_return"] == pytest.approx(191413.0 / 200120.0 - 1.0)


def test_a6_unrelated_shadow_baseline_is_ignored(tmp_path, monkeypatch):
    exec_root = tmp_path / "state" / "hl_core_exec"
    tn_root = tmp_path / "state" / "testnet"
    app_root = tmp_path / "state" / "app"
    for p in (exec_root / "stack_core" / "testnet", tn_root, app_root):
        p.mkdir(parents=True)
    (exec_root / "stack_core" / "testnet" / "last_fast.json").write_text(json.dumps({"equity": 195000.0}), encoding="utf-8")
    (app_root / "desk.json").write_text(
        json.dumps({
            "testnet_since": "2026-11-18T02:11:30Z",
            "testnet_baseline_equity": 200000.0,
            "testnet_baseline_shadow": {"runner": "some_other_runner", "equity": 9999.0, "spot_net": 0.0},
        }),
        encoding="utf-8",
    )
    (tn_root / "runner.txt").write_text("stack_core\n", encoding="utf-8")
    monkeypatch.setattr(D, "STATE", tmp_path / "state")
    monkeypatch.setattr(D, "EXEC", exec_root)
    monkeypatch.setattr(D, "TESTNET", tn_root)
    monkeypatch.setattr(D, "APP", app_root)

    s = D.runner_summary("stack_core/testnet")
    assert s["shadow_start_equity"] is None
    assert s["start_equity"] == pytest.approx(200000.0)


# ------------------------------------------------------------------------------------------------ A8/A10/A16/A18 UI + A9 runbook
def test_a8_a10_a16_a18_ui_contracts():
    v2_js = (ROOT / "apex" / "app" / "static" / "v2" / "app.js").read_text(encoding="utf-8")
    old_js = (ROOT / "apex" / "app" / "static" / "app.js").read_text(encoding="utf-8")
    v2_css = (ROOT / "apex" / "app" / "static" / "v2" / "app.css").read_text(encoding="utf-8")
    sw_js = (ROOT / "apex" / "app" / "static" / "sw.js").read_text(encoding="utf-8")

    # A8 + A10: lift phrases + rotate_owner phrase in both classic and v2
    for js in (v2_js, old_js):
        assert "LIFT HALT MAINNET" in js
        assert "LIFT FLATTEN MAINNET" in js
        assert "ROTATE OWNER LINK" in js
        assert 'value: "rotate_owner"' in js
        assert "history.replaceState" in js

    # A8: top HALT button never lifts HALT directly; routes to Risk when halted and marks saved copy
    assert 'HALTED${stale} · Risk ›' in v2_js
    assert 'HALTED · lift' not in v2_js
    assert 'const stale = h.cached ? " (saved copy)" : "";' in v2_js

    # A16: runner detail source stamp uses runner file age, not HTTP arrival time alone
    assert 'src("Runner journal", tms(r.ran) || (isNum(r.ran_age_s)' in v2_js

    # A6 UI label: testnet runner equity explicitly labelled account + shadow
    assert 'Equity (account + shadow)' in v2_js
    assert 'r.account_return' in v2_js

    # Mobile "What happened": 24h clock + non-overlapping mobile width
    assert 'hour12: false' in v2_js
    assert 'min-width: 92px; white-space: nowrap;' in v2_css
    from apex.app import version as V
    maj, mn = V.VERSION.split(".")[:2]          # the static shell follows apex/app/version.py
    assert f"apex-shell-v{maj}-{mn}" in sw_js


def test_a9_and_a10_runbook_sections():
    rb = (ROOT / "docs" / "RUNBOOK.md").read_text(encoding="utf-8")
    assert "Emergency kill when the app or PC is unreachable" in rb
    assert "Revoke the APEX API wallet first" in rb
    assert "Replace my link" in rb
    assert "ROTATE OWNER LINK" in rb


# ------------------------------------------------------------------------------------------------ Y05 / system.md job hygiene
def test_job_hygiene_reaps_old_running_records_and_fixes_eta(tmp_path, monkeypatch):
    assert "30 to 40 minutes" in C.JOBS["tests_all"]["desc"]
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    old1 = jobs_dir / "20261117T010000-tests_all.json"
    old2 = jobs_dir / "20261118T010000-tests_all.json"
    newest = jobs_dir / "20261119T010000-tests_all.json"
    for p, pid in ((old1, 999991), (old2, 999992), (newest, 999993)):
        p.write_text(json.dumps({"job": "tests_all", "status": "running", "pid": pid}), encoding="utf-8")

    monkeypatch.setattr(C, "JOBS_DIR", jobs_dir)
    monkeypatch.setattr(C, "_RUNNING", {})
    monkeypatch.setattr(C, "_REAPED_JOB_FILES", set())
    monkeypatch.setattr(C, "_alive", lambda pid: False)

    assert all(j["last"] is None or j["last"]["status"] == "done" for j in C.jobs_state("owner"))   # derived on read...
    assert all(json.loads(p.read_text(encoding="utf-8"))["status"] == "running" for p in (old1, old2, newest))  # ...not written (W63 E7)
    C.reap_job_files()                                                     # the owner's job.run writes it down
    for p in (old1, old2, newest):
        assert json.loads(p.read_text(encoding="utf-8"))["status"] == "done"


def test_heavy_jobs_blocked_during_tick_window_and_run_below_normal(tmp_path, monkeypatch):
    monkeypatch.delenv("APEX_ALLOW_HEAVY_DURING_TICK", raising=False)
    assert C._in_heavy_tick_window(dt.datetime(2026, 11, 21, 10, 12, tzinfo=dt.timezone.utc)) is True
    assert C._in_heavy_tick_window(dt.datetime(2026, 11, 21, 10, 35, tzinfo=dt.timezone.utc)) is False

    # During HH:05-HH:30 UTC, heavy jobs are refused
    monkeypatch.setattr(C, "_in_heavy_tick_window", lambda now=None: True)
    with pytest.raises(C.Refusal, match=":30 UTC"):
        C.a_job_run({"target": "tests_all"})

    # Outside window (or forced), heavy jobs launch at BELOW_NORMAL_PRIORITY_CLASS on Windows
    seen_flags = []

    class DummyProc:
        pid = 424242

        def poll(self):
            return None

    def fake_popen(cmd, **kw):
        seen_flags.append(kw.get("creationflags", 0))
        return DummyProc()

    monkeypatch.setattr(C, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(C, "_RUNNING", {})
    monkeypatch.setattr(C, "_in_heavy_tick_window", lambda now=None: False)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    meta = C.a_job_run({"target": "tests_all"})
    assert meta["job"] == "tests_all" and meta["status"] == "running"
    if sys.platform == "win32":
        below = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
        assert seen_flags and (seen_flags[0] & below) == below


# ------------------------------------------------------------------------------------------------ hl_recorder LAB_COINS
def test_hl_recorder_top_coins_includes_listed_lab_coins(monkeypatch, tmp_path):
    import apex.hl_data as data

    # BTC is top-1 by volume; INJ (in LAB_COINS) has tiny volume; FAKE_DELISTED is delisted
    meta = {
        "universe": [
            {"name": "BTC"},
            {"name": "ETH"},
            {"name": "INJ"},
            {"name": "ARB", "isDelisted": True},
        ]
    }
    ctx = [{"dayNtlVlm": "900"}, {"dayNtlVlm": "800"}, {"dayNtlVlm": "1"}, {"dayNtlVlm": "500"}]
    monkeypatch.setattr(data, "post", lambda body: (meta, ctx))
    monkeypatch.chdir(tmp_path)

    assert "INJ" in es.LAB_COINS and "ARB" in es.LAB_COINS
    coins = hr.top_coins(1, builders=lambda: ["xyz:SP500"])
    assert "BTC" in coins
    assert "INJ" in coins
    assert "ARB" not in coins
    assert coins.index("BTC") < coins.index("INJ") < coins.index("xyz:SP500")
