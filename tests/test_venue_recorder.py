"""apex/venue_recorder: faked replies, one venue down at a time, the files and interval_of."""
import json
import time
from datetime import datetime, timezone

import pytest

from apex import venue_recorder as vr
from apex.venue_profiles import settlements

NOW = datetime(2026, 11, 20, 10, 0, 5, tzinfo=timezone.utc)


def fake_get(url, params=None, timeout=None):
    if url.endswith("/fapi/v1/premiumIndex"):
        return [{"symbol": "BTCUSDT", "lastFundingRate": "0.0001", "nextFundingTime": 1763625600000, "time": 1763600000000},
                {"symbol": "ONEUSDT", "lastFundingRate": "-0.002", "nextFundingTime": 1763604000000, "time": 1763600000000},
                {"symbol": "ETHUSDT", "lastFundingRate": "0.00005", "nextFundingTime": 1763625600000, "time": 1763600000000},
                {"symbol": "BAD", "lastFundingRate": ""}]
    if url.endswith("/fapi/v1/fundingInfo"):
        return [{"symbol": "ONEUSDT", "fundingIntervalHours": 1}, {"symbol": "ETHUSDT", "fundingIntervalHours": 4}]
    if "bybit" in url:
        return {"retCode": 0, "time": 1763600001000, "result": {"list": [
            {"symbol": "BTCUSDT", "fundingRate": "0.0001", "nextFundingTime": "1763625600000", "fundingIntervalHour": "8"},
            {"symbol": "XUSDT", "fundingRate": "0.0003", "nextFundingTime": "1763611200000", "fundingIntervalHour": "4"},
            {"symbol": "BTC-26DEC25", "fundingRate": "", "nextFundingTime": "", "fundingIntervalHour": ""}]}}
    if "okx" in url:
        assert params == {"instId": "ANY"}
        return {"code": "0", "data": [{"instId": "BTC-USDT-SWAP", "fundingRate": "0.00012", "fundingTime": "1763625600000",
                                       "nextFundingTime": "1763654400000", "ts": "1763600002000"}]}
    raise AssertionError(url)


def fake_post(url, body, timeout=None):
    assert body == {"type": "predictedFundings"}
    return [["BTC", [["HlPerp", {"fundingRate": "0.0000125", "nextFundingTime": 1763604000000, "fundingIntervalHours": 1}],
                     ["BinPerp", {"fundingRate": "0.0001", "nextFundingTime": 1763625600000, "fundingIntervalHours": 8}]]],
            ["ETH", [["BinPerp", {"fundingRate": "0.0001"}]]]]


def lines(p):
    import gzip
    return [json.loads(x) for x in gzip.open(p, "rt", encoding="utf-8").read().splitlines()]


def test_all_venues_written(tmp_path):
    out = vr.record(tmp_path, NOW, fake_get, fake_post)
    assert out == {"binance": 3, "bybit": 2, "okx": 1, "hyperliquid": 1}
    b = {r["symbol"]: r for r in lines(tmp_path / "binance" / "2026-11-20.jsonl.gz")}
    assert b["BTCUSDT"]["interval_h"] == 8 and b["BTCUSDT"]["interval_src"] == "default"
    assert b["ONEUSDT"]["interval_h"] == 1 and b["ETHUSDT"]["interval_h"] == 4 and b["ETHUSDT"]["interval_src"] == "fundingInfo"
    assert b["BTCUSDT"]["rate"] == 0.0001 and b["BTCUSDT"]["venue_ts"] == 1763600000000
    assert b["BTCUSDT"]["read_at"] == "2026-11-20T10:00:05+00:00"
    assert {r["symbol"]: r["interval_h"] for r in lines(tmp_path / "bybit" / "2026-11-20.jsonl.gz")} == {"BTCUSDT": 8, "XUSDT": 4}
    o = lines(tmp_path / "okx" / "2026-11-20.jsonl.gz")[0]
    assert o["interval_h"] == 8 and o["interval_src"] == "derived" and o["venue_ts"] == 1763600002000
    h = lines(tmp_path / "hyperliquid" / "2026-11-20.jsonl.gz")
    assert len(h) == 1 and h[0]["symbol"] == "BTC" and h[0]["interval_h"] == 1 and h[0]["venue_ts"] is None
    runs = lines(tmp_path / "_runs" / "2026-11-20.jsonl.gz")
    assert [r["venue"] for r in runs] == ["binance", "bybit", "okx", "hyperliquid"] and all(r["ok"] for r in runs)


