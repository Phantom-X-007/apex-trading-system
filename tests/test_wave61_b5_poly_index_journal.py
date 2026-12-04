"""Wave 61 B5 (lane-b): the Polymarket cloid index as an in-memory dict + append-only journal (proposal P1 in
docs/pending/W61_HOTPATH_LATENCY_PROPOSALS.md). The INTENT record is fsync'd before the POST (never resend blind); the answer
after it is appended without fsync (a lost one leaves the INTENT, resolved by a lookup by order hash first); a torn final line
is ignored, any other damage fails closed; compaction happens only at construction; a v1 index file is read as it always was.
All offline: the CLOB is a fake at the HTTP edge."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, List

import pytest

from apex import fsutil
from apex.live import deribit_mt5_pred_transports as T
from tests.test_wave52_deribit_mt5_pred_transports import (_no_network, PM_CLOID, PolyVenue, pm_open,  # noqa: F401 (fixture)
                                                           pm_order_hash, pm_transport)

OTHER = "apx" + "7" * 29


class _Crash(BaseException):
    """The process dies here: nothing after it runs (not an Exception, so no handler in send() sees it)."""


def _idx(tmp_path: Path) -> Path:
    return tmp_path / "pm" / "index.json"


def _journal(tmp_path: Path) -> Path:
    return tmp_path / "pm" / "index.json.journal"


def _restart(monkeypatch) -> None:
    """A new process: nothing kept in memory (the per-path lock may stay; a new process has a fresh one either way)."""
    monkeypatch.setattr(T, "_POLY_INDEXES", {}, raising=False)


def _records(tmp_path: Path) -> List[Dict[str, Any]]:
    raw = _journal(tmp_path).read_bytes()
    assert raw == b"" or raw.endswith(b"\n")
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def _methods(http) -> List[str]:
    return [r.method for r in http.requests]


# ===================================================================================================== latency: one fsync per send

def test_send_path_is_one_fsync_no_rewrite_and_no_reread(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open(cloid="apx" + "0" * 29))["accepted"] is True        # first send creates the journal (+ dir fsync on POSIX)
    calls = {"fsync": 0, "write_durable": 0, "disk": 0}
    real_fsync, real_wd, real_disk = os.fsync, fsutil.write_durable, T.PolymarketClobTransport._index_disk

    def fsync(fd):
        calls["fsync"] += 1
        return real_fsync(fd)

    def wd(*a, **k):
        calls["write_durable"] += 1
        return real_wd(*a, **k)

    def disk(*a, **k):
        calls["disk"] += 1
        return real_disk(*a, **k)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(fsutil, "write_durable", wd)
    monkeypatch.setattr(T.PolymarketClobTransport, "_index_disk", staticmethod(disk))
    sizes = []
    for i in range(1, 21):
        before = calls["fsync"]
        assert t.send(pm_open(cloid=f"apx{i:029x}"))["accepted"] is True
        assert calls["fsync"] - before == 1                                  # the INTENT only; the ACKED record is not fsync'd
        sizes.append(_journal(tmp_path).stat().st_size)
    assert calls["write_durable"] == 0 and calls["disk"] == 0                 # no whole-file rewrite, no re-read on the send path
    steps = {b - a for a, b in zip(sizes, sizes[1:])}
    assert len(steps) == 1                                                    # flat: each send appends the same bytes, whatever the size
    assert t.lookup("apx" + "0" * 29)["status"] == "live" and calls["disk"] == 0 and venue.posts == 21


# ===================================================================================================== crash windows

def test_crash_after_intent_before_post_restart_looks_up_first(tmp_path, monkeypatch):
    t, venue, http = pm_transport(tmp_path)
    real = T.PolymarketClobTransport._request

    def dies_before_post(self, method, path, body_text=""):
        if method == "POST":
            raise _Crash()
        return real(self, method, path, body_text)
    monkeypatch.setattr(T.PolymarketClobTransport, "_request", dies_before_post)
    with pytest.raises(_Crash):
        t.send(pm_open())
    assert venue.posts == 0 and http.requests == []
    monkeypatch.setattr(T.PolymarketClobTransport, "_request", real)
    _restart(monkeypatch)
    entry = T.polymarket_index_entries(_idx(tmp_path))[PM_CLOID]             # the fsync'd INTENT survived the crash
    assert entry["state"] == "INTENT" and entry["order_id"]
    t2, _v, http2 = pm_transport(tmp_path, venue=venue)
    assert t2.lookup(PM_CLOID) is None and _methods(http2) == ["GET"]         # asked the CLOB by order hash: it never got it
    ack = t2.send(pm_open())
    assert ack["accepted"] is True and venue.posts == 1
    assert _methods(http2) == ["GET", "GET", "POST"]                          # lookup first, then the one POST: never blind
    assert t2.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == 1


def test_crash_without_order_hash_never_resends(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path, order_signer=lambda o, n: {"signature": "0x" + "1b" * 65})
    real = T.PolymarketClobTransport._request
    monkeypatch.setattr(T.PolymarketClobTransport, "_request",
                        lambda self, m, p, b="": (_ for _ in ()).throw(_Crash()) if m == "POST" else (200, None))
    with pytest.raises(_Crash):
        t.send(pm_open())
    monkeypatch.setattr(T.PolymarketClobTransport, "_request", real)
    _restart(monkeypatch)
    t2, _v, http2 = pm_transport(tmp_path, venue=venue, order_signer=lambda o, n: {"signature": "0x" + "1b" * 65})
    assert t2.send(pm_open())["status"] == "SEND_UNRESOLVED" and venue.posts == 0 and http2.requests == []
    with pytest.raises(T.LookupUnresolved):
        t2.lookup(PM_CLOID)


def test_crash_after_post_before_ack_record_is_looked_up_never_resent(tmp_path, monkeypatch):
    venue = PolyVenue()

    def answer_lost(req):
        venue(req)                                                            # the CLOB took the order ...
        if req.method == "POST":
            raise _Crash()                                                    # ... and the process died before the ACKED record
    t, _v, _http = pm_transport(tmp_path, venue=answer_lost)
    with pytest.raises(_Crash):
        t.send(pm_open())
    _restart(monkeypatch)
    t2, _v2, http2 = pm_transport(tmp_path, venue=venue)
    assert t2.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == 1 and _methods(http2) == ["GET"]
    assert t2.lookup(PM_CLOID)["status"] == "live"


def test_unsynced_ack_lost_on_power_cut_leaves_intent_resolved_by_lookup(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True
    j = _journal(tmp_path)
    lines = j.read_bytes().splitlines(keepends=True)
    assert [json.loads(x)["entry"]["state"] for x in lines] == ["INTENT", "ACKED"]
    j.write_bytes(lines[0])                                                   # the page cache never reached the disk
    _restart(monkeypatch)
    t2, _v, http2 = pm_transport(tmp_path, venue=venue)
    assert t2.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == 1 and _methods(http2) == ["GET"]
    j.write_bytes(lines[0] + lines[1][:17])                                   # the same, torn half-way through the ACKED line
    _restart(monkeypatch)
    t3, _v, _h = pm_transport(tmp_path, venue=venue)
    assert t3.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == 1


# ===================================================================================================== torn tail / damage

def test_torn_tail_is_ignored_and_cut_before_the_next_append(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True
    j = _journal(tmp_path)
    j.write_bytes(j.read_bytes() + b'{"schema":"apex.polymarket.cloid_journal.v1","cloid":"' + OTHER.encode())   # mid-run
    assert t.send(pm_open(cloid=OTHER))["accepted"] is True and venue.posts == 2   # re-read on the change; tail cut, then appended
    assert [r["entry"]["state"] for r in _records(tmp_path)] == ["INTENT", "ACKED", "INTENT", "ACKED"]
    j.write_bytes(j.read_bytes() + b"\x00" * 9)                               # a zero-filled tail after a power cut
    _restart(monkeypatch)
    t2, _v, _h = pm_transport(tmp_path, venue=venue)                         # construction compacts: snapshot + empty journal
    assert j.read_bytes() == b""
    snap = json.loads(_idx(tmp_path).read_text(encoding="utf-8"))
    assert snap["schema"] == T.POLY_INDEX_SCHEMA and {k: v["state"] for k, v in snap["entries"].items()} == {
        PM_CLOID: "ACKED", OTHER: "ACKED"}
    assert json.loads((tmp_path / "pm" / "index.json.bak").read_text(encoding="utf-8")) == snap
    assert t2.send(pm_open(cloid=OTHER))["status"] == "ALREADY_AT_VENUE" and venue.posts == 2


@pytest.mark.parametrize("bad", [b"garbage", b'{"schema":"apex.polymarket.cloid_index.v1","cloid":"x","entry":{}}',
                                 b'{"schema":"apex.polymarket.cloid_journal.v1","cloid":"x","entry":"junk"}', b""])
def test_damaged_line_that_is_not_the_torn_tail_fails_closed(tmp_path, monkeypatch, bad):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True and t.send(pm_open(cloid=OTHER))["accepted"] is True
    j = _journal(tmp_path)
    lines = j.read_bytes().splitlines(keepends=True)
    j.write_bytes(lines[0] + bad + b"\n" + b"".join(lines[2:]))              # a whole line in the middle is damaged
    for restart in (False, True):                                             # seen mid-run (the file changed) and after a restart
        if restart:
            _restart(monkeypatch)
            t, _v, _h = pm_transport(tmp_path, venue=venue)
        assert t.send(pm_open(cloid="apx" + "5" * 29))["status"] == "POLY_INDEX_UNREADABLE" and venue.posts == 2
        with pytest.raises(T.TransportError) as e:
            t.lookup(PM_CLOID)
        assert e.value.reason == "POLY_INDEX_UNREADABLE"
    assert j.read_bytes().count(b"\n") == len(lines)                          # never compacted or cut over damage


def test_damaged_terminated_last_line_fails_closed(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True
    j = _journal(tmp_path)
    j.write_bytes(j.read_bytes() + b'{"half":\n')                             # has its newline: damage, not a torn append
    _restart(monkeypatch)
    t2, _v, _h = pm_transport(tmp_path, venue=venue)
    assert t2.send(pm_open(cloid=OTHER))["status"] == "POLY_INDEX_UNREADABLE" and venue.posts == 1


def test_failed_intent_fsync_refuses_and_leaves_no_record(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True
    before = _journal(tmp_path).read_bytes()
    real = os.fsync

    def broken(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(os, "fsync", broken)
    assert t.send(pm_open(cloid=OTHER))["status"] == "INDEX_WRITE_FAILED" and venue.posts == 1   # no POST without a durable INTENT
    assert _journal(tmp_path).read_bytes() == before                          # the unsynced record was cut back off
    monkeypatch.setattr(os, "fsync", real)
    assert t.send(pm_open(cloid=OTHER))["accepted"] is True and venue.posts == 2
    assert [r["entry"]["state"] for r in _records(tmp_path)] == ["INTENT", "ACKED", "INTENT", "ACKED"]


def test_failed_ack_append_keeps_intent_and_says_so(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    real, n = T._append_line, {"i": 0}

    def second_fails(p, line, sync):
        n["i"] += 1
        if n["i"] == 2:
            raise OSError(28, "No space left on device")
        return real(p, line, sync)
    monkeypatch.setattr(T, "_append_line", second_fails)
    ack = t.send(pm_open())
    assert ack["accepted"] is True and ack["reasons"] == ["INDEX_UPDATE_FAILED"]   # the answer is never hidden
    assert T.polymarket_index_entries(_idx(tmp_path))[PM_CLOID]["state"] == "INTENT"
    assert t.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == 1


# ===================================================================================================== migration / replay

def test_v1_index_file_migrates_transparently_and_replay_equals_the_old_index(tmp_path, monkeypatch):
    venue = PolyVenue()
    t0, _v, _h = pm_transport(tmp_path / "seed", venue=venue)
    assert t0.send(pm_open())["accepted"] is True                             # PM_CLOID really rests at the venue
    acked = T.polymarket_index_entries(tmp_path / "seed" / "pm" / "index.json")[PM_CLOID]
    order, _m, _c, _ot = t0.build_order(pm_open(cloid=OTHER))
    v1 = {"schema": T.POLY_INDEX_SCHEMA, "entries": {PM_CLOID: acked, OTHER: {
        "token_id": "1" * 20, "order_id": pm_order_hash(order), "state": "INTENT", "ts_ms": 7}}}
    idx = _idx(tmp_path)
    idx.parent.mkdir(parents=True)
    raw = json.dumps(v1).encode("utf-8")                                      # written by the pre-B5 code: no journal beside it
    idx.write_bytes(raw)
    (idx.parent / "index.json.bak").write_bytes(raw)
    _restart(monkeypatch)
    t, _v, http = pm_transport(tmp_path, venue=venue)
    assert idx.read_bytes() == raw and not _journal(tmp_path).exists()        # read as-is; nothing rewritten at construction
    assert t.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == 1
    assert t.lookup(OTHER) is None                                            # the INTENT: looked up by hash, never at the CLOB
    assert t.send(pm_open(cloid=OTHER))["accepted"] is True and venue.posts == 2
    third = "apx" + "9" * 29
    venue.post_status = 400
    assert t.send(pm_open(cloid=third))["status"] == "VENUE_REJECTED"
    want = {PM_CLOID: "ACKED", OTHER: "ACKED", third: "REJECTED"}
    assert {k: v["state"] for k, v in T.polymarket_index_entries(idx).items()} == want
    _restart(monkeypatch)
    pm_transport(tmp_path, venue=venue)                                       # restart: compacted into the v1 snapshot
    snap = json.loads(idx.read_text(encoding="utf-8"))
    assert snap["schema"] == T.POLY_INDEX_SCHEMA and {k: v["state"] for k, v in snap["entries"].items()} == want
    assert snap["entries"][PM_CLOID] == acked and snap["entries"][OTHER]["order_id"] == pm_order_hash(order)
    assert _journal(tmp_path).read_bytes() == b""


# ===================================================================================================== concurrency

def test_transports_on_one_path_share_one_index_and_write_whole_records(tmp_path):
    venue = PolyVenue()
    ts = [pm_transport(tmp_path, venue=venue)[0] for _ in range(4)]
    assert len({id(t._index) for t in ts}) == 1                               # one in-memory index per path, like the lock
    cloids = [f"apx{i:029x}" for i in range(4)]
    results: List[Dict[str, Any]] = []
    barrier = threading.Barrier(16)

    def go(t, cl):
        barrier.wait()
        results.append(t.send(pm_open(cloid=cl)))
    threads = [threading.Thread(target=go, args=(ts[i % 4], cloids[i % 4])) for i in range(16)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    assert len(results) == 16 and venue.posts == 4                            # each cloid posted exactly once
    assert sum(r["accepted"] is True for r in results) == 4
    assert {r["status"] for r in results if r["accepted"] is not True} == {"ALREADY_AT_VENUE"}
    recs = _records(tmp_path)                                                 # every line a whole record: no interleaving
    assert sorted((r["cloid"], r["entry"]["state"]) for r in recs) == sorted(
        [(c, "INTENT") for c in cloids] + [(c, "ACKED") for c in cloids])
    for c in cloids:                                                          # INTENT always before its ACKED
        states = [r["entry"]["state"] for r in recs if r["cloid"] == c]
        assert states == ["INTENT", "ACKED"]
