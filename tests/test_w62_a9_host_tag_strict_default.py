"""W62 A-9 review follow-ups (PR #610): apex/live/w60_wiring_providers.py journal readers.

(a) Unstamped rows are NOT owned unless the caller opts in (legacy_unstamped_owned=True): no writer stamps a host yet, so the
    original copied-journal scenario (machine A's unstamped journal on machine B) must fail toward FOREIGN_ORDER: the rail halts
    and nothing is cancelled.
(b) An undecodable line that is not the LAST line raises (a corrupt middle line could be the only row naming another host); a torn
    last line is still skipped.
(c) Each file reader's result is cached on the file's (st_size, st_mtime_ns, st_ino) so the boot reconcile does not re-read and
    re-verify a 50k-row journal per order; any change to the file forces a fresh read.
Every test here failed on the merged #610 head (d1a048f1). Fakes only, no network.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from apex.live import fleet_reconciler as fr
from apex.live import hl_universal_router as R
from apex.live import w60_wiring_providers as P

CEX = "CEX_MULTI_VENUE_PERP_SPOT"
HL = "HL_UNIVERSAL_PERP_HIP3"


def order(rail, oid, cloid):
    v, s = {HL: ("hyperliquid", "BTC"), CEX: ("binance", "BTCUSDT")}[rail]
    return fr.VenueOpenOrder(rail=rail, venue=v, symbol=s, venue_order_id=oid, cloid=cloid)


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


# ------------------------------------------------------------------------------------------------ (a) strict default
def test_unstamped_rows_are_not_owned_by_default_in_every_reader(tmp_path, monkeypatch):
    journal = tmp_path / "carry_journal.jsonl"
    write_jsonl(journal, [{"k": "intent", "cloid": "apx-U1"}, {"k": "intent", "cloid": "apx-U2"}])
    assert P.jsonl_ids(journal, "cloid", kind="intent", host="machine-B") == frozenset()
    assert P.jsonl_ids(journal, "cloid", kind="intent", host="machine-B", legacy_unstamped_owned=True) == {"apx-U1", "apx-U2"}
    recs = [{"seq": 0, "event": "INTENT", "cloid": "apx-m1", "data": {}}]
    assert P.record_ids(recs, events={"INTENT"}, host="machine-B") == frozenset()
    assert P.record_ids(recs, events={"INTENT"}, host="machine-B", legacy_unstamped_owned=True) == {"apx-m1"}
    router = tmp_path / "router_journal.jsonl"
    c = "0x" + "d" * 32
    monkeypatch.setenv("APEX_HOST_ID", "apex-server")       # a shared host id stamps nothing (W63): an unstamped entry
    R.HashChainJournal(router, lambda: 1).append("submit", {"kind": "order", "cloid": c})
    assert P.router_journal_ids(router, host="machine-B") == frozenset()
    assert P.router_journal_ids(router, host="machine-B", legacy_unstamped_owned=True) == {c}
    assert P.host_owned_ids([("x", None, None)], "machine-B") == frozenset()
    assert P.host_owned_ids([("x", None, None)], "machine-B", legacy_unstamped_owned=1) == frozenset()   # only True opts in


def test_copied_unstamped_journal_halts_the_rail_and_cancels_nothing(tmp_path):
    """The original A-9 scenario: machine A's carry journal (written before any stamping) copied to machine B."""
    from tests import test_wave60_b9_fleet_reconciler as B9
    calls = B9.Calls()
    exp, _ = B9._book()
    journal = tmp_path / "carry_journal.jsonl"
    write_jsonl(journal, [{"k": "baseline"}, {"k": "intent", "cloid": "apx-A1"}, {"k": "intent", "cloid": "apx-A2"}])

    def cancel(o):
        calls.cancels.append(o.venue_order_id)
        return True

    rec = B9._reconciler(tmp_path, calls, overrides={
        CEX: {"cancel": cancel, "owns": P.CloidOwnership(CEX, host="machine-B", known_ids=lambda: P.jsonl_ids(
            journal, "cloid", kind="intent", host="machine-B")),
              "orders": [B9._order(CEX, "1", cloid="apx-A1"), B9._order(CEX, "2", cloid="apx-A2")]}})
    out = rec.reconcile_boot(exp, now_ms=B9.NOW, intents=())
    by = {f["detail"]["venue_order_id"]: f for f in out["findings"] if "venue_order_id" in f.get("detail", {})}
    assert calls.cancels == []
    assert by["1"]["kind"] == by["2"]["kind"] == fr.FOREIGN_ORDER


