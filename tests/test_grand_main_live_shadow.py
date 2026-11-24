"""Institutional safety & fail-closed tests for Wave 19 Grand Main Live Shadow Bridge."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest

from apex.fund import apex_grand_combined_main_stack as gm
from apex.fund import grand_main_live_shadow as shadow


def _seed_fresh_live_dirs(
    root: Path,
    mtime: float,
    bar_iso: str = "2026-11-23T08:00:00Z",
    d1_iso: str | None = None,
) -> None:
    d1_bar = d1_iso if d1_iso is not None else ("2026-11-22T00:00:00Z" if bar_iso.startswith("2026-11-23") else bar_iso)
    for rel, row in (
        ("data/hl/live/d1/BTC.csv", f"open_time,close\n{d1_bar},91000.0\n"),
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
    #    (Persist cleanly in an isolated root so ledger + content integrity pass while testing strict bool parsing!)
    sf_root = tmp_path / "str_false_root"
    str_false = dict(summary)
    str_false["live_order_capable"] = False
    str_false["real_historical_market_data"] = "false"
    str_false["summary_sha256"] = gm.compute_grand_summary_content_sha256(str_false)
    gm.persist_grand_main_artifacts(sf_root, str_false)
    pred_sf = PD._load_grand_main_stack_snapshot(sf_root)
    assert pred_sf["present"] is True
    assert pred_sf["real_historical_market_data"] is False
    ars_sf = AD._load_grand_main_stack_payload(sf_root)
    assert ars_sf["available"] is True
    assert ars_sf["real_historical_market_data"] is False
    w19_preds = PD._build_wave19_grand_predictions(pred_sf, "2026-11-23T09:00:00Z")
    for wp in w19_preds:
        assert "Real PC" not in wp["horizon"]
        assert "Offline Preview" in wp["horizon"]


def test_codex_round4_strict_close_parquet_open_time_enforce_false_and_ledger_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing Codex Round-4 HIGH #1 (strict 0s bar close, Parquet open_time vs index, enforce_freshness=False) & MEDIUM #2 (ledger provenance)."""
    from datetime import date, datetime, timedelta, timezone
    import pandas as pd

    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    # 1. HIGH #1a: 4 seconds BEFORE UTC midnight close (2026-11-23T23:59:56Z) -> D1 CSV AND panel MUST BOTH FAIL CLOSED!
    now_4s_before = datetime(2026, 11, 23, 23, 59, 56, tzinfo=timezone.utc).timestamp()
    d1_csv = tmp_path / "data" / "hl" / "live" / "d1" / "BTC.csv"
    d1_csv.parent.mkdir(parents=True, exist_ok=True)
    d1_csv.write_text("open_time,close\n2026-11-23T00:00:00Z,91000.0\n", encoding="utf-8")
    os.utime(d1_csv, (now_4s_before - 60.0, now_4s_before - 60.0))
    f_csv = tmp_path / "data" / "hl" / "live" / "funding" / "BTC.csv"
    f_csv.parent.mkdir(parents=True, exist_ok=True)
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T23:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_4s_before - 60.0, now_4s_before - 60.0))

    fr_4s = shadow.check_live_data_freshness(tmp_path, now_ts=now_4s_before)
    assert fr_4s["passed"] is False
    assert fr_4s["feeds"]["hl_live_d1"]["reason"] == "future_or_unclosed_bar_timestamp"

    base_p = gm.build_grand_fixture_panel(n_days=140, seed=41)
    dates_nov23 = tuple((date(2026, 11, 23) - timedelta(days=139 - i)).isoformat() for i in range(140))
    panel_nov23 = gm.GrandMarketPanel(
        dates=dates_nov23,
        sleeves=base_p.sleeves,
        btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close,
        source_label=base_p.source_label,
    )
    # Even if CSVs are closed (2026-11-22), panel with 2026-11-23 at 23:59:56Z MUST fail closed!
    d1_csv.write_text("open_time,close\n2026-11-22T00:00:00Z,91000.0\n", encoding="utf-8")
    os.utime(d1_csv, (now_4s_before - 60.0, now_4s_before - 60.0))
    r_4s = shadow.run_grand_main_forward_tick(tmp_path, panel=panel_nov23, now_ts=now_4s_before, dry_run=True)
    assert r_4s["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_4s["all_exchanges_target_weights"] == {}

    # 2. HIGH #1b: Parquet with datetime index 08:00Z AND open_time=2026-11-23T00:00:00Z MUST fail closed at 09:00Z!
    now_09 = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    d1_csv.unlink()
    d1_pq = tmp_path / "data" / "hl" / "live" / "d1" / "BTC.parquet"
    df_pq = pd.DataFrame(
        {"open_time": [pd.Timestamp("2026-11-23T00:00:00Z")], "close": [91000.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-11-23T08:00:00Z")]),
    )
    df_pq.to_parquet(d1_pq)
    os.utime(d1_pq, (now_09 - 600.0, now_09 - 600.0))
    os.utime(f_csv, (now_09 - 600.0, now_09 - 600.0))
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T08:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_09 - 600.0, now_09 - 600.0))
    fr_pq = shadow.check_live_data_freshness(tmp_path, now_ts=now_09)
    assert fr_pq["passed"] is False
    assert fr_pq["feeds"]["hl_live_d1"]["reason"] == "future_or_unclosed_bar_timestamp"
    d1_pq.unlink()

    # 3. HIGH #1c: Calling enabled bridge with enforce_freshness=False on real-labelled disk loader with future row MUST STILL FAIL CLOSED!
    real_like_future = gm.GrandMarketPanel(
        dates=dates_nov23,
        sleeves=base_p.sleeves,
        btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close,
        source_label="real_pc_grand_all_waves_parquets",
    )
    monkeypatch.setattr(gm, "load_grand_main_real_panel_from_disk", lambda root: real_like_future)
    r_enf_false = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False)
    assert r_enf_false["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_enf_false["wrote_files"] is False
    assert r_enf_false["all_exchanges_target_weights"] == {}

    # 4. MEDIUM #2: Forward ledger entries MUST hash provenance_tier, status & real_historical_market_data!
    dates_nov22 = tuple((date(2026, 11, 22) - timedelta(days=139 - i)).isoformat() for i in range(140))
    fix_p = gm.GrandMarketPanel(
        dates=dates_nov22, sleeves=base_p.sleeves, btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close, source_label="deterministic_grand_fixture",
    )
    real_p = gm.GrandMarketPanel(
        dates=dates_nov22, sleeves=base_p.sleeves, btc_returns=base_p.btc_returns,
        btc_close=base_p.btc_close, source_label="real_pc_grand_all_waves_parquets",
    )
    dir_fix = tmp_path / "state" / "paper" / "prov_fix"
    dir_real = tmp_path / "state" / "paper" / "prov_real"
    for d in (dir_fix, dir_real):
        d.mkdir(parents=True, exist_ok=True)
        (d / "ENABLED").write_text("enabled\n", encoding="utf-8")
    monkeypatch.setattr(gm, "load_grand_main_real_panel_from_disk", lambda root: real_p)
    d1_csv.write_text("open_time,close\n2026-11-22T00:00:00Z,91000.0\n", encoding="utf-8")
    os.utime(d1_csv, (now_09 - 600.0, now_09 - 600.0))
    shadow.run_grand_main_forward_tick(tmp_path, panel=fix_p, subdir="state/paper/prov_fix", now_ts=now_09, enforce_freshness=False, allow_fixture_write=True)
    shadow.run_grand_main_forward_tick(tmp_path, panel=None, subdir="state/paper/prov_real", now_ts=now_09, enforce_freshness=False)
    e_fix = json.loads((dir_fix / "forward_shadow_ledger.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    e_real = json.loads((dir_real / "forward_shadow_ledger.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert e_fix["provenance_tier"] == "OFFLINE_FIXTURE_SHADOW_TEST"
    assert e_fix["status"] == "FIXTURE_TEST_TICK"
    assert e_fix["real_historical_market_data"] is False
    assert e_real["provenance_tier"] == "LIVE_FORWARD_ON_DISK_SHADOW"
    assert e_real["status"] == "ACTIVE_FORWARD_SHADOW_TICK"
    assert e_real["real_historical_market_data"] is True
    assert e_fix["entry_sha256"] != e_real["entry_sha256"]

    # 5. HIGH #5: Forward shadow subprocess hard-exit (os._exit(97)) right after forward_shadow_latest.json replacement
    #    leaves snapshot == ledger head AND zero stuck lock on retry!
    import subprocess
    import sys

    fwd_crash_dir = tmp_path / "state" / "paper" / "fwd_crash"
    fwd_crash_dir.mkdir(parents=True, exist_ok=True)
    (fwd_crash_dir / "ENABLED").write_text("enabled\n", encoding="utf-8")
    fwd_script = "\n".join([
        "import os",
        "from datetime import date, datetime, timedelta, timezone",
        "from pathlib import Path",
        "from apex.fund import apex_grand_combined_main_stack as gm, grand_main_live_shadow as sh",
        "real_atomic = sh._atomic_write_text",
        "def _exit_after_latest(p, txt):",
        "    real_atomic(p, txt)",
        "    if p.name == 'forward_shadow_latest.json':",
        "        os._exit(97)",
        "sh._atomic_write_text = _exit_after_latest",
        "bp = gm.build_grand_fixture_panel(n_days=140, seed=81)",
        "ds = tuple((date(2026, 11, 22) - timedelta(days=139 - i)).isoformat() for i in range(140))",
        "fp = gm.GrandMarketPanel(dates=ds, sleeves=bp.sleeves, btc_returns=bp.btc_returns, btc_close=bp.btc_close, source_label='deterministic_grand_fixture')",
        "now0 = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()",
        f"sh.run_grand_main_forward_tick(Path(r'{tmp_path}'), panel=fp, subdir='state/paper/fwd_crash', now_ts=now0, enforce_freshness=False, allow_fixture_write=True)",
    ])
    p_fwd = subprocess.run([sys.executable, "-X", "specialize=0", "-c", fwd_script], capture_output=True)
    assert p_fwd.returncode == 97, p_fwd.stderr.decode("utf-8", errors="ignore")
    v_fwd = shadow.verify_forward_shadow_ledger(fwd_crash_dir / "forward_shadow_ledger.jsonl")
    assert v_fwd["valid"] is True and v_fwd["entries"] == 1
    lat_doc = json.loads((fwd_crash_dir / "forward_shadow_latest.json").read_text(encoding="utf-8"))
    assert lat_doc["ledger_verification"]["head_sha256"] == v_fwd["head_sha256"]
    # Retry immediately succeeds without lock timeout!
    r_retry = shadow.run_grand_main_forward_tick(
        tmp_path, panel=fix_p, subdir="state/paper/fwd_crash", now_ts=now_09 + 60.0, enforce_freshness=False, allow_fixture_write=True
    )
    assert r_retry["wrote_files"] is True
    assert r_retry["ledger_verification"]["entries"] == 2


def test_codex_round5_quoted_csv_and_disk_loader_unclosed_open_time_parquet(tmp_path: Path) -> None:
    """Targeted regressions closing Codex Round-5 HIGH #1 (quoted CSV open_time, BTC parquet index=Nov22 + open_time=Nov23T00:00Z with newer ETH.csv, both enforce_freshness=True & False)."""
    from datetime import datetime, timezone
    import pandas as pd

    now_4s = datetime(2026, 11, 23, 23, 59, 56, tzinfo=timezone.utc).timestamp()
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    # 1. Quoted CSV open_time MUST be unquoted via csv.reader and rejected as unclosed!
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    d1_dir.mkdir(parents=True, exist_ok=True)
    f_dir.mkdir(parents=True, exist_ok=True)
    q_csv = d1_dir / "BTC.csv"
    q_csv.write_text('open_time,timestamp,close\n"2026-11-23T00:00:00Z",2026-11-23T08:00:00Z,91000\n', encoding="utf-8")
    os.utime(q_csv, (now_4s - 60.0, now_4s - 60.0))
    f_csv = f_dir / "BTC.csv"
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T23:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_4s - 60.0, now_4s - 60.0))
    fr_q = shadow.check_live_data_freshness(tmp_path, now_ts=now_4s)
    assert fr_q["passed"] is False
    assert fr_q["feeds"]["hl_live_d1"]["reason"] == "future_or_unclosed_bar_timestamp"
    q_csv.unlink()

    # 2. Real BTC D1 Parquet with index=2026-11-22 AND open_time=2026-11-23T00:00:00Z + newer valid ETH.csv:
    #    MUST fail closed under BOTH enforce_freshness=True AND enforce_freshness=False!
    idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    open_times = [pd.Timestamp(d, tz="UTC") for d in idx]
    open_times[-1] = pd.Timestamp("2026-11-23T00:00:00Z")
    px = [60_000.0 + i * 50.0 for i in range(len(idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pd.DataFrame({"open_time": open_times, "c": px, "v": [1e6] * len(idx)}, index=idx).to_parquet(btc_pq)
    os.utime(btc_pq, (now_4s - 300.0, now_4s - 300.0))
    # Newer valid closed ETH.csv so ETH.csv has the newest mtime in data/hl/live/d1!
    eth_csv = d1_dir / "ETH.csv"
    eth_csv.write_text("open_time,close\n2026-11-22T00:00:00Z,3200.0\n", encoding="utf-8")
    os.utime(eth_csv, (now_4s - 10.0, now_4s - 10.0))

    # 2a. Freshness enabled MUST catch unclosed BTC.parquet even behind newer ETH.csv!
    fr_eth_newer = shadow.check_live_data_freshness(tmp_path, now_ts=now_4s)
    assert fr_eth_newer["passed"] is False
    assert fr_eth_newer["feeds"]["hl_live_d1"]["reason"] == "future_or_unclosed_bar_timestamp"

    # 2b. Freshness disabled on real disk loader MUST ALSO detect has_unclosed_source_bar and fail closed!
    r_off = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_4s, enforce_freshness=False)
    assert r_off["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_off["wrote_files"] is False
    assert r_off["all_exchanges_target_weights"] == {}


def test_codex_round6_epoch_ms_out_of_order_eth_unclosed_hl_cutoff_and_fwd_rollback_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing Codex Round-6 HIGH #1 (epoch-ms, out-of-order row, unclosed ETH), HIGH #2 (HL forward cutoff isolation), & HIGH #3 (forward failed rollback WAL)."""
    from datetime import date, datetime, timedelta, timezone
    import pandas as pd

    now_4s = datetime(2026, 11, 23, 23, 59, 56, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    d1_dir.mkdir(parents=True, exist_ok=True)
    f_dir.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")
    f_csv = f_dir / "BTC.csv"
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T23:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_4s - 60.0, now_4s - 60.0))

    # 1. HIGH #1a: Epoch-ms open_time=1795392000000 (Nov 23 midnight UTC) placed BEFORE a valid final Nov 22 row!
    idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    ots_ms = [int(pd.Timestamp(d, tz="UTC").timestamp() * 1000) for d in idx]
    ots_ms[-2] = 1795392000000  # Unclosed Nov 23 midnight UTC in epoch ms, BEFORE valid final row!
    px = [60_000.0 + i * 50.0 for i in range(len(idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pd.DataFrame({"open_time": ots_ms, "c": px, "v": [1e6] * len(idx)}, index=idx).to_parquet(btc_pq)
    os.utime(btc_pq, (now_4s - 60.0, now_4s - 60.0))

    # Both freshness=True AND freshness=False MUST fail closed!
    fr_ms = shadow.check_live_data_freshness(tmp_path, now_ts=now_4s)
    assert fr_ms["passed"] is False
    assert fr_ms["feeds"]["hl_live_d1"]["reason"] == "future_or_unclosed_bar_timestamp"
    r_ms_off = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_4s, enforce_freshness=False, dry_run=True)
    assert r_ms_off["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 2. HIGH #1b: Valid BTC + ISO-timestamped unclosed ETH bar -> MUST fail closed even with enforce_freshness=False!
    ots_ok = [int(pd.Timestamp(d, tz="UTC").timestamp() * 1000) for d in idx]
    pd.DataFrame({"open_time": ots_ok, "c": px, "v": [1e6] * len(idx)}, index=idx).to_parquet(btc_pq)
    os.utime(btc_pq, (now_4s - 60.0, now_4s - 60.0))
    eth_idx = pd.date_range("2026-07-01", "2026-11-23", freq="D")
    eth_pq = d1_dir / "ETH.parquet"
    pd.DataFrame({"c": [3000.0 + i * 10.0 for i in range(len(eth_idx))], "v": [1e6] * len(eth_idx)}, index=eth_idx).to_parquet(eth_pq)
    os.utime(eth_pq, (now_4s - 120.0, now_4s - 120.0))
    r_eth_off = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_4s, enforce_freshness=False, dry_run=True)
    assert r_eth_off["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 3. HIGH #2: Blanking last 25 Binance BTC closes (with HL BTC missing last 25 & HL sleeves intact) MUST NOT change HL-only forward NAV!
    base_p = gm.build_grand_fixture_panel(n_days=140, seed=111)
    dates_may = tuple((date(2024, 5, 29) - timedelta(days=139 - i)).isoformat() for i in range(140))
    hl_btc_missing_tail = base_p.btc_returns[:-25] + (None,) * 25
    hl_btc_c_missing_tail = base_p.btc_close[:-25] + (None,) * 25
    p_bn_full = gm.GrandMarketPanel(
        dates=dates_may, sleeves=base_p.sleeves, btc_returns=base_p.btc_returns, btc_close=base_p.btc_close,
        hl_btc_returns=hl_btc_missing_tail, hl_btc_close=hl_btc_c_missing_tail, require_native_hl_btc=True,
        source_label="deterministic_grand_fixture",
    )
    p_bn_blank = gm.GrandMarketPanel(
        dates=dates_may, sleeves=base_p.sleeves, btc_returns=hl_btc_missing_tail, btc_close=hl_btc_c_missing_tail,
        hl_btc_returns=hl_btc_missing_tail, hl_btc_close=hl_btc_c_missing_tail, require_native_hl_btc=True,
        source_label="deterministic_grand_fixture",
    )
    now_may30 = datetime(2024, 5, 30, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    t1 = shadow.run_grand_main_forward_tick(tmp_path, panel=p_bn_full, now_ts=now_may30, enforce_freshness=False, dry_run=True)
    t2 = shadow.run_grand_main_forward_tick(tmp_path, panel=p_bn_blank, now_ts=now_may30, enforce_freshness=False, dry_run=True)
    assert t1["hl_only_snapshot"]["ending_nav_usd"] == t2["hl_only_snapshot"]["ending_nav_usd"]
    assert t1["hl_only_target_weights"] == t2["hl_only_target_weights"]

    # 4. HIGH #3: Forward writer failed rollback (snapshot fail + ledger restore fail) MUST preserve WAL so recovery heals snapshot!
    rb_dir = tmp_path / "state" / "paper" / "fwd_rb_wal"
    rb_dir.mkdir(parents=True, exist_ok=True)
    (rb_dir / "ENABLED").write_text("enabled\n", encoding="utf-8")
    r_a = shadow.run_grand_main_forward_tick(
        tmp_path, panel=p_bn_full, subdir="state/paper/fwd_rb_wal", now_ts=now_may30, enforce_freshness=False, allow_fixture_write=True
    )
    head_a = r_a["ledger_verification"]["head_sha256"]
    real_atomic = shadow._atomic_write_text
    ledg_n = {"n": 0}

    def _fail_fwd_snap_and_restore(p: Path, txt: str) -> None:
        if p.name == "forward_shadow_latest.json":
            raise OSError("injected_fwd_snap_fail")
        if p.name == "forward_shadow_ledger.jsonl":
            ledg_n["n"] += 1
            if ledg_n["n"] >= 2:
                raise OSError("injected_fwd_ledger_restore_fail")
        real_atomic(p, txt)

    monkeypatch.setattr(shadow, "_atomic_write_text", _fail_fwd_snap_and_restore)
    with pytest.raises(OSError, match="injected_fwd_snap_fail"):
        shadow.run_grand_main_forward_tick(
            tmp_path, panel=p_bn_full, subdir="state/paper/fwd_rb_wal", now_ts=now_may30 + 60.0, enforce_freshness=False, allow_fixture_write=True
        )
    assert (rb_dir / ".apex_pending_commit.json").exists()
    assert json.loads((rb_dir / "forward_shadow_latest.json").read_text(encoding="utf-8"))["ledger_verification"]["head_sha256"] == head_a
    ver_b = shadow.verify_forward_shadow_ledger(rb_dir / "forward_shadow_ledger.jsonl")
    assert ver_b["valid"] is True and ver_b["entries"] == 2 and ver_b["head_sha256"] != head_a

    monkeypatch.setattr(shadow, "_atomic_write_text", real_atomic)
    gm._recover_pending_commit(rb_dir, shadow.verify_forward_shadow_ledger)
    assert not (rb_dir / ".apex_pending_commit.json").exists()
    assert json.loads((rb_dir / "forward_shadow_latest.json").read_text(encoding="utf-8"))["ledger_verification"]["head_sha256"] == ver_b["head_sha256"]


def test_codex_round7_csv_jsonl_etf_nat_rangeindex_barclose_and_independent_hl_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing ALL four Codex Round-7 HIGH findings."""
    from datetime import date, datetime, timedelta, timezone
    import pandas as pd

    now_4s = datetime(2026, 11, 23, 23, 59, 56, tzinfo=timezone.utc).timestamp()
    now_09 = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    # Seed valid closed BTC parquet (with default RangeIndex + explicit midnight bar_close_ts_ms!) + funding
    btc_idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    # bar_close_ts_ms = 2026-11-23T00:00:00Z (1795392000000 ms) is ALREADY CLOSED at 09:00Z!
    close_ms = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp() * 1000) for d in btc_idx]
    btc_pq = d1_dir / "BTC.parquet"
    pd.DataFrame({"bar_close_ts_ms": close_ms, "c": [60_000.0 + i * 20.0 for i in range(len(btc_idx))], "v": [1e6] * len(btc_idx)}).to_parquet(btc_pq)
    os.utime(btc_pq, (now_09 - 600.0, now_09 - 600.0))
    f_csv = f_dir / "BTC.csv"
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T08:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_09 - 600.0, now_09 - 600.0))

    # 1. HIGH #1b: RangeIndex + explicit midnight bar_close_ts_ms MUST PASS as fresh at 09:00Z (not stale / not unclosed!)
    fr_ok = shadow.check_live_data_freshness(tmp_path, now_ts=now_09)
    assert fr_ok["passed"] is True, fr_ok

    # 2. HIGH #1b: Parquet open_time=[unclosed, NaT, valid] in older ETH.parquet MUST fail freshness even behind newer BTC!
    eth_pq = d1_dir / "ETH.parquet"
    pd.DataFrame(
        {"open_time": [pd.Timestamp("2026-11-23T00:00:00Z"), pd.NaT, pd.Timestamp("2026-11-22T00:00:00Z")], "c": [3000.0, 3010.0, 3020.0]}
    ).to_parquet(eth_pq)
    os.utime(eth_pq, (now_09 - 1200.0, now_09 - 1200.0))
    fr_nat = shadow.check_live_data_freshness(tmp_path, now_ts=now_09)
    assert fr_nat["passed"] is False
    assert fr_nat["feeds"]["hl_live_d1"]["reason"] == "future_or_unclosed_bar_timestamp"
    eth_pq.unlink()

    # 3. HIGH #1a: Unclosed row in optional data/etf_live MUST fail freshness=True!
    spy_csv = etf_dir / "SPY.csv"
    spy_csv.write_text("open_time,close\n2026-11-23T00:00:00Z,590.0\n", encoding="utf-8")
    os.utime(spy_csv, (now_09 - 300.0, now_09 - 300.0))
    fr_etf = shadow.check_live_data_freshness(tmp_path, now_ts=now_09)
    assert fr_etf["passed"] is False
    spy_csv.unlink()

    # 4. HIGH #1a: Unclosed SOL.csv / SOL.jsonl with enforce_freshness=False on disk-backed tick MUST fail closed!
    sol_csv = d1_dir / "SOL.csv"
    sol_csv.write_text("open_time,close\n2026-11-23T00:00:00Z,210.0\n2026-11-22T00:00:00Z,205.0\n", encoding="utf-8")
    os.utime(sol_csv, (now_4s - 100.0, now_4s - 100.0))
    r_sol_csv = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_4s, enforce_freshness=False, dry_run=True)
    assert r_sol_csv["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    sol_csv.unlink()

    sol_jl = d1_dir / "SOL.jsonl"
    sol_jl.write_text('{"open_time":"2026-11-23T00:00:00Z","c":210.0}\n{"open_time":"2026-11-22T00:00:00Z","c":205.0}\n', encoding="utf-8")
    os.utime(sol_jl, (now_4s - 100.0, now_4s - 100.0))
    r_sol_jl = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_4s, enforce_freshness=False, dry_run=True)
    assert r_sol_jl["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    sol_jl.unlink()

    # 5. HIGH #2: With enforce_freshness=True, blanking last 25 Binance BTC (while HL sleeves intact) MUST preserve HL-only snapshot!
    base_p = gm.build_grand_fixture_panel(n_days=140, seed=131)
    dates_nov22 = tuple((date(2026, 11, 22) - timedelta(days=139 - i)).isoformat() for i in range(140))
    hl_miss = base_p.btc_returns[:-25] + (None,) * 25
    hl_miss_c = base_p.btc_close[:-25] + (None,) * 25
    p_full = gm.GrandMarketPanel(
        dates=dates_nov22, sleeves=base_p.sleeves, btc_returns=base_p.btc_returns, btc_close=base_p.btc_close,
        hl_btc_returns=hl_miss, hl_btc_close=hl_miss_c, require_native_hl_btc=True, source_label="deterministic_grand_fixture",
    )
    p_blank = gm.GrandMarketPanel(
        dates=dates_nov22, sleeves=base_p.sleeves, btc_returns=hl_miss, btc_close=hl_miss_c,
        hl_btc_returns=hl_miss, hl_btc_close=hl_miss_c, require_native_hl_btc=True, source_label="deterministic_grand_fixture",
    )
    t_full = shadow.run_grand_main_forward_tick(tmp_path, panel=p_full, now_ts=now_09, enforce_freshness=True, dry_run=True)
    t_blank = shadow.run_grand_main_forward_tick(tmp_path, panel=p_blank, now_ts=now_09, enforce_freshness=True, dry_run=True)
    assert t_full["status"] == "DRY_RUN_PREVIEW" and t_blank["status"] == "DRY_RUN_PREVIEW"
    assert t_full["hl_only_snapshot"]["ending_nav_usd"] == t_blank["hl_only_snapshot"]["ending_nav_usd"]
    assert t_full["hl_only_target_weights"] == t_blank["hl_only_target_weights"]
    assert t_blank["all_exchanges_target_weights"] == {}

    # 6. HIGH #2b: 29 observed HL bars on a 70-day panel MUST NOT pass all 70 dates into hl_sim!
    base_70 = gm.build_grand_fixture_panel(n_days=70, seed=137)
    sl_29 = tuple(
        gm.GrandSleeveSeries(**{
            **sl.__dict__,
            "daily_returns": (sl.daily_returns[:29] + (None,) * 41) if sl.hl_only_eligible else sl.daily_returns,
        })
        for sl in base_70.sleeves
    )
    p_29 = gm.GrandMarketPanel(
        dates=base_70.dates, sleeves=sl_29, btc_returns=base_70.btc_returns, btc_close=base_70.btc_close,
        hl_btc_returns=base_70.btc_returns[:29] + (None,) * 41, hl_btc_close=base_70.btc_close[:29] + (None,) * 41,
        require_native_hl_btc=True, source_label="deterministic_grand_fixture",
    )
    t_29 = shadow.run_grand_main_forward_tick(tmp_path, panel=p_29, now_ts=now_09, enforce_freshness=False, dry_run=True)
    assert t_29["hl_only_target_weights"] == {}
    assert t_29["hl_only_snapshot"]["regime"] == "FAIL_CLOSED_INSUFFICIENT_OR_STALE_DATA"


def test_codex_round8_exhaustive_scan_malformed_jsonl_trailing_nat_close_label_and_actual_bar_count(
    tmp_path: Path,
) -> None:
    """Targeted regressions closing ALL four Codex Round-8 HIGH findings."""
    from datetime import date, datetime, timedelta, timezone
    import pandas as pd

    now_09 = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    # Seed valid BTC & funding
    btc_idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    close_ms = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp() * 1000) for d in btc_idx]
    btc_px = [1000.0 + float(i) for i in range(len(btc_idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pd.DataFrame({"bar_close_ts_ms": close_ms, "c": btc_px, "v": [1e6] * len(btc_idx)}).to_parquet(btc_pq)
    os.utime(btc_pq, (now_09 - 600.0, now_09 - 600.0))
    f_csv = f_dir / "BTC.csv"
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T08:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_09 - 600.0, now_09 - 600.0))

    # 1. HIGH #3: Explicit midnight close bar_close_ts_ms=2026-11-23T00:00Z MUST retain newest BTC close (1144.0) on 2026-11-22!
    #    AND date-only ISO value "2026-11-23" in explicit bar_close_ts_ms column MUST pass at 09:00Z (no +24h shift)!
    p_loaded = gm.load_grand_main_real_panel_from_disk(tmp_path, start_date="2026-07-01", now_ts=now_09)
    assert p_loaded.dates[-1] == "2026-11-22"
    assert p_loaded.btc_close[-1] == btc_px[-1]
    assert p_loaded.hl_btc_close[-1] == btc_px[-1]
    close_iso_csv = etf_dir / "CLOSE_ISO.csv"
    close_iso_csv.write_text("bar_close_ts_ms,close\n2026-11-23,590.0\n", encoding="utf-8")
    os.utime(close_iso_csv, (now_09 - 600.0, now_09 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is True
    close_iso_csv.unlink()

    # 2. HIGH #1: Unclosed SPY.csv behind 26 newer valid ETF CSVs MUST STILL FAIL CLOSED under both freshness settings!
    spy_csv = etf_dir / "SPY.csv"
    spy_csv.write_text("open_time,close\n2026-11-23T00:00:00Z,590.0\n", encoding="utf-8")
    os.utime(spy_csv, (now_09 - 900.0, now_09 - 900.0))
    for i in range(26):
        ep = etf_dir / f"ETF_{i:02d}.csv"
        ep.write_text("open_time,close\n2026-11-22T00:00:00Z,100.0\n", encoding="utf-8")
        os.utime(ep, (now_09 - 60.0 + i, now_09 - 60.0 + i))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    r_etf_off = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)
    assert r_etf_off["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    spy_csv.unlink()
    for i in range(26):
        (etf_dir / f"ETF_{i:02d}.csv").unlink()

    # 3. HIGH #2a: Malformed JSONL middle line MUST NOT discard unclosed timestamp on line 1!
    sol_jl = d1_dir / "SOL.jsonl"
    sol_jl.write_text('{"open_time":"2026-11-23T00:00:00Z","c":210.0}\n{MALFORMED_JSON\n{"open_time":"2026-11-22T00:00:00Z","c":205.0}\n', encoding="utf-8")
    os.utime(sol_jl, (now_09 - 600.0, now_09 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    r_jl_off = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)
    assert r_jl_off["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    sol_jl.unlink()

    # 4. HIGH #2b: Optional Parquet with open_time=[unclosed, valid, NaT] (trailing NaT!) MUST STILL FAIL CLOSED!
    opt_pq = etf_dir / "OPT_NAT.parquet"
    pd.DataFrame(
        {"open_time": [pd.Timestamp("2026-11-23T00:00:00Z"), pd.Timestamp("2026-11-22T00:00:00Z"), pd.NaT], "c": [1.0, 2.0, 3.0]}
    ).to_parquet(opt_pq)
    os.utime(opt_pq, (now_09 - 600.0, now_09 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    r_nat_off = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)
    assert r_nat_off["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    opt_pq.unlink()

    # 5. HIGH #4: 41 leading None + 29 trailing populated HL bars on 70-date panel -> actual count 29 < 30 -> FAIL CLOSED!
    base_70 = gm.build_grand_fixture_panel(n_days=70, seed=149)
    dates_70 = tuple((date(2026, 11, 22) - timedelta(days=69 - i)).isoformat() for i in range(70))
    sl_lead_none = tuple(
        gm.GrandSleeveSeries(**{
            **sl.__dict__,
            "daily_returns": ((None,) * 41 + sl.daily_returns[41:]) if sl.hl_only_eligible else sl.daily_returns,
        })
        for sl in base_70.sleeves
    )
    p_lead = gm.GrandMarketPanel(
        dates=dates_70, sleeves=sl_lead_none, btc_returns=base_70.btc_returns, btc_close=base_70.btc_close,
        hl_btc_returns=(None,) * 41 + base_70.btc_returns[41:], hl_btc_close=(None,) * 41 + base_70.btc_close[41:],
        require_native_hl_btc=True, source_label="deterministic_grand_fixture",
    )
    t_lead = shadow.run_grand_main_forward_tick(tmp_path, panel=p_lead, now_ts=now_09, enforce_freshness=True, dry_run=True)
    assert t_lead["hl_only_target_weights"] == {}
    assert t_lead["hl_only_snapshot"]["regime"] == "FAIL_CLOSED_INSUFFICIENT_OR_STALE_DATA"


def test_codex_round9_overflow_epoch_bom_etf_d1_and_sep_eligible_observation_count(tmp_path: Path) -> None:
    """Targeted regressions closing ALL three Codex Round-9 HIGH findings."""
    from datetime import date, datetime, timedelta, timezone
    import pandas as pd

    now_09 = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    close_ms = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp() * 1000) for d in btc_idx]
    btc_pq = d1_dir / "BTC.parquet"
    pd.DataFrame({"bar_close_ts_ms": close_ms, "c": [1000.0 + i for i in range(len(btc_idx))], "v": [1e6] * len(btc_idx)}).to_parquet(btc_pq)
    os.utime(btc_pq, (now_09 - 10.0, now_09 - 10.0))
    f_csv = f_dir / "BTC.csv"
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T08:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_09 - 10.0, now_09 - 10.0))

    # 1. HIGH #1: 1e100 overflow epoch on middle JSONL line MUST NOT discard unclosed line 1!
    sol_jl = d1_dir / "SOL.jsonl"
    sol_jl.write_text(
        '{"open_time":"2026-11-23T00:00Z","c":210.0}\n{"open_time":1e100,"c":208.0}\n{"open_time":"2026-11-22T00:00Z","c":205.0}\n',
        encoding="utf-8",
    )
    os.utime(sol_jl, (now_09 - 600.0, now_09 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    sol_jl.unlink()

    # 2. HIGH #2: UTF-8 BOM before open_time in SPY.csv AND time header in SPY_D1.csv MUST BOTH fail closed!
    for i in range(28):
        ep = etf_dir / f"ETF_{i:02d}.csv"
        ep.write_text("open_time,close\n2026-11-22T00:00:00Z,100.0\n", encoding="utf-8")
        os.utime(ep, (now_09 - 60.0 + i, now_09 - 60.0 + i))

    bom_csv = etf_dir / "SPY.csv"
    bom_csv.write_bytes("\ufeffopen_time,close\n2026-11-23T00:00:00Z,590.0\n".encode("utf-8"))
    os.utime(bom_csv, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    bom_csv.unlink()

    d1_etf = etf_dir / "SPY_D1.csv"
    d1_etf.write_text("time,close\n2026-11-23T00:00:00Z,590.0\n", encoding="utf-8")
    os.utime(d1_etf, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    d1_etf.unlink()

    # 3. HIGH #3: HL-only sleeve (all_exchanges_eligible=False) MUST NOT satisfy All-Exchanges 30-bar minimum!
    #    AND failure diagnostic MUST report actual observed count (29), NOT calendar index (70)!
    dates_70 = tuple((date(2026, 11, 22) - timedelta(days=69 - i)).isoformat() for i in range(70))
    btc_30 = (None,) * 40 + tuple(0.002 for _ in range(30))
    sep_29 = (None,) * 41 + tuple(0.004 if (i % 2 == 0) else 0.008 for i in range(29))
    hl_only_1 = (None,) * 40 + (0.005,) + (None,) * 29
    sl_sep = gm.GrandSleeveSeries(
        sleeve_id="sep_29_bars", label="Sep 29", engine_id="test_s", wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV", hl_only_eligible=False, all_exchanges_eligible=True, daily_returns=sep_29,
    )
    sl_hl = gm.GrandSleeveSeries(
        sleeve_id="hl_only_fill_missing", label="HL Only Fill", engine_id="test_h", wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV", hl_only_eligible=True, all_exchanges_eligible=False, daily_returns=hl_only_1,
    )
    p_cross = gm.GrandMarketPanel(
        dates=dates_70, sleeves=(sl_sep, sl_hl), btc_returns=btc_30, btc_close=(),
        hl_btc_returns=(None,) * 70, hl_btc_close=(), require_native_hl_btc=True,
        source_label="deterministic_grand_fixture",
    )
    r_cross = shadow.run_grand_main_forward_tick(tmp_path, panel=p_cross, now_ts=now_09, enforce_freshness=False, dry_run=True)
    assert r_cross["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_cross["all_exchanges_target_weights"] == {}
    assert r_cross["freshness"]["sep_observed_bars"] == 29
    assert r_cross["freshness"]["hl_observed_bars"] == 1


def test_codex_round10_multiline_csv_and_invalid_utf8_jsonl_byte(tmp_path: Path) -> None:
    """Targeted regressions closing both Codex Round-10 HIGH findings."""
    from datetime import datetime, timezone
    import pandas as pd

    now_09 = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    close_ms = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp() * 1000) for d in btc_idx]
    btc_pq = d1_dir / "BTC.parquet"
    pd.DataFrame({"bar_close_ts_ms": close_ms, "c": [1000.0 + i for i in range(len(btc_idx))], "v": [1e6] * len(btc_idx)}).to_parquet(btc_pq)
    os.utime(btc_pq, (now_09 - 10.0, now_09 - 10.0))
    f_csv = f_dir / "BTC.csv"
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T08:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_09 - 10.0, now_09 - 10.0))
    for i in range(28):
        ep = etf_dir / f"ETF_{i:02d}.csv"
        ep.write_text("open_time,close\n2026-11-22T00:00:00Z,100.0\n", encoding="utf-8")
        os.utime(ep, (now_09 - 60.0 + i, now_09 - 60.0 + i))

    # 1. HIGH #1: Multiline quoted CSV field in SPY_D1.csv MUST parse via streaming csv.reader & fail closed!
    ml_csv = etf_dir / "SPY_D1.csv"
    ml_csv.write_bytes(b'note,time,close\r\n"line 1\r\nline 2,with comma",2026-11-23T00:00Z,590\r\nplain,2026-11-22T00:00Z,580\r\n')
    os.utime(ml_csv, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    ml_csv.unlink()

    # 2. HIGH #2: Invalid UTF-8 byte (0xff) on line 2 of SOL.jsonl MUST NOT discard unclosed line 1!
    sol_jl = d1_dir / "SOL.jsonl"
    sol_jl.write_bytes(b'{"open_time":"2026-11-23T00:00Z","c":210.0}\n{"note":"\xff"}\n{"open_time":"2026-11-22T00:00Z","c":205.0}\n')
    os.utime(sol_jl, (now_09 - 600.0, now_09 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    sol_jl.unlink()

    # 3. Round-11 HIGH: Oversized CSV field (131,073 chars > csv default limit!) & NUL byte MUST NOT hide a later unclosed row!
    big_csv = etf_dir / "SPY_D1.csv"
    big_note = "x" * 131_073
    big_csv.write_text(
        f'note,time,close\nclosed1,2026-11-22T00:00Z,580\n"{big_note}",2026-11-22T00:00Z,581\nplain,2026-11-23T00:00Z,590\n',
        encoding="utf-8",
    )
    os.utime(big_csv, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    big_csv.unlink()

    nul_csv = etf_dir / "SPY_D1.csv"
    nul_csv.write_bytes(b"note,time,close\nclosed1,2026-11-22T00:00Z,580\nbad\x00row,2026-11-22T00:00Z,581\nplain,2026-11-23T00:00Z,590\n")
    os.utime(nul_csv, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    nul_csv.unlink()

    # 4. Round-12 HIGH: Unterminated CSV quote absorbing later lines AND strict csv.Error + comma-shifted later row MUST BOTH fail closed!
    unterm_csv = etf_dir / "SPY_D1.csv"
    unterm_csv.write_text('note,time,close\nclosed1,2026-11-22T00:00Z,580\n"bad,2026-11-22T00:00Z,581\nplain,2026-11-23T00:00Z,590\n', encoding="utf-8")
    os.utime(unterm_csv, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    unterm_csv.unlink()

    shift_csv = etf_dir / "SPY_D1.csv"
    shift_csv.write_text('note,time,close\nclosed1,2026-11-22T00:00Z,580\n"bad"x,2026-11-22T00:00Z,581\n"later,note",2026-11-23T00:00Z,590\n', encoding="utf-8")
    os.utime(shift_csv, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    shift_csv.unlink()

    # 5. Round-13 HIGH: Balanced bare quotes, scientific/compact timestamps in malformed CSV, AND valid multi-col open_time+bar_close_ts_ms!
    bare_q = etf_dir / "SPY_D1.csv"
    bare_q.write_text('note,time,close\nclosed1,2026-11-22T00:00Z,580\nbad"note",extra,2026-11-23T00:00Z\n', encoding="utf-8")
    os.utime(bare_q, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    bare_q.unlink()

    sci_csv = etf_dir / "SPY_D1.csv"
    sci_csv.write_text('note,time,close\nclosed1,2026-11-22T00:00Z,580\n"bad"x,2026-11-22T00:00Z,581\n"later,note",1.795392e12,590\n', encoding="utf-8")
    os.utime(sci_csv, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    sci_csv.unlink()

    # Valid closed-only CSV with open_time BEFORE bar_close_ts_ms MUST PASS (zero header-order regression!)
    valid_both = etf_dir / "SPY_D1.csv"
    valid_both.write_text("note,open_time,bar_close_ts_ms,close\nok,2026-11-22T00:00Z,2026-11-23T00:00Z,580\n", encoding="utf-8")
    os.utime(valid_both, (now_09 - 900.0, now_09 - 900.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is True
    valid_both.unlink()


def test_codex_round14_ragged_empty_csv_strict_jsonl_parquet_checksum_and_zero_byte_files(tmp_path: Path) -> None:
    """Targeted regressions closing ALL three Codex Round-14 HIGH findings."""
    from datetime import datetime, timezone
    import struct
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    now_09 = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    close_ms = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp() * 1000) for d in btc_idx]
    btc_pq = d1_dir / "BTC.parquet"
    pd.DataFrame({"bar_close_ts_ms": close_ms, "c": [1000.0 + i for i in range(len(btc_idx))], "v": [1e6] * len(btc_idx)}).to_parquet(btc_pq)
    os.utime(btc_pq, (now_09 - 10.0, now_09 - 10.0))
    f_csv = f_dir / "BTC.csv"
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T08:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_09 - 10.0, now_09 - 10.0))
    for i in range(28):
        ep = etf_dir / f"ETF_{i:02d}.csv"
        ep.write_text("open_time,close\n2026-11-22T00:00:00Z,100.0\n", encoding="utf-8")
        os.utime(ep, (now_09 - 60.0 + i, now_09 - 60.0 + i))

    def _assert_both_fail_closed() -> None:
        assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is False
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=True, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_09, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 1. HIGH #1: Ragged CSV records with empty/whitespace fields (",\r\n" and "\"\",\" \"\r\n") MUST fail closed!
    for payload in (
        b"note,open_time,bar_close_ts_ms,close\r\nok,2026-11-22T00:00Z,2026-11-23T00:00Z,580\r\n,\r\n",
        b'note,open_time,bar_close_ts_ms,close\r\nok,2026-11-22T00:00Z,2026-11-23T00:00Z,580\r\n""," "\r\n',
        b"note,open_time,bar_close_ts_ms,close\r\nok,2026-11-22T00:00Z,2026-11-23T00:00Z,580\r\n,,,\r\n",
    ):
        p = etf_dir / "SPY_D1.csv"
        p.write_bytes(payload)
        os.utime(p, (now_09 - 900.0, now_09 - 900.0))
        _assert_both_fail_closed()
        p.unlink()

    # 2. HIGH #2: JSONL bare NaN, leading 0x0B byte, AND duplicate "open_time" key hiding unclosed bar MUST ALL fail closed!
    for payload in (
        b'{"open_time":"2026-11-22T00:00Z","c":NaN}\n',
        b'\x0b{"open_time":"2026-11-22T00:00Z","c":100.0}\n',
        b'{"open_time":"2026-11-23T00:00Z","open_time":"2026-11-22T00:00Z","c":100.0}\n',
    ):
        p = d1_dir / "SOL.jsonl"
        p.write_bytes(payload)
        os.utime(p, (now_09 - 900.0, now_09 - 900.0))
        _assert_both_fail_closed()
        p.unlink()

    # 3. HIGH #3a: Corrupted Parquet page CRC32 checksum MUST fail closed (page_checksum_verification=True)!
    bad_pq = d1_dir / "SOL.parquet"
    ts_orig = 1795478400000  # 2026-11-24T00:00Z
    ts_fake = 1795392000000  # 2026-11-23T00:00Z
    tbl = pa.table({"bar_close_ts_ms": pa.array([ts_orig], type=pa.int64()), "c": pa.array([100.0])})
    pq.write_table(tbl, bad_pq, compression="NONE", use_dictionary=False, write_statistics=False, write_page_checksum=True)
    raw = bad_pq.read_bytes()
    bad_pq.write_bytes(raw.replace(struct.pack("<q", ts_orig), struct.pack("<q", ts_fake), 1))
    os.utime(bad_pq, (now_09 - 900.0, now_09 - 900.0))
    _assert_both_fail_closed()
    bad_pq.unlink()

    # 4. HIGH #3b: Zero-byte .parquet (and .csv / .jsonl) alongside healthy feeds MUST fail closed!
    for zpath in (d1_dir / "EMPTY.parquet", etf_dir / "EMPTY.csv", d1_dir / "EMPTY.jsonl"):
        zpath.write_bytes(b"")
        os.utime(zpath, (now_09 - 900.0, now_09 - 900.0))
        _assert_both_fail_closed()
        zpath.unlink()

    # Control: healthy fixture still passes after cleanup!
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_09)["passed"] is True


def test_codex_round15_toctou_snapshot_hourly_cadence_null_row_core_freshness_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing ALL three Codex Round-15 blocking HIGHs + all confirmed gaps."""
    from datetime import datetime, timezone
    import struct
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    now_0915 = datetime(2026, 11, 23, 9, 15, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    lh_dir = tmp_path / "data" / "live_hl"
    etf_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, lh_dir, etf_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    close_ms = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp() * 1000) for d in btc_idx]
    closes = [1000.0 + float(i) for i in range(len(btc_idx))]
    closes[-1] = 1052.0
    btc_pq = d1_dir / "BTC.parquet"
    tbl_btc = pa.table({
        "bar_close_ts_ms": pa.array(close_ms, type=pa.int64()),
        "c": pa.array(closes, type=pa.float64()),
        "v": pa.array([1e6] * len(btc_idx), type=pa.float64()),
    })
    pq.write_table(tbl_btc, btc_pq, compression="NONE", use_dictionary=False, write_statistics=False, write_page_checksum=True)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    f_csv = f_dir / "BTC.csv"
    f_csv.write_text("timestamp,fundingRate\n2026-11-23T09:00:00Z,0.0001\n", encoding="utf-8")
    os.utime(f_csv, (now_0915 - 600.0, now_0915 - 600.0))

    def _assert_both_fail_closed() -> None:
        assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=False, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 1. Blocking HIGH #1 (TOCTOU): Replacing BTC.parquet with mutated-close bytes (1500.0, invalid CRC32)
    #    AFTER freshness scan returns MUST NEVER feed 1500.0 into the loader (exact validated 1052.0 snapshot used)!
    orig_btc_bytes = btc_pq.read_bytes()
    mutated_btc_bytes = orig_btc_bytes.replace(struct.pack("<d", 1052.0), struct.pack("<d", 1500.0), 1)
    assert mutated_btc_bytes != orig_btc_bytes
    seen_last_btc_close: list[float] = []
    real_check = shadow.check_live_data_freshness
    real_load = gm.load_grand_main_real_panel_from_disk

    def _swap_after_check(*args, **kwargs):
        res = real_check(*args, **kwargs)
        tmp_bad = d1_dir / "BTC.parquet.bad"
        tmp_bad.write_bytes(mutated_btc_bytes)
        os.replace(tmp_bad, btc_pq)
        return res

    def _spy_load(*args, **kwargs):
        p = real_load(*args, **kwargs)
        seen_last_btc_close.append(float(p.btc_close[-1]))
        return p

    monkeypatch.setattr(shadow, "check_live_data_freshness", _swap_after_check)
    monkeypatch.setattr(gm, "load_grand_main_real_panel_from_disk", _spy_load)
    for enf in (True, False):
        btc_pq.write_bytes(orig_btc_bytes)
        os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
        seen_last_btc_close.clear()
        shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=enf, dry_run=True)
        assert seen_last_btc_close == [1052.0], f"TOCTOU leak under enforce_freshness={enf}: {seen_last_btc_close}"

    # Direct loader call without snapshot on corrupted CRC32 bytes MUST ALSO fail closed!
    btc_pq.write_bytes(mutated_btc_bytes)
    p_corrupt = real_load(tmp_path, now_ts=now_0915)
    assert p_corrupt.has_unclosed_source_bar is True

    monkeypatch.setattr(shadow, "check_live_data_freshness", real_check)
    monkeypatch.setattr(gm, "load_grand_main_real_panel_from_disk", real_load)
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 2. Blocking HIGH #2: Still-open hourly candles (09:00 at 09:15 -> closes at 10:00!) & off-grid daily 01:00 MUST fail closed!
    eth_1h = lh_dir / "ETH_1h.parquet"
    pd.DataFrame({"close": [2000.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-11-23T09:00:00Z")])).to_parquet(eth_1h)
    os.utime(eth_1h, (now_0915 - 300.0, now_0915 - 300.0))
    _assert_both_fail_closed()
    eth_1h.unlink()

    eth_h1_csv = etf_dir / "ETHUSDT_H1.csv"
    eth_h1_csv.write_text("open_time,close\n2026-11-23T09:00:00Z,2000\n", encoding="utf-8")
    os.utime(eth_h1_csv, (now_0915 - 300.0, now_0915 - 300.0))
    _assert_both_fail_closed()
    eth_h1_csv.unlink()

    # Valid closed 08:00 hourly candle (closes at 09:00 <= 09:15) MUST pass!
    eth_h1_ok = etf_dir / "ETHUSDT_H1.csv"
    eth_h1_ok.write_text("open_time,close\n2026-11-23T08:00:00Z,2000\n", encoding="utf-8")
    os.utime(eth_h1_ok, (now_0915 - 300.0, now_0915 - 300.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is True
    eth_h1_ok.unlink()

    # Off-grid daily open_time (01:00 on current day OR past day) MUST fail closed!
    for off_iso in ("2026-11-23T01:00:00Z", "2026-11-22T01:00:00Z"):
        og = d1_dir / "SOL.csv"
        og.write_text(f"open_time,close\n{off_iso},210.0\n", encoding="utf-8")
        os.utime(og, (now_0915 - 300.0, now_0915 - 300.0))
        _assert_both_fail_closed()
        og.unlink()

    # 3. Blocking HIGH #3: Populated Parquet row with null bar_close_ts_ms MUST fail closed (both freshness & loader)!
    tbl_null = pa.table({
        "bar_close_ts_ms": pa.array(close_ms + [None], type=pa.int64()),
        "c": pa.array(closes + [999.0], type=pa.float64()),
        "v": pa.array([1e6] * (len(btc_idx) + 1), type=pa.float64()),
    })
    pq.write_table(tbl_null, btc_pq, write_page_checksum=True)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    _assert_both_fail_closed()
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 4. Gap A: Stale consumed BTC.parquet (49h old) MUST NOT borrow freshness from unrelated fresh SOL.csv!
    os.utime(btc_pq, (now_0915 - 49.0 * 3600.0, now_0915 - 49.0 * 3600.0))
    sol_fresh = d1_dir / "SOL.csv"
    sol_fresh.write_text("open_time,close\n2026-11-22T00:00:00Z,210.0\n", encoding="utf-8")
    os.utime(sol_fresh, (now_0915 - 60.0, now_0915 - 60.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=True)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    sol_fresh.unlink()
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 5. Gap B & C: Microsecond future epoch, non-monotonic CSV order, future arrival_ts_ms, and EOF bare CR JSONL MUST ALL fail closed!
    us_csv = d1_dir / "SOL.csv"
    us_csv.write_text("open_time,c\n1795478400000000,100\n", encoding="utf-8")
    os.utime(us_csv, (now_0915 - 900.0, now_0915 - 900.0))
    _assert_both_fail_closed()
    us_csv.unlink()

    nm_csv = d1_dir / "SOL.csv"
    nm_csv.write_text("open_time,c\n2026-11-22T00:00:00Z,101\n2026-11-21T00:00:00Z,100\n", encoding="utf-8")
    os.utime(nm_csv, (now_0915 - 900.0, now_0915 - 900.0))
    _assert_both_fail_closed()
    nm_csv.unlink()

    arr_jl = d1_dir / "SOL.jsonl"
    arr_jl.write_text('{"open_time":"2026-11-22T00:00:00Z","arrival_ts_ms":1795478400000,"c":100}\n', encoding="utf-8")
    os.utime(arr_jl, (now_0915 - 900.0, now_0915 - 900.0))
    _assert_both_fail_closed()
    arr_jl.unlink()

    cr_jl = d1_dir / "SOL.jsonl"
    cr_jl.write_bytes(b'{"open_time":"2026-11-22T00:00:00Z","c":100}\r')
    os.utime(cr_jl, (now_0915 - 900.0, now_0915 - 900.0))
    _assert_both_fail_closed()
    cr_jl.unlink()

    # Control: clean fixture passes again!
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is True


def test_codex_round16_top150_snapshot_all_file_freshness_ns_grid_null_index_late_arrival_and_truncated_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing ALL six Codex Round-16 HIGH findings."""
    from datetime import datetime, timezone
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    now_0915 = datetime(2026, 11, 23, 9, 15, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    for d in (d1_dir, f_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-07-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) * 3.0 for i in range(len(btc_idx))]
    closes[-1] = 1444.5203396
    btc_pq = d1_dir / "BTC.parquet"
    df_btc = pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)
    pq.write_table(pa.Table.from_pandas(df_btc), btc_pq, write_page_checksum=True)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 1. HIGH #1 (Top-150 TOCTOU): Atomically replacing BTC.parquet with a valid-checksum 1500.0 copy
    #    AFTER freshness returns MUST NOT alter Top-150 sleeve returns (both modes use validated 1444.5203396 bytes)!
    orig_btc_bytes = btc_pq.read_bytes()
    closes_1500 = list(closes)
    closes_1500[-1] = 1500.0
    btc_1500_tmp = d1_dir / "BTC_1500.tmp"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes_1500, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_1500_tmp,
        write_page_checksum=True,
    )
    swap_1500_bytes = btc_1500_tmp.read_bytes()
    btc_1500_tmp.unlink()

    baseline_t = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=True)
    assert baseline_t["status"] == "DRY_RUN_PREVIEW"

    real_check = shadow.check_live_data_freshness
    def _swap_valid_1500(*args, **kwargs):
        res = real_check(*args, **kwargs)
        p_tmp = d1_dir / "BTC.swap"
        p_tmp.write_bytes(swap_1500_bytes)
        os.replace(p_tmp, btc_pq)
        return res

    monkeypatch.setattr(shadow, "check_live_data_freshness", _swap_valid_1500)
    for enf in (True, False):
        btc_pq.write_bytes(orig_btc_bytes)
        os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
        t_sw = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=enf, dry_run=True)
        assert t_sw["hl_only_snapshot"]["ending_nav_usd"] == baseline_t["hl_only_snapshot"]["ending_nav_usd"]
        assert t_sw["all_exchanges_separate_snapshot"]["ending_nav_usd"] == baseline_t["all_exchanges_separate_snapshot"]["ending_nav_usd"]
        assert t_sw["all_exchanges_target_weights"] == baseline_t["all_exchanges_target_weights"]
    monkeypatch.setattr(shadow, "check_live_data_freshness", real_check)
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    def _assert_both_fail_closed() -> None:
        assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=False, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 2. HIGH #2: Disk-backed ticks MUST reject stale BTC (even enforce_freshness=False!), missing funding, AND stale non-core ATOM.parquet!
    os.utime(btc_pq, (now_0915 - 49.0 * 3600.0, now_0915 - 49.0 * 3600.0))
    sol_csv = d1_dir / "SOL.csv"
    sol_csv.write_text("open_time,close\n2026-11-22T00:00:00Z,210.0\n", encoding="utf-8")
    os.utime(sol_csv, (now_0915 - 60.0, now_0915 - 60.0))
    _assert_both_fail_closed()
    sol_csv.unlink()
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    atom_pq = d1_dir / "ATOM.parquet"
    atom_pq.write_bytes(orig_btc_bytes)
    os.utime(atom_pq, (now_0915 - 49.0 * 3600.0, now_0915 - 49.0 * 3600.0))
    _assert_both_fail_closed()
    atom_pq.unlink()

    f_bytes = f_pq.read_bytes()
    f_pq.unlink()
    _assert_both_fail_closed()
    f_pq.write_bytes(f_bytes)
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 3. HIGH #3: Off-grid bar_close_ts_ms (01:00:00Z) AND +100ns integer Parquet open_time MUST BOTH fail closed!
    close_ms = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp() * 1000) for d in btc_idx]
    close_ms_01 = list(close_ms)
    close_ms_01[-1] = int(pd.Timestamp("2026-11-23T01:00:00Z").timestamp() * 1000)
    pq.write_table(
        pa.table({"bar_close_ts_ms": pa.array(close_ms_01, type=pa.int64()), "c": pa.array(closes), "v": pa.array([1e6] * len(btc_idx))}),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    _assert_both_fail_closed()
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True

    open_ns = [int(pd.Timestamp(d, tz="UTC").timestamp()) * 1_000_000_000 for d in btc_idx]
    open_ns[-1] += 100  # +100 nanoseconds after UTC midnight!
    pq.write_table(
        pa.table({"open_time": pa.array(open_ns, type=pa.int64()), "c": pa.array(closes), "v": pa.array([1e6] * len(btc_idx))}),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    _assert_both_fail_closed()
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True

    # 4. HIGH #4: NaT DatetimeIndex alongside valid open_time MUST fail closed in both freshness & loader!
    idx_nat = list(btc_idx)
    idx_nat[-1] = pd.NaT
    df_nat = pd.DataFrame(
        {"open_time": [pd.Timestamp(d, tz="UTC") for d in btc_idx], "c": closes, "v": [1e6] * len(btc_idx)},
        index=pd.DatetimeIndex(idx_nat),
    )
    pq.write_table(pa.Table.from_pandas(df_nat), btc_pq, write_page_checksum=True)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    _assert_both_fail_closed()
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True

    # 5. HIGH #5: Late arrival (Nov 10 bar with arrival_ts=Nov 18) MUST NOT leak mutated Nov 10 close into Nov 11 MA50 & MUST fail closed!
    nov10_pos = list(btc_idx).index(pd.Timestamp("2026-11-10"))
    arr_times = [pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1) for d in btc_idx]
    arr_times[nov10_pos] = pd.Timestamp("2026-11-18T00:00:00Z")
    c_a = list(closes)
    c_b = list(closes)
    c_a[nov10_pos] = 1013.2
    c_b[nov10_pos] = 1150.0
    pq.write_table(pa.Table.from_pandas(pd.DataFrame({"arrival_ts": arr_times, "c": c_a, "v": [1e6] * len(btc_idx)}, index=btc_idx)), btc_pq, write_page_checksum=True)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    _assert_both_fail_closed()
    pa_late = gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915)
    assert pa_late.has_unclosed_source_bar is True
    pq.write_table(pa.Table.from_pandas(pd.DataFrame({"arrival_ts": arr_times, "c": c_b, "v": [1e6] * len(btc_idx)}, index=btc_idx)), btc_pq, write_page_checksum=True)
    pb_late = gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915)
    assert pb_late.has_unclosed_source_bar is True
    # Nov 11 MA50 return MUST be bit-for-bit identical when Nov 10 close mutates from 1013.2 -> 1150.0!
    ma_a = next(sl for sl in pa_late.sleeves if sl.sleeve_id == "core_ma50_trend_20coin")
    ma_b = next(sl for sl in pb_late.sleeves if sl.sleeve_id == "core_ma50_trend_20coin")
    assert ma_a.daily_returns == ma_b.daily_returns

    # 6. HIGH #6: Truncating forward_shadow_ledger.jsonl while forward_shadow_latest.json holds a 2-entry head MUST fail closed!
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    t1 = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=False)
    t2 = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915 + 60.0, enforce_freshness=True, dry_run=False)
    assert t1["status"] == "ACTIVE_FORWARD_SHADOW_TICK" and t2["ledger_verification"]["entries"] == 2
    lp = tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_ledger.jsonl"
    lines = lp.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    # Truncate last line while keeping forward_shadow_latest.json at 2-entry head!
    lp.write_text(lines[0] + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_LEDGER"):
        shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915 + 120.0, enforce_freshness=True, dry_run=False)


def test_codex_round17_hermetic_etf_snapshot_conflicting_ns_arrival_nan_closes_and_monotonic_forward_ticks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing ALL Round-17 HIGH findings (1, 2, 3, 5; #4 covered in grand stack suite)."""
    from datetime import datetime, timezone
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    now_0915 = datetime(2026, 11, 23, 9, 15, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-04-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) * 2.0 for i in range(len(btc_idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    orig_btc_bytes = btc_pq.read_bytes()

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # Seed data/etf_live/{GLD,SPY,QQQ,TLT,UUP,USO}_D1.csv so MT5 Macro engine actually runs inside Omni!
    etf_dates = pd.date_range("2025-06-01", "2026-11-22", freq="D")
    for sym_i, sym in enumerate(("GLD", "SPY", "QQQ", "TLT", "UUP", "USO")):
        ep = etf_dir / f"{sym}_D1.csv"
        rows = ["time,open,high,low,close,volume"]
        px = 100.0 + sym_i * 25.0
        for d_i, dt_e in enumerate(etf_dates):
            px *= 1.0 + (0.0015 if (d_i % 3 != 0) else -0.001)
            rows.append(f"{dt_e.strftime('%Y-%m-%d')},{px:.4f},{px*1.01:.4f},{px*0.99:.4f},{px:.4f},1000000")
        ep.write_text("\n".join(rows) + "\n", encoding="utf-8")
        os.utime(ep, (now_0915 - 600.0, now_0915 - 600.0))

    gld_p = etf_dir / "GLD_D1.csv"
    orig_gld_bytes = gld_p.read_bytes()
    gld_lines = orig_gld_bytes.decode("utf-8").splitlines()
    mut_lines = list(gld_lines)
    for k in range(1, 11):
        parts = mut_lines[-k].split(",")
        mult = 1.0 + 0.01 * (11 - k)
        for j in (1, 2, 3, 4):
            parts[j] = f"{float(parts[j]) * mult:.4f}"
        mut_lines[-k] = ",".join(parts)
    mut_gld_bytes = ("\n".join(mut_lines) + "\n").encode("utf-8")

    # 1. HIGH #1: Atomically swapping data/etf_live/GLD_D1.csv AFTER freshness MUST NOT change MT5/Omni weights or NAV!
    base_tick = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=True)
    assert base_tick["status"] == "DRY_RUN_PREVIEW"

    real_check = shadow.check_live_data_freshness
    def _swap_gld(*args, **kwargs):
        res = real_check(*args, **kwargs)
        tmp_g = etf_dir / "GLD_D1.swap"
        tmp_g.write_bytes(mut_gld_bytes)
        os.replace(tmp_g, gld_p)
        return res

    monkeypatch.setattr(shadow, "check_live_data_freshness", _swap_gld)
    for enf in (True, False):
        gld_p.write_bytes(orig_gld_bytes)
        os.utime(gld_p, (now_0915 - 600.0, now_0915 - 600.0))
        t_sw = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=enf, dry_run=True)
        assert t_sw["all_exchanges_separate_snapshot"]["ending_nav_usd"] == base_tick["all_exchanges_separate_snapshot"]["ending_nav_usd"]
        assert t_sw["all_exchanges_target_weights"] == base_tick["all_exchanges_target_weights"]
    monkeypatch.setattr(shadow, "check_live_data_freshness", real_check)
    gld_p.write_bytes(orig_gld_bytes)
    os.utime(gld_p, (now_0915 - 600.0, now_0915 - 600.0))

    def _assert_both_fail_closed() -> None:
        assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=False, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 2. HIGH #2a: Conflicting timestamps (index=Nov 10, bar_close_ts_ms=Nov 18, arrival_ts=Nov 18, omitting Nov 11..17) MUST fail closed!
    keep_idx = [d for d in btc_idx if not (pd.Timestamp("2026-11-11") <= d <= pd.Timestamp("2026-11-17"))]
    close_ms_c = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp() * 1000) for d in keep_idx]
    arr_c = [pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1) for d in keep_idx]
    p10 = keep_idx.index(pd.Timestamp("2026-11-10"))
    close_ms_c[p10] = int(pd.Timestamp("2026-11-18T00:00:00Z").timestamp() * 1000)
    arr_c[p10] = pd.Timestamp("2026-11-18T00:00:00Z")
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"bar_close_ts_ms": close_ms_c, "arrival_ts": arr_c, "c": [1000.0 + i for i in range(len(keep_idx))], "v": [1e6] * len(keep_idx)}, index=pd.DatetimeIndex(keep_idx))),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    _assert_both_fail_closed()
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True

    # 2b. HIGH #2b: arrival_ts = close + 100 ns MUST fail closed (exact integer ns comparison!)
    arr_ns_plus100 = [pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1) for d in btc_idx]
    arr_ns_plus100[-1] = arr_ns_plus100[-1] + pd.Timedelta(nanoseconds=100)
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"arrival_ts": arr_ns_plus100, "c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    _assert_both_fail_closed()
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True

    # 3. HIGH #3: Last 5 BTC closes = NaN (valid timestamps through Nov 22!) MUST fail closed (never publish 1.44x HL leverage on stale Nov 17 prices!)
    closes_nan5 = list(closes)
    for k in range(1, 6):
        closes_nan5[-k] = float("nan")
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes_nan5, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    _assert_both_fail_closed()

    # 5. HIGH #5: Backward tick (09:16Z -> 09:15Z) AND duplicate tick retry (09:16Z -> 09:16Z) MUST fail closed with zero writes!
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    now_0916 = now_0915 + 60.0
    r_0916 = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0916, enforce_freshness=True, dry_run=False)
    assert r_0916["status"] == "ACTIVE_FORWARD_SHADOW_TICK" and r_0916["wrote_files"] is True
    for bad_ts in (now_0915, now_0916):
        for enf in (True, False):
            r_bad = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=bad_ts, enforce_freshness=enf, dry_run=False)
            assert r_bad["status"] == "FAIL_CLOSED_BACKWARD_OR_DUPLICATE_TICK"
            assert r_bad["wrote_files"] is False
            assert r_bad["hl_only_target_weights"] == {}
    lp = tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_ledger.jsonl"
    lat = json.loads((tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_latest.json").read_text(encoding="utf-8"))
    assert len(lp.read_text(encoding="utf-8").splitlines()) == 1
    assert lat["as_of_utc"] == "2026-11-23T09:16:00Z"


def test_codex_round18_junction_dry_run_decimal_ns_zero_price_stale_btc_missing_snapshot_and_tampered_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targeted regressions closing ALL five Codex Round-18 HIGH findings."""
    from datetime import datetime, timezone
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq
    from apex.app import arsenal_data as AD, predictions_data as PD

    now_0915 = datetime(2026, 11, 23, 9, 15, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    hist_d1_dir = tmp_path / "data" / "hl" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_hist = tmp_path / "data" / "etf"
    etf_live = tmp_path / "data" / "etf_live"
    for d in (d1_dir, hist_d1_dir, f_dir, etf_hist):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-04-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) * 2.0 for i in range(len(btc_idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    orig_btc_bytes = btc_pq.read_bytes()

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 1. HIGH #1: Make data/etf_live a junction/symlink to data/etf; swap GLD_D1.csv after freshness ->
    #    dry_run=True MUST NEVER overwrite or alter mtime of the swapped source file in data/etf!
    etf_dates = pd.date_range("2025-06-01", "2026-11-22", freq="D")
    gld_src = etf_hist / "GLD_D1.csv"
    rows = ["time,open,high,low,close,volume"] + [
        f"{dt_e.strftime('%Y-%m-%d')},100.0,101.0,99.0,100.0,1000000" for dt_e in etf_dates
    ]
    gld_orig_bytes = ("\n".join(rows) + "\n").encode("utf-8")
    gld_swapped_bytes = ("\n".join(rows[:-1] + ["2026-11-22,200.0,202.0,198.0,200.0,1000000"]) + "\n").encode("utf-8")
    gld_src.write_bytes(gld_orig_bytes)
    os.utime(gld_src, (now_0915 - 600.0, now_0915 - 600.0))
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(etf_hist), str(etf_live))
    else:
        os.symlink(str(etf_hist), str(etf_live), target_is_directory=True)
    try:
        real_check = shadow.check_live_data_freshness
        swap_mtime = now_0915 - 120.0

        def _swap_gld_src(*args, **kwargs):
            res = real_check(*args, **kwargs)
            gld_src.write_bytes(gld_swapped_bytes)
            os.utime(gld_src, (swap_mtime, swap_mtime))
            return res

        monkeypatch.setattr(shadow, "check_live_data_freshness", _swap_gld_src)
        for enf in (True, False):
            gld_src.write_bytes(gld_orig_bytes)
            os.utime(gld_src, (now_0915 - 600.0, now_0915 - 600.0))
            out_dry = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=enf, dry_run=True)
            assert out_dry["status"] == "DRY_RUN_PREVIEW" and out_dry["wrote_files"] is False
            assert gld_src.read_bytes() == gld_swapped_bytes
            assert abs(gld_src.stat().st_mtime - swap_mtime) < 1.0
        monkeypatch.setattr(shadow, "check_live_data_freshness", real_check)
    finally:
        if os.name == "nt":
            os.rmdir(etf_live)
        else:
            etf_live.unlink()

    def _assert_both_fail_closed() -> None:
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=False, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 2. HIGH #2: Decimal epoch string "1795392000.000000100" (+100ns after close) MUST fail closed in both freshness & loader!
    arr_str = [f"{int((pd.Timestamp(d, tz='UTC') + pd.Timedelta(days=1)).timestamp())}.000000000" for d in btc_idx]
    arr_str[-1] = "1795392000.000000100"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"arrival_ts": arr_str, "c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True
    _assert_both_fail_closed()

    # 3a. HIGH #3a: Latest live BTC close == 0.0 MUST fail closed under both settings!
    closes_zero = list(closes)
    closes_zero[-1] = 0.0
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes_zero, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True
    _assert_both_fail_closed()

    # 3b. HIGH #3b: Fresh ETH live d1 + BTC funding, NO live BTC d1, historical HL BTC ending Nov 17 -> MUST fail closed even with enforce_freshness=False!
    btc_pq.unlink()
    eth_pq = d1_dir / "ETH.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": [3000.0 + i for i in range(len(btc_idx))], "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        eth_pq,
        write_page_checksum=True,
    )
    os.utime(eth_pq, (now_0915 - 600.0, now_0915 - 600.0))
    hist_idx = pd.date_range("2026-04-01", "2026-11-17", freq="D")
    hist_btc = hist_d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": [1000.0 + i * 2.0 for i in range(len(hist_idx))], "v": [1e6] * len(hist_idx)}, index=hist_idx)),
        hist_btc,
        write_page_checksum=True,
    )
    _assert_both_fail_closed()
    eth_pq.unlink()
    hist_btc.unlink()

    # 4. HIGH #4: Removing forward_shadow_latest.json after 09:16Z tick MUST STILL reject 09:15Z & 09:16Z in BOTH writer & verifier!
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    now_0916 = now_0915 + 60.0
    r_ok = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0916, enforce_freshness=True, dry_run=False)
    assert r_ok["status"] == "ACTIVE_FORWARD_SHADOW_TICK" and r_ok["wrote_files"] is True
    lat_p = tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_latest.json"
    lp_p = tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_ledger.jsonl"
    lat_p.unlink()
    for bad_ts in (now_0915, now_0916):
        for enf in (True, False):
            r_b = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=bad_ts, enforce_freshness=enf, dry_run=False)
            assert r_b["status"] == "FAIL_CLOSED_BACKWARD_OR_DUPLICATE_TICK" and r_b["wrote_files"] is False
    assert len(lp_p.read_text(encoding="utf-8").splitlines()) == 1

    # Also prove verify_forward_shadow_ledger directly rejects a non-monotonic chain!
    e0 = json.loads(lp_p.read_text(encoding="utf-8").splitlines()[0])
    e1_body = {k: v for k, v in e0.items() if k != "entry_sha256"}
    e1_body["seq"] = 1
    e1_body["prev_sha256"] = e0["entry_sha256"]
    e1_body["as_of_utc"] = "2026-11-23T09:15:00Z"  # backward!
    e1 = dict(e1_body)
    e1["entry_sha256"] = gm.hashlib.sha256(shadow._dumps(e1_body).encode("utf-8")).hexdigest()
    bad_lp = tmp_path / "bad_mono_ledger.jsonl"
    bad_lp.write_text(shadow._dumps(e0) + "\n" + shadow._dumps(e1) + "\n", encoding="utf-8")
    v_bad = shadow.verify_forward_shadow_ledger(bad_lp)
    assert v_bad["valid"] is False and v_bad["error"] == "non_monotonic_or_duplicate_as_of_utc"

    # 5. HIGH #5: Mutating on-disk grand_main_summary.json Sharpe (1.0 -> 9.0) while keeping digest/checkpoint
    #    MUST fail closed in predictions_data, arsenal_data, AND next persist_grand_main_artifacts!
    p_fix = gm.build_grand_fixture_panel(n_days=140, seed=181)
    s_orig = gm.run_complete_grand_main_study(p_fix, run_lookahead_proof=False, include_full_system_omnibus=False)
    s_orig["flagship_grand_stack"]["metrics"]["sharpe"] = 1.0
    s_orig["summary_sha256"] = gm.compute_grand_summary_content_sha256(s_orig)
    gm.persist_grand_main_artifacts(tmp_path, s_orig)
    sp = tmp_path / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json"
    tampered = json.loads(sp.read_text(encoding="utf-8"))
    tampered["flagship_grand_stack"]["metrics"]["sharpe"] = 9.0
    sp.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    pred_t = PD._load_grand_main_stack_snapshot(tmp_path)
    assert pred_t["present"] is False and pred_t["status"] == "SAFETY_CONTRACT_MISMATCH"
    assert pred_t["flagship_metrics"] == {}
    ars_t = AD._load_grand_main_stack_payload(tmp_path)
    assert ars_t["available"] is False and ars_t["status"] == "SAFETY_CONTRACT_MISMATCH"
    with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_LEDGER"):
        gm.persist_grand_main_artifacts(tmp_path, s_orig)


def test_codex_round19_missing_ledger_forward_weights_tamper_bool_close_jsonl_ns_early_arrival_and_asia_h1(
    tmp_path: Path,
) -> None:
    """Targeted regressions closing ALL six Codex Round-19 HIGH findings."""
    from datetime import datetime, timezone
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq
    from apex.app import arsenal_data as AD, predictions_data as PD

    now_0915 = datetime(2026, 11, 23, 9, 15, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    for d in (d1_dir, f_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-04-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) * 2.0 for i in range(len(btc_idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    orig_btc_bytes = btc_pq.read_bytes()

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 1. HIGH #1: Deleting grand_main_ledger.jsonl (even if Sharpe is rewritten to 9.0 & checkpoint re-hashed!)
    #    MUST fail closed in BOTH predictions_data AND arsenal_data!
    r1_root = tmp_path / "r19_missing_ledger"
    p_fix = gm.build_grand_fixture_panel(n_days=140, seed=191)
    s1 = gm.run_complete_grand_main_study(p_fix, run_lookahead_proof=False, include_full_system_omnibus=False)
    s1["flagship_grand_stack"]["metrics"]["sharpe"] = 1.0
    s1["summary_sha256"] = gm.compute_grand_summary_content_sha256(s1)
    gm.persist_grand_main_artifacts(r1_root, s1)
    sp = r1_root / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json"
    lp_r = r1_root / "state" / "paper" / "grand_main_stack" / "grand_main_ledger.jsonl"
    lp_r.unlink()
    assert PD._load_grand_main_stack_snapshot(r1_root)["status"] == "SAFETY_CONTRACT_MISMATCH"
    assert AD._load_grand_main_stack_payload(r1_root)["status"] == "SAFETY_CONTRACT_MISMATCH"
    rehashed = json.loads(sp.read_text(encoding="utf-8"))
    rehashed["flagship_grand_stack"]["metrics"]["sharpe"] = 9.0
    rehashed["ledger_checkpoint"]["content_sha256"] = gm.compute_grand_summary_content_sha256(rehashed)
    sp.write_text(json.dumps(rehashed, indent=2), encoding="utf-8")
    assert PD._load_grand_main_stack_snapshot(r1_root)["status"] == "SAFETY_CONTRACT_MISMATCH"
    assert AD._load_grand_main_stack_payload(r1_root)["status"] == "SAFETY_CONTRACT_MISMATCH"

    # 2. HIGH #2: Rewriting hl_only_target_weights in forward_shadow_latest.json while preserving ledger_verification
    #    MUST fail closed on the next tick 60s later under BOTH freshness settings!
    t1 = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=False)
    assert t1["status"] == "ACTIVE_FORWARD_SHADOW_TICK"
    lat_p = tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_latest.json"
    bad_lat = json.loads(lat_p.read_text(encoding="utf-8"))
    bad_lat["hl_only_target_weights"] = {"fixture_rewrite": 0.999}
    lat_p.write_text(json.dumps(bad_lat, indent=2), encoding="utf-8")
    for enf in (True, False):
        with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_LEDGER"):
            shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915 + 60.0, enforce_freshness=enf, dry_run=False)
    # Clean forward state before testing remaining data gates
    lat_p.unlink()
    (tmp_path / "state" / "paper" / "grand_main_stack" / "forward_shadow_ledger.jsonl").unlink()

    def _assert_both_fail_closed() -> None:
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=False, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 3. HIGH #3: Boolean Parquet closes (True) MUST NOT coerce to 1.0 — fail closed in BOTH freshness & loader!
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": [True] * len(btc_idx), "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True
    _assert_both_fail_closed()
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 4. HIGH #4: Unquoted JSONL numeric arrival_ts=1795392000.000000100 (+100ns) MUST preserve exact Decimal precision & fail closed!
    extra_jl = f_dir / "extra.jsonl"
    extra_jl.write_text('{"time":"2026-11-23T00:00:00Z","rate":0.001,"arrival_ts":1795392000.000000100}\n', encoding="utf-8")
    os.utime(extra_jl, (now_0915 - 600.0, now_0915 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    _assert_both_fail_closed()
    extra_jl.unlink()

    # 5. HIGH #5: Premature arrival_ts (1795305599 = 1s before 2026-11-22 open!) MUST fail closed in BOTH freshness & loader!
    arr_early = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp()) for d in btc_idx]
    arr_early[-1] = 1795305599  # 1s before 2026-11-22T00:00:00Z open!
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"arrival_ts": arr_early, "c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True
    _assert_both_fail_closed()
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 6. HIGH #6: data/BTCUSDT_H1.csv with 2026-11-22 H1 bars arriving at 2026-11-24T00:00:00Z MUST fail closed (zero +13.51% return)!
    h1_csv = tmp_path / "data" / "BTCUSDT_H1.csv"
    h1_rows = ["time,open,high,low,close,arrival_ts"]
    for h in range(22):
        px = 100.0 if h <= 6 else (110.0 if h <= 20 else 125.0)
        h1_rows.append(f"2026-11-22T{h:02d}:00:00Z,{px},{px+1.0},{px-1.0},{px},2026-11-24T00:00:00Z")
    h1_csv.write_text("\n".join(h1_rows) + "\n", encoding="utf-8")
    p_h1 = gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915)
    assert p_h1.has_unclosed_source_bar is True
    assert not any(sl.sleeve_id == "core_asia_breakout_gold_btc" for sl in p_h1.sleeves)
    _assert_both_fail_closed()
    h1_csv.unlink()


def test_codex_round20_csv_decimal_ns_min_max_arrival_asia_nan_exit_and_cli_unclosed_bar(tmp_path: Path) -> None:
    """Round-20 adversarial regression covering all 4 HIGH findings:
    1. CSV dtype=str preserves exact sub-microsecond arrival_ts (1795384800.000000100 H1 & 1795392000.000000100 ETF D1).
    2. Valid received_ts=1795392000 can NEVER mask premature arrival_ts=1795305599 on the same Parquet row.
    3. Missing/NaN 21:00 exit close in data/BTCUSDT_H1.csv NEVER turns into +15.0% via min(0.15, NaN) — fails closed!
    4. Research CLI `main(["--root", ..., "--end-date", today_utc, "--run"])` enforces wall-clock closed-bar cutoff and
       fails closed on unclosed daily bars without writing summary or ledger files!
    """
    from datetime import datetime, timedelta, timezone
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    now_0915 = datetime(2026, 11, 23, 9, 15, 0, tzinfo=timezone.utc).timestamp()
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_dir = tmp_path / "data" / "etf"
    for d in (d1_dir, f_dir, etf_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-04-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) * 2.0 for i in range(len(btc_idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    orig_btc_bytes = btc_pq.read_bytes()

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))

    def _assert_both_fail_closed() -> None:
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=False, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 1a. HIGH #1 (H1 CSV): arrival_ts=1795384800.000000100 (+100ns) MUST fail closed (no float64 rounding!)
    h1_csv = tmp_path / "data" / "BTCUSDT_H1.csv"
    h1_rows = ["time,open,high,low,close,arrival_ts"]
    for h in range(22):
        px = 100.0 if h <= 6 else (110.0 if h <= 20 else 125.0)
        close_s = int(datetime(2026, 11, 22, h, 0, 0, tzinfo=timezone.utc).timestamp()) + 3600
        arr_str = "1795384800.000000100" if h == 21 else str(close_s)
        h1_rows.append(f"2026-11-22T{h:02d}:00:00Z,{px},{px+1.0},{px-1.0},{px},{arr_str}")
    h1_csv.write_text("\n".join(h1_rows) + "\n", encoding="utf-8")
    p_h1_ns = gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915)
    assert p_h1_ns.has_unclosed_source_bar is True
    _assert_both_fail_closed()
    h1_csv.unlink()

    # 1b. HIGH #1 (ETF D1 CSV): arrival_ts=1795392000.000000100 (+100ns) on SPY_D1.csv MUST fail closed!
    spy_csv = etf_dir / "SPY_D1.csv"
    spy_csv.write_text(
        "time,open,high,low,close,arrival_ts\n"
        "2026-11-21,500,502,499,501,1795305600\n"
        "2026-11-22,501,504,500,503,1795392000.000000100\n",
        encoding="utf-8",
    )
    p_etf_ns = gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915)
    assert p_etf_ns.has_unclosed_source_bar is True
    _assert_both_fail_closed()
    spy_csv.unlink()

    # 2. HIGH #2: Valid received_ts=1795392000 MUST NOT mask premature arrival_ts=1795305599 on Nov 22 BTC Parquet!
    arr_col = [int((pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)).timestamp()) for d in btc_idx]
    rec_col = list(arr_col)
    arr_col[-1] = 1795305599  # premature by 1s before open; rec_col[-1] stays 1795392000 (exact close)
    pq.write_table(
        pa.Table.from_pandas(
            pd.DataFrame({"arrival_ts": arr_col, "received_ts": rec_col, "c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)
        ),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True
    _assert_both_fail_closed()
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 3. HIGH #3: Missing/NaN 21:00 exit close in BTCUSDT_H1.csv MUST fail closed (NEVER +15.0% via min(0.15, NaN)!)
    h1_nan_rows = ["time,open,high,low,close,arrival_ts"]
    for h in range(22):
        px = 100.0 if h <= 6 else 110.0
        close_s = int(datetime(2026, 11, 22, h, 0, 0, tzinfo=timezone.utc).timestamp()) + 3600
        close_val = "NaN" if h == 21 else str(px)
        h1_nan_rows.append(f"2026-11-22T{h:02d}:00:00Z,{px},{px+1.0},{px-1.0},{close_val},{close_s}")
    h1_csv.write_text("\n".join(h1_nan_rows) + "\n", encoding="utf-8")
    p_h1_nan = gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915)
    assert p_h1_nan.has_unclosed_source_bar is True
    for sl in p_h1_nan.sleeves:
        if sl.sleeve_id == "core_asia_breakout_gold_btc":
            assert all((r is None or r < 0.14) for r in sl.daily_returns)
    _assert_both_fail_closed()
    h1_csv.unlink()

    # 4. HIGH #4: Research CLI with today's unclosed daily bar MUST fail closed & write ZERO summary/ledger files!
    cli_root = tmp_path / "r20_cli_unclosed"
    cli_d1 = cli_root / "data" / "hl" / "live" / "d1"
    cli_d1.mkdir(parents=True, exist_ok=True)
    today_utc = datetime.now(timezone.utc).date()
    start_d = today_utc - timedelta(days=149)
    idx_cli = pd.date_range(start_d.isoformat(), today_utc.isoformat(), freq="D")
    btc_c = [1000.0 + float(i) * 2.0 for i in range(len(idx_cli))]
    btc_c[-1] = btc_c[-2] * 1.3889  # +38.89% unclosed intraday spike on today_utc!
    eth_c = [2000.0 + float(i) * 3.0 for i in range(len(idx_cli))]
    for sym_c, vals_c in (("BTC", btc_c), ("ETH", eth_c)):
        pq.write_table(
            pa.Table.from_pandas(pd.DataFrame({"c": vals_c, "v": [1e6] * len(idx_cli)}, index=idx_cli)),
            cli_d1 / f"{sym_c}.parquet",
            write_page_checksum=True,
        )
    # Direct loader without now_ts MUST still apply wall-clock cutoff and flag unclosed bar
    p_cli = gm.load_grand_main_real_panel_from_disk(
        cli_root, start_date=start_d.isoformat(), end_date=today_utc.isoformat()
    )
    assert p_cli.has_unclosed_source_bar is True
    assert p_cli.dates[-1] < today_utc.isoformat()
    # CLI --run MUST fail closed before persisting any artifact!
    with pytest.raises(RuntimeError, match="FAIL_CLOSED_UNCLOSED_OR_CORRUPT_SOURCE_BAR"):
        gm.main(["--root", str(cli_root), "--start-date", start_d.isoformat(), "--end-date", today_utc.isoformat(), "--run"])
    assert not (cli_root / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json").exists()
    assert not (cli_root / "state" / "paper" / "grand_main_stack" / "grand_main_ledger.jsonl").exists()


def test_codex_round21_dup_csv_headers_iso_comma_ns_cutoff_funding_arrival_and_dup_json_key(tmp_path: Path) -> None:
    """Round-21 regression covering all 4 HIGH findings + duplicate ledger JSON key defense:
    1. Duplicate CSV headers (`arrival_ts,arrival_ts`) in BTCUSDT_H1.csv / ETF CSV fail closed (no pandas `.1` hiding!).
    2. ISO-8601 comma fractional seconds (`2026-11-23T00:00:00,5Z`) preserve sub-second fraction in BOTH freshness & loader!
    3. Exact integer-ns freshness cutoff catches `1795425300.000000100` (> `now_ts=1795425300`) with zero float64 rounding!
    4. Funding Parquet loader validates `received_at`/`arrival_ts` + `now_ts` so late funding fails closed in CLI `--run`!
    5. Duplicate JSON key inserted before original key in `grand_main_ledger.jsonl` fails closed in ledger & BOTH UI readers!
    """
    from datetime import datetime, timedelta, timezone
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq
    from apex.app import arsenal_data as AD, predictions_data as PD

    now_0915 = int(datetime(2026, 11, 23, 9, 15, 0, tzinfo=timezone.utc).timestamp())  # 1795425300
    assert now_0915 == 1795425300
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_live_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_live_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-04-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) * 2.0 for i in range(len(btc_idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_0915 - 600.0, now_0915 - 600.0))

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))
    orig_f_bytes = f_pq.read_bytes()

    def _assert_both_fail_closed() -> None:
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=True, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_0915, enforce_freshness=False, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 1. HIGH #1: Duplicate CSV headers `arrival_ts,arrival_ts` in data/BTCUSDT_H1.csv MUST fail closed!
    h1_csv = tmp_path / "data" / "BTCUSDT_H1.csv"
    h1_rows = ["time,open,high,low,close,arrival_ts,arrival_ts"]
    for h in range(22):
        close_s = int(datetime(2026, 11, 22, h, 0, 0, tzinfo=timezone.utc).timestamp()) + 3600
        a2 = close_s + 1 if h == 21 else close_s
        h1_rows.append(f"2026-11-22T{h:02d}:00:00Z,100,101,99,100,{close_s},{a2}")
    h1_csv.write_text("\n".join(h1_rows) + "\n", encoding="utf-8")
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True
    _assert_both_fail_closed()
    h1_csv.unlink()

    # 2. HIGH #2: ISO-8601 comma fractional seconds `2026-11-23T00:00:00,5Z` MUST NOT truncate to midnight!
    spy_live = etf_live_dir / "SPY_D1.csv"
    spy_live.write_text(
        'time,open,high,low,close,arrival_ts\n'
        '2026-11-22,500,502,499,501,"2026-11-23T00:00:00,5Z"\n',
        encoding="utf-8",
    )
    os.utime(spy_live, (now_0915 - 600.0, now_0915 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    _assert_both_fail_closed()
    spy_live.unlink()
    etf_hist = tmp_path / "data" / "etf" / "SPY_D1.csv"
    etf_hist.parent.mkdir(parents=True, exist_ok=True)
    etf_hist.write_text(
        'time,open,high,low,close,arrival_ts\n'
        '2026-11-22,500,502,499,501,"2026-11-23T00:00:00,5Z"\n',
        encoding="utf-8",
    )
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, now_ts=now_0915).has_unclosed_source_bar is True
    _assert_both_fail_closed()
    etf_hist.unlink()

    # 3. HIGH #3: Exact integer-ns freshness cutoff catches `1795425300.000000100` (> `now_ts=1795425300`)!
    eth_jl = f_dir / "ETH.jsonl"
    eth_jl.write_text('{"timestamp":1795425300.000000100,"rate":0.01}\n', encoding="utf-8")
    os.utime(eth_jl, (now_0915 - 600.0, now_0915 - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_0915)["passed"] is False
    _assert_both_fail_closed()
    eth_jl.unlink()

    # 4. HIGH #4: Late funding Parquet row (`received_at=2026-11-24T12:00:00Z` on Nov 22 row) MUST fail closed in loader & CLI!
    f_late_idx = pd.DatetimeIndex([pd.Timestamp("2026-11-22T12:00:00Z")])
    pq.write_table(
        pa.Table.from_pandas(
            pd.DataFrame({"rate": [0.25], "received_at": ["2026-11-24T12:00:00Z"]}, index=f_late_idx)
        ),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, end_date="2026-11-22", now_ts=now_0915).has_unclosed_source_bar is True
    with pytest.raises(RuntimeError, match="FAIL_CLOSED_UNCLOSED_OR_CORRUPT_SOURCE_BAR"):
        gm.main(["--root", str(tmp_path), "--start-date", "2026-04-01", "--end-date", "2026-11-22", "--run"])
    assert not (tmp_path / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json").exists()
    f_pq.write_bytes(orig_f_bytes)
    os.utime(f_pq, (now_0915 - 600.0, now_0915 - 600.0))

    # 5. BONUS: Duplicate JSON key (`"sharpe":9.99,`) injected before original key in ledger line MUST fail closed!
    d_root = tmp_path / "r21_dup_json"
    p_fix = gm.build_grand_fixture_panel(n_days=140, seed=211)
    s_fix = gm.run_complete_grand_main_study(p_fix, run_lookahead_proof=False, include_full_system_omnibus=False)
    gm.persist_grand_main_artifacts(d_root, s_fix)
    lp = d_root / "state" / "paper" / "grand_main_stack" / "grand_main_ledger.jsonl"
    orig_line = lp.read_text(encoding="utf-8").strip()
    assert '"sharpe":' in orig_line
    dup_line = orig_line.replace('"sharpe":', '"sharpe":9.99,"sharpe":', 1)
    lp.write_text(dup_line + "\n", encoding="utf-8")
    assert gm.verify_grand_main_ledger(lp)["valid"] is False
    assert PD._load_grand_main_stack_snapshot(d_root)["status"] == "SAFETY_CONTRACT_MISMATCH"
    assert AD._load_grand_main_stack_payload(d_root)["status"] == "SAFETY_CONTRACT_MISMATCH"


def test_codex_round22_nextafter_cutoff_funding_replay_missing_col_wal_dup_key_and_blank_csv_header(tmp_path: Path) -> None:
    """Round-22 regression covering all 3 HIGH + 1 MEDIUM findings:
    1. Fractional float cutoff `math.nextafter(1795425300.0, math.inf)` (~238.419ns) floors to exact 238ns via Decimal.from_float
       so `2026-11-23T09:15:00.000000250Z` (250ns) fails closed in freshness, funding loader, and CLI!
    2. Funding replay (duplicate timestamp) AND missing recognized rate column (`unrecognized_rate`) fail closed in BOTH
       freshness and funding loader / CLI (even with future timestamp)!
    3. Duplicate `snapshot_text` key in `.apex_pending_commit.json` fails closed BEFORE mutating the valid summary or deleting WAL!
    4. Single blank header in live CSV (`time,close,`) fails closed in freshness & forward shadow tick!
    """
    from datetime import datetime, timezone
    import math
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    now_exact = 1795425300.0  # 2026-11-23T09:15:00Z
    now_next = math.nextafter(now_exact, math.inf)  # +238.418579... ns
    assert gm._ts_to_exact_floor_ns(now_next) == 1795425300_000_000_238

    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_live_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_live_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-04-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) * 2.0 for i in range(len(btc_idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_exact - 600.0, now_exact - 600.0))

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    orig_f_bytes = f_pq.read_bytes()

    def _assert_both_fail_closed(ts_use: float) -> None:
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=ts_use, enforce_freshness=True, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=ts_use, enforce_freshness=False, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 1. HIGH #1: nextafter(+238.419ns) MUST reject funding at +250ns in freshness, loader & forward tick!
    f_250_idx = pd.DatetimeIndex([pd.Timestamp("2026-11-23T09:15:00.000000250Z")])
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001]}, index=f_250_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_next)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, end_date="2026-11-22", now_ts=now_next).has_unclosed_source_bar is True
    _assert_both_fail_closed(now_next)
    f_pq.write_bytes(orig_f_bytes)
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))

    # 2a. HIGH #2: Repeated funding row at same timestamp MUST fail closed in freshness & loader!
    dup_ts = pd.Timestamp("2026-11-22T12:00:00Z")
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.01, 0.01]}, index=pd.DatetimeIndex([dup_ts, dup_ts]))),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_exact)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, end_date="2026-11-22", now_ts=now_exact).has_unclosed_source_bar is True
    _assert_both_fail_closed(now_exact)

    # 2b. HIGH #2: Missing recognized rate column (`unrecognized_rate`) MUST fail closed even with future timestamp!
    fut_ts = pd.Timestamp("2026-11-25T12:00:00Z")
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"unrecognized_rate": [0.01]}, index=pd.DatetimeIndex([fut_ts]))),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_exact)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, end_date="2026-11-22", now_ts=now_exact).has_unclosed_source_bar is True
    with pytest.raises(RuntimeError, match="FAIL_CLOSED_UNCLOSED_OR_CORRUPT_SOURCE_BAR"):
        gm.main(["--root", str(tmp_path), "--start-date", "2026-04-01", "--end-date", "2026-11-22", "--run"])
    _assert_both_fail_closed(now_exact)
    f_pq.write_bytes(orig_f_bytes)
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))

    # 3. HIGH #3: Duplicate `snapshot_text` key in `.apex_pending_commit.json` MUST NOT mutate valid summary or delete WAL!
    w_root = tmp_path / "r22_wal_dup"
    p_fix = gm.build_grand_fixture_panel(n_days=140, seed=222)
    s_fix = gm.run_complete_grand_main_study(p_fix, run_lookahead_proof=False, include_full_system_omnibus=False)
    pinfo = gm.persist_grand_main_artifacts(w_root, s_fix)
    sp = Path(pinfo["summary_path"])
    lp = Path(pinfo["ledger_path"])
    orig_summary_text = sp.read_text(encoding="utf-8")
    lver = gm.verify_grand_main_ledger(lp)
    wal_p = sp.parent / ".apex_pending_commit.json"
    bad_wal = (
        '{"snapshot_path":' + json.dumps(str(sp))
        + ',"ledger_path":' + json.dumps(str(lp))
        + ',"expected_head_sha256":' + json.dumps(lver["head_sha256"])
        + ',"snapshot_text":' + json.dumps(orig_summary_text)
        + ',"snapshot_text":"{\\"tampered\\":true}"}'
    )
    wal_p.write_text(bad_wal, encoding="utf-8")
    with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_WAL"):
        gm.persist_grand_main_artifacts(w_root, s_fix)
    assert sp.read_text(encoding="utf-8") == orig_summary_text
    assert wal_p.exists()

    # 4. MEDIUM #4: Single blank CSV header (`time,close,`) in `data/etf_live/SPY_D1.csv` MUST fail closed!
    spy_blank = etf_live_dir / "SPY_D1.csv"
    spy_blank.write_text("time,close,\n2026-11-22,501,\n", encoding="utf-8")
    os.utime(spy_blank, (now_exact - 600.0, now_exact - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_exact)["passed"] is False
    _assert_both_fail_closed(now_exact)
    spy_blank.unlink()


def test_codex_round23_wal_pair_lock_decimal_now_ts_cross_field_funding_dup_bool_r_and_cli_live_admission(tmp_path: Path) -> None:
    """Round-23 regression covering all 4 blocking findings:
    1. WAL recovery rejects `snapshot_path == ledger_path` (invalid filename pair) BEFORE mutating ledger or deleting WAL!
    2. `Decimal("1795425300.000000150")` passed as `now_ts` is preserved end-to-end without float rounding (+150ns rejects +200ns)!
    3. Cross-field funding JSONL duplicate (`time` row 0 vs `timestamp` row 1) AND boolean `{"r": true}` fail closed!
    4. CLI `--run` rejects blank-header `data/etf_live/SPY_D1.csv` AND case-duplicate `rate`/`RATE` Parquet with zero artifacts!
    """
    from datetime import date, datetime, timedelta, timezone
    from decimal import Decimal
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    now_exact = 1795425300.0
    now_dec = Decimal("1795425300.000000150")
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_live_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_live_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-04-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) * 2.0 for i in range(len(btc_idx))]
    btc_pq = d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_exact - 600.0, now_exact - 600.0))

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    orig_f_bytes = f_pq.read_bytes()

    # 1. HIGH #1: WAL with snapshot_path == ledger_path MUST NOT overwrite ledger or delete WAL!
    w_root = tmp_path / "r23_wal_overwrite"
    p_fix = gm.build_grand_fixture_panel(n_days=140, seed=231)
    s_fix = gm.run_complete_grand_main_study(p_fix, run_lookahead_proof=False, include_full_system_omnibus=False)
    pinfo = gm.persist_grand_main_artifacts(w_root, s_fix)
    lp = Path(pinfo["ledger_path"])
    orig_ledger_text = lp.read_text(encoding="utf-8")
    lver = gm.verify_grand_main_ledger(lp)
    wal_p = lp.parent / ".apex_pending_commit.json"
    wal_p.write_text(
        json.dumps({
            "snapshot_path": str(lp),
            "ledger_path": str(lp),
            "expected_head_sha256": lver["head_sha256"],
            "snapshot_text": '{"x":1}',
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_WAL"):
        gm.persist_grand_main_artifacts(w_root, s_fix)
    assert lp.read_text(encoding="utf-8") == orig_ledger_text
    assert wal_p.exists()

    # 2. HIGH #2: Decimal("1795425300.000000150") MUST reject +200ns funding in freshness, disk loader & forward tick!
    f_200_idx = pd.DatetimeIndex([pd.Timestamp("2026-11-23T09:15:00.000000200Z")])
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001]}, index=f_200_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_dec)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, end_date="2026-11-22", now_ts=now_dec).has_unclosed_source_bar is True
    for enf in (True, False):
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_dec, enforce_freshness=enf, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    f_pq.write_bytes(orig_f_bytes)
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))

    # 3a. HIGH #3: Cross-field funding JSONL replay (`time` vs `timestamp` at same UTC instant) MUST fail closed!
    eth_jl = f_dir / "ETH.jsonl"
    eth_jl.write_text(
        '{"time":"2026-11-23T09:00:00Z","rate":0.0001}\n'
        '{"timestamp":"2026-11-23T09:00:00Z","rate":0.0001}\n',
        encoding="utf-8",
    )
    os.utime(eth_jl, (now_exact - 600.0, now_exact - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_exact)["passed"] is False
    for enf in (True, False):
        assert shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=now_exact, enforce_freshness=enf, dry_run=False)["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"

    # 3b. HIGH #3: Boolean short-alias funding field `{"r": true}` MUST fail closed!
    eth_jl.write_text('{"time":"2026-11-23T09:00:00Z","r":true}\n', encoding="utf-8")
    os.utime(eth_jl, (now_exact - 600.0, now_exact - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=now_exact)["passed"] is False
    eth_jl.unlink()

    # 4a. HIGH #4: CLI `--run` MUST fail closed on blank-header `data/etf_live/SPY_D1.csv` with zero artifacts!
    spy_blank = etf_live_dir / "SPY_D1.csv"
    spy_blank.write_text("time,close,\n2026-11-22,501,\n", encoding="utf-8")
    os.utime(spy_blank, (now_exact - 600.0, now_exact - 600.0))
    with pytest.raises(RuntimeError, match="FAIL_CLOSED_UNCLOSED_OR_CORRUPT_SOURCE_BAR"):
        gm.main(["--root", str(tmp_path), "--start-date", "2026-04-01", "--end-date", "2026-11-22", "--run"])
    assert not (tmp_path / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json").exists()
    spy_blank.unlink()

    # 4b. HIGH #4: CLI `--run` MUST fail closed on case-duplicate `rate`/`RATE` Parquet with zero artifacts!
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx), "RATE": [0.0002] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    with pytest.raises(RuntimeError, match="FAIL_CLOSED_UNCLOSED_OR_CORRUPT_SOURCE_BAR"):
        gm.main(["--root", str(tmp_path), "--start-date", "2026-04-01", "--end-date", "2026-11-22", "--run"])
    assert not (tmp_path / "state" / "paper" / "grand_main_stack" / "grand_main_summary.json").exists()
    f_pq.write_bytes(orig_f_bytes)
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))

    # 5. Non-core coin (`ATOM.parquet` outside 20 core coins) with future funding MUST ALSO fail closed in direct public loader!
    atom_f = f_dir / "ATOM.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001]}, index=pd.DatetimeIndex([pd.Timestamp("2026-11-23T09:15:00.000000200Z")]))),
        atom_f,
        write_page_checksum=True,
    )
    os.utime(atom_f, (now_exact - 600.0, now_exact - 600.0))
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, end_date="2026-11-22", now_ts=now_dec).has_unclosed_source_bar is True
    atom_f.unlink()


def test_codex_round24_cross_stream_wal_direct_loader_toctou_permission_high_prec_decimal_and_midnight_minus_100ns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-24 regression covering all 3 HIGH findings:
    1. Cross-stream WAL recovery: an interrupted research write (after ledger commit) followed by a forward tick MUST
       roll forward the committed research summary instead of mis-verifying it with the forward verifier & deleting WAL!
    2. Direct `load_grand_main_real_panel_from_disk`: (a) swapping BTC.parquet after the internal scan MUST still return
       the validated bytes (1235, never 9000); (b) PermissionError on an optional live file MUST fail closed (never erase
       an already-detected future ATOM row)!
    3. Arbitrary-precision Decimal & pre-midnight floor cutoffs:
       (a) `Decimal("1795425300.0000001999999999999999")` MUST floor to `...199` and reject `+200 ns` funding!
       (b) `Decimal("1795391999.999999900")` (`100 ns` before 2026-11-23T00:00:00Z midnight) MUST reject the unclosed
           2026-11-22 daily bar in forward preview with zero target weights!
    """
    from datetime import date, datetime, timedelta, timezone
    from decimal import Decimal
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq

    now_exact = 1795425300.0  # 2026-11-23T09:15:00Z
    d1_dir = tmp_path / "data" / "hl" / "live" / "d1"
    f_dir = tmp_path / "data" / "hl" / "live" / "funding"
    etf_live_dir = tmp_path / "data" / "etf_live"
    for d in (d1_dir, f_dir, etf_live_dir):
        d.mkdir(parents=True, exist_ok=True)
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    btc_idx = pd.date_range("2026-04-01", "2026-11-22", freq="D")
    closes = [1000.0 + float(i) for i in range(len(btc_idx))]
    assert closes[-1] == 1235.0
    btc_pq = d1_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        btc_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (now_exact - 600.0, now_exact - 600.0))
    orig_btc_bytes = btc_pq.read_bytes()

    f_idx = pd.date_range("2026-11-20T00:00:00Z", "2026-11-23T09:00:00Z", freq="h")
    f_pq = f_dir / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx)}, index=f_idx)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    orig_f_bytes = f_pq.read_bytes()

    # 1. HIGH #1: Research write interrupted after ledger commit -> forward tick runs -> next research write MUST succeed!
    cw_root = tmp_path / "r24_cross_wal"
    (cw_root / "state" / "paper" / "grand_main_stack").mkdir(parents=True, exist_ok=True)
    (cw_root / "state" / "paper" / "grand_main_stack" / "ENABLED").write_text("enabled\n", encoding="utf-8")
    p_fix1 = gm.build_grand_fixture_panel(n_days=140, seed=241)
    s1 = gm.run_complete_grand_main_study(p_fix1, run_lookahead_proof=False, include_full_system_omnibus=False)
    gm.persist_grand_main_artifacts(cw_root, s1)
    p_fix2 = gm.build_grand_fixture_panel(n_days=140, seed=242)
    s2 = gm.run_complete_grand_main_study(p_fix2, run_lookahead_proof=False, include_full_system_omnibus=False)
    orig_atomic = gm._atomic_write_text

    class _HardCrash(BaseException):
        pass

    def _crash_on_summary(path: Path, text: str) -> None:
        if path.name == "grand_main_summary.json":
            raise _HardCrash("simulated_sigkill_after_research_ledger_commit")
        orig_atomic(path, text)

    monkeypatch.setattr(gm, "_atomic_write_text", _crash_on_summary)
    with pytest.raises(_HardCrash, match="simulated_sigkill_after_research_ledger_commit"):
        gm.persist_grand_main_artifacts(cw_root, s2)
    monkeypatch.setattr(gm, "_atomic_write_text", orig_atomic)
    assert (cw_root / "state" / "paper" / "grand_main_stack" / ".apex_pending_commit.json").exists()
    assert gm.verify_grand_main_ledger(cw_root / "state" / "paper" / "grand_main_stack" / "grand_main_ledger.jsonl")["entries"] == 2
    # Forward tick runs while research WAL is pending -> must roll forward research summary cleanly (NOT delete WAL!)
    fwd_r = shadow.run_grand_main_forward_tick(
        cw_root, panel=p_fix2, now_ts=datetime(2025, 5, 22, 12, 0, 0, tzinfo=timezone.utc).timestamp(),
        enforce_freshness=False, dry_run=False, allow_fixture_write=True,
    )
    assert fwd_r["wrote_files"] is True
    # Subsequent research write MUST succeed with zero ledger_checkpoint_mismatch!
    pinfo3 = gm.persist_grand_main_artifacts(cw_root, s2)
    assert pinfo3["ledger_entries"] == 3

    # 2a. HIGH #2: Swapping BTC.parquet from 1235 -> 9000 right after direct-loader scan MUST still return 1235!
    orig_check = shadow.check_live_data_freshness
    swapped = [False]

    def _swap_after_scan(*args, **kwargs):
        res = orig_check(*args, **kwargs)
        if not swapped[0]:
            swapped[0] = True
            mut_closes = list(closes)
            mut_closes[-1] = 9000.0
            pq.write_table(
                pa.Table.from_pandas(pd.DataFrame({"c": mut_closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
                btc_pq,
                write_page_checksum=True,
            )
            os.utime(btc_pq, (now_exact - 600.0, now_exact - 600.0))
        return res

    monkeypatch.setattr(shadow, "check_live_data_freshness", _swap_after_scan)
    p_direct = gm.load_grand_main_real_panel_from_disk(tmp_path, start_date="2026-04-01", end_date="2026-11-22", now_ts=now_exact)
    monkeypatch.setattr(shadow, "check_live_data_freshness", orig_check)
    assert p_direct.has_unclosed_source_bar is False
    assert p_direct.hl_btc_close[-1] == pytest.approx(1235.0)
    btc_pq.write_bytes(orig_btc_bytes)
    os.utime(btc_pq, (now_exact - 600.0, now_exact - 600.0))

    # 2b. HIGH #2: PermissionError on optional file MUST NOT erase detected future ATOM row!
    atom_f = f_dir / "ATOM.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001]}, index=pd.DatetimeIndex([pd.Timestamp("2026-11-23T09:15:01Z")]))),
        atom_f,
        write_page_checksum=True,
    )
    os.utime(atom_f, (now_exact - 600.0, now_exact - 600.0))
    opt_csv = etf_live_dir / "SPY_D1.csv"
    opt_csv.write_text("time,close\n2026-11-22,501\n", encoding="utf-8")
    orig_stat = Path.stat

    def _perm_err_stat(self: Path, *args, **kwargs):
        if self.name == "SPY_D1.csv":
            raise PermissionError("simulated_permission_denied")
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _perm_err_stat)
    p_perm = gm.load_grand_main_real_panel_from_disk(tmp_path, start_date="2026-04-01", end_date="2026-11-22", now_ts=now_exact)
    monkeypatch.setattr(Path, "stat", orig_stat)
    assert p_perm.has_unclosed_source_bar is True
    atom_f.unlink()
    opt_csv.unlink()

    # 3a. HIGH #3: 32-digit Decimal("1795425300.0000001999999999999999") MUST floor to ...199 and reject +200ns funding!
    dec_199 = Decimal("1795425300.0000001999999999999999")
    assert gm._ts_to_exact_floor_ns(dec_199) == 1795425300_000_000_199
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001]}, index=pd.DatetimeIndex([pd.Timestamp("2026-11-23T09:15:00.000000200Z")]))),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))
    assert shadow.check_live_data_freshness(tmp_path, now_ts=dec_199)["passed"] is False
    assert gm.load_grand_main_real_panel_from_disk(tmp_path, end_date="2026-11-22", now_ts=dec_199).has_unclosed_source_bar is True
    f_pq.write_bytes(orig_f_bytes)
    os.utime(f_pq, (now_exact - 600.0, now_exact - 600.0))

    # 3b. HIGH #3: 100 ns before 2026-11-23T00:00:00Z midnight MUST treat 2026-11-22 daily bar as UNCLOSED (zero target weights)!
    pre_midnight = Decimal("1795391999.999999900")  # 2026-11-22T23:59:59.999999900Z
    f_idx_pre = pd.date_range("2026-11-20T00:00:00Z", "2026-11-22T23:00:00Z", freq="h")
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"rate": [0.0001] * len(f_idx_pre)}, index=f_idx_pre)),
        f_pq,
        write_page_checksum=True,
    )
    os.utime(btc_pq, (1795391400.0, 1795391400.0))
    os.utime(f_pq, (1795391400.0, 1795391400.0))
    for enf in (True, False):
        r_pre = shadow.run_grand_main_forward_tick(tmp_path, panel=None, now_ts=pre_midnight, enforce_freshness=enf, dry_run=True)
        assert r_pre["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
        assert r_pre["hl_only_target_weights"] == {}
        assert r_pre["all_exchanges_target_weights"] == {}
    # Also test injected panel directly at 100ns before midnight (bypassing disk freshness) -> STILL rejects unclosed 2026-11-22!
    inj = gm.build_grand_fixture_panel(n_days=60, seed=244)
    # Shift dates so final bar is 2026-11-22 (closes 2026-11-23T00:00:00Z = 1795392000 > pre_midnight!)
    from datetime import date, timedelta
    end_d = date(2026, 11, 22)
    shifted_dates = tuple((end_d - timedelta(days=59 - i)).isoformat() for i in range(60))
    inj_shifted = gm.GrandMarketPanel(
        dates=shifted_dates,
        sleeves=inj.sleeves,
        btc_returns=inj.btc_returns,
        btc_close=inj.btc_close,
        hl_btc_returns=inj.hl_btc_returns,
        hl_btc_close=inj.hl_btc_close,
    )
    r_inj = shadow.run_grand_main_forward_tick(tmp_path, panel=inj_shifted, now_ts=pre_midnight, enforce_freshness=False, dry_run=True)
    assert r_inj["status"] == "FAIL_CLOSED_STALE_OR_MISSING_DATA"
    assert r_inj["hl_only_target_weights"] == {}
    assert r_inj["all_exchanges_target_weights"] == {}

    # 4a. Live feed appearing AFTER an empty scan MUST NOT be read by direct loader (empty {} snapshot still mounts hermetic root)!
    emp_root = tmp_path / "r25_empty_scan"
    (emp_root / "data" / "hl" / "d1").mkdir(parents=True, exist_ok=True)
    (emp_root / "data" / "hl" / "live" / "d1").mkdir(parents=True, exist_ok=True)
    hist_btc = emp_root / "data" / "hl" / "d1" / "BTC.parquet"
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"c": closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
        hist_btc,
        write_page_checksum=True,
    )
    appeared = [False]

    def _appear_after_empty_scan(*args, **kwargs):
        res = orig_check(*args, **kwargs)
        if not appeared[0]:
            appeared[0] = True
            bad_closes = list(closes)
            bad_closes[-1] = 9999.0
            pq.write_table(
                pa.Table.from_pandas(pd.DataFrame({"c": bad_closes, "v": [1e6] * len(btc_idx)}, index=btc_idx)),
                emp_root / "data" / "hl" / "live" / "d1" / "BTC.parquet",
                write_page_checksum=True,
            )
        return res

    monkeypatch.setattr(shadow, "check_live_data_freshness", _appear_after_empty_scan)
    p_emp = gm.load_grand_main_real_panel_from_disk(emp_root, start_date="2026-04-01", end_date="2026-11-22", now_ts=now_exact)
    monkeypatch.setattr(shadow, "check_live_data_freshness", orig_check)
    assert p_emp.hl_btc_close[-1] == pytest.approx(1235.0)

    # 4b. PermissionError on the feed directory itself (`dpath.is_dir()`) MUST fail closed in both freshness & direct loader!
    orig_is_dir = Path.is_dir

    def _perm_err_is_dir(self: Path, *args, **kwargs):
        if self.name == "etf_live":
            raise PermissionError("simulated_dir_permission_denied")
        return orig_is_dir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_dir", _perm_err_is_dir)
    fr_dir_perm = shadow.check_live_data_freshness(tmp_path, now_ts=now_exact)
    p_dir_perm = gm.load_grand_main_real_panel_from_disk(tmp_path, start_date="2026-04-01", end_date="2026-11-22", now_ts=now_exact)
    monkeypatch.setattr(Path, "is_dir", orig_is_dir)
    assert fr_dir_perm["passed"] is False
    assert p_dir_perm.has_unclosed_source_bar is True
