"""The full-rate recorder (apex.fullrate): parsing, files, bounds and the socket loop, with no network anywhere."""
import asyncio
import calendar
import gzip
import io
import json
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import pytest

from apex import fullrate as fr

T0 = calendar.timegm((2026, 11, 17, 10, 0, 0)) * 1000         # ms


@pytest.fixture(autouse=True)
def own_log(monkeypatch, tmp_path):
    monkeypatch.setattr(fr, "LOG", tmp_path / "logs" / "fullrate.log")


class FakeClock:
    def __init__(self, ms=T0):
        self.ms = ms

    def now(self):
        self.ms += 1
        return self.ms, self.ms * 1000 + 7


def read(path):
    return pd.read_csv(io.BytesIO(gzip.decompress(path.read_bytes())), dtype=str, keep_default_na=False)


HL_BBO = {"channel": "bbo", "data": {"coin": "BTC", "time": 1763373600123, "bbo": [{"px": "91000.0", "sz": "1.5", "n": 3}, {"px": "91001.0", "sz": "0.2", "n": 1}]}}
HL_TRADES = {"channel": "trades", "data": [{"coin": "ETH", "side": "B", "px": "3100.5", "sz": "2", "hash": "0xabc", "time": 1763373600200, "tid": 77, "users": ["0x1", "0x2"]},
                                           {"coin": "ETH", "side": "A", "px": "3100.4", "sz": "1", "hash": "0xabd", "time": 1763373600201, "tid": 78, "users": ["0x3", "0x4"]}]}
BN_BBO = {"stream": "btcusdt@bookTicker", "data": {"e": "bookTicker", "u": 400900217, "E": 1763373600893, "T": 1763373600891, "s": "BTCUSDT", "b": "91000.10", "B": "31.21", "a": "91000.20", "A": "40.66", "ps": "BTCUSDT", "st": 1}}
BN_TRADE = {"stream": "btcusdt@aggTrade", "data": {"e": "aggTrade", "E": 1763373600900, "s": "BTCUSDT", "a": 5933014, "p": "91000.10", "q": "0.5", "nq": "0.5", "f": 100, "l": 105, "T": 1763373600895, "m": True}}
NAMES = {"BTCUSDT": "BTC"}


def test_the_steady_clock_is_anchored_once_and_a_wall_clock_correction_does_not_move_it():
    wall, steady = [1_700_000_000_000_000_000], [5_000_000_000]
    c = fr.Clock(lambda: wall[0], lambda: steady[0])
    assert c.now() == (1_700_000_000_000, 1_700_000_000_000_000)
    wall[0] -= 3_000_000_000                                   # Windows steps the clock back three seconds
    steady[0] += 250_000                                       # a quarter of a millisecond really passed
    recv_ms, mono_us = c.now()
    assert recv_ms == 1_700_000_000_000 - 3000
    assert mono_us == 1_700_000_000_000_000 + 250


def test_hyperliquid_bbo_and_trades_become_rows_with_both_local_stamps_and_the_block_time():
    assert fr.parse_hl(HL_BBO, 11, 22) == [("bbo", [11, 22, 1763373600123, "", "BTC", "91000.0", "1.5", "91001.0", "0.2", ""])]
    rows = fr.parse_hl(HL_TRADES, 11, 22)
    assert rows[0] == ("trades", [11, 22, 1763373600200, "", "ETH", "B", "3100.5", "2", 77])
    assert [r[1][5] for r in rows] == ["B", "A"]
    assert all("0x" not in str(v) for _, r in rows for v in r)                     # no wallets here: the main tape keeps those


def test_an_empty_side_of_the_hyperliquid_book_is_written_empty_and_other_channels_are_ignored():
    one_sided = {"channel": "bbo", "data": {"coin": "HYPE", "time": 5, "bbo": [None, {"px": "30.1", "sz": "9", "n": 1}]}}
    assert fr.parse_hl(one_sided, 1, 2) == [("bbo", [1, 2, 5, "", "HYPE", "", "", "30.1", "9", ""])]
    assert fr.parse_hl({"channel": "subscriptionResponse", "data": {"method": "subscribe"}}, 1, 2) == []
    assert fr.parse_hl({"channel": "pong"}, 1, 2) == []
    with pytest.raises(KeyError):
        fr.parse_hl({"channel": "bbo", "data": {"coin": "BTC"}}, 1, 2)


