"""Data-layer fixes of 2026-11-20 (docs/DATA_CONTRACTS.md). Each test failed on the code as it stood, then passed with its fix.

Clock domains, bar labels, half-written files and holes that were cached as if they were data. Synthetic data only: no network, no state/ or data/.
"""
import gzip
import io
import json
import urllib.error
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex import gate_recorder, hl_data, wallet_book
from apex.data import hourly, loaders, metrics, perp_ohlcv, perp_universe
from apex.micro.features import markouts
from apex.micro.recorder import Recorder, load_book, load_trades


# ------------------------------------------------------------------------------------------------ micro recorder: clock domain, ids, atomic flush
def _depth(**kw):
    return json.dumps({"stream": "btcusdt@depth20@100ms", "data": {"bids": [["100", "1"]], "asks": [["101", "2"]], **kw}})


def test_a_book_row_without_an_event_time_says_its_stamp_is_receipt_time(tmp_path):
    """Binance spot's partial book carries no event time. The row used to fall back to the PC's clock in the same `ts` column the
    exchange-stamped rows use, so a reader could not tell them apart."""
    r = Recorder(["BTCUSDT"], str(tmp_path))
    r.on_message(_depth(E=1_700_000_000_123), 1_700_000_000.5)
    r.on_message(_depth(), 1_700_000_001.5)
    ts, clock = [x["ts"] for x in r.book["btcusdt"]], [x["ts_clock"] for x in r.book["btcusdt"]]
    assert clock == ["exch", "recv"] and ts == [1_700_000_000_123, 1_700_000_001_500]


def test_a_trade_row_keeps_the_aggregate_id_so_a_gap_can_be_seen(tmp_path):
    r = Recorder(["BTCUSDT"], str(tmp_path))
    r.on_message(json.dumps({"stream": "btcusdt@aggTrade", "data": {"a": 41, "T": 5, "p": "1", "q": "2", "m": True}}), 1.0)
    row = r.trades["btcusdt"][0]
    assert row["agg_id"] == 41 and row["ts_clock"] == "exch"


def test_markouts_refuse_a_book_and_trades_on_different_clocks():
    book = pd.DataFrame({"ts": [0, 100, 200], "bid_px_0": [1.0, 1, 1], "ask_px_0": [1.1, 1.1, 1.1], "ts_clock": "recv"})
    trades = pd.DataFrame({"ts": [50], "qty": [1.0], "buyer_maker": [False], "ts_clock": "exch"})
    with pytest.raises(ValueError, match="clock"):
        markouts(trades, book, horizons_ms=(100,))
    ok = markouts(trades.assign(ts_clock="recv"), book, horizons_ms=(100,))
    assert len(ok) == 1


def test_a_flush_that_dies_leaves_the_hour_as_it_was(tmp_path, monkeypatch):
    r = Recorder(["BTCUSDT"], str(tmp_path))
    r.on_message(_depth(E=1_700_000_000_000), 1.0)
    r.flush()
    first = load_book(str(tmp_path), "BTCUSDT")
    real = pd.DataFrame.to_parquet

    def dying(self, path, *a, **k):
        Path(path).write_bytes(b"PAR1 half")
        raise OSError("disk full")

    r.on_message(_depth(E=1_700_000_000_500), 2.0)
    monkeypatch.setattr(pd.DataFrame, "to_parquet", dying)
    with pytest.raises(OSError):
        r.flush()
    monkeypatch.setattr(pd.DataFrame, "to_parquet", real)
    assert load_book(str(tmp_path), "BTCUSDT").equals(first)


def test_connection_events_are_written_beside_the_data(tmp_path):
    r = Recorder(["BTCUSDT"], str(tmp_path))
    r.log_conn("disconnect", 1_700_000_000_000, "TimeoutError")
    r.log_conn("connect", 1_700_000_003_000)
    lines = [json.loads(x) for x in (tmp_path / "_conn.jsonl").read_text().splitlines()]
    assert [x["event"] for x in lines] == ["disconnect", "connect"] and lines[0]["recv_ms"] == 1_700_000_000_000


# ------------------------------------------------------------------------------------------------ snapshots written whole or not at all
def _dying_parquet(monkeypatch):
    def dying(self, path, *a, **k):
        Path(path).write_bytes(b"PAR1 half")
        raise OSError("killed")
    monkeypatch.setattr(pd.DataFrame, "to_parquet", dying)


