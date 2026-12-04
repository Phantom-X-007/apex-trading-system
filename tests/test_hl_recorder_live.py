"""The recorder's live loop: nothing the feed or the disk does may end the tape, and a coin the book starts holding must reach the tape."""
import asyncio
import json

import pandas as pd
import pytest

from apex import hl_recorder as hr

T = int(pd.Timestamp("2026-11-05 10:00:00").timestamp() * 1000)
REAL_DISK_OK = hr.disk_ok


def trade(tid=1, coin="BTC"):
    return json.dumps({"channel": "trades", "data": [{"time": T, "coin": coin, "side": "B", "px": "100", "sz": "1", "tid": tid, "users": ["0xa", "0xb"]}]})


class FakeWS:
    def __init__(self, messages=(), drop=False):
        self.messages, self.drop, self.sent = list(messages), drop, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, s):
        self.sent.append(json.loads(s)["subscription"])

    async def recv(self):
        await asyncio.sleep(0.005)
        if self.messages:
            return self.messages.pop(0)
        if self.drop:
            raise ConnectionError("dropped")
        return json.dumps({"channel": "pong"})


class Quiet:
    def tick(self, now):
        return False


@pytest.fixture(autouse=True)
def _local(tmp_path, monkeypatch):
    monkeypatch.setattr(hr, "LOG", tmp_path / "rec.log")
    monkeypatch.setattr(hr, "MemoryWatch", Quiet)
    # the 20 GB floor reads the disk under the working directory: on a small disk (a 15 GB /tmp, a CI runner) record() would open no socket
    # and every feed test here would see nothing. The floor itself is tested below, with a faked disk.
    monkeypatch.setattr(hr, "disk_ok", lambda *a, **k: True)


def _connect(monkeypatch, *sockets):
    import websockets
    left = list(sockets)
    monkeypatch.setattr(websockets, "connect", lambda *a, **k: left.pop(0) if len(left) > 1 else left[0])


def _run(tmp_path, coins=("BTC",), seconds=0.25, **kw):
    return asyncio.run(hr.record(list(coins), seconds / 60, hr.Tape(tmp_path / "tape"), **kw))


def _subscribed(ws):
    return {s["coin"] for s in ws.sent}


def test_a_coin_new_to_the_book_is_added_without_reconnecting(tmp_path, monkeypatch):
    ws = FakeWS()
    _connect(monkeypatch, ws)
    out = _run(tmp_path, refresh=lambda: ["BTC", "APT"], every_s=0.05)
    assert _subscribed(ws) == {"BTC", "APT"} and out["reconnects"] == 0 and out["coins"] == 2
    assert sum(s["coin"] == "APT" for s in ws.sent) == 4                  # subscribed once, on every channel, however many looks


def test_a_failed_look_at_the_coin_list_does_not_stop_the_tape(tmp_path, monkeypatch):
    def down():
        raise ConnectionError("api down")

    ws = FakeWS([trade(1)])
    _connect(monkeypatch, ws)
    out = _run(tmp_path, refresh=down, every_s=0.01)
    assert out["rows"] == 1 and out["reconnects"] == 0 and "could not refresh" in hr.LOG.read_text(encoding="utf-8")


def test_a_reconnect_keeps_the_coins_added_since_the_start(tmp_path, monkeypatch):
    first, second = FakeWS([trade(1)] * 3, drop=True), FakeWS()
    _connect(monkeypatch, first, second)
    monkeypatch.setattr(hr.asyncio, "sleep", _fast_sleep)
    _run(tmp_path, seconds=0.5, refresh=lambda: ["APT"], every_s=0.0)
    assert "APT" in _subscribed(second)


_real_sleep = asyncio.sleep


async def _fast_sleep(s):
    await _real_sleep(min(s, 0.005))


@pytest.mark.parametrize("bad", ["not json", json.dumps({"channel": "trades", "data": [{"coin": "BTC"}]}), json.dumps({"channel": "bbo", "data": {"time": T}}), json.dumps({"channel": "trades", "data": None})])
def test_an_odd_message_is_skipped_and_noted(tmp_path, monkeypatch, bad):
    ws = FakeWS([bad, trade(1)])
    _connect(monkeypatch, ws)
    out = _run(tmp_path)
    assert out["bad_messages"] == 1 and out["rows"] == 1 and out["reconnects"] == 0
    assert "could not read" in hr.LOG.read_text(encoding="utf-8")


def test_a_format_change_cannot_fill_the_disk_with_notes(tmp_path, monkeypatch):
    ws = FakeWS(["bad"] * (hr.MAX_BAD_NOTES + 10))
    _connect(monkeypatch, ws)
    out = _run(tmp_path, seconds=0.5)
    assert out["bad_messages"] > hr.MAX_BAD_NOTES
    assert hr.LOG.read_text(encoding="utf-8").count("could not read") == hr.MAX_BAD_NOTES