def test_binance_book_ticker_is_read_wrapped_or_raw_with_transaction_and_event_time():
    want = [("bbo", [11, 22, 1763373600891, 1763373600893, "BTC", "91000.10", "31.21", "91000.20", "40.66", 400900217])]
    assert fr.parse_binance(BN_BBO, 11, 22, NAMES) == want
    assert fr.parse_binance(BN_BBO["data"], 11, 22, NAMES) == want
    assert fr.parse_binance({"result": None, "id": 1}, 11, 22, NAMES) == []
    with pytest.raises(KeyError):
        fr.parse_binance({"data": dict(BN_BBO["data"], s="PEPEUSDT")}, 11, 22, NAMES)   # a symbol nobody asked for


def test_a_binance_trade_where_the_buyer_was_the_maker_is_written_as_a_sell():
    assert fr.parse_binance(BN_TRADE, 11, 22, NAMES) == [("trades", [11, 22, 1763373600895, 1763373600900, "BTC", "A", "91000.10", "0.5", 5933014])]
    bought = {"data": dict(BN_TRADE["data"], m=False)}
    assert fr.parse_binance(bought, 11, 22, NAMES)[0][1][5] == "B"


def test_the_feeds_are_public_streams_only_on_the_paths_binance_now_requires():
    hl, public, market = fr.feeds(fr.MARKETS)
    assert hl.url == "wss://api.hyperliquid.xyz/ws"
    subs = [json.loads(s) for s in hl.subs]
    assert len(subs) == 12 and {s["method"] for s in subs} == {"subscribe"}
    assert {s["subscription"]["type"] for s in subs} == {"bbo", "trades"}
    assert {s["subscription"]["coin"] for s in subs} == {"BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE"}
    assert all(set(s["subscription"]) == {"type", "coin"} for s in subs)            # no user, no address: nothing private can be asked for
    assert public.url.startswith("wss://fstream.binance.com/public/stream?streams=btcusdt@bookTicker/ethusdt@bookTicker/")
    assert market.url.startswith("wss://fstream.binance.com/market/stream?streams=btcusdt@aggTrade/")
    assert public.url == public.url.lower().replace("bookticker", "bookTicker") and public.subs == () and public.ping is None
    assert (hl.kinds, public.kinds, market.kinds) == (("bbo", "trades"), ("bbo",), ("trades",))
    assert [f.key for f in fr.feeds({"BTC": "btcusdt"}, trades=False)] == ["hl/ws", "binance/public"]
    assert public.parse(BN_BBO, 1, 2)[0][1][4] == "BTC"


def test_the_recorder_loads_no_signing_or_exchange_library_and_no_pandas():
    code = "import sys, apex.fullrate; print(sorted(m for m in ('ccxt', 'eth_account', 'hyperliquid', 'pandas', 'numpy', 'requests') if m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "[]"


def test_rows_land_in_hourly_files_by_receive_time_with_one_header_over_several_flushes(tmp_path):
    s = fr.Store(tmp_path, FakeClock())
    s.add("hl", "bbo", [T0 + 5, 1, 9, "", "BTC", "1", "2", "3", "4", ""])
    assert s.write(s.take())[1] == 0
    s.add("hl", "bbo", [T0 + 6, 2, 9, "", "BTC", "1", "2", "3", "4", ""])
    s.add("hl", "bbo", [T0 + fr.HOUR_MS, 3, 9, "", "ETH", "1", "2", "3", "4", ""])
    s.add("binance", "trades", [T0 + 7, 4, 9, 9, "BTC", "A", "1", "2", 5])
    size, lost = s.write(s.take())
    assert lost == 0 and size > 0 and s.pending == 0 and s.rows == 4
    ten = tmp_path / "hl" / "2026-11-17" / "bbo-10.csv.gz"
    d = read(ten)
    assert list(d.columns) == fr.FIELDS["bbo"] and list(d["mono_us"]) == ["1", "2"]
    assert ten.read_bytes().count(b"\x1f\x8b\x08") >= 2                             # one gzip member per flush: a crash loses only the last
    assert list(read(tmp_path / "hl" / "2026-11-17" / "bbo-11.csv.gz")["coin"]) == ["ETH"]
    assert list(read(tmp_path / "binance" / "2026-11-17" / "trades-10.csv.gz").columns) == fr.FIELDS["trades"]


