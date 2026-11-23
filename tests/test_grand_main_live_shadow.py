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

    # Build a fresh CLOSED-bar fixture panel ending on 2026-11-22 (closed at 2026-11-23T00:00Z, 9h old at 09:00Z!)
    base_p = gm.build_grand_fixture_panel(n_days=140, seed=13)
    end_d = date(2026, 11, 22)
    fresh_dates = tuple((end_d - timedelta(days=139 - i)).isoformat() for i in range(140))
    panel = gm.GrandMarketPanel(
        dates=fresh_dates,
        sleeves=base_p.sleeves,
        btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close,
        source_label=base_p.source_label,
        engines_loaded=base_p.engines_loaded,
    )

    # 0a. HIGH #5: Modeled omnibus panel MUST be rejected fail-closed!
    omni_panel = gm.build_full_system_omnibus_panel(panel, seed=42)
    with pytest.raises(ValueError, match="FAIL_CLOSED_PROVENANCE_MIXING"):
        shadow.run_grand_main_forward_tick(tmp_path, panel=omni_panel, now_ts=now, dry_run=True, enforce_freshness=False)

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

    # 4. Fresh (1h old) + closed market bar (2026-11-22 -> 9h old at 2026-11-23T09:00Z):
    # HIGH #2: Offline fixture (AND any injected custom-label panel!) MUST fail closed if allow_fixture_write=False!
    _seed_fresh_live_dirs(tmp_path, now - 3600.0, bar_iso="2026-11-23T08:00:00Z")
    with pytest.raises(ValueError, match="FAIL_CLOSED_FIXTURE_LIVE_PUBLICATION"):
        shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now)
    spoof_panel = gm.GrandMarketPanel(
        dates=panel.dates,
        sleeves=panel.sleeves,
        btc_returns=panel.btc_returns,
        btc_close=panel.btc_close,
        source_label="real_pc_grand_all_waves_parquets",
    )
    with pytest.raises(ValueError, match="FAIL_CLOSED_FIXTURE_LIVE_PUBLICATION"):
        shadow.run_grand_main_forward_tick(tmp_path, panel=spoof_panel, now_ts=now)

    # With explicit allow_fixture_write=True in test, writes with honest OFFLINE_FIXTURE_SHADOW_TEST provenance!
    r_ok = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now, allow_fixture_write=True)
    assert r_ok["status"] == "FIXTURE_TEST_TICK"
    assert r_ok["provenance_tier"] == "OFFLINE_FIXTURE_SHADOW_TEST"
    assert r_ok["real_historical_market_data"] is False
    assert r_ok["wrote_files"] is True
    assert r_ok["live_order_capable"] is False
    assert r_ok["ledger_verification"]["valid"] is True
    assert r_ok["ledger_verification"]["entries"] == 1
    assert len(r_ok["all_exchanges_target_weights"]) > 0

    # 4a-csv. HIGH #1: D1 CSV with open_time=2026-11-23T00:00:00Z (unclosed until 2026-11-24T00:00Z) MUST fail closed!
    d1_csv = tmp_path / "data" / "hl" / "live" / "d1" / "BTC.csv"
    d1_csv.write_text("open_time,close\n2026-11-23T00:00:00Z,91000.0\n", encoding="utf-8")
    os.utime(d1_csv, (now - 600.0, now - 600.0))
    r_d1_unclosed = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now, dry_run=True)
    assert r_d1_unclosed["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    _seed_fresh_live_dirs(tmp_path, now - 3600.0, bar_iso="2026-11-23T08:00:00Z")

    # 4a-btcnone. HIGH #1: Unclosed 2026-11-23 row with missing BTC + populated sleeves MUST ALSO fail closed!
    unclosed_part_dates = panel.dates + ("2026-11-23",)
    unclosed_part_sleeves = tuple(
        gm.GrandSleeveSeries(
            **{
                **sl.__dict__,
                "daily_returns": sl.daily_returns + (0.05,),
                "daily_funding_returns": (sl.daily_funding_returns + (0.0,) if sl.daily_funding_returns is not None else None),
            }
        )
        for sl in panel.sleeves
    )
    unclosed_part_panel = gm.GrandMarketPanel(
        dates=unclosed_part_dates,
        sleeves=unclosed_part_sleeves,
        btc_returns=panel.btc_returns + (None,),
        btc_close=(panel.btc_close + (None,) if panel.btc_close else ()),
        source_label=panel.source_label,
    )
    r_unclosed_part = shadow.run_grand_main_forward_tick(tmp_path, panel=unclosed_part_panel, now_ts=now, dry_run=True)
    assert r_unclosed_part["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_unclosed_part["all_exchanges_target_weights"] == {}

    # 4a. HIGH #2: Unclosed intraday daily bar (2026-11-23 at 09:00Z, closes 15h later!) MUST fail closed!
    unclosed_dates = tuple((date(2026, 11, 23) - timedelta(days=139 - i)).isoformat() for i in range(140))
    unclosed_panel = gm.GrandMarketPanel(
        dates=unclosed_dates,
        sleeves=panel.sleeves,
        btc_returns=panel.btc_returns,
        btc_close=panel.btc_close,
        source_label=panel.source_label,
    )
    r_unclosed = shadow.run_grand_main_forward_tick(tmp_path, panel=unclosed_panel, now_ts=now, dry_run=True)
    assert r_unclosed["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_unclosed["all_exchanges_target_weights"] == {}

    # 4b-tail. HIGH #2: Padded all-None last 10 days MUST fail closed (stale actual observations)!
    padded_sleeves = tuple(
        gm.GrandSleeveSeries(**{**sl.__dict__, "daily_returns": sl.daily_returns[:-10] + (None,) * 10})
        for sl in panel.sleeves
    )
    padded_panel = gm.GrandMarketPanel(
        dates=panel.dates,
        sleeves=padded_sleeves,
        btc_returns=panel.btc_returns[:-10] + (None,) * 10,
        btc_close=panel.btc_close,
        source_label=panel.source_label,
    )
    r_padded = shadow.run_grand_main_forward_tick(tmp_path, panel=padded_panel, now_ts=now, dry_run=True)
    assert r_padded["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_padded["all_exchanges_target_weights"] == {}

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
        shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now, allow_fixture_write=True)


def test_forward_writer_rolls_back_snapshot_on_persistent_ledger_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date, datetime, timedelta, timezone

    now = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")
    _seed_fresh_live_dirs(tmp_path, now - 3600.0, bar_iso="2026-11-23T08:00:00Z")

    base_p = gm.build_grand_fixture_panel(n_days=140, seed=19)
    end_d = date(2026, 11, 22)
    fresh_dates = tuple((end_d - timedelta(days=139 - i)).isoformat() for i in range(140))
    panel = gm.GrandMarketPanel(
        dates=fresh_dates,
        sleeves=base_p.sleeves,
        btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close,
        source_label=base_p.source_label,
    )
    r1 = shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now, allow_fixture_write=True)
    assert r1["wrote_files"] is True
    latest_p = tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_latest.json"
    orig_latest = latest_p.read_text(encoding="utf-8")

    real_atomic = shadow._atomic_write_text

    def _fail_ledger(path: Path, text: str) -> None:
        if path.name.endswith(".jsonl"):
            raise OSError("injected_persistent_forward_ledger_error")
        real_atomic(path, text)

    monkeypatch.setattr(shadow, "_atomic_write_text", _fail_ledger)
    with pytest.raises(OSError, match="injected_persistent_forward_ledger_error"):
        shadow.run_grand_main_forward_tick(tmp_path, panel=panel, now_ts=now + 60.0, allow_fixture_write=True)
    assert latest_p.read_text(encoding="utf-8") == orig_latest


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

    # 4. HIGH #5: String "false" for real_historical_market_data MUST parse as False (not True!) and label "Offline Preview"
    str_false = json.loads(sp.read_text(encoding="utf-8"))
    str_false["live_order_capable"] = False
    str_false["real_historical_market_data"] = "false"
    sp.write_text(json.dumps(str_false), encoding="utf-8")
    pred_sf = PD._load_grand_main_stack_snapshot(tmp_path)
    assert pred_sf["real_historical_market_data"] is False
    ars_sf = AD._load_grand_main_stack_payload(tmp_path)
    assert ars_sf["real_historical_market_data"] is False
    w19_preds = PD._build_wave19_grand_predictions(pred_sf, "2026-11-23T09:00:00Z")
    for wp in w19_preds:
        assert "Real PC" not in wp["horizon"]
        assert "Offline Preview" in wp["horizon"]