def test_the_tape_does_not_start_below_the_free_disk_floor(tmp_path, monkeypatch):
    monkeypatch.setattr(hr, "disk_ok", REAL_DISK_OK)                      # the real check, over a faked disk
    monkeypatch.chdir(tmp_path)
    free = {"gb": hr.MIN_FREE_GB - 0.1}
    monkeypatch.setattr(hr.shutil, "disk_usage", lambda p: type("U", (), {"free": free["gb"] * 1e9})())
    assert not hr.disk_ok()
    free["gb"] = hr.MIN_FREE_GB
    assert hr.disk_ok()
    free["gb"] = hr.MIN_FREE_GB - 0.1
    ws = FakeWS([trade(1)])
    _connect(monkeypatch, ws)
    out = _run(tmp_path)
    assert ws.sent == [] and out["rows"] == 0                             # below the floor no socket is opened and nothing is written


def test_a_locked_file_keeps_its_rows_and_writes_the_rest_once(tmp_path):
    t = hr.Tape(tmp_path)
    t.add("trades", [T, "BTC", "B", 100, 1, 1, "0xa", "0xb"])
    t.add("bbo", [T, "BTC", 99, 1, 101, 1])
    locked = tmp_path / "bbo/2026-11-05/10.csv.gz"
    locked.mkdir(parents=True)                                            # stands in for a file that cannot be opened
    assert t.flush() == 1
    assert len(t.buf) == 1
    locked.rmdir()
    assert t.flush() == 1
    assert len(hr.read_tape("trades", tmp_path)) == 1 and len(hr.read_tape("bbo", tmp_path)) == 1


def test_flush_writes_a_header_once_across_flushes(tmp_path):
    t = hr.Tape(tmp_path)
    for tid in (1, 2):
        t.add("trades", [T, "BTC", "B", 100, 1, tid, "0xa", "0xb"])
        t.flush()
    d = hr.read_tape("trades", tmp_path)
    assert list(d["tid"]) == [1, 2]


def test_coin_list_only_grows_and_a_cap_holds():
    w = hr.CoinWatch(["A", "B"], cap=3, now=0)
    assert w.add(["B", "C", "D"]) == ["C"] and w.coins == ["A", "B", "C"] and w.add(["A"]) == []


def test_no_refresh_is_ever_due_without_a_way_to_fetch():
    assert not hr.CoinWatch(["A"], fetch=None, now=0).due(10 ** 9)
    w = hr.CoinWatch(["A"], fetch=list, every_s=60, now=0)
    assert not w.due(59) and w.due(60)


def test_what_the_book_holds_outranks_the_volume_list(monkeypatch, tmp_path):
    import apex.hl_data as data
    monkeypatch.setattr(data, "post", lambda body: ({"universe": [{"name": "BTC"}, {"name": "ETH"}]}, [{"dayNtlVlm": "9"}, {"dayNtlVlm": "8"}]))
    monkeypatch.chdir(tmp_path)
    p = tmp_path / "state/fund/hl_shadow/hl_core_targets.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"binance_sleeve_perps": {"APT": 0.01}}), encoding="utf-8")
    coins = hr.top_coins(2)
    assert coins.index("APT") < coins.index("BTC") and coins.index(hr.HYPE_SPOT) < coins.index("BTC")


def test_a_death_leaves_its_reason_in_the_log(tmp_path, monkeypatch):
    def boom(n):
        raise ValueError("feed changed")

    monkeypatch.setattr(hr, "top_coins", boom)
    monkeypatch.chdir(tmp_path)                                           # run_logged's disk check reads (and creates) data/hl/tape here
    with pytest.raises(ValueError):
        hr.run_logged(30)
    text = hr.LOG.read_text(encoding="utf-8")
    assert "stopped by ValueError: feed changed" in text and "Traceback" in text


def test_the_log_rolls_and_a_full_disk_cannot_stop_the_tape(tmp_path, monkeypatch):
    monkeypatch.setattr(hr, "LOG_MAX_BYTES", 10)
    hr.note("a long enough first line")
    hr.note("second")
    assert hr.LOG.with_suffix(".log.1").exists() and "second" in hr.LOG.read_text(encoding="utf-8")
    hr.note("nowhere to go", log=tmp_path)                                # a folder cannot be opened for writing


def test_the_tape_takes_the_most_traded_builder_markets_after_the_crypto_ones(monkeypatch, tmp_path):
    import apex.hl_data as data
    monkeypatch.setattr(data, "post", lambda body: ({"universe": [{"name": "BTC"}]}, [{"dayNtlVlm": "9"}]))
    monkeypatch.chdir(tmp_path)
    coins = hr.top_coins(1, builders=lambda: ["xyz:SP500"])
    assert coins.index("BTC") < coins.index("xyz:SP500")
    meta = {"universe": [{"name": "xyz:A"}, {"name": "xyz:B"}, {"name": "xyz:GONE", "isDelisted": True}]}
    assert hr.builder_coins(1, lambda body: (meta, [{"dayNtlVlm": "1"}, {"dayNtlVlm": "5"}, {"dayNtlVlm": "9"}])) == ["xyz:B"]


def test_a_failed_look_at_builder_markets_cannot_stop_the_crypto_tape(monkeypatch, tmp_path):
    monkeypatch.setattr(hr, "LOG", tmp_path / "r.log")

    def boom(body):
        raise OSError("down")

    assert hr.builder_coins(40, boom) == []
    assert "could not list the builder markets" in (tmp_path / "r.log").read_text(encoding="utf-8")