def test_a_file_that_cannot_be_written_loses_its_rows_and_both_venues_get_a_conn_row(tmp_path):
    s = fr.Store(tmp_path, FakeClock())
    (tmp_path / "hl").mkdir()
    (tmp_path / "hl" / "2026-11-17").write_text("in the way")                       # the day folder cannot be made
    s.add("hl", "bbo", [T0 + 5, 1, 9, "", "BTC", "1", "2", "3", "4", ""])
    s.add("binance", "bbo", [T0 + 5, 1, 9, 9, "BTC", "1", "2", "3", "4", 1])
    size, lost = s.write(s.take())
    assert lost == 1 and size > 0
    s.add("binance", "bbo", [T0 + 6, 2, 9, 9, "BTC", "1", "2", "3", "4", 2])      # arrived while the write was failing
    s.drop("a file could not be written")
    assert s.lost == 1 and s.pending == 2                                           # that row went too; what is left is the two conn rows
    (tmp_path / "hl" / "2026-11-17").unlink()
    s.write(s.take())
    for v in fr.VENUES:
        d = read(tmp_path / v / "2026-11-17" / "conn-10.csv.gz")
        assert list(d["event"]) == ["lost"] and list(d["kinds"]) == ["bbo trades"]
    assert list(read(tmp_path / "binance" / "2026-11-17" / "bbo-10.csv.gz")["seq"]) == ["1"]


def test_memory_is_bounded_when_nothing_flushes(tmp_path):
    s = fr.Store(tmp_path, FakeClock(), max_rows=10)
    wants = [s.add("hl", "bbo", [T0 + i, i, 9, "", "BTC", "1", "2", "3", "4", ""]) for i in range(100)]
    assert wants[8] is False and wants[9] is True                                   # asks for a flush at max_rows
    assert s.pending <= 4 * 10 + 2 and s.lost >= 40
    kinds = {k[1] for k in s.buf}
    assert "conn" in kinds                                                          # the hole is on record


def test_the_daily_cap_is_released_by_the_hour_and_low_disk_pauses_first():
    gb = 1e9
    assert fr.pause_reason(0, 24 * gb, 0, 100, 25) == ""
    assert fr.pause_reason(int(0.99 * gb), 24 * gb, 0, 100, 25) == ""
    assert fr.pause_reason(int(1.0 * gb), 24 * gb, 0, 100, 25).startswith("cap")   # one hour's share used up in hour 0
    assert fr.pause_reason(int(1.0 * gb), 24 * gb, 1, 100, 25) == ""               # the next hour releases more
    assert fr.pause_reason(int(24 * gb), 24 * gb, 23, 100, 25).startswith("cap")   # never more than the cap in a day
    assert fr.pause_reason(0, 24 * gb, 5, 24.9, 25).startswith("disk")


def test_prune_removes_only_this_recorders_old_day_folders(tmp_path):
    for v in fr.VENUES:
        for day in ("2026-10-26", "2026-10-27", "2026-11-17"):
            (tmp_path / v / day).mkdir(parents=True)
            (tmp_path / v / day / "bbo-00.csv.gz").write_bytes(b"x")
    (tmp_path / "hl" / "notes").mkdir()
    (tmp_path / "other" / "2020-01-01").mkdir(parents=True)
    assert fr.prune(tmp_path, 21, "2026-11-17") == ["hl/2026-10-26", "binance/2026-10-26"]
    assert sorted(p.name for p in (tmp_path / "hl").iterdir()) == ["2026-10-27", "2026-11-17", "notes"]
    assert (tmp_path / "other" / "2020-01-01").exists()
    assert fr.prune(tmp_path, 21, "2026-11-17") == []


