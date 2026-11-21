"""Regression tests for Workstream W4 operational resilience fixes:
- hl_status: cash-backed no-hedge books (stack_core) do not emit a false 'margin_use none' alert
- hl_status: non-primary server (Y03: APEX_HOST_ID set, APEX_TICK_MESSAGES != 1) does not emit false stale-ledger alert
- macro_shadow: bounded retry on empty/failed ETF downloads + 1h retry cadence when etf_failed is non-empty
- fullrate (E15): per-feed receipt-vs-exchange lag telemetry in FeedStats / Session.status
"""
from __future__ import annotations

import asyncio
import json

import pandas as pd
import pytest

from apex import fullrate as fr
from apex import hl_status as hs
from apex.fund import macro_shadow as ms


# ------------------------------------------------------------------------------------------------ hl_status: stack_core cash-backed margin
def _seed_runner(root, name: str, *, spot_qty: float, idle_cash: float, margin_use):
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    now_iso = "2026-11-21T07:00:00"
    (d / "last_run.json").write_text(json.dumps({
        "ran": now_iso, "last_traded": now_iso, "status": "traded", "trigger": "sleeves",
        "hedge_gap": 0.0, "failed": 0, "margin_use": margin_use, "isolated_cash": 0.0,
        "idle_cash": idle_cash, "usdc_rates": {"supply": 0.027, "borrow": 0.05},
        "fade_legs": 0, "funding_paid": 0.0,
    }), encoding="utf-8")
    (d / "last_watch.json").write_text(json.dumps({"ran": now_iso, "no_price": [], "margin_use": margin_use}), encoding="utf-8")
    (d / "risk.json").write_text(json.dumps({"peak": 10_000.0}), encoding="utf-8")
    (d / "paper_venue.json").write_text(json.dumps({"equity": 10_000.0, "qty": {"BTC": 0.05}, "funding_paid": 0.0}), encoding="utf-8")
    (d / "paper_spot.json").write_text(json.dumps({"qty": spot_qty, "cash": 0.0}), encoding="utf-8")


