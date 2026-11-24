"""Wave 21 comprehensive offline tests for:
1. Public multi-venue closed-bar feed refresher (`scripts/refresh_multi_venue_feeds.py`)
2. Per-venue freshness diagnostics (`inspect_multi_venue_freshness` & `venue_freshness`)
3. Independent incremental `$200,000.00` Forward Paper-Fill Book (`paper_book_state.json` + SHA-256 `paper_fills_ledger.jsonl`)
4. Unified All-Engines Shadow Telemetry (`unified_engines_status` across all 5 layers)
5. Windows Task Scheduler additions (`APEX grand paper`, `APEX multi-venue feeds`) in `scripts/install_all_tasks.ps1`
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import time
from typing import Any, Dict, List

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from apex.fund import apex_grand_combined_main_stack as gm
from apex.fund import grand_main_live_shadow as shadow
from apex.strategies.mt5_macro_fx_commodities_engine import MT5_INSTRUMENT_CATALOG
from scripts import refresh_multi_venue_feeds as mv


def _utc_ms(iso_s: str) -> int:
    dt = datetime.fromisoformat(iso_s.replace("Z", "+00:00"))
    return int(dt.timestamp() * 1000)


def _seed_hl_live(root: Path, now_ts: float, d1_date: str = "2026-11-23", fund_iso: str = "2026-11-24T00:00:00Z") -> None:
    d1_dir = root / "data" / "hl" / "live" / "d1"
    f_dir = root / "data" / "hl" / "live" / "funding"
    d1_dir.mkdir(parents=True, exist_ok=True)
    f_dir.mkdir(parents=True, exist_ok=True)
    p1 = d1_dir / "BTC.csv"
    p1.write_text(f"open_time,close\n{d1_date}T00:00:00Z,92000.0\n", encoding="utf-8")
    p2 = f_dir / "BTC.csv"
    p2.write_text(f"timestamp,fundingRate\n{fund_iso},0.0001\n", encoding="utf-8")
    for p in (p1, p2):
        os.utime(p, (now_ts - 600.0, now_ts - 600.0))


def _make_dated_panel(end_iso: str, n_days: int = 140, seed: int = 2026) -> gm.GrandMarketPanel:
    base = gm.build_grand_fixture_panel(n_days=n_days, seed=seed)
    end_d = date.fromisoformat(end_iso)
    dates = tuple((end_d - timedelta(days=n_days - 1 - i)).isoformat() for i in range(n_days))
    return gm.GrandMarketPanel(
        dates=dates,
        sleeves=base.sleeves,
        btc_returns=base.btc_returns,
        btc_close=base.btc_close,
        hl_btc_returns=base.btc_returns,
        hl_btc_close=base.btc_close,
        source_label=base.source_label,
        engines_loaded=base.engines_loaded,
    )


def _mock_http_fetcher(now_iso: str = "2026-11-24T00:25:00Z", *, geo_block_binance: bool = False):
    """Build deterministic mocked public REST responses including BOTH closed bars AND unclosed current-day candles."""
    day_closed_1 = _utc_ms("2026-11-22T00:00:00Z")
    day_closed_2 = _utc_ms("2026-11-23T00:00:00Z")
    day_unclosed = _utc_ms("2026-11-24T00:00:00Z")  # Current unclosed day at 2026-11-24T00:25:00Z!
    now_ms = _utc_ms(now_iso)

    def _fetch(url: str) -> Any:
        if "fapi.binance.com/fapi/v1/klines" in url or "api.binance.com/api/v3/klines" in url:
            if geo_block_binance:
                raise mv.GeoBlockedError(451, url)
            return [
                [day_closed_1, "90000", "91000", "89500", "90500", "1200", day_closed_1 + mv.DAY_MS - 1],
                [day_closed_2, "90500", "92500", "90100", "92000", "1500", day_closed_2 + mv.DAY_MS - 1],
                # Unclosed current-day candle MUST be rejected!
                [day_unclosed, "92000", "99999", "91000", "98000", "100", day_unclosed + mv.DAY_MS - 1],
            ]
        if "fapi.binance.com/fapi/v1/fundingRate" in url:
            if geo_block_binance:
                raise mv.GeoBlockedError(451, url)
            return [
                {"symbol": "BTCUSDT", "fundingTime": _utc_ms("2026-11-23T16:00:00Z"), "fundingRate": "0.00010"},
                {"symbol": "BTCUSDT", "fundingTime": _utc_ms("2026-11-24T00:00:00Z"), "fundingRate": "0.00012"},
                # Future funding row MUST be rejected!
                {"symbol": "BTCUSDT", "fundingTime": now_ms + 3_600_000, "fundingRate": "0.99999"},
            ]
        if "okx.com/api/v5/market/candles" in url:
            return {
                "code": "0",
                "msg": "",
                "data": [
                    # Unclosed bar (confirm="0" AND open+1d > now_ms)
                    [str(day_unclosed), "92000", "93000", "91500", "92500", "50", "0", "0", "0"],
                    # Closed bars (confirm="1")
                    [str(day_closed_2), "90500", "92200", "90000", "91900", "1300", "0", "0", "1"],
                    [str(day_closed_1), "89800", "90900", "89400", "90500", "1100", "0", "0", "1"],
                ],
            }
        if "api.bybit.com/v5/market/kline" in url:
            return {
                "retCode": 0,
                "retMsg": "OK",
                "result": {
                    "list": [
                        [str(day_unclosed), "92000", "94000", "91900", "93500", "40", "3700000"],
                        [str(day_closed_2), "90400", "92100", "90100", "91950", "1400", "128000000"],
                        [str(day_closed_1), "89700", "90800", "89200", "90400", "1050", "95000000"],
                    ]
                },
            }
        raise ValueError(f"Unexpected URL in offline test: {url}")

    return _fetch


def _mock_etf_downloader(*, fail_symbols: set[str] | None = None):
    fail_set = fail_symbols or set()

    def _dl(sym: str) -> pd.DataFrame:
        if sym in fail_set:
            raise ConnectionError(f"simulated_etf_error_{sym}")
        # Includes BOTH closed days (Nov 22, Nov 23) AND an unclosed current day (Nov 24) that MUST be rejected!
        idx = pd.DatetimeIndex([
            pd.Timestamp("2026-11-22"),
            pd.Timestamp("2026-11-23"),
            pd.Timestamp("2026-11-24"),
        ])
        return pd.DataFrame(
            {
                "Open": [100.0, 101.0, 102.0],
                "High": [101.5, 102.5, 199.0],
                "Low": [99.5, 100.5, 101.0],
                "Close": [101.0, 102.0, 188.0],
                "Volume": [1_000_000.0, 1_100_000.0, 50_000.0],
            },
            index=idx,
        )

    return _dl


# ---------------------------------------------------------------------------
# 1. Public Multi-Venue Feed Refresher Tests (100% Offline Mocked)
# ---------------------------------------------------------------------------
def test_multi_venue_feed_refresher_closed_bars_28_mt5_etfs_and_archive_isolation(tmp_path: Path) -> None:
    assert mv.EXECUTION_MODE == "READ_ONLY_PUBLIC_REST"
    assert mv.LIVE_ORDER_CAPABLE is False
    assert mv.API_KEYS_USED is False
    assert len(mv.ALL_MT5_ETF_SYMBOLS) == 28
    assert set(mv.ALL_MT5_ETF_SYMBOLS) == set(MT5_INSTRUMENT_CATALOG.keys())

    # Seed immutable historical archives to prove they are NEVER mutated!
    hist_etf = tmp_path / "data" / "etf" / "SPY_D1.csv"
    hist_etf.parent.mkdir(parents=True, exist_ok=True)
    hist_etf_content = "time,open,high,low,close,volume\n2026-11-21,200.0,202.0,199.0,202.0,500000\n2026-11-22,202.0,204.0,201.0,202.0,510000\n"
    hist_etf.write_text(hist_etf_content, encoding="utf-8")

    hist_uni = tmp_path / "data" / "universe" / "BTCUSDT.parquet"
    hist_uni.parent.mkdir(parents=True, exist_ok=True)
    hist_uni.write_bytes(b"SENTINEL_UNIVERSE")

    # 1. Dry-run MUST write ZERO files anywhere
    dry_res = mv.refresh_all_venues(
        tmp_path,
        now_utc="2026-11-24T00:25:00Z",
        dry_run=True,
        crypto_symbols=("BTC", "ETH"),
        http_get_json=_mock_http_fetcher("2026-11-24T00:25:00Z"),
        etf_downloader=_mock_etf_downloader(),
        sleep_fn=lambda _: None,
    )
    assert dry_res["dry_run"] is True
    assert dry_res["wrote_files"] is False
    assert dry_res["all_ok"] is True
    assert dry_res["venues"]["etf_live_mt5"]["symbols_updated"] == 28
    assert not (tmp_path / "data" / "live_multi_venue").exists()
    assert not (tmp_path / "data" / "etf_live").exists()

    # 2. Full refresh writes isolated parquets/CSVs + atomic refresh_status.json with strictly closed bars only!
    res = mv.refresh_all_venues(
        tmp_path,
        now_utc="2026-11-24T00:25:00Z",
        dry_run=False,
        crypto_symbols=("BTC", "ETH"),
        http_get_json=_mock_http_fetcher("2026-11-24T00:25:00Z"),
        etf_downloader=_mock_etf_downloader(),
        sleep_fn=lambda _: None,
    )
    assert res["wrote_files"] is True
    assert res["all_ok"] is True
    assert res["cutoff_closed_bar_date"] == "2026-11-23"

    # Verify refresh_status.json strict RFC-8259 JSON and required per-venue keys
    status_path = tmp_path / "data" / "live_multi_venue" / "refresh_status.json"
    assert status_path.is_file()
    status_doc = gm.loads_strict_json_object(status_path.read_text(encoding="utf-8"))
    for vkey in mv.ALL_VENUE_KEYS:
        v = status_doc["venues"][vkey]
        assert v["ok"] is True
        assert v["symbols_updated"] >= 2
        assert v["last_bar_date"] in ("2026-11-23", "2026-11-24")  # funding has 00:00Z on Nov 24
        assert "error" in v and v["error"] is None
        assert v["as_of_utc"] == "2026-11-24T00:25:00Z"

    # Verify ALL 5 crypto venue dirs have valid CRC32-checksummed parquets with NO unclosed Nov 24 D1 candle!
    now_ns = gm._ts_to_exact_floor_ns(_utc_ms("2026-11-24T00:25:00Z") / 1000.0)
    for rel in (
        "data/live_multi_venue/binance/perp_d1/BTCUSDT.parquet",
        "data/live_multi_venue/binance/spot_d1/BTCUSDT.parquet",
        "data/live_multi_venue/okx/perp_d1/BTCUSDT.parquet",
        "data/live_multi_venue/bybit/perp_d1/BTCUSDT.parquet",
    ):
        p = tmp_path / rel
        assert p.is_file(), rel
        pf = pq.ParquetFile(p, page_checksum_verification=True)
        df = pf.read().to_pandas()
        pf.close()
        assert df.index.max() == pd.Timestamp("2026-11-23"), (rel, df.index)
        bounds_ns, err, _ = shadow._inspect_feed_file_with_bytes_ns(p)
        assert err is None and bounds_ns is not None and bounds_ns[1] <= now_ns

    # Verify Binance funding parquet rejected the future +1h row
    bf = tmp_path / "data" / "live_multi_venue" / "binance" / "funding" / "BTCUSDT.parquet"
    df_f = pd.read_parquet(bf)
    assert len(df_f) == 2
    assert df_f.index.max() == pd.Timestamp("2026-11-24T00:00:00Z")

    # Verify ALL 28 MT5 ETF symbols written in BOTH CSV (preserving existing format) AND Parquet, with Nov 24 dropped!
    etf_live_dir = tmp_path / "data" / "etf_live"
    for sym in MT5_INSTRUMENT_CATALOG:
        assert (etf_live_dir / f"{sym}_D1.csv").is_file()
        assert (etf_live_dir / f"{sym}_D1.parquet").is_file()
    spy_csv = pd.read_csv(etf_live_dir / "SPY_D1.csv", index_col=0, parse_dates=True)
    assert spy_csv.index.max() == pd.Timestamp("2026-11-23")
    # Dividend-adjusted splice from data/etf/SPY_D1.csv (202.0 / 101.0 = 2.0x scale on Nov 23 close 102.0 -> 204.0!)
    assert float(spy_csv.loc[pd.Timestamp("2026-11-23"), "close"]) == pytest.approx(204.0)
    assert pd.Timestamp("2026-11-21") in spy_csv.index

    # Historical archives MUST remain bit-for-bit untouched!
    assert hist_etf.read_text(encoding="utf-8") == hist_etf_content
    assert hist_uni.read_bytes() == b"SENTINEL_UNIVERSE"

    # Hard write containment refuses protected paths
    for bad in (
        tmp_path / "state" / "mainnet" / "x.json",
        tmp_path / "data" / "universe" / "BTCUSDT.parquet",
        tmp_path / "data" / "binance_spot" / "BTCUSDT.parquet",
        tmp_path / "data" / "depth" / "BTC.parquet",
        tmp_path / "data" / "etf" / "SPY_D1.csv",
    ):
        with pytest.raises(ValueError, match="FAIL_CLOSED_"):
            mv._assert_safe_output_path(tmp_path, bad)


def test_multi_venue_refresher_graceful_geoblock_and_per_symbol_etf_failures(tmp_path: Path) -> None:
    res = mv.refresh_all_venues(
        tmp_path,
        now_utc="2026-11-24T00:25:00Z",
        dry_run=False,
        crypto_symbols=("BTC", "ETH"),
        http_get_json=_mock_http_fetcher("2026-11-24T00:25:00Z", geo_block_binance=True),
        etf_downloader=_mock_etf_downloader(fail_symbols={"WEAT", "CORN"}),
        retries=0,
        sleep_fn=lambda _: None,
    )
    # Binance skipped gracefully on 451 geo-block while OKX, Bybit, and 26/28 ETFs still succeed!
    assert res["venues"]["binance_perp_d1"]["ok"] is False
    assert res["venues"]["binance_perp_d1"]["geo_blocked"] is True
    assert res["venues"]["okx_perp_d1"]["ok"] is True
    assert res["venues"]["bybit_perp_d1"]["ok"] is True
    assert res["venues"]["etf_live_mt5"]["ok"] is True
    assert res["venues"]["etf_live_mt5"]["symbols_updated"] == 26
    assert res["venues"]["etf_live_mt5"]["symbols_failed"] == 2
    assert set(res["venues"]["etf_live_mt5"]["symbol_errors"].keys()) == {"WEAT", "CORN"}


# ---------------------------------------------------------------------------
# 2. Per-Venue Freshness Diagnostics (`venue_freshness`) Tests
# ---------------------------------------------------------------------------
def test_per_venue_freshness_diagnostics_never_blends_stale_non_hl_into_live(tmp_path: Path) -> None:
    now_ts = datetime(2026, 11, 24, 1, 0, 0, tzinfo=timezone.utc).timestamp()
    _seed_hl_live(tmp_path, now_ts, d1_date="2026-11-23", fund_iso="2026-11-24T00:00:00Z")

    # Fresh OKX parquet (1h old) + STALE Binance parquet (72h old) + ABSENT Bybit
    okx_p = tmp_path / "data" / "live_multi_venue" / "okx" / "perp_d1" / "BTCUSDT.parquet"
    okx_p.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"close": [92000.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-11-23")], name="time"))),
        okx_p,
        write_page_checksum=True,
    )
    os.utime(okx_p, (now_ts - 1800.0, now_ts - 1800.0))

    bn_p = tmp_path / "data" / "live_multi_venue" / "binance" / "perp_d1" / "BTCUSDT.parquet"
    bn_p.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pa.Table.from_pandas(pd.DataFrame({"close": [88000.0]}, index=pd.DatetimeIndex([pd.Timestamp("2026-11-19")], name="time"))),
        bn_p,
        write_page_checksum=True,
    )
    os.utime(bn_p, (now_ts - 72.0 * 3600.0, now_ts - 72.0 * 3600.0))

    vf = shadow.inspect_multi_venue_freshness(tmp_path, now_ts=now_ts)
    assert vf["hl_live_ready"] is True
    assert vf["venues"]["hl_live_d1"]["status"] == "fresh"
    assert vf["venues"]["okx_perp_d1"]["status"] == "fresh"
    assert vf["venues"]["okx_perp_d1"]["last_bar_date"] == "2026-11-23"
    assert vf["venues"]["binance_perp_d1"]["status"] == "stale"
    assert vf["venues"]["binance_perp_d1"]["age_hours"] >= 72.0
    assert vf["venues"]["bybit_perp_d1"]["status"] == "absent"
    assert vf["venues"]["bybit_perp_d1"]["age_hours"] is None
    # Non-HL stale feed MUST NEVER be blended into fake "live ready" status!
    assert vf["any_non_hl_stale"] is True
    assert vf["non_hl_live_ready"] is False


# ---------------------------------------------------------------------------
# 3. Independent $200,000.00 Forward Paper-Fill Book + Unified 5-Layer Tick
# ---------------------------------------------------------------------------
def test_independent_200k_forward_paper_book_settlement_idempotency_and_unified_5_layers(tmp_path: Path) -> None:
    gate = tmp_path / "state" / "paper" / "grand_main_stack" / "ENABLED"
    gate.parent.mkdir(parents=True, exist_ok=True)
    gate.write_text("enabled\n", encoding="utf-8")

    # Seed parallel live paper engines in state/ to verify honest read-only rollup
    (tmp_path / "state" / "twin_exec").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "twin_exec" / "status.json").write_text(
        json.dumps({"connected": True, "halt": False, "equity": 102345.67, "day_pnl": 412.5, "open": [{"pair": "BTC/ETH"}], "counts": {"entered": 4, "closed": 3}, "ran": "2026-11-24T00:20:00Z"}),
        encoding="utf-8",
    )
    (tmp_path / "state" / "crypto_book").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "crypto_book" / "paper.json").write_text(
        json.dumps({"equity": 104500.25, "qty": {"BTC": 0.5, "ETH": -2.0}, "last_bar": "2026-11-24T00:00:00Z"}),
        encoding="utf-8",
    )
    (tmp_path / "state" / "crypto_book" / "health.json").write_text(
        json.dumps({"last_ok": "2026-11-24T00:05:00Z", "consecutive_errors": 0}),
        encoding="utf-8",
    )
    for runner, eq in (("stack", 51200.0), ("stack_lab", 25400.0)):
        rdir = tmp_path / "state" / "hl_core_exec" / runner
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "last_run.json").write_text(json.dumps({"ran": "2026-11-24T00:10:00Z", "status": "ok", "margin_use": 0.42}), encoding="utf-8")
        (rdir / "paper_venue.json").write_text(json.dumps({"equity": eq}), encoding="utf-8")

    # Tick 1: Day 2026-11-22 -> initializes fresh $200,000.00 paper book (separate from backtest NAV!)
    t1_ts = datetime(2026, 11, 23, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    _seed_hl_live(tmp_path, t1_ts, d1_date="2026-11-22", fund_iso="2026-11-23T08:00:00Z")
    p_day1 = _make_dated_panel("2026-11-22", n_days=140, seed=77)
    r1 = shadow.run_grand_main_forward_tick(
        tmp_path,
        panel=p_day1,
        now_ts=t1_ts,
        allow_fixture_write=True,
    )
    assert r1["wrote_files"] is True
    assert r1["execution_mode"] == "PAPER_SHADOW_ONLY"
    assert r1["live_order_capable"] is False

    # Verify strict RFC-8259 JSON serialization
    assert json.dumps(r1, allow_nan=False)

    # Verify independent $200,000.00 paper book on inception tick
    pb1 = r1["forward_paper_book"]
    assert pb1["starting_nav_usd"] == "200000.00"
    assert pb1["nav_usd"] == "200000.00"
    assert pb1["last_settled_date"] == "2026-11-22"
    assert pb1["settled_bars"] == 0
    assert pb1["settlement_action"] == "INITIALIZED_FRESH_200K"
    assert pb1["exact_conservation_passed"] is True
    assert pb1["conservation_residual_usd"] == "0.00"
    assert pb1["max_venue_margin_util"] <= 0.80 + 1e-9
    assert pb1["separate_from_historical_backtest"] is True
    assert pb1["fee_schedule_verified"] is False
    # Historical backtest NAV is strictly separated from fresh $200,000.00 forward paper book!
    assert r1["all_exchanges_separate_snapshot"]["ending_nav_usd"] != "200000.00"

    out_dir = tmp_path / "state" / "paper" / "grand_main_stack"
    assert (out_dir / "paper_book_state.json").is_file()
    assert (out_dir / "paper_fills_ledger.jsonl").is_file()
    ver1 = shadow.verify_paper_fills_ledger(out_dir / "paper_fills_ledger.jsonl")
    assert ver1["valid"] is True and ver1["entries"] == 1

    # Verify ALL 5 unified engine layers reported together with strict provenance separation!
    ue = r1["unified_engines_status"]
    assert set(ue.keys()) == {
        "real_pc_grand_stack",
        "omnibus_82_model",
        "total_system_12pillar",
        "flashloan_mev_6vector",
        "live_parallel_paper_engines",
    }
    assert ue["real_pc_grand_stack"]["forward_paper_book"]["nav_usd"] == "200000.00"
    assert ue["omnibus_82_model"]["provenance_tier"] == "OFFLINE_FULL_SYSTEM_INFRA_MODEL"
    assert ue["omnibus_82_model"]["external_infra_sleeves_count"] == 16
    assert ue["omnibus_82_model"]["is_live_data"] is False
    assert "separate_margin_max_prop_50v" in ue["omnibus_82_model"]
    assert "prime_custody_max_prop_50v" in ue["omnibus_82_model"]

    ts12 = ue["total_system_12pillar"]
    assert ts12["provenance_tier"] == "OFFLINE_CALIBRATED_12PILLAR_MODEL"
    assert ts12["pillar_count"] == 12
    assert ts12["is_live_data"] is False
    assert ts12["lookahead_proof_passed"] is True
    assert ts12["dynamic_ratchet_total_cagr_pct"] == pytest.approx(86.39, abs=0.2)
    assert ts12["prop_35v_cagr_pct"] == pytest.approx(125.17, abs=0.2)
    assert ts12["max_prop_50v_cagr_pct"] == pytest.approx(144.73, abs=0.2)

    fl = ue["flashloan_mev_6vector"]
    assert fl["mode"] == "DRY_RUN_PLAN_ONLY"
    assert fl["live_order_capable"] is False
    assert fl["vectors_evaluated"] == 6
    assert fl["selected_count"] == 6
    assert fl["safety_verifier_8gates"]["gates_total"] == 8
    assert fl["safety_verifier_8gates"]["gates_passed"] == 8
    assert fl["safety_verifier_8gates"]["approved_for_private_sim"] is True

    lpe = ue["live_parallel_paper_engines"]
    assert lpe["provenance_tier"] == "LIVE_FORWARD_ON_DISK_READONLY"
    assert lpe["engines"]["twin_exec"]["present"] is True
    assert lpe["engines"]["twin_exec"]["status"] == "ACTIVE"
    assert lpe["engines"]["crypto_book"]["present"] is True
    assert lpe["engines"]["hl_core_exec"]["stack"]["present"] is True
    assert lpe["engines"]["hl_core_exec"]["stack_lab"]["present"] is True
    # Absent engines MUST honestly report ABSENT (never fabricated!)
    assert lpe["engines"]["hl_core_exec"]["stack_core"]["present"] is False
    assert lpe["engines"]["hl_core_exec"]["stack_core"]["status"] == "ABSENT"
    assert lpe["engines"]["outcome_taker"]["present"] is False
    assert lpe["engines"]["whale_exit"]["present"] is False
    assert lpe["engines"]["xyz_orb"]["present"] is False

    # Tick 1b: Duplicate bar_date (2026-11-22) at +1 hour -> MUST refuse duplicate settlement (idempotent!)
    r1_dup = shadow.run_grand_main_forward_tick(
        tmp_path,
        panel=p_day1,
        now_ts=t1_ts + 3600.0,
        allow_fixture_write=True,
    )
    assert r1_dup["forward_paper_book"]["settlement_action"] == "SKIPPED_DUPLICATE_BAR_DATE"
    assert r1_dup["forward_paper_book"]["settled_this_tick"] is False
    assert r1_dup["forward_paper_book"]["nav_usd"] == "200000.00"
    assert shadow.verify_paper_fills_ledger(out_dir / "paper_fills_ledger.jsonl")["entries"] == 1

    # Tick 2: New closed bar_date 2026-11-23 (> last_settled_date 2026-11-22) -> Settles MTM + funding + crossing costs + idle yield!
    t2_ts = datetime(2026, 11, 24, 9, 0, 0, tzinfo=timezone.utc).timestamp()
    _seed_hl_live(tmp_path, t2_ts, d1_date="2026-11-23", fund_iso="2026-11-24T08:00:00Z")
    p_day2 = _make_dated_panel("2026-11-23", n_days=141, seed=77)
    r2 = shadow.run_grand_main_forward_tick(
        tmp_path,
        panel=p_day2,
        now_ts=t2_ts,
        allow_fixture_write=True,
    )
    pb2 = r2["forward_paper_book"]
    assert pb2["settlement_action"] == "SETTLED_NEW_BAR"
    assert pb2["settled_this_tick"] is True
    assert pb2["settled_bars"] == 1
    assert pb2["last_settled_date"] == "2026-11-23"
    assert Decimal(pb2["cum_crossing_cost_usd"]) > Decimal("0.00")  # No-mid-fill crossing cost strictly charged!
    assert Decimal(pb2["cum_idle_yield_usd"]) >= Decimal("0.00")
    assert pb2["max_venue_margin_util"] <= 0.80 + 1e-9
    assert pb2["conservation_residual_usd"] == "0.00"
    assert pb2["exact_conservation_passed"] is True
    # Independent manual conservation verification from persisted paper_book_state.json
    st2 = gm.loads_strict_json_object((out_dir / "paper_book_state.json").read_text(encoding="utf-8"))
    expected_nav = (
        Decimal(st2["starting_nav_usd"])
        + Decimal(st2["cum_mtm_pnl_usd"])
        + Decimal(st2["cum_funding_pnl_usd"])
        + Decimal(st2["cum_idle_yield_usd"])
        + Decimal(st2["cum_insolvency_writeoff_usd"])
        - Decimal(st2["cum_crossing_cost_usd"])
    )
    assert Decimal(st2["nav_usd"]) == expected_nav
    ver2 = shadow.verify_paper_fills_ledger(out_dir / "paper_fills_ledger.jsonl")
    assert ver2["valid"] is True and ver2["entries"] == 2

    # Tampering paper_fills_ledger.jsonl MUST fail closed on next tick!
    fills_p = out_dir / "paper_fills_ledger.jsonl"
    lines = fills_p.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[-1])
    tampered["crossing_cost_usd"] = "0.00"
    lines[-1] = json.dumps(tampered)
    fills_p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert shadow.verify_paper_fills_ledger(fills_p)["valid"] is False
    with pytest.raises(ValueError, match="FAIL_CLOSED_CORRUPTED_PAPER_BOOK_LEDGER"):
        shadow.run_grand_main_forward_tick(
            tmp_path,
            panel=p_day2,
            now_ts=t2_ts + 3600.0,
            allow_fixture_write=True,
        )


def test_paper_book_spot_and_venue_costs_margin_cap_halt_and_cli_force(tmp_path: Path, capsys) -> None:
    # Verify exact per-venue crossing cost schedule (HL 6.5bp, Binance/OKX/Bybit 7bp, Spot 10bp, MT5 2bp)
    assert shadow.PAPER_BOOK_VENUE_COST_MODEL_BP["hyperliquid_perp"]["total_side_bp"] == 6.5
    assert shadow.PAPER_BOOK_VENUE_COST_MODEL_BP["binance_cex"]["total_side_bp"] == 7.0
    assert shadow.PAPER_BOOK_VENUE_COST_MODEL_BP["okx_bybit_cex"]["total_side_bp"] == 7.0
    assert shadow.PAPER_BOOK_VENUE_COST_MODEL_BP["spot_leg"]["total_side_bp"] == 10.0
    assert shadow.PAPER_BOOK_VENUE_COST_MODEL_BP["ic_markets_mt5"]["fee_bp"] == 0.35
    assert shadow.PAPER_BOOK_VENUE_COST_MODEL_BP["ic_markets_mt5"]["total_side_bp"] == 2.0

    # Verify standalone 80% per-venue margin cap clamps excessive target weights cleanly
    sl_hl = gm.GrandSleeveSeries(
        sleeve_id="test_hl_oversized",
        label="Test HL",
        engine_id="test",
        wave_cohort="LIVE_CORE",
        pillar="LIVE_CORE_EARLY_NOV",
        hl_only_eligible=True,
        daily_returns=(0.01,) * 40,
    )
    clamped, v_utils, max_u, agg_u = shadow._clamp_weights_standalone_venue_margin(
        {"test_hl_oversized": 10.0},
        {"test_hl_oversized": sl_hl},
        {"hyperliquid_perp": 0.25, "binance_cex": 0.25, "okx_bybit_cex": 0.12, "ic_markets_mt5": 0.18, "deribit_defi_pred": 0.14, "hip3_builder": 0.06},
    )
    assert max_u <= 0.80
    assert v_utils["hyperliquid_perp"] <= 0.80
    assert agg_u <= 0.80
    assert clamped["test_hl_oversized"] < 10.0

    # Verify Gate 8 blocks flashloan bundle when HALT flag is active
    fl_halted = shadow._build_flashloan_mev_6vector_status(
        starting_capital_usd=Decimal("200000.00"),
        halt_flag_active=True,
    )
    assert fl_halted["safety_verifier_8gates"]["approved_for_private_sim"] is False
    assert fl_halted["safety_verifier_8gates"]["verdict"] == "BLOCKED_UNSAFE"

    # Verify CLI --now-utc and --force flags work seamlessly in --fixture preview mode
    rc = shadow.main([
        "--root", str(tmp_path),
        "--fixture",
        "--force",
        "--now-utc", "2026-11-24T00:35:00Z",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["status"] == "DRY_RUN_PREVIEW"
    assert cli_out["live_order_capable"] is False
    assert cli_out["paper_book_nav_usd"] == "200000.00"
    assert len(cli_out["unified_layers"]) == 5


# ---------------------------------------------------------------------------
# 4. Windows Task Scheduler Definitions in `scripts/install_all_tasks.ps1`
# ---------------------------------------------------------------------------
def test_install_all_tasks_registers_grand_paper_and_multi_venue_feeds() -> None:
    src = Path("scripts/install_all_tasks.ps1").read_text(encoding="utf-8")
    assert src.isascii()

    assert src.count('Install-Task "APEX grand paper"') == 1
    assert src.count('Install-Task "APEX multi-venue feeds"') == 1

    gp_idx = src.index('$grandPaper = New-ScheduledTaskAction')
    mv_idx = src.index('$mvFeeds = New-ScheduledTaskAction')
    gp_block = src[gp_idx:mv_idx]
    mv_block = src[mv_idx:src.index('# The Control Center', mv_idx)]

    assert "-B -X specialize=0 -m apex.fund.grand_main_live_shadow" in gp_block
    assert "--if-due --min-interval-min 55" in gp_block
    assert "(Next-At 35 0)" in gp_block
    assert "-ExecutionTimeLimit (New-TimeSpan -Minutes 15)" in gp_block
    assert "-MultipleInstances IgnoreNew" in gp_block

    assert "-B -X specialize=0" in mv_block
    assert "refresh_multi_venue_feeds.py" in mv_block
    assert "New-ScheduledTaskTrigger -Daily -At $utcFeedAt" in mv_block
    assert "-MultipleInstances IgnoreNew" in mv_block
    assert "mainnet" not in gp_block.lower()
    assert "mainnet" not in mv_block.lower()