def test_settings_come_from_the_file_then_the_command_line_and_a_mistyped_key_is_refused(tmp_path):
    p = tmp_path / "config.json"
    assert fr.load_config(p) == fr.Config()
    assert (fr.Config().daily_cap_gb, fr.Config().retention_days) == (1.5, 21)
    assert fr.Config().min_free_gb > 20.0                                           # gives way before the main recorder's own floor
    p.write_text(json.dumps({"daily_cap_gb": 0.5, "retention_days": 7}))
    assert fr.load_config(p, retention_days=3, daily_cap_gb=None).retention_days == 3
    assert fr.load_config(p, retention_days=3).daily_cap_gb == 0.5
    p.write_text(json.dumps({"daily_cap": 0.5}))
    with pytest.raises(ValueError, match="daily_cap"):
        fr.load_config(p)
    p.write_text(json.dumps({"daily_cap_gb": 0}))
    with pytest.raises(ValueError):
        fr.load_config(p)


def session(tmp_path, clock, free_gb=100.0, **cfg):
    store = fr.Store(tmp_path / "data", FakeClock())
    return fr.Session(fr.Config(**cfg), store, tmp_path / "state", usage=lambda p: SimpleNamespace(free=free_gb * 1e9), now=lambda: clock[0])


def test_a_flush_over_the_hours_share_pauses_with_conn_rows_and_the_next_hour_resumes(tmp_path):
    clock = [T0 / 1000 + 60]                                                        # 10:01 UTC: 11/24 of the cap is released
    ses = session(tmp_path, clock)
    for i in range(200):
        ses.store.add("hl", "bbo", [T0 + i, i, 9, "", "BTC", f"9{i}.5", "2", f"9{i}.6", "4", ""])
    asyncio.run(ses.flush())
    assert ses.store.paused == "" and ses.bytes_today > 0
    ses.cfg = replace(ses.cfg, daily_cap_gb=2 * ses.bytes_today / 1e9)              # 11/24 of twice what is on disk: already over
    asyncio.run(ses.flush())
    assert ses.store.paused.startswith("cap")
    status = json.loads((tmp_path / "state" / "status.json").read_text())
    assert status["state"].startswith("paused: cap") and status["today_bytes"] == ses.bytes_today
    asyncio.run(ses.flush())                                                        # still over: no second pause row
    clock[0] += 12 * 3600                                                           # 22:01: 23/24 released
    asyncio.run(ses.flush())
    assert ses.store.paused == ""
    asyncio.run(ses.flush())
    for v in fr.VENUES:
        events = pd.concat([read(p) for p in sorted((tmp_path / "data" / v / "2026-11-17").glob("conn-*.csv.gz"))])
        assert list(events["event"]) == ["pause", "resume"]
    assert json.loads((tmp_path / "state" / "status.json").read_text())["state"] == "recording"


def test_a_restart_counts_what_the_day_already_holds_and_a_new_day_starts_from_zero(tmp_path):
    day = tmp_path / "data" / "binance" / "2026-11-17"
    day.mkdir(parents=True)
    (day / "bbo-03.csv.gz").write_bytes(b"x" * 1000)
    clock = [T0 / 1000]
    ses = session(tmp_path, clock)
    assert ses.bytes_today == 1000
    clock[0] += 86400
    asyncio.run(ses.flush())
    assert ses.bytes_today == 0 and ses.day == "2026-11-18"


def test_low_disk_pauses_and_the_stop_flag_is_seen_on_the_next_flush(tmp_path):
    clock = [T0 / 1000]
    ses = session(tmp_path, clock, free_gb=24.0)
    asyncio.run(ses.flush())
    assert ses.store.paused.startswith("disk") and not ses.stopping
    (tmp_path / "state" / "STOP").write_text("")
    asyncio.run(ses.flush())
    assert ses.stopping == "STOP flag"
    assert json.loads((tmp_path / "state" / "status.json").read_text())["state"] == "stopped: STOP flag"


def test_old_days_are_pruned_from_the_flush_once_an_hour(tmp_path):
    old = tmp_path / "data" / "hl" / "2026-10-01"
    old.mkdir(parents=True)
    (old / "bbo-00.csv.gz").write_bytes(b"x")
    ses = session(tmp_path, [T0 / 1000])
    asyncio.run(ses.flush())
    assert not old.exists()


