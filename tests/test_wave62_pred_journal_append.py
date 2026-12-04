"""Wave 62 (lane-b), W62 Opus audit H-3 of apex/live/prediction_markets_exec.py: the rail's hash-chained journal was rewritten in full
on every append and re-verified in full on every read, with the rail's lock held (12 ms per append empty, 48 ms at ~2,000 records;
a one-position flatten 37 / 116 ms). It is now append-only JSONL: the chain verified in full when first read (or when the file
changes outside the object), the head kept in memory, one fsync'd line per record. Every fail-closed rule of the kernel journal is
kept, mid-run and after a restart. Fakes only."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable, List

import pytest

from apex.live import prediction_markets_exec as pm
from tests.test_wave51_mt5_deribit_prediction_exec import FakeVenue, pm_order, pm_rail


def _opening(i: int) -> pm.BinaryOrder:
    return pm_order(cycle=f"2027-01-15T{i:02d}")


def _reduction(i: int = 0) -> pm.BinaryOrder:
    return pm_order(side="SELL", reduce_only=True, cycle=f"2027-01-16T{i:02d}")


def _lines(path: Path) -> List[bytes]:
    return path.read_bytes().splitlines(keepends=True)


def _rewrite(path: Path, mutate: Callable[[List[Any]], None]) -> None:
    head, *rest = _lines(path)
    recs = [json.loads(x) for x in rest]
    mutate(recs)
    path.write_bytes(head + b"".join(json.dumps(r, sort_keys=True, separators=(",", ":")).encode() + b"\n" for r in recs))


def _seeded(tmp_path, n: int = 3):
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue)
    for i in range(n):
        assert r.submit(_opening(i)).status == pm.ACCEPTED
    return r, venue


# ===================================================================================================== the hot path

def test_append_is_one_fsync_no_rewrite_no_reread_and_flat(tmp_path, monkeypatch):
    r, venue = _seeded(tmp_path, 2)
    calls = {"fsync": 0, "write_durable": 0, "read": 0}
    real_fsync, real_wd, real_read = os.fsync, pm.write_durable, Path.read_bytes

    def fsync(fd):
        calls["fsync"] += 1
        return real_fsync(fd)

    def wd(*a, **k):
        calls["write_durable"] += 1
        return real_wd(*a, **k)

    def read(self):
        calls["read"] += 1
        return real_read(self)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(pm, "write_durable", wd)
    monkeypatch.setattr(Path, "read_bytes", read)
    for i in range(40):
        before, size = calls["fsync"], r.journal.path.stat().st_size
        rec = r.journal.append("NOTE", f"n{i}", 1, {"i": "x"})
        assert calls["fsync"] - before == 1                                   # the journal line only; the .bak mirror is not fsync'd
        line = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        assert r.journal.path.stat().st_size - size == len(line)              # that one line added, whatever the size: no rewrite
    assert calls["write_durable"] == 0 and calls["read"] == 0                 # no whole-file rewrite, no re-read, no re-verify
    res = r.flatten([pm.BinaryPosition("kalshi", "KXRAIN-27JAN16", "NO", "7", "0.50")], cycle="f1")
    assert res[0].status == pm.ACCEPTED and calls["write_durable"] == 0 and calls["read"] == 0
    assert r.journal.bak.read_bytes() == r.journal.path.read_bytes()          # the mirror holds the same records


def test_records_and_hashes_are_the_kernel_chain(tmp_path):
    r, _venue = _seeded(tmp_path, 3)
    head, *rest = _lines(r.journal.path)
    assert json.loads(head) == {"format": pm.JOURNAL_FORMAT, "schema": pm.JOURNAL_SCHEMA}
    recs = [json.loads(x) for x in rest]
    assert recs == r.journal.records() and recs[0]["prev"] == f"GENESIS:{pm.JOURNAL_SCHEMA}"
    assert pm.HashChainJournal(tmp_path / "x", pm.JOURNAL_SCHEMA)._chain({"schema": pm.JOURNAL_SCHEMA, "records": recs}, "x") == recs
    assert r.journal.head() == recs[-1]["hash"] and r.journal.verify() == (True, "ok")
    assert [x["event"] for x in r.journal.for_cloid(recs[0]["cloid"])] == ["INTENT", "ACK"]


# ===================================================================================================== fail closed, as the kernel

TAMPERS = {
    "edited": lambda p: _rewrite(p, lambda rs: rs[1]["data"].__setitem__("accepted", False)),
    "removed": lambda p: _rewrite(p, lambda rs: rs.pop(1)),
    "reordered": lambda p: _rewrite(p, lambda rs: rs.insert(0, rs.pop(1))),
    "inserted": lambda p: _rewrite(p, lambda rs: rs.insert(2, dict(rs[2]))),
    "damaged_line": lambda p: p.write_bytes(b"".join(_lines(p)[:2]) + b"{not json\n" + b"".join(_lines(p)[3:])),
    "cut_behind_bak": lambda p: p.write_bytes(b"".join(_lines(p)[:-1])),
    "other_schema": lambda p: p.write_bytes(json.dumps({"format": pm.JOURNAL_FORMAT, "schema": "apex.other.v1"},
                                                       sort_keys=True, separators=(",", ":")).encode() + b"\n"
                                            + b"".join(_lines(p)[1:])),
    "deleted_beside_bak": lambda p: p.unlink(),
    "bak_diverges": lambda p: _rewrite(p.with_name(p.name + ".bak"), lambda rs: rs[0]["data"].__setitem__("x", 1)),
    "bak_unreadable": lambda p: p.with_name(p.name + ".bak").write_bytes(b"\x00garbage"),
}


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("how", sorted(TAMPERS))
def test_tamper_blocks_openings_never_reductions(tmp_path, how, restart):
    r, venue = _seeded(tmp_path, 3)
    TAMPERS[how](r.journal.path)
    if restart:
        r = pm_rail(tmp_path, venue)
    ok, why = r.journal.verify()
    assert not ok and why.startswith("JOURNAL_TAMPERED"), why
    sent = len(venue.sent)
    assert r.submit(_opening(9)).reasons == ("JOURNAL_TAMPERED",) and len(venue.sent) == sent
    assert r.submit(_reduction()).status == pm.ACCEPTED and len(venue.sent) == sent + 1


def test_symlinked_journal_is_refused(tmp_path, monkeypatch):
    r, _venue = _seeded(tmp_path, 1)
    real = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == r.journal.path or real(self))
    ok, why = r.journal.verify()
    assert not ok and "symlink" in why
    assert r.submit(_opening(9)).reasons == ("JOURNAL_TAMPERED",)


def test_unreadable_journal_reads_from_bak_tells_the_owner_and_is_rewritten(tmp_path):
    told: List[str] = []
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue, notify=told.append)
    assert r.submit(_opening(0)).status == pm.ACCEPTED
    good = r.journal.records()
    r.journal.path.write_bytes(b"\x00" * 64)                                  # torn by a power cut: the .bak holds the records
    r2 = pm_rail(tmp_path, venue, notify=told.append)
    assert r2.journal.records() == good and told
    assert r2.submit(_opening(1)).status == pm.ACCEPTED
    assert r2.journal.path.read_bytes() == r2.journal.bak.read_bytes() and r2.journal.verify() == (True, "ok")
    r2.journal.bak.write_bytes(b"\x00" * 8)
    r2.journal.path.write_bytes(b"\x00" * 8)
    r3 = pm_rail(tmp_path, venue)
    ok, why = r3.journal.verify()
    assert not ok and why.startswith("JOURNAL_UNREADABLE")
    assert r3.submit(_opening(2)).reasons == ("JOURNAL_UNREADABLE",) and r3.submit(_reduction()).status == pm.ACCEPTED


# ===================================================================================================== crash / power cut

def test_torn_tail_is_left_out_and_cut_before_the_next_append(tmp_path):
    r, venue = _seeded(tmp_path, 2)
    whole = r.journal.path.read_bytes()
    r.journal.path.write_bytes(whole + b'{"cloid":"apx1","data":{')          # an append whose fsync never returned
    for rail in (r, pm_rail(tmp_path, venue)):                                # seen mid-run, and after a restart
        assert rail.journal.verify() == (True, "ok") and len(rail.journal.records()) == 4
    r2 = pm_rail(tmp_path, venue)
    assert r2.submit(_opening(5)).status == pm.ACCEPTED
    assert r2.journal.path.read_bytes().startswith(whole) and r2.journal.path.read_bytes().endswith(b"\n")
    assert r2.journal.verify() == (True, "ok") and len(r2.journal.records()) == 6


def test_bak_that_lost_its_unsynced_tail_is_behind_which_is_allowed(tmp_path):
    r, venue = _seeded(tmp_path, 3)
    bak = r.journal.bak
    bak.write_bytes(b"".join(_lines(bak)[:-2]) + _lines(bak)[-2][:9])          # a power cut: the .bak's unsynced tail, torn
    r2 = pm_rail(tmp_path, venue)
    assert r2.journal.verify() == (True, "ok") and r2.submit(_opening(7)).status == pm.ACCEPTED


def test_failed_fsync_cuts_the_record_and_refuses_the_opening_not_the_reduction(tmp_path, monkeypatch):
    r, venue = _seeded(tmp_path, 1)
    before = r.journal.path.read_bytes()

    def broken(fd):
        raise OSError(5, "I/O error")
    monkeypatch.setattr(os, "fsync", broken)
    assert r.submit(_opening(3)).reasons == ("JOURNAL_WRITE_FAILED",) and len(venue.sent) == 1
    assert r.journal.path.read_bytes() == before                              # the unsynced INTENT was cut back off
    assert r.submit(_reduction()).status == pm.ACCEPTED and len(venue.sent) == 2   # a reduction goes without its INTENT
    monkeypatch.undo()


# ===================================================================================================== migration / downgrade / sharing

def test_kernel_format_journal_is_read_then_continued_as_jsonl(tmp_path):
    path = tmp_path / "pm.json"
    old = pm.HashChainJournal(path, pm.JOURNAL_SCHEMA)                        # written by the code before this change
    for i in range(3):
        old.append("NOTE", f"c{i}", 5, {"i": i})
    legacy = old.records()
    r = pm_rail(tmp_path, FakeVenue())
    assert r.journal.records() == legacy and r.journal.verify() == (True, "ok")
    assert json.loads(path.read_bytes())["records"] == legacy                 # read as-is; nothing rewritten by a read
    assert r.submit(_opening(0)).status == pm.ACCEPTED
    recs = r.journal.records()
    assert recs[:3] == legacy and recs[3]["prev"] == legacy[-1]["hash"] and [x["seq"] for x in recs] == list(range(5))
    assert _lines(path)[0].startswith(b'{"format"') and path.read_bytes() == r.journal.bak.read_bytes()
    assert pm_rail(tmp_path, FakeVenue()).journal.verify() == (True, "ok")


def test_kernel_reader_refuses_a_jsonl_journal(tmp_path):
    r, _venue = _seeded(tmp_path, 2)
    ok, why = pm.HashChainJournal(r.journal.path, pm.JOURNAL_SCHEMA).verify()  # a downgrade fails closed, never "no history"
    assert not ok and why.startswith(("JOURNAL_UNREADABLE", "JOURNAL_TAMPERED"))


def test_two_journal_objects_on_one_path_keep_one_chain(tmp_path):
    venue = FakeVenue()
    a, b = pm_rail(tmp_path, venue), pm_rail(tmp_path, venue)
    assert a._lock is b._lock
    for i in range(6):
        assert (a if i % 2 else b).submit(_opening(i)).status == pm.ACCEPTED
    assert a.submit(_opening(0)).status == pm.DUPLICATE                       # b's record seen by a
    assert a.journal.verify() == (True, "ok") and a.journal.records() == b.journal.records()
    assert len(a.journal.records()) == 13


# ===================================================================================================== a .bak behind its journal (Opus P1)

@pytest.mark.parametrize("torn", [False, True])
def test_bak_behind_then_append_then_restart_still_verifies(tmp_path, torn):
    r, venue = _seeded(tmp_path, 3)
    bak = r.journal.bak
    lines = _lines(bak)
    bak.write_bytes(b"".join(lines[:-2]) + (lines[-2][:9] if torn else b""))   # power cut after the journal's fsync, before the .bak's
    r2 = pm_rail(tmp_path, venue)                                             # restart: a .bak behind is allowed
    assert r2.journal.verify() == (True, "ok") and r2.submit(_opening(7)).status == pm.ACCEPTED
    assert bak.read_bytes() == r2.journal.path.read_bytes()                   # the first append rewrote the .bak whole, not at its end
    r3 = pm_rail(tmp_path, venue)                                             # the NEXT restart reads both copies again
    assert r3.journal.verify() == (True, "ok"), r3.journal.verify()
    assert r3.submit(_opening(8)).status == pm.ACCEPTED and len(r3.journal.records()) == 10
    assert pm_rail(tmp_path, venue).journal.verify() == (True, "ok")


def test_mid_run_bak_failure_is_repaired_at_the_next_append(tmp_path, monkeypatch):
    r, venue = _seeded(tmp_path, 2)
    real = pm.AppendOnlyChainJournal._append_at
    fails = {"n": 1}

    def flaky(p, at, line, sync):
        if p.name.endswith(".bak") and fails["n"]:
            fails["n"] -= 1
            raise OSError(13, "locked by a virus scanner")
        return real(p, at, line, sync)
    monkeypatch.setattr(pm.AppendOnlyChainJournal, "_append_at", staticmethod(flaky))
    r.journal.append("NOTE", "n0", 1, {})                                     # the journal is durable; the .bak mirror failed once
    assert len(_lines(r.journal.bak)) < len(_lines(r.journal.path))
    r.journal.append("NOTE", "n1", 1, {})                                     # the next append rewrites the .bak from the journal
    assert r.journal.bak.read_bytes() == r.journal.path.read_bytes()
    assert r.submit(_opening(4)).status == pm.ACCEPTED and r.journal.bak.read_bytes() == r.journal.path.read_bytes()
    fails["n"] = 1
    r.journal.append("NOTE", "n2", 1, {})                                     # fails again, then the process dies
    monkeypatch.undo()
    assert len(_lines(r.journal.bak)) < len(_lines(r.journal.path))
    r2 = pm_rail(tmp_path, venue)
    assert r2.submit(_opening(6)).status == pm.ACCEPTED
    r3 = pm_rail(tmp_path, venue)
    assert r3.journal.verify() == (True, "ok") and r3.journal.bak.read_bytes() == r3.journal.path.read_bytes()
    assert r3.submit(_opening(7)).status == pm.ACCEPTED


def test_bak_that_cannot_be_repaired_never_blocks_the_journal(tmp_path, monkeypatch):
    r, venue = _seeded(tmp_path, 1)
    r.journal.bak.write_bytes(b"".join(_lines(r.journal.bak)[:-1]))
    r2 = pm_rail(tmp_path, venue)
    real_wd = pm.write_durable

    def no_bak(p, *a, **k):
        if Path(p).name.endswith(".bak"):
            raise OSError(13, "denied")
        return real_wd(p, *a, **k)
    monkeypatch.setattr(pm, "write_durable", no_bak)
    assert r2.submit(_opening(2)).status == pm.ACCEPTED and r2.submit(_reduction()).status == pm.ACCEPTED
    assert r2.journal.verify() == (True, "ok")                                # the .bak stays an older prefix: behind, allowed
    monkeypatch.undo()
    assert r2.submit(_opening(3)).status == pm.ACCEPTED and r2.journal.bak.read_bytes() == r2.journal.path.read_bytes()
    assert pm_rail(tmp_path, venue).journal.verify() == (True, "ok")


# ===================================================================================================== one writer process (Opus P2)

ROOT = Path(__file__).resolve().parents[1]
_SECOND_PROCESS = (
    "import sys, json\nfrom pathlib import Path\nfrom apex.live import prediction_markets_exec as pm\n"
    "from tests.test_wave51_mt5_deribit_prediction_exec import FakeVenue, pm_order, pm_rail\n"
    "venue = FakeVenue()\nr = pm_rail(Path(sys.argv[1]), venue)\n"
    "o = r.submit(pm_order(cycle='2027-01-15T20'))\n"
    "f = r.submit(pm_order(side='SELL', reduce_only=True, cycle='2027-01-16T20'))\n"
    "try:\n    r.journal.append('NOTE', 'x', 1, {})\n    j = 'APPENDED'\nexcept pm.JournalError as e:\n    j = e.reason\n"
    "print(json.dumps([o.status, list(o.reasons), f.status, len(venue.sent), j, r.journal.verify()[0]]))\n")


def _second_process(tmp_path) -> List[Any]:
    import subprocess
    import sys
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    out = subprocess.run([sys.executable, "-c", _SECOND_PROCESS, str(tmp_path)], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_second_process_on_the_journal_refuses_openings_never_reductions(tmp_path):
    r, _venue = _seeded(tmp_path, 2)
    before = r.journal.path.read_bytes()
    opening, reasons, flatten, sent, append, readable = _second_process(tmp_path)
    assert (opening, reasons) == (pm.REJECTED, ["JOURNAL_WRITE_FAILED"]) and append == "JOURNAL_LOCKED"
    assert flatten == pm.ACCEPTED and sent == 1 and readable is True          # the reduction went; reading is never locked
    assert r.journal.path.read_bytes() == before                              # nothing cut, nothing written under the holder
    assert r.submit(_opening(9)).status == pm.ACCEPTED and r.journal.verify() == (True, "ok")
    pm._journal_os_unlock(r.journal.path)                                     # the holder exits: the next process may write
    opening, reasons, flatten, sent, append, readable = _second_process(tmp_path)
    assert opening == pm.ACCEPTED and append == "APPENDED" and readable is True


def test_journal_lock_file_symlink_is_refused(tmp_path, monkeypatch):
    venue = FakeVenue()
    r = pm_rail(tmp_path, venue)
    lock = r.journal.path.with_name(r.journal.path.name + ".lock")
    real = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == lock or real(self))
    assert r.submit(_opening(0)).reasons == ("JOURNAL_WRITE_FAILED",) and venue.sent == []
    assert r.submit(_reduction()).status == pm.ACCEPTED
