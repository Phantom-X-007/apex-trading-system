"""The live stream (apex/app/stream.py): one poller shared by every stream, at most one allMids per network per MIDS_MIN_S, backoff on
failures, a cap on open streams, the SSE wire format and the once=1 snapshot. Every read is a fake: nothing touches the network."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import threading
import time
import urllib.request

import pytest

from apex.app import server as S
from apex.app import stream as ST
from tests.test_app import TOKEN, _req, root, server  # noqa: F401  (fixtures)


class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _account(eq=10_000.0, mark=100.0, upnl=50.0, fills=None):
    return {"ok": True, "venue": "Hyperliquid testnet", "read_ms": 1, "equity": eq, "upnl": upnl,
            "windows": {"track": {"total_pnl": 200.0}, "1d": {"total_pnl": 20.0}},
            "open": [{"coin": "ETH", "side": "long", "qty": 2.0, "entry": 75.0, "mark": mark, "value": 2 * mark, "upnl": upnl, "liq": 50.0},
                     {"coin": "HYPE spot", "side": "long", "qty": 1.0, "entry": 1.0, "mark": 1.0, "value": 1.0, "upnl": 0.0}],
            "feed": fills or [{"t": "2026-11-20T08:00:00", "coin": "ETH", "side": "buy", "qty": 2.0, "px": 75.0, "usd": 150.0}]}


CTX = [{"universe": [{"name": "BTC"}, {"name": "ETH"}, {"name": "THIN"}]},
       [{"prevDayPx": "100000", "markPx": "103000", "dayNtlVlm": "9e9", "funding": "0.00001", "openInterest": "1"},
        {"prevDayPx": "100", "markPx": "95", "dayNtlVlm": "5e9", "funding": "-0.00002", "openInterest": "2"},
        {"prevDayPx": "1", "markPx": "3", "dayNtlVlm": "10", "funding": "0", "openInterest": "0"}]]


class Fake:
    def __init__(self, fail_mids=False):
        self.n = {"tn": 0, "mn": 0, "ctx": 0, "acct": 0, "ov": 0}
        self.times = {"tn": [], "mn": []}
        self.fail_mids = fail_mids
        self.clock = None
        self.lock = threading.Lock()

    def _hit(self, k):
        with self.lock:
            self.n[k] += 1
            if k in self.times:
                self.times[k].append(self.clock() if self.clock else time.monotonic())

    def tn(self, dex=""):
        self._hit("tn")
        if self.fail_mids:
            raise OSError("testnet down")
        return {"ETH": 101.0, "BTC": 100_500.0}

    def mn(self, coins):
        self._hit("mn")
        return {c: {"ETH": 96.0, "BTC": 103_000.0}[c] for c in coins if c in ("ETH", "BTC")}

    def ctxs(self, testnet):
        self._hit("ctx")
        return CTX

    def account(self, testnet):
        self._hit("acct")
        return _account() if testnet else {"ok": False, "error": "not connected yet"}

    def overview(self):
        self._hit("ov")
        return {"health": {"bad": ["the tape is 2 h old"], "at": "2026-11-20T08:00:00"}, "flags": [{"runner": "stack_core", "flag": "FLATTEN"}],
                "loops": [{"name": "fast_watch", "label": "Fast watch", "running": False, "note": "stopped"}], "notices": [],
                "ticks": {"fund": {"last_ok": "2026-11-20T07:06:30", "age_s": 1200, "errors": 0}}, "testnet": {}}

    def sources(self):
        return ST.Sources(testnet_mids=self.tn, mainnet_mids=self.mn, ctxs=self.ctxs, account=self.account, overview=self.overview,
                          engine=lambda: {"at": "2026-11-20T08:00:00Z", "status": "traded", "age_s": 30})


def _poller(fake, clock=None, **k):
    fake.clock = clock
    return ST.Poller(src=fake.sources(), clock=clock or time.time, **k)


# ------------------------------------------------------------------------------------------------ caps on the exchange reads
def test_never_more_than_one_allmids_per_network_per_three_seconds():
    clk, f = Clock(), Fake()
    p = _poller(f, clk)
    for _ in range(31):                                      # a round every second for 30 s
        p.round()
        clk.t += 1.0
    for k in ("tn", "mn"):
        ts = f.times[k]
        assert len(ts) == 11, (k, len(ts))                   # at 0, 3, 6 ... 30
        assert min(b - a for a, b in zip(ts, ts[1:])) >= ST.MIDS_MIN_S
    assert f.n["ctx"] == 2 * 1                               # metaAndAssetCtxs once a minute per network: only the first in 30 s


def test_failures_back_off_and_are_named_then_clear():
    clk, f = Clock(), Fake(fail_mids=True)
    p = _poller(f, clk)
    for _ in range(40):
        p.round()
        clk.t += 1.0
    ts = [t - f.times["tn"][0] for t in f.times["tn"]]
    assert ts == [0.0, 3.0, 9.0, 21.0], ts                   # waits of 3, 6, 12 s after each failure (BACKOFF_BASE_S doubling)
    snap = p.snap
    assert snap["errors"]["mids:testnet"]["fails"] == 4 and snap["errors"]["mids:testnet"]["retry_in_s"] == 24.0
    assert "testnet down" in snap["errors"]["mids:testnet"]["error"]
    f.fail_mids = False
    clk.t += 30
    p.round()
    assert "mids:testnet" not in p.snap["errors"] and p.snap["mids"]["testnet"]["ETH"] == 101.0
    assert ST.BACKOFF_BASE_S * 2 ** 10 > ST.BACKOFF_MAX_S    # and the wait stops growing at BACKOFF_MAX_S
    p.fails["x"] = 20
    p._fail("x", OSError("again"))
    assert p.errors["x"]["retry_in_s"] == ST.BACKOFF_MAX_S


def test_n_streams_share_one_set_of_reads():
    f = Fake()
    p = _poller(f, None, poll_s=0.05, mids_min_s=0.25, idle_stop_s=0.2)
    got = {i: 0 for i in range(6)}

    def sub(i):
        assert p.acquire()
        try:
            seq, end = 0, time.monotonic() + 1.2
            while time.monotonic() < end:
                r = p.wait(seq, 0.5)
                if r:
                    seq = r[0]
                    got[i] += 1
        finally:
            p.release()
    th = [threading.Thread(target=sub, args=(i,)) for i in range(6)]
    for t in th:
        t.start()
    for t in th:
        t.join()
    assert all(v >= 5 for v in got.values()), got           # every stream saw the snapshots
    assert f.n["tn"] <= 1.2 / 0.25 + 2 and f.n["mn"] <= 1.2 / 0.25 + 2, f.n    # one set of reads for six streams, not six
    ts = f.times["tn"]
    assert min(b - a for a, b in zip(ts, ts[1:])) >= 0.25 - 1e-6
    deadline = time.monotonic() + 3
    while p.thread is not None and time.monotonic() < deadline:   # nobody watching: the poller stops
        time.sleep(0.05)
    assert p.thread is None


def test_the_stream_cap():
    p = _poller(Fake(), None, max_streams=2, idle_stop_s=0.1, poll_s=0.05)
    assert p.acquire() and p.acquire() and not p.acquire()
    p.release()
    assert p.acquire()
    p.release(); p.release()


# ------------------------------------------------------------------------------------------------ what a snapshot says
def test_positions_and_the_account_are_restated_at_the_live_mid():
    clk, f = Clock(), Fake()
    p = _poller(f, clk)
    s = p.round()
    a = s["accounts"]["testnet"]
    eth = next(x for x in a["positions"] if x["coin"] == "ETH")
    assert eth["mark"] == 100.0 and eth["mark_live"] == 101.0
    assert eth["upnl_live"] == pytest.approx(50.0 + 2 * (101.0 - 100.0))
    assert eth["pct"] == pytest.approx(101 / 75 - 1) and eth["value_live"] == pytest.approx(202.0)
    spot = next(x for x in a["positions"] if x["coin"] == "HYPE spot")
    assert spot["mark_live"] is None and spot["upnl_live"] == 0.0     # spot is never repriced from a perp mid
    assert a["equity_live"] == pytest.approx(10_002.0) and a["pnl_live"] == pytest.approx(202.0) and a["day_live"] == pytest.approx(22.0)
    assert a["equity"] == 10_000.0 and a["pnl"] == 200.0             # the exchange's own figures beside them, unchanged
    assert a["fills"][0]["id"] == "2026-11-20T08:00:00|ETH|buy|75.0|2.0"
    assert s["accounts"]["mainnet"] == {"ok": False, "venue": "Hyperliquid mainnet", "error": "not connected yet"}
    assert s["mids"]["mainnet"]["ETH"] == 96.0 and s["ctx"]["mainnet"]["ETH"]["prev"] == 100.0
    assert s["top"][:2] == ["BTC", "ETH"]                            # by day volume
    assert [m["coin"] for m in s["movers24"]["up"]] == ["BTC", "ETH"] and s["movers24"]["of"] == 2   # THIN trades under $1M a day
    assert s["clock"]["funding_next_ms"] % 3_600_000 == 0 and s["clock"]["funding_next_ms"] > clk.t * 1000
    assert all(x["next_ms"] > clk.t * 1000 for x in s["clock"]["passes"])
    kinds = {x["kind"]: x for x in s["alerts"]}
    assert kinds["limit"]["level"] == "bad" and "FLATTEN" in kinds["limit"]["text"] and "health" in kinds and "loop" in kinds
    assert [x["id"] for x in ST.alerts(f.overview())] == [x["id"] for x in s["alerts"]]   # the same thing keeps its id
    assert s["heart"]["fund"]["age_s"] == 1200 and s["heart"]["engine"]["status"] == "traded"
    assert s["seq"] == 1 and p.round()["seq"] == 2


def test_the_sse_frame():
    b = ST.sse("tick", {"a": 1, "s": "two\nlines"}, 7)
    assert b.startswith(b"id: 7\nevent: tick\ndata: ") and b.endswith(b"\n\n")
    lines = b.decode().rstrip("\n").split("\n")
    assert len(lines) == 3                                   # the JSON is on one data line, newlines escaped
    assert json.loads(lines[2][len("data: "):]) == {"a": 1, "s": "two\nlines"}
    p = _poller(Fake(), Clock())
    p.round()
    assert p.frame.startswith(b"id: 1\nevent: tick\n") and json.loads(p.frame.decode().split("data: ", 1)[1])["seq"] == 1
    assert ST.KEEPALIVE.startswith(b":") and ST.KEEPALIVE.endswith(b"\n\n")


def test_next_pass_and_funding():
    t = 1_800_000_000.0
    nf = ST.next_funding_ms(t)
    assert nf % 3_600_000 == 0 and 0 < nf - t * 1000 <= 3_600_000
    n = ST.next_pass_ms(t, 6, 30)
    assert 0 < n - t * 1000 <= 3_600_000
    import datetime as dt
    local = dt.datetime.fromtimestamp(n / 1000).astimezone()
    assert (local.minute, local.second) == (6, 30)


def test_parse_ctxs_refuses_an_odd_answer():
    with pytest.raises(ValueError):
        ST.parse_ctxs({"not": "a list"})
    assert ST.parse_ctxs(CTX)["ETH"] == {"prev": 100.0, "mark": 95.0, "vol": 5e9, "fr": -2e-05, "oi": 2.0}


# ------------------------------------------------------------------------------------------------ over HTTP, with the token
@pytest.fixture()
def fake_poller(monkeypatch):
    p = _poller(Fake(), None, poll_s=0.05, mids_min_s=0.2, idle_stop_s=0.3, stream_max_s=0.6, keepalive_s=0.2)
    monkeypatch.setattr(ST, "POLLER", p)
    yield p


def test_once_answers_one_snapshot_with_the_token(server, fake_poller):
    assert _req(server, "/api/stream?once=1")[0] == 401
    code, body, h = _req(server, "/api/stream?once=1", headers={"X-APEX-Token": TOKEN})
    d = json.loads(body)
    assert code == 200 and h["Content-Type"].startswith("application/json") and d["v"] == 1 and d["seq"] >= 1
    assert d["accounts"]["testnet"]["ok"] and "ETH" in d["mids"]["testnet"]
    assert "/api/stream" in S.routes()


def test_the_event_stream_over_http(server, fake_poller):
    assert _req(server, "/api/stream")[0] == 401
    req = urllib.request.Request(f"http://127.0.0.1:{server.port}/api/stream", headers={"Host": f"127.0.0.1:{server.port}", "X-APEX-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.status == 200 and r.headers["Content-Type"].startswith("text/event-stream") and r.headers["Cache-Control"] == "no-store"
        body = r.read().decode()                             # the server ends the stream after stream_max_s
    assert body.startswith("retry: 3000\n\n")
    frames = [b for b in body.split("\n\n") if "event: tick" in b]
    assert len(frames) >= 3
    seqs = [json.loads(f.split("data: ", 1)[1])["seq"] for f in frames]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    deadline = time.monotonic() + 2
    while fake_poller.subs and time.monotonic() < deadline:  # the slot is given back when the stream ends
        time.sleep(0.02)
    assert fake_poller.subs == 0


def test_a_full_house_gets_503_and_polls_instead(server, fake_poller):
    fake_poller.max_streams = 0
    code, body, _ = _req(server, "/api/stream", headers={"X-APEX-Token": TOKEN})
    assert code == 503 and b"once=1" in body
    assert _req(server, "/api/stream?once=1", headers={"X-APEX-Token": TOKEN})[0] == 200


def test_a_client_that_goes_away_frees_its_slot(server, fake_poller):
    import socket
    fake_poller.stream_max_s = 30
    s = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    s.sendall(f"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\nX-APEX-Token: {TOKEN}\r\n\r\n".encode())
    assert b"event-stream" in s.recv(4096)
    assert fake_poller.subs == 1
    s.close()
    deadline = time.monotonic() + 5
    while fake_poller.subs and time.monotonic() < deadline:  # the next write fails and the thread ends
        time.sleep(0.05)
    assert fake_poller.subs == 0


def test_the_stream_reads_only_through_the_desks_helpers():
    tree = ast.parse(Path(ST.__file__).read_text(encoding="utf-8"))
    blocked_imports = {"urllib", "http", "requests", "httpx", "aiohttp", "live", "execution",
                       "stack_exec", "hl_core_exec", "order_gate", "inflight", "exchange", "hyperliquid"}
    blocked_calls = {"order", "orders", "bulk_orders", "place_order", "submit_order", "send_order",
                     "market_open", "market_close", "cancel_order", "withdraw", "post", "order_send"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names]
            if isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            assert not (blocked_imports & {part for name in names for part in name.split(".")}), names
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
            assert name not in blocked_calls, name