def test_hl_status_no_false_margin_alert_for_cash_backed_no_hedge_book(tmp_path, monkeypatch):
    exec_dir = tmp_path / "exec"
    shadow = tmp_path / "fund" / "hl_shadow"
    shadow.mkdir(parents=True)
    _seed_runner(exec_dir, "stack_core", spot_qty=0.0, idle_cash=1.0, margin_use=None)
    monkeypatch.setattr(hs._runner_names, "STACK_RUNNERS", ("stack_core",))
    monkeypatch.setattr(hs, "fast_watch_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "step_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "pending_flag_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "evidence_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "heartbeat_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "delivery_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "clock_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "mainnet_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "_adl_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "backup_lines", lambda *a, **k: ([], []))

    lines, bad = hs.check(
        shadow=shadow, exec_dir=exec_dir, tape=tmp_path / "tape",
        ledger=tmp_path / "ledger", now=pd.Timestamp("2026-11-21 07:30:00"),
    )
    assert not any("margin use could not be measured" in b for b in bad), bad
    assert any("cash-backed" in ln for ln in lines), lines


def test_hl_status_still_alerts_when_hedged_book_has_null_margin_use(tmp_path, monkeypatch):
    exec_dir = tmp_path / "exec"
    shadow = tmp_path / "fund" / "hl_shadow"
    shadow.mkdir(parents=True)
    _seed_runner(exec_dir, "stack", spot_qty=100.0, idle_cash=0.1, margin_use=None)
    monkeypatch.setattr(hs._runner_names, "STACK_RUNNERS", ("stack",))
    monkeypatch.setattr(hs, "fast_watch_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "step_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "pending_flag_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "evidence_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "heartbeat_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "delivery_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "clock_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "mainnet_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "_adl_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "backup_lines", lambda *a, **k: ([], []))

    _, bad = hs.check(
        shadow=shadow, exec_dir=exec_dir, tape=tmp_path / "tape",
        ledger=tmp_path / "ledger", now=pd.Timestamp("2026-11-21 07:30:00"),
    )
    assert any("margin use could not be measured" in b for b in bad), bad


# ------------------------------------------------------------------------------------------------ hl_status: Y03 non-primary server ledger
def test_hl_status_skips_stale_ledger_alert_on_standby_server(tmp_path, monkeypatch):
    ledger_dir = tmp_path / "ledger"
    ledger_dir.mkdir()
    (ledger_dir / "ledger.jsonl").write_text('{"t": "2026-11-20T00:00:00Z"}\n', encoding="utf-8")
    shadow = tmp_path / "fund" / "hl_shadow"
    shadow.mkdir(parents=True)
    monkeypatch.setattr(hs._runner_names, "STACK_RUNNERS", ())
    monkeypatch.setattr(hs, "fast_watch_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "step_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "pending_flag_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "evidence_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "heartbeat_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "delivery_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "clock_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "mainnet_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "_adl_lines", lambda *a, **k: ([], []))
    monkeypatch.setattr(hs, "backup_lines", lambda *a, **k: ([], []))

    from apex.fund import ledger as L
    monkeypatch.setattr(L, "health", lambda p, now: ["ledger not written for 10 h"])

    # Standby server: APEX_HOST_ID set, APEX_TICK_MESSAGES unset -> no false alert
    monkeypatch.setenv("APEX_HOST_ID", "tokyo-1")
    monkeypatch.delenv("APEX_TICK_MESSAGES", raising=False)
    lines, bad = hs.check(
        shadow=shadow, exec_dir=tmp_path / "exec", tape=tmp_path / "tape",
        ledger=ledger_dir, now=pd.Timestamp("2026-11-21 07:30:00"),
    )
    assert not any("ledger not written" in b for b in bad), bad
    assert any("Ledger: standby" in ln for ln in lines), lines

    # Primary server (APEX_TICK_MESSAGES=1): alert fires
    monkeypatch.setenv("APEX_TICK_MESSAGES", "1")
    _, bad_primary = hs.check(
        shadow=shadow, exec_dir=tmp_path / "exec", tape=tmp_path / "tape",
        ledger=ledger_dir, now=pd.Timestamp("2026-11-21 07:30:00"),
    )
    assert any("ledger not written" in b for b in bad_primary), bad_primary

    # PC (APEX_HOST_ID unset): alert still fires as before
    monkeypatch.delenv("APEX_HOST_ID", raising=False)
    monkeypatch.delenv("APEX_TICK_MESSAGES", raising=False)
    _, bad_pc = hs.check(
        shadow=shadow, exec_dir=tmp_path / "exec", tape=tmp_path / "tape",
        ledger=ledger_dir, now=pd.Timestamp("2026-11-21 07:30:00"),
    )
    assert any("ledger not written" in b for b in bad_pc), bad_pc


# ------------------------------------------------------------------------------------------------ macro_shadow retry
def test_macro_shadow_retries_empty_etf_download_and_recovers(tmp_path):
    base = tmp_path / "base"
    out = tmp_path / "live"
    base.mkdir()
    seed = pd.DataFrame(
        {"open": [100.0, 101.0], "high": [102.0, 103.0], "low": [99.0, 100.0], "close": [101.0, 102.0], "volume": [1000.0, 1000.0]},
        index=pd.to_datetime(["2026-11-17", "2026-11-18"]),
    )
    seed.index.name = "time"
    seed.to_csv(base / "SPY_D1.csv")

    calls = {"n": 0}
    waits = []

    def flaky_dl(ticker):
        calls["n"] += 1
        if calls["n"] == 1:
            return pd.DataFrame()
        return pd.DataFrame(
            {"Open": [101.0, 102.0], "High": [103.0, 104.0], "Low": [100.0, 101.0], "Close": [102.0, 103.0], "Volume": [1000.0, 1200.0]},
            index=pd.to_datetime(["2026-11-18", "2026-11-19"]),
        )

    info = {}
    through = ms.refresh_etfs(
        out=out, base=base, etfs=["SPY"], download=flaky_dl,
        now=pd.Timestamp("2026-11-21 07:00:00"), info=info, tries=3, sleep=waits.append,
    )
    assert calls["n"] == 2
    assert through == pd.Timestamp("2026-11-19")
    assert not info.get("etf_failed")
    assert len(waits) == 1


def test_macro_shadow_due_retries_sooner_after_etf_failed(tmp_path):
    (tmp_path / "summary.json").write_text(json.dumps({
        "ran": "2026-11-21T06:00:00",
        "etf_failed": ["SPY: no rows"],
    }), encoding="utf-8")
    # 2 hours later: normally not due (RUN_EVERY_H=20), but etf_failed triggers fast retry!
    assert ms.due(tmp_path, now=pd.Timestamp("2026-11-21 08:00:00")) is True

    (tmp_path / "summary.json").write_text(json.dumps({"ran": "2026-11-21T06:00:00"}), encoding="utf-8")
    assert ms.due(tmp_path, now=pd.Timestamp("2026-11-21 08:00:00")) is False


# ------------------------------------------------------------------------------------------------ fullrate E15 lag telemetry
def test_fullrate_e15_tracks_receipt_vs_exchange_lag_in_status(tmp_path):
    class _FixedClock:
        def now(self):
            return 1_700_000_002_500, 1_000

    store = fr.Store(root=tmp_path / "tape", clock=_FixedClock())
    sess = fr.Session(fr.Config(), store, state=tmp_path / "state", now=lambda: 1_700_000_002.5)
    st = fr.FeedStats(connected=True)
    sess.stats["hl:ws"] = st

    # Two rows: one with 200 ms lag, one with 1500 ms lag (>1 s)
    fr.record_lag(st, "bbo", [1_700_000_002_500, 1_000, 1_700_000_002_300, 0, "BTC", 1, 1, 2, 1, 0])
    fr.record_lag(st, "bbo", [1_700_000_002_500, 1_000, 1_700_000_001_000, 0, "BTC", 1, 1, 2, 1, 0])

    s = sess.status(1_700_000_002.5, 100.0)
    fstat = s["feeds"]["hl:ws"]
    assert fstat["lag_ms_max"] == 1500
    assert fstat["lag_over_1s"] == 1
    assert fstat["lag_ms_p50"] in (200, 850, 1500)