class FakeWs:
    def __init__(self, script):
        self.script, self.sent = list(script), []

    async def send(self, text):
        self.sent.append(text)

    async def recv(self):
        if not self.script:
            await asyncio.sleep(3600)
        x = self.script.pop(0)
        if isinstance(x, Exception):
            raise x
        return x


class FakeConnect:
    """Stands in for websockets.connect: one scripted socket per call, then sockets that refuse."""

    def __init__(self, scripts):
        self.scripts, self.calls, self.sockets = list(scripts), [], []

    def __call__(self, url, **kw):
        self.calls.append((url, kw))
        outer = self

        class Ctx:
            async def __aenter__(self):
                if not outer.scripts:
                    raise OSError("connection refused")
                ws = FakeWs(outer.scripts.pop(0))
                outer.sockets.append(ws)
                return ws

            async def __aexit__(self, *a):
                return False
        return Ctx()


def run_feed_until(n_sleeps, feed, store, st, connect, **kw):
    delays = []

    async def sleep(s):
        delays.append(s)
        if len(delays) >= n_sleeps:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(fr.run_feed(feed, store, st, asyncio.Event(), connect, sleep, **kw))
    return delays


def test_the_socket_loop_records_skips_a_bad_message_and_reconnects_with_growing_waits(tmp_path):
    hl = fr.feeds({"BTC": "btcusdt"})[0]
    store, st = fr.Store(tmp_path, FakeClock()), fr.FeedStats()
    connect = FakeConnect([[json.dumps(HL_BBO), "not json", json.dumps({"channel": "bbo", "data": {}}), json.dumps(HL_TRADES), ConnectionError("reset by peer")],
                           [json.dumps(HL_BBO), OSError("gone")]])
    delays = run_feed_until(9, hl, store, st, connect)
    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]              # never a tight loop, never more than a minute
    assert [json.loads(s)["subscription"]["type"] for s in connect.sockets[0].sent] == ["bbo", "trades"]
    assert connect.calls[0] == (fr.HL_WS, {"ping_interval": 20.0, "max_size": 2 ** 20, "close_timeout": 2})
    assert (st.rows, st.bad, st.reconnects, st.connected) == (4, 2, 9, False) and "refused" in st.last_error
    store.write(store.take())
    day = tmp_path / "hl" / "2026-11-17"
    assert len(read(day / "bbo-10.csv.gz")) == 2 and len(read(day / "trades-10.csv.gz")) == 2
    conn = read(day / "conn-10.csv.gz")
    assert list(conn["event"]) == ["connect", "disconnect", "connect", "disconnect"]   # a refused connection adds none: nothing had been continuous
    assert "reset by peer" in conn["detail"][1]
    bbo = read(day / "bbo-10.csv.gz")
    assert int(bbo["mono_us"][0]) == int(bbo["recv_ms"][0]) * 1000 + 7               # both stamps from the one clock reading


def test_a_silent_socket_is_dropped_and_a_paused_store_keeps_no_quotes(tmp_path):
    public = fr.feeds({"BTC": "btcusdt"})[1]
    store, st = fr.Store(tmp_path, FakeClock()), fr.FeedStats()
    store.paused = "cap: test"
    delays = run_feed_until(1, public, store, st, FakeConnect([[json.dumps(BN_BBO), json.dumps(BN_BBO)]]), quiet_s=0.05)
    assert delays == [1.0] and st.last_error == "ConnectionError: no data for 0.05 seconds"
    assert st.rows == 0 and st.last_msg > 0
    assert {k[1] for k in store.buf} == {"conn"}