# ------------------------------------------------------------------------------------------------ (b) corrupt middle line
def test_undecodable_middle_line_raises_and_a_torn_last_line_is_skipped(tmp_path):
    p = tmp_path / "carry_journal.jsonl"
    good = json.dumps({"k": "intent", "cloid": "apx-B1", "host": "machine-B"}).encode()
    p.write_bytes(good + b"\n{\"k\": \"intent\", \"host\": \"mach\xff\n" + good + b"\n")
    with pytest.raises(ValueError, match="line 2"):
        P.jsonl_ids(p, "cloid", kind="intent", host="machine-B")
    own = P.CloidOwnership(CEX, host="machine-B", known_ids=lambda: P.jsonl_ids(p, "cloid", kind="intent", host="machine-B"))
    with pytest.raises(ValueError):
        own(order(CEX, "1", "apx-B1"))                                       # owns raises: the reconciler halts, no cancel
    q = tmp_path / "torn.jsonl"
    q.write_bytes(good + b"\n" + b'{"k": "intent", "cloid": "apx-B2", "ho')   # a torn LAST line (no newline)
    assert P.jsonl_ids(q, "cloid", kind="intent", host="machine-B") == {"apx-B1"}
    r = tmp_path / "torn_trailing_blank.jsonl"
    r.write_bytes(good + b"\n{torn\n\n")                                       # the last non-empty line is still the last line
    assert P.jsonl_ids(r, "cloid", kind="intent", host="machine-B") == {"apx-B1"}


# ------------------------------------------------------------------------------------------------ (c) per-signature cache
def test_jsonl_reader_reads_once_per_file_signature(tmp_path, monkeypatch):
    p = tmp_path / "sent.jsonl"
    write_jsonl(p, [{"c": "apx-1", "host": "machine-B"}])
    reads = []
    real = Path.read_bytes

    def counting(self):
        reads.append(self.name)
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", counting)
    for _ in range(5):
        assert P.jsonl_ids(p, "c", host="machine-B") == {"apx-1"}
    assert reads.count("sent.jsonl") == 1
    assert P.jsonl_ids(p, "c", host="machine-A") == frozenset()            # another host: its own cache entry
    assert reads.count("sent.jsonl") == 2
    with p.open("a") as f:                                                  # an append changes the signature
        f.write(json.dumps({"c": "apx-2", "host": "machine-B"}) + "\n")
    assert P.jsonl_ids(p, "c", host="machine-B") == {"apx-1", "apx-2"}
    assert reads.count("sent.jsonl") == 3
    st = p.stat()
    other = tmp_path / "other.jsonl"                                        # same size, replaced atomically: re-read
    other.write_bytes(p.read_bytes().replace(b"apx-1", b"apx-9"))
    os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(other, p)
    assert P.jsonl_ids(p, "c", host="machine-B") == {"apx-9", "apx-2"}
    p.unlink()
    assert P.jsonl_ids(p, "c", host="machine-B") == frozenset()


def test_router_reader_verifies_once_per_signature_and_never_caches_a_failure(tmp_path, monkeypatch):
    path = tmp_path / "router_journal.jsonl"
    j = R.HashChainJournal(path, lambda: 1)
    a = "0x" + "a" * 32
    monkeypatch.setenv("APEX_HOST_ID", "machine-B")         # the journal stamps the writing machine (W63)
    j.append("submit", {"kind": "order", "cloid": a})
    scans = []
    real = R._scan

    def counting(raw):
        scans.append(len(raw))
        return real(raw)

    monkeypatch.setattr(R, "_scan", counting)
    for _ in range(4):
        assert P.router_journal_ids(path, host="machine-B") == {a}
    assert len(scans) == 1
    b = "0x" + "b" * 32
    j.append("submit", {"kind": "order", "cloid": b})
    assert P.router_journal_ids(path, host="machine-B") == {a, b}
    assert len(scans) == 2
    path.write_bytes(path.read_bytes()[:-5])                                 # cut: raises every time, never a cached answer
    for _ in range(2):
        with pytest.raises(ValueError):
            P.router_journal_ids(path, host="machine-B")
    assert len(scans) == 4
