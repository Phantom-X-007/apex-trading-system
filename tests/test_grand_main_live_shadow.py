"""Institutional safety & fail-closed tests for Wave 19 Grand Main Live Shadow Bridge."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest

from apex.fund import apex_grand_combined_main_stack as gm
from apex.fund import grand_main_live_shadow as shadow


def _seed_fresh_live_dirs(root: Path, mtime: float, bar_iso: str = "2026-11-23T08:00:00Z") -> None:
    for rel, row in (
        ("data/hl/live/d1/BTC.csv", f"timestamp,close\n{bar_iso},91000.0\n"),
        ("data/hl/live/funding/BTC.csv", f"timestamp,fundingRate\n{bar_iso},0.0001\n"),
    ):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(row, encoding="utf-8")
        os.utime(p, (mtime, mtime))


def test_off_by_default_and_live_order_refusal(tmp_path: Path) -> None:
    assert shadow.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert shadow.LIVE_ORDER_CAPABLE is False
    assert shadow.FEE_SCHEDULE_VERIFIED is False

    panel = gm.build_grand_fixture_panel(n_days=140, seed=5)
    with pytest.raises(PermissionError):
        shadow.run_grand_main_forward_tick(tmp_path, panel=panel, live=True)

    # Without state/paper/grand_main_stack/ENABLED, MUST stay disabled and write ZERO files
    out = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, enforce_freshness=False)
    assert out["status"] == "DISABLED_OFF_BY_DEFAULT"
    assert out["enabled"] is False
    assert out["wrote_files"] is False
    assert out["hl_only_target_weights"] == {}
    assert out["all_exchanges_target_weights"] == {}
    assert not (tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_ledger.jsonl").exists()


def test_mainnet_write_refusal(tmp_path: Path) -> None:
    panel = gm.build_grand_fixture_panel(n_days=140, seed=9)
    with pytest.raises(ValueError, match="FAIL_CLOSED_MAINNET_GUARD"):
        shadow.run_grand_main_forward_tick(tmp_path, panel=panel, subdir="state/mainnet", enforce_freshness=False)


def test_fail_closed_freshness_missing_stale_and_future_skew(tmp_path: Path) -> None:
    from datetime import date, datetime, timedelta, timezone

    now = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    # Build a fresh fixture panel ending on 2026-11-23 so panel bar freshness matches now_ts!
    base_p = gm.build_grand_fixture_panel(n_days=140, seed=13)
    end_d = date(2026, 11, 23)
    fresh_dates = tuple((end_d - timedelta(days=139 - i)).isoformat() for i in range(140))
    panel = gm.GrandMarketPanel(
        dates=fresh_dates,
        sleeves=base_p.sleeves,
        btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close,
        source_label=base_p.source_label,
        engines_loaded=base_p.engines_loaded,
    )

    # 1. Missing required live dirs -> FAIL_CLOSED
    r_miss = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now)
    assert r_miss["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_miss["wrote_files"] is False
    assert r_miss["hl_only_target_weights"] == {}

    # 1b. Mocked gibberish bytes with fresh mtime MUST fail closed (unparseable market rows!)
    for rel in ("data/hl/live/d1/BTC.parquet", "data/hl/live/funding/BTC.parquet"):
        bp = tmp_path / rel
        bp.parent.mkdir(parents=True, exist_ok=True)
        bp.write_bytes(b"PAR1_FAKE_NONEMPTY_BYTES")
        os.utime(bp, (now - 600.0, now - 600.0))
    r_gib = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now)
    assert r_gib["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_gib["wrote_files"] is False
    for rel in ("data/hl/live/d1/BTC.parquet", "data/hl/live/funding/BTC.parquet"):
        (tmp_path / rel).unlink()

    # 2. Stale (> 48h) -> FAIL_CLOSED
    _seed_fresh_live_dirs(tmp_path, now - 49.0 * 3600.0, bar_iso="2026-11-20T00:00:00Z")
    r_stale = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now)
    assert r_stale["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_stale["wrote_files"] is False

    # 3. Future timestamp skew (+10s > 5s) -> FAIL_CLOSED
    _seed_fresh_live_dirs(tmp_path, now + 10.0, bar_iso="2026-11-23T08:00:00Z")
    r_fut = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now)
    assert r_fut["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_fut["wrote_files"] is False

    # 4. Fresh (1h old) + fresh market bar -> ACTIVE tick + hash-chained ledger verified!
    _seed_fresh_live_dirs(tmp_path, now - 3600.0, bar_iso="2026-11-23T08:00:00Z")
    r_ok = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now)
    assert r_ok["status"] == "ACTIVE_FORWARD_SHADOW_TICK"
    assert r_ok["wrote_files"] is True
    assert r_ok["live_order_capable"] is False
    assert r_ok["ledger_verification"]["valid"] is True
    assert r_ok["ledger_verification"]["entries"] == 1
    assert len(r_ok["all_exchanges_target_weights"]) > 0

    # 4b. Final-bar insolvency shock MUST fail closed with zero weights (never nonzero weights at $0 NAV!)
    crash_sleeves = tuple(
        gm.GrandSleeveSeries(**{**sl.__dict__, "daily_returns": sl.daily_returns[:-1] + (-0.99,)})
        for sl in panel.sleeves
    )
    crash_panel = gm.GrandMarketPanel(
        dates=panel.dates,
        sleeves=crash_sleeves,
        btc_returns=panel.btc_returns,
        btc_close=panel.btc_close,
        source_label=panel.source_label,
    )
    r_ins = shadow.run_grand_main_forward_tick(tmp_path, panel=crash_panel, now_ts=now, dry_run=True)
    assert r_ins["status"] == "FAIL_CLOSED_INSOLVENT_HALT"
    assert r_ins["hl_only_target_weights"] == {}
    assert r_ins["all_exchanges_target_weights"] == {}

    # 5. Tampering ledger detected immediately AND pre-append check refuses next tick!
    lp = tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_ledger.jsonl"
    obj = json.loads(lp.read_text(encoding="utf-8").splitlines()[0])
    obj["hl_only_gross"] = 999.0
    lp.write_text(json.dumps(obj) + "\n", encoding="utf-8")
    ver = shadow.verify_forward_shadow_ledger(lp)
    assert ver["valid"] is False
    assert ver["error"] == "hash_mismatch"
    with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_LEDGER"):
        shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now)


def test_terminal_v17_2_grand_main_read_only_wiring_and_mismatch_guard(tmp_path: Path) -> None:
    from apex.app import arsenal_data as AD
    from apex.app import predictions_data as PD

    # 1. Absent summary -> honest NOT YET WRITTEN (never fabricated)
    pred_empty = PD._load_grand_main_stack_snapshot(tmp_path)
    assert pred_empty["present"] is False
    assert pred_empty["status"] == "NOT YET WRITTEN"
    ars_empty = AD._load_grand_main_stack_payload(tmp_path)
    assert ars_empty["available"] is False
    assert ars_empty["status"] == "NOT YET WRITTEN"

    # 2. Valid persisted summary -> loaded cleanly with live_order_capable=False
    panel = gm.build_grand_fixture_panel(n_days=140, seed=17)
    summary = gm.run_complete_grand_main_study(panel, run_lookahead_proof=False)
    gm.persist_grand_main_artifacts(tmp_path, summary)

    pred_ok = PD._load_grand_main_stack_snapshot(tmp_path)
    assert pred_ok["present"] is True
    assert pred_ok["status"] == "ACTIVE"
    assert pred_ok["live_order_capable"] is False

    ars_ok = AD._load_grand_main_stack_payload(tmp_path)
    assert ars_ok["available"] is True
    assert ars_ok["status"] == "ON_DISK_VERIFIED"
    assert ars_ok["live_order_capable"] is False

    # 3. Safety-contract mismatch (tampered live_order_capable=True) rejected fail-closed
    sp = tmp_path / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json"
    tampered = json.loads(sp.read_text(encoding="utf-8"))
    tampered["live_order_capable"] = True
    sp.write_text(json.dumps(tampered), encoding="utf-8")

    pred_bad = PD._load_grand_main_stack_snapshot(tmp_path)
    assert pred_bad["status"] == "SAFETY_CONTRACT_MISMATCH"
    assert pred_bad["present"] is False
    ars_bad = AD._load_grand_main_stack_payload(tmp_path)
    assert ars_bad["status"] == "SAFETY_CONTRACT_MISMATCH"
    assert ars_bad["available"] is False