def test_record_runs_three_sockets_and_ends_cleanly_on_the_stop_flag(tmp_path):
    scripts = {fr.HL_WS: [json.dumps(HL_BBO), json.dumps(HL_TRADES)], "public": [json.dumps(BN_BBO)], "market": [json.dumps(BN_TRADE)]}
    urls = []

    def connect(url, **kw):
        urls.append(url)
        key = url if url == fr.HL_WS else "public" if "/public/" in url else "market"
        return FakeConnect([scripts[key]])(url, **kw)

    async def go():
        async def stop():
            await asyncio.sleep(0.5)
            (tmp_path / "state" / "STOP").write_text("")
        return (await asyncio.gather(fr.record(fr.Config(flush_s=0.05, min_free_gb=0.0), None, tmp_path / "data", tmp_path / "state", connect, FakeClock()), stop()))[0]

    out = asyncio.run(asyncio.wait_for(go(), 20))
    assert out["stopped"] == "STOP flag" and out["lost_rows"] == 0 and out["bad_messages"] == 0
    assert len(urls) == 3 and sum("fstream.binance.com" in u for u in urls) == 2
    day = "2026-11-17"
    assert list(read(tmp_path / "data" / "hl" / day / "bbo-10.csv.gz")["coin"]) == ["BTC"]
    assert len(read(tmp_path / "data" / "hl" / day / "trades-10.csv.gz")) == 2
    assert list(read(tmp_path / "data" / "binance" / day / "bbo-10.csv.gz")["exch_ms"]) == ["1763373600891"]
    assert list(read(tmp_path / "data" / "binance" / day / "trades-10.csv.gz")["side"]) == ["A"]
    status = json.loads((tmp_path / "state" / "status.json").read_text())
    assert status["state"] == "stopped: STOP flag" and set(status["feeds"]) == {"hl/ws", "binance/public", "binance/market"}
    assert status["feeds"]["hl/ws"]["rows"] == 3 and status["lost_rows"] == 0
    assert not any(f["connected"] for f in status["feeds"].values())                # the last status does not claim a live socket


def test_main_does_not_start_while_the_stop_flag_is_there_and_a_second_copy_exits(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "state" / "fullrate").mkdir(parents=True)
    stop = tmp_path / "state" / "fullrate" / "STOP"
    stop.write_text("")

    def no_network(*a, **k):
        raise AssertionError("connected")

    assert fr.main(["--loop"], tmp_path / "state" / "fullrate", tmp_path / "data", no_network) == 0
    assert not (tmp_path / "data").exists()
    stop.unlink()
    first = fr.hold()
    try:
        assert fr.main(["--loop"], tmp_path / "state" / "fullrate", tmp_path / "data", no_network) == 3
    finally:
        first.release()
    with pytest.raises(SystemExit):
        fr.main([], tmp_path / "state" / "fullrate", tmp_path / "data", no_network)


def test_main_reports_a_broken_settings_file_and_exits_without_looping(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state" / "fullrate"
    state.mkdir(parents=True)
    (state / "config.json").write_text(json.dumps({"dayly_cap_gb": 1}))
    assert fr.main(["--minutes", "1"], state, tmp_path / "data", None) == 1
    assert "dayly_cap_gb" in (tmp_path / "logs" / "fullrate.log").read_text()
    assert fr.hold() is not None                                                    # the lock was given back


def test_builder_markets_also_record_every_oracle_update():
    fs = fr.feeds({"BTC": "btcusdt", "xyz:GOLD": "xauusdt"})
    hl = fs[0]
    subs = [json.loads(s)["subscription"] for s in hl.subs]
    assert {"type": "activeAssetCtx", "coin": "xyz:GOLD"} in subs and {"type": "activeAssetCtx", "coin": "BTC"} not in subs
    assert "ctx" in hl.kinds
    rows = fr.parse_hl({"channel": "activeAssetCtx", "data": {"coin": "xyz:GOLD", "ctx": {"markPx": "4010.1", "oraclePx": "4009.8",
                                                                                          "midPx": "4010.05", "funding": "0.00001", "premium": "0.0001"}}}, 5, 6)
    assert rows == [("ctx", [5, 6, "", "", "xyz:GOLD", "4010.1", "4009.8", "4010.05", "0.00001", "0.0001"])]
    assert len(fr.FIELDS["ctx"]) == len(rows[0][1])
    assert "ctx" not in fr.feeds({"BTC": "btcusdt"})[0].kinds


def test_a_market_with_no_binance_twin_is_recorded_on_hyperliquid_only():
    fs = fr.feeds({"xyz:NVDA": "nvdausdt", "io:NVDA": ""})
    hl_coins = {json.loads(s)["subscription"]["coin"] for s in fs[0].subs}
    assert {"xyz:NVDA", "io:NVDA"} <= hl_coins
    assert [f.url.count("@") for f in fs[1:]] == [1, 1]
    assert [f.venue for f in fr.feeds({"io:NVDA": ""})] == ["hl"]
