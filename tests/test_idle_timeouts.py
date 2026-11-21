"""Idle-feed and dead-peer timeouts (audit of 2026-11-20): a connection that goes quiet without an error is dropped and opened again,
with a log line, after a named number of seconds; a slow side task cannot stop a feed being read; an HTTP read never waits for ever.
Fake sockets only."""
import asyncio
import json
import time

import pandas as pd
import pytest
import requests

from apex import http_keepalive as ka
from apex import hl_recorder as hr
from apex.micro import recorder as mr

T = int(pd.Timestamp("2026-11-05 10:00:00").timestamp() * 1000)


class Silent:
    """A socket that connects, takes the subscriptions and then says nothing, without closing or erroring: the wedge."""

    def __init__(self):
        self.sent = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, s):
        self.sent.append(s)

    async def recv(self):
        await asyncio.Event().wait()                                   # for ever


class Talking(Silent):
    def __init__(self, messages):
        super().__init__()
        self.messages = list(messages)

    async def recv(self):
        await asyncio.sleep(0.005)
        if self.messages:
            return self.messages.pop(0)
        await asyncio.Event().wait()


def trade(tid=1):
    return json.dumps({"channel": "trades", "data": [{"time": T, "coin": "BTC", "side": "B", "px": "100", "sz": "1", "tid": tid, "users": ["0xa", "0xb"]}]})


class Quiet:
    def tick(self, now):
        return False


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    import websockets
    monkeypatch.setattr(hr, "LOG", tmp_path / "rec.log")
    monkeypatch.setattr(hr, "MemoryWatch", Quiet)
    monkeypatch.setattr(hr, "MAX_BACKOFF_S", 0.01)
    monkeypatch.setattr(hr, "disk_ok", lambda *a, **k: True)          # the 20 GB floor reads the host's disk (tests/test_hl_recorder_live.py tests it)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(hr.asyncio, "sleep", lambda s: real_sleep(min(s, 0.01)))
    socks = []

    def connect(*a, **k):
        s = socks.pop(0) if len(socks) > 1 else socks[0]
        return s
    monkeypatch.setattr(websockets, "connect", connect)
    return socks


def test_the_timeouts_are_named_constants():
    assert hr.IDLE_S == 30.0 and hr.REFRESH_TIMEOUT_S > 0 and mr.IDLE_S == 30.0 and ka.DEFAULT_TIMEOUT_S > 0
    from apex import fullrate
    from apex.live import twin_exec
    assert fullrate.QUIET_S > 0 and twin_exec.QUIET_S > 0


def test_a_silent_hl_feed_is_reconnected_and_the_reconnect_is_logged(tmp_path, recorder):
    recorder += [Silent(), Talking([trade(1)])]
    t0 = time.monotonic()
    out = asyncio.run(hr.record(["BTC"], 0.6 / 60, hr.Tape(tmp_path / "tape"), idle_s=0.1))
    assert out["reconnects"] >= 1 and out["rows"] == 1                 # the second socket's trade reached the tape
    assert "no data for 0.1 seconds" in hr.LOG.read_text(encoding="utf-8")
    assert time.monotonic() - t0 < 5


def test_a_slow_coin_list_look_cannot_stop_the_tape(tmp_path, recorder, monkeypatch):
    monkeypatch.setattr(hr, "REFRESH_TIMEOUT_S", 0.05)
    recorder += [Talking([trade(i) for i in range(1, 30)])]
    out = asyncio.run(hr.record(["BTC"], 3.0 / 60, hr.Tape(tmp_path / "tape"), refresh=lambda: time.sleep(2.0) or ["ETH"], every_s=0.1, idle_s=0.3))   # 3 s: 29 reads at Windows' 15.6 ms timer tick need ~0.5 s, more under load
    assert out["rows"] == 29                                           # every trade read while each look hung for two seconds
    assert "no answer in 0.05 s" in hr.LOG.read_text(encoding="utf-8")


def test_a_silent_binance_feed_is_reconnected(tmp_path, capsys):
    socks = [Silent(), Silent(), Talking([])]
    calls = []

    def connect(url, **k):
        calls.append(url)
        return socks.pop(0) if len(socks) > 1 else socks[0]

    async def no_wait(s):
        await asyncio.sleep(0)
    rec = mr.Recorder(["btcusdt"], str(tmp_path / "micro"))
    n = asyncio.run(rec.run(0.5, connect=connect, idle_s=0.05, sleep=no_wait))
    assert n >= 2 and len(calls) >= 3 and "no data for 0.05 seconds" in capsys.readouterr().out


def test_an_http_read_without_a_timeout_gets_the_default(monkeypatch):
    seen = []
    monkeypatch.setattr(requests.Session, "post", lambda self, url, **kw: seen.append(kw.get("timeout")) or "posted")
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kw: seen.append(kw.get("timeout")) or "got")
    monkeypatch.setattr(ka, "_note", lambda url, r, started=None: r)
    assert ka.post("http://127.0.0.1:9/info", json={}) == "posted"
    ka.post("http://127.0.0.1:9/info", json={}, timeout=None)          # None is requests' "for ever"
    ka.post("http://127.0.0.1:9/info", json={}, timeout=7)             # a caller's own is kept
    ka.get("http://127.0.0.1:9/x")
    assert seen == [ka.DEFAULT_TIMEOUT_S, ka.DEFAULT_TIMEOUT_S, 7, ka.DEFAULT_TIMEOUT_S]


def test_a_dead_peer_read_times_out_instead_of_hanging():
    """A server that accepts and never answers: the default timeout ends the read with an error the loops already handle."""
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    held = []
    threading.Thread(target=lambda: held.append(srv.accept()), daemon=True).start()
    old = ka.DEFAULT_TIMEOUT_S
    ka.DEFAULT_TIMEOUT_S = 0.3
    try:
        t0 = time.monotonic()
        with pytest.raises(requests.Timeout):
            ka.post(f"http://127.0.0.1:{srv.getsockname()[1]}/info", json={})
        assert time.monotonic() - t0 < 5
    finally:
        ka.DEFAULT_TIMEOUT_S = old
        ka.reset()
        srv.close()