def test_one_venue_down_does_not_stop_the_others(tmp_path):
    def get(url, params=None, timeout=None):
        if "okx" in url:
            raise ConnectionError("dns failure")
        return fake_get(url, params, timeout)
    out = vr.record(tmp_path, NOW, get, fake_post)
    assert out["okx"].startswith("failed: ConnectionError") and out["binance"] == 3 and out["bybit"] == 2 and out["hyperliquid"] == 1
    assert not (tmp_path / "okx").exists()
    run = {r["venue"]: r for r in lines(tmp_path / "_runs" / "2026-11-20.jsonl.gz")}
    assert run["okx"]["ok"] is False and "dns failure" in run["okx"]["error"] and run["binance"]["ok"] is True


def test_every_venue_down_still_returns(tmp_path):
    def boom(*a, **k):
        raise TimeoutError("down")
    out = vr.record(tmp_path, NOW, boom, boom)
    assert all(v.startswith("failed") for v in out.values())
    assert len(lines(tmp_path / "_runs" / "2026-11-20.jsonl.gz")) == 4


def test_binance_funding_info_down_keeps_rates_without_interval(tmp_path):
    def get(url, params=None, timeout=None):
        if url.endswith("fundingInfo"):
            raise ConnectionError("x")
        return fake_get(url, params, timeout)
    vr.record(tmp_path, NOW, get, fake_post, venues={"binance": vr.read_binance})
    rows = lines(tmp_path / "binance" / "2026-11-20.jsonl.gz")
    assert len(rows) == 3 and all(r["interval_h"] is None and r["interval_src"] is None for r in rows)
    assert vr.interval_of("binance", "BTCUSDT", tmp_path) is None


def test_unparsable_reply_is_a_failure_not_a_row(tmp_path):
    out = vr.record(tmp_path, NOW, lambda *a, **k: {"retCode": 10001, "result": {}}, lambda *a, **k: {"oops": 1})
    assert all(v.startswith("failed") for v in out.values())
    assert not (tmp_path / "bybit").exists()


def test_hung_venue_times_out_alone(tmp_path):
    def slow(read_get, read_post, read_at):
        time.sleep(5)
        return []
    t0 = time.monotonic()
    out = vr.record(tmp_path, NOW, fake_get, fake_post, venues={"okx": slow, "bybit": vr.read_bybit}, deadline_s=0.3)
    assert time.monotonic() - t0 < 2
    assert out["okx"].startswith("failed: timeout") and out["bybit"] == 2


def test_reads_append_and_interval_of_uses_latest_file(tmp_path):
    vr.record(tmp_path, NOW, fake_get, fake_post)
    vr.record(tmp_path, NOW.replace(hour=11), fake_get, fake_post)
    assert len(lines(tmp_path / "binance" / "2026-11-20.jsonl.gz")) == 6
    assert vr.interval_of("binance", "ETHUSDT", tmp_path) == 4
    assert vr.interval_of("binance", "ONEUSDT", tmp_path) == 1
    assert vr.interval_of("binance", "NOPE", tmp_path) is None
    assert vr.interval_of("bybit", "XUSDT", tmp_path) == 4
    # a newer day's file wins, and a torn last line is skipped
    import gzip
    p = tmp_path / "binance" / "2026-11-21.jsonl.gz"
    with gzip.open(p, "wt", encoding="utf-8") as f:
        f.write(json.dumps({"symbol": "ETHUSDT", "interval_h": 1}) + "\n" + '{"symbol": "ETH')
    assert vr.interval_of("binance", "ETHUSDT", tmp_path) == 1
    assert vr.interval_of("deribit", "X", tmp_path) is None


def test_interval_of_feeds_settlements(tmp_path):
    vr.record(tmp_path, NOW, fake_get, fake_post)
    s, e = datetime(2026, 11, 20, 0, tzinfo=timezone.utc), datetime(2026, 11, 21, 0, tzinfo=timezone.utc)
    four = settlements("binance", s, e, interval_h=vr.interval_of("binance", "ETHUSDT", tmp_path))
    default = settlements("binance", s, e, interval_h=vr.interval_of("binance", "MISSING", tmp_path))
    assert len(four) == 6 and len(default) == 3


def test_non_dividing_interval_is_refused(tmp_path):
    (tmp_path / "okx").mkdir()
    (tmp_path / "okx" / "2026-11-20.jsonl.gz").write_text(json.dumps({"symbol": "A", "interval_h": 5}) + "\n")
    assert vr.interval_of("okx", "A", tmp_path) is None


def test_fund_tick_runs_the_recorders_in_their_own_short_processes_before_fwd_desk():
    from pathlib import Path
    src = Path("scripts/fund_tick.py").read_text(encoding="utf-8")
    calls = [line.strip().split('"')[1] for line in src.splitlines() if line.strip().startswith('isolated("')]
    assert calls.count("venue_funding") == 1 and calls.count("shocks") == 1 and calls[-1] == "fwd_desk"
    assert "venue_recorder.record()" in src and "VENUES_LIMIT_S = 45" in src and "shocks.scan()" in src
