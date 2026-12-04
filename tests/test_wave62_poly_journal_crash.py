"""Wave 62 (lane-b), W62 Opus audit of apex/live/deribit_mt5_pred_transports.py (Polymarket cloid index, PR #526 follow-ups):

A-6   The first record on a path wrote the v2 snapshot + .bak BEFORE creating the journal, so a crash between the two left a v2
      snapshot with no journal: every send, reduce-only SELLs included, was POLY_INDEX_UNREADABLE until an operator acted. Now the
      genesis journal is created first (atomically), then the snapshot, then the genesis line is cut. Every crash point reads.
A-13  A signer that returns no order_hash left the INTENT with no id: a timed-out send was SEND_UNRESOLVED forever. The order's
      EIP-712 hash is now computed locally and recorded.
Lock  POLY_INDEX_LOCKED is kept (a held OS lock means a live handle; it is never broken), but a lock refused for a moment (Windows
      drops a dead holder's lock "depending upon available system resources") is retried, and the holder is recorded.
All offline: the CLOB is a fake at the HTTP edge."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict

import pytest

from apex import fsutil
from apex.live import deribit_mt5_pred_transports as T
from apex.live import live_signers as L
from tests import test_wave52_deribit_mt5_pred_transports as W52
from tests.test_wave52_deribit_mt5_pred_transports import _no_network, PM_CLOID, PolyVenue, pm_open, pm_transport  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
OTHER = "apx" + "7" * 29
EXIT = "apx" + "e" * 29


class _Crash(BaseException):
    """The process dies here: nothing after it runs."""


def _idx(tmp_path: Path) -> Path:
    return tmp_path / "pm" / "index.json"


def _restart(monkeypatch) -> None:
    for st in list(T._POLY_INDEXES.values()):
        T._poly_index_release(st)
    monkeypatch.setattr(T, "_POLY_INDEXES", {}, raising=False)


def _crash_at(monkeypatch, point: str) -> Callable[[], None]:
    """Makes the first create die at one step; returns the function that puts the real code back (monkeypatch.undo would also
    drop the autouse no-network guard)."""
    saved = []

    def patch(obj: Any, name: str, fn: Any) -> None:
        saved.append((obj, name, getattr(obj, name)))
        monkeypatch.setattr(obj, name, fn)

    def die(*_a, **_k):
        raise _Crash()
    if point == "journal_not_yet_named":                                     # genesis written under .new, not moved yet
        patch(os, "rename" if os.name == "nt" else "link", die)
    elif point == "journal_named":                                           # moved into place, the folder not fsync'd yet
        patch(fsutil, "_fsync_dir", die)
    elif point == "snapshot_main_only":                                      # write_durable replaced the snapshot, not its .bak
        real, n = fsutil._write_replace, {"i": 0}

        def second_dies(path, raw):
            n["i"] += 1
            if n["i"] == 2:
                raise _Crash()
            return real(path, raw)
        patch(fsutil, "_write_replace", second_dies)
    elif point == "snapshot_written":                                        # snapshot and .bak written, nothing after
        real_wd = fsutil.write_durable

        def then_dies(*a, **k):
            real_wd(*a, **k)
            raise _Crash()
        patch(fsutil, "write_durable", then_dies)
    elif point == "genesis_not_cut":                                         # both copies read back, the genesis line still there
        patch(os, "ftruncate", die)
    elif point == "before_intent":                                           # the journal is ready, the INTENT not appended
        patch(T, "_append_line", die)
    else:
        raise AssertionError(point)

    def restore() -> None:
        for obj, name, fn in reversed(saved):
            monkeypatch.setattr(obj, name, fn)
    return restore


POINTS = ["journal_not_yet_named", "journal_named", "snapshot_main_only", "snapshot_written", "genesis_not_cut", "before_intent"]


def _seed_v1(tmp_path: Path, venue: PolyVenue, monkeypatch) -> Dict[str, Any]:
    """A pre-B5 (v1, no journal) index on tmp_path whose PM_CLOID really rests at the venue."""
    t0, _v, _h = pm_transport(tmp_path / "seed", venue=venue)
    assert t0.send(pm_open())["accepted"] is True
    entries = {PM_CLOID: T.polymarket_index_entries(tmp_path / "seed" / "pm" / "index.json")[PM_CLOID]}
    idx = _idx(tmp_path)
    idx.parent.mkdir(parents=True)
    raw = json.dumps({"schema": T.POLY_INDEX_SCHEMA_V1, "entries": entries}).encode("utf-8")
    idx.write_bytes(raw)
    (idx.parent / "index.json.bak").write_bytes(raw)
    _restart(monkeypatch)
    return entries


@pytest.mark.parametrize("seed", ["fresh", "v1"])
@pytest.mark.parametrize("point", POINTS)
def test_a6_crash_at_every_first_create_step_never_refuses_an_exit(tmp_path, monkeypatch, point, seed):
    venue = PolyVenue()
    entries = _seed_v1(tmp_path, venue, monkeypatch) if seed == "v1" else {}
    posts = venue.posts
    t, _v, _h = pm_transport(tmp_path, venue=venue)
    restore = _crash_at(monkeypatch, point)
    with pytest.raises(_Crash):
        t.send(pm_open(cloid=OTHER))                                          # the first record on the path dies part-way
    restore()
    assert venue.posts == posts                                               # no INTENT on disk, so no POST either
    _restart(monkeypatch)
    assert T.polymarket_index_entries(_idx(tmp_path)) == entries              # every crash state reads, as the index it was
    t2, _v, http2 = pm_transport(tmp_path, venue=venue)
    ack = t2.send(pm_open(cloid=EXIT, side="SELL", reduce_only=True))         # the exit: placed, not refused
    assert ack["accepted"] is True and venue.posts == posts + 1 and [r.method for r in http2.requests] == ["POST"]
    if seed == "v1":
        assert t2.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == posts + 1   # the v1 entry kept
    snap = json.loads(_idx(tmp_path).read_text(encoding="utf-8"))
    assert snap["schema"] == T.POLY_INDEX_SCHEMA and snap["entries"] == entries
    assert (_idx(tmp_path).parent / "index.json.bak").read_bytes() == _idx(tmp_path).read_bytes()
    journal = (tmp_path / "pm" / "index.json.journal").read_bytes()
    assert T.POLY_JOURNAL_GENESIS not in journal and journal.count(b"\n") == 2   # the exit's INTENT + ACKED, nothing else
    _restart(monkeypatch)
    t3, _v, _h = pm_transport(tmp_path, venue=venue)                         # compacted at construction
    assert t3.send(pm_open(cloid=EXIT, side="SELL", reduce_only=True))["status"] == "ALREADY_AT_VENUE"
    assert set(T.polymarket_index_entries(_idx(tmp_path))) == set(entries) | {EXIT}


def test_a6_v2_snapshot_with_no_journal_still_fails_closed(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True
    (tmp_path / "pm" / "index.json.journal").unlink()                         # the journal lost: only a loss can make this now
    _restart(monkeypatch)
    t2, _v, http2 = pm_transport(tmp_path, venue=venue)
    assert t2.send(pm_open(cloid=EXIT, side="SELL", reduce_only=True))["status"] == "POLY_INDEX_UNREADABLE"
    assert venue.posts == 1 and http2.requests == []


@pytest.mark.parametrize("journal", [b"", "genesis+record"])
def test_a6_journal_states_the_create_never_makes_fail_closed(tmp_path, monkeypatch, journal):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True
    j = tmp_path / "pm" / "index.json.journal"
    if journal == b"":                                                        # empty journal, snapshot and .bak gone
        for p in (_idx(tmp_path), _idx(tmp_path).parent / "index.json.bak"):
            p.unlink()
        j.write_bytes(b"")
    else:                                                                     # a record after the genesis line
        j.write_bytes(T.POLY_JOURNAL_GENESIS + b"\n" + j.read_bytes())
    _restart(monkeypatch)
    t2, _v, _h = pm_transport(tmp_path, venue=venue)
    assert t2.send(pm_open(cloid=OTHER))["status"] == "POLY_INDEX_UNREADABLE" and venue.posts == 1


# ===================================================================================================== A-13 local order hash

def test_a13_signer_without_order_hash_records_the_eip712_hash_and_resolves_a_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(W52, "pm_order_hash", lambda order: L.polymarket_order_hash(order, False))   # the CLOB's real order id
    venue = PolyVenue()
    timed_out = {"on": True}

    def http(req):
        if req.method == "POST" and timed_out["on"]:
            raise TimeoutError("read timed out")                              # placed or not: unknown
        return venue(req)
    t, _v, fake = pm_transport(tmp_path, venue=http, order_signer=lambda o, n: {"signature": "0x" + "1b" * 65})
    with pytest.raises(T.TransportError):
        t.send(pm_open())
    order, _m, _c, _ot = t.build_order(pm_open())
    entry = T.polymarket_index_entries(_idx(tmp_path))[PM_CLOID]
    assert entry["state"] == "INTENT" and entry["order_id"] == L.polymarket_order_hash(order, False)
    assert t.lookup(PM_CLOID) is None and [r.method for r in fake.requests][-1] == "GET"   # never got it: asked by hash
    timed_out["on"] = False
    ack = t.send(pm_open())
    assert ack["accepted"] is True and ack["reasons"] == [] and ack["order_id"] == entry["order_id"] and venue.posts == 1
    assert t.send(pm_open())["status"] == "ALREADY_AT_VENUE" and venue.posts == 1
    _restart(monkeypatch)
    t2, _v, _h = pm_transport(tmp_path, venue=http, order_signer=lambda o, n: {"signature": "0x" + "1b" * 65})
    assert t2.lookup(PM_CLOID)["status"] == "live"


def test_a13_signer_hash_is_used_as_given_and_nothing_is_computed(tmp_path, monkeypatch):
    def never(order, neg_risk):
        raise AssertionError("the signer gave the hash")
    monkeypatch.setattr(T, "_poly_local_order_hash", never)
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True and venue.posts == 1
    order, _m, _c, _ot = t.build_order(pm_open())
    assert T.polymarket_index_entries(_idx(tmp_path))[PM_CLOID]["order_id"] == W52.pm_order_hash(order)


def test_a13_local_hash_refused_order_falls_back_to_no_id():
    assert T._poly_local_order_hash({"salt": 1}, False) is None                # the Order struct refuses it: no id, as before
    assert T._poly_local_order_hash({}, "yes") is None


# ===================================================================================================== lock: never taken over

def test_lock_records_its_holder_and_a_live_holder_is_never_taken_over(tmp_path, monkeypatch):
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True
    holder = T.polymarket_index_lock_holder(_idx(tmp_path))
    assert holder["pid"] == os.getpid() and type(holder["locked_ms"]) is int
    monkeypatch.setattr(T, "_POLY_INDEXES", {}, raising=False)                 # a second index on the path, the first still held
    t2, _v, http2 = pm_transport(tmp_path, venue=venue)
    assert t2.send(pm_open(cloid=OTHER))["status"] == "POLY_INDEX_LOCKED" and http2.requests == []
    assert T.polymarket_index_lock_holder(_idx(tmp_path)) == holder            # the refused opener wrote nothing
    T._poly_index_release(t._index)


def test_lock_of_a_dead_process_opens_and_records_the_new_holder(tmp_path):
    code = ("import sys\nfrom apex.live import deribit_mt5_pred_transports as T\n"
            "t = T.PolymarketClobTransport(index_path=sys.argv[1])\nt._index_load()\nimport os\nprint(os.getpid())\n")
    out = subprocess.run([sys.executable, "-c", code, str(_idx(tmp_path))], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)},
                         capture_output=True, text=True, timeout=120)
    dead = int(out.stdout.strip())                                            # the holder exited: the OS dropped its lock
    assert T.polymarket_index_lock_holder(_idx(tmp_path))["pid"] == dead
    t, venue, _http = pm_transport(tmp_path)
    assert t.send(pm_open())["accepted"] is True and venue.posts == 1
    assert T.polymarket_index_lock_holder(_idx(tmp_path))["pid"] == os.getpid()


def test_lock_refused_for_a_moment_is_retried_not_refused(tmp_path, monkeypatch):
    """A dead holder's lock that Windows has not dropped yet: the first try fails, a retry takes it."""
    n = {"i": 0}
    if os.name == "nt":
        real = T.msvcrt.locking

        def flaky(fd, mode, nbytes):
            n["i"] += 1
            if n["i"] == 1 and mode == T.msvcrt.LK_NBLCK:
                raise PermissionError(13, "Permission denied")
            return real(fd, mode, nbytes)
        monkeypatch.setattr(T.msvcrt, "locking", flaky)
    else:
        real = T.fcntl.flock

        def flaky(fd, op):
            n["i"] += 1
            if n["i"] == 1:
                raise BlockingIOError(11, "Resource temporarily unavailable")
            return real(fd, op)
        monkeypatch.setattr(T.fcntl, "flock", flaky)
    t, venue, _http = pm_transport(tmp_path)
    assert t._index.lock_fd is not None and n["i"] >= 2                      # construction took it on the retry
    assert t.send(pm_open())["accepted"] is True and venue.posts == 1