def test_wallet_book_hour_is_not_left_half_written(tmp_path, monkeypatch):
    now = pd.Timestamp("2026-11-20 10:05")
    c = tmp_path / "cohorts"
    c.mkdir(parents=True)
    pd.DataFrame({"wallet": ["0xa"], "cohort": ["ranked"]}).to_csv(c / "2026-11-20_09.csv", index=False)
    read = lambda w: {"marginSummary": {"accountValue": "200000"}, "assetPositions": []}
    _dying_parquet(monkeypatch)
    with pytest.raises(OSError):
        wallet_book.snap(tmp_path, now, read=read)
    assert not wallet_book.snap_path(tmp_path, now.floor("h")).exists()          # so the next call retakes the hour


def test_gate_recorder_hour_is_not_left_half_written(tmp_path, monkeypatch):
    now = pd.Timestamp("2026-11-20 10:05")
    _dying_parquet(monkeypatch)
    out = gate_recorder.record(tmp_path, now, sources={"upbit_flags": lambda: pd.DataFrame({"market": ["KRW-BTC"]})})
    assert str(out["upbit_flags"]).startswith("failed")
    assert not gate_recorder.path(tmp_path, "upbit_flags", now.floor("h")).exists()


# ------------------------------------------------------------------------------------------------ bars: the one still forming is not a finished bar
def test_hyperliquid_candles_leave_out_the_candle_still_forming(monkeypatch):
    """endTime is now, so the newest daily candle is partial. Its open time labels it, and a reader takes its close as the day's."""
    now_ms = int(pd.Timestamp("2026-11-20 10:00").timestamp() * 1000)
    day = 86_400_000
    rows = [{"t": now_ms - 10 * 3_600_000 - k * day, "o": "1", "h": "2", "l": "0.5", "c": "1.5", "v": "3"} for k in (2, 1, 0)]
    monkeypatch.setattr(hl_data, "post", lambda body, **k: rows)
    monkeypatch.setattr(hl_data.time, "time", lambda: now_ms / 1000)
    d = hl_data._candles("BTC", "1d")
    assert len(d) == 2 and d.index.max() < pd.Timestamp("2026-11-20")


def test_drop_open_bar_keeps_only_bars_that_have_closed():
    idx = pd.date_range("2026-11-20 08:00", periods=4, freq="h")
    df = pd.DataFrame({"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0}, index=idx)
    out = loaders.drop_open_bar(df, "1h", pd.Timestamp("2026-11-20 10:30"))
    assert list(out.index) == list(idx[:2])                      # the 10:00 bar closes at 11:00


def test_binance_spot_loader_drops_the_forming_bar(monkeypatch):
    base = int(pd.Timestamp("2026-11-20 09:00").timestamp() * 1000)
    kl = [[base + k * 3_600_000, "1", "2", "0.5", "1.5", "7"] + [0] * 6 for k in range(3)]

    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    calls = []
    def fake(req, timeout=0):
        calls.append(1)
        return R(json.dumps(kl if len(calls) == 1 else []).encode())
    monkeypatch.setattr("urllib.request.urlopen", fake)
    d = loaders.load_binance_spot("BTCUSDT", "1h", "2026-11-20", now=pd.Timestamp("2026-11-20 10:30"))
    assert len(d) == 1 and d.index[0] == pd.Timestamp("2026-11-20 09:00")


def test_archive_zip_is_not_cached_half_written(tmp_path, monkeypatch):
    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: R(b"PK-not-a-whole-zip"))
    real = Path.write_bytes

    def dying(self, data):
        real(self, data[:4])
        raise OSError("killed")
    monkeypatch.setattr(Path, "write_bytes", dying)
    with pytest.raises(OSError):
        loaders.load_binance_archive("BTCUSDT", "1h", ["2026-01"], cache_dir=str(tmp_path))
    assert not list(tmp_path.rglob("*.zip"))


# ------------------------------------------------------------------------------------------------ holes are failures, not data
def _boom(url, *a, **k):
    raise urllib.error.URLError("network down")


def _gone(url, *a, **k):
    raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)


@pytest.mark.parametrize("fn,mod", [(perp_universe._zip_csv, perp_universe)])
def test_a_network_failure_is_raised_and_only_a_404_is_a_missing_month(fn, mod, monkeypatch):
    monkeypatch.setattr(mod, "_get", _gone)
    assert fn("http://x/a.zip") is None
    monkeypatch.setattr(mod, "_get", _boom)
    with pytest.raises(urllib.error.URLError):
        fn("http://x/a.zip")


def test_a_failed_month_does_not_get_cached_as_a_short_history(tmp_path, monkeypatch):
    monkeypatch.setattr(perp_universe, "_get", _boom)
    with pytest.raises(urllib.error.URLError):
        perp_universe.fetch_symbol("BTCUSDT", ["2026-01"], str(tmp_path))
    assert not list(tmp_path.glob("*.parquet"))
    monkeypatch.setattr(perp_ohlcv, "_zip_csv", perp_universe._zip_csv)
    with pytest.raises(urllib.error.URLError):
        perp_ohlcv.fetch_symbol("BTCUSDT", ["2026-01"], tmp_path)
    assert not list(tmp_path.glob("*.parquet"))


def test_a_failed_metrics_day_is_not_cached_as_an_absent_one(tmp_path, monkeypatch):
    monkeypatch.setattr(metrics, "_get", _boom)
    with pytest.raises(urllib.error.URLError):
        metrics.binance_metrics("BTCUSDT", "2026-01-01", "2026-01-02", cache_dir=str(tmp_path), workers=1)
    assert not list(tmp_path.glob("*.parquet"))
    monkeypatch.setattr(metrics, "_get", _gone)
    assert metrics.binance_metrics("BTCUSDT", "2026-01-01", "2026-01-02", cache_dir=str(tmp_path), workers=1).empty


def test_an_hourly_return_across_a_missing_hour_is_not_one_hours_return():
    """h.close.diff() across a hole gave the whole move to the hour after it and counted it as one hour (n, m2, m3, the US-hours sum)."""
    idx = pd.to_datetime(["2026-01-05 10:00", "2026-01-05 11:00", "2026-01-05 14:00", "2026-01-05 15:00"])
    h = pd.DataFrame({"close": [100.0, 101.0, 110.0, 111.0], "quote_volume": 1.0, "count": 1.0, "taker_buy_quote_volume": 1.0}, index=idx)
    f = hourly.daily_features(h)
    assert f["n"].iloc[0] == 2.0                                  # 11:00 and 15:00; the 14:00 return spans three hours and is not one


def test_tape_lab_hour_is_not_left_half_written(tmp_path, monkeypatch):
    from apex import tape_lab
    monkeypatch.setattr(tape_lab, "tape_hours", lambda tape: [pd.Timestamp("2026-11-20 08:00")])
    monkeypatch.setattr(tape_lab, "hour_features", lambda h, tape: (pd.DataFrame({"a": [1.0]}), pd.DataFrame({"coin": ["BTC"], "wallet": ["x"], "net": [1.0]})))
    _dying_parquet(monkeypatch)
    with pytest.raises(OSError):
        tape_lab.update(tmp_path / "tape", tmp_path / "st", now=pd.Timestamp("2026-11-20 12:00"))
    assert not list((tmp_path / "st").rglob("*.parquet"))


def test_hl_recorder_writes_its_reconnect_holes_beside_the_tape(tmp_path):
    """A reconnect left only a line in logs/hl_recorder.log. Research reading the tape could not tell a quiet hour from a deaf one."""
    from apex import hl_recorder as hr
    tape = hr.Tape(tmp_path / "tape")
    tape.log_conn("disconnect", 1_763_632_800_000, "ConnectionError")
    tape.log_conn("connect", 1_763_632_812_000)
    f = tmp_path / "tape_conn" / "2025-11-20.jsonl"
    rows = [json.loads(x) for x in f.read_text().splitlines()]
    assert [r["event"] for r in rows] == ["disconnect", "connect"] and rows[1]["recv_ms"] - rows[0]["recv_ms"] == 12_000
    assert not (tmp_path / "tape" / "tape_conn").exists() and not list((tmp_path / "tape").glob("*.jsonl"))      # apex.compact walks the tape root
