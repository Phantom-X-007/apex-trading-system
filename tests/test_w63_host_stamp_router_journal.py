"""W63 (W62 A-9 follow-up, writer 2): the HL universal router's hash-chained journal (and every DualGateRail's, e.g. the CEX
multi-venue rail) stamps the machine that wrote each entry inside the hashed body (apex/live/host_stamp.py).

The submit and stop_submit bodies (and every other entry) carry host = exch_stops.host_id() and boot_id; the writing machine owns
its sent cloids without legacy_unstamped_owned, a copy on another machine owns nothing, a shared host id writes the very bytes an
older build wrote, and a file mixing old unstamped entries with new stamped ones verifies, reopens and deduplicates as before.
Fake venue only: no network, no keys, no orders.
"""
from __future__ import annotations

import json

import pytest

from apex.live import host_stamp as HS
from apex.live import hl_universal_router as hl
from apex.live import w60_wiring_providers as P
from tests.test_wave51_hl_universal_and_cex_exec import FakeVenue, cex_exec, cex_open, hl_open, hl_router


@pytest.fixture
def machine(monkeypatch):
    def as_(name, boot="boot-1"):
        monkeypatch.setenv("APEX_HOST_ID", name)
        monkeypatch.setattr(HS, "boot_id", lambda: boot)
        P.clear_read_cache()
    yield as_
    P.clear_read_cache()


def entries(path):
    raw = path.read_bytes()
    problems, lines, _ = hl._scan(raw)
    assert problems == []
    return [json.loads(ln) for ln in lines]


def test_submit_and_stop_submit_bodies_carry_this_machine(tmp_path, machine):
    machine("machine-A")
    v = FakeVenue()
    res = hl_router(tmp_path, v).execute(hl_open())
    assert res.status == hl.FILLED and res.stop_cloid
    es = entries(tmp_path / "hl.jsonl")
    kinds = {e["kind"] for e in es}
    assert {"submit", "stop_submit"} <= kinds
    assert all(e["body"]["host"] == "machine-A" and e["body"]["boot_id"] == "boot-1" for e in es)   # every entry, sent or not
    sent = {e["body"]["cloid"] for e in es if e["kind"] in ("submit", "stop_submit")}
    assert sent == {res.cloid.lower(), res.stop_cloid.lower()}
    assert all("host" not in o and "boot_id" not in o for o in v.sent)       # the stamp is journal-only: never sent to the venue
    path = tmp_path / "hl.jsonl"
    assert P.router_journal_ids(path) == sent == P.router_journal_ids(path, host="machine-A")
    machine("machine-B")                                                       # the same journal, copied to another machine
    assert P.router_journal_ids(path) == frozenset()
    assert P.router_journal_ids(path, legacy_unstamped_owned=True) == frozenset()


def test_cex_multi_venue_rail_stamps_through_the_shared_journal(tmp_path, machine):
    machine("machine-A")
    res = cex_exec(tmp_path, FakeVenue()).execute(cex_open())
    assert res.status == hl.FILLED
    es = entries(tmp_path / "cex.jsonl")
    assert es and all(e["body"]["host"] == "machine-A" for e in es)
    assert res.cloid.lower() in P.router_journal_ids(tmp_path / "cex.jsonl")


def test_shared_host_id_writes_the_bytes_an_older_build_wrote(tmp_path, machine):
    machine("apex-server")
    path = tmp_path / "j.jsonl"
    c = "0x" + "d" * 32
    hl.HashChainJournal(path, lambda: 7).append("submit", {"kind": "order", "cloid": c})
    entry = {"seq": 1, "t_ms": 7, "kind": "submit", "prev": hl.GENESIS, "body": {"kind": "order", "cloid": c}}
    entry["hash"] = hl._entry_hash(entry)
    assert path.read_bytes() == hl._canon(entry).encode("utf-8") + b"\n"     # unstamped, hashed exactly as before
    assert P.router_journal_ids(path) == frozenset()                          # and so not owned by default


def test_old_unstamped_entries_and_new_stamped_ones_verify_reopen_and_dedupe(tmp_path, machine):
    machine("apex-server")                                                     # entries as an older build wrote them
    old = hl_router(tmp_path, FakeVenue()).execute(hl_open(nonce_bucket="old"))
    machine("machine-A")
    v = FakeVenue()
    r = hl_router(tmp_path, v)                                                 # a restart on the old journal
    assert r.journal.problems == []
    new = r.execute(hl_open(nonce_bucket="new"))
    assert new.status == hl.FILLED
    es = entries(tmp_path / "hl.jsonl")
    assert any("host" not in e["body"] for e in es) and any(e["body"].get("host") == "machine-A" for e in es)
    old_ids = {old.cloid.lower(), old.stop_cloid.lower()}
    new_ids = {new.cloid.lower(), new.stop_cloid.lower()}
    path = tmp_path / "hl.jsonl"
    assert P.router_journal_ids(path) == new_ids                               # only the stamped entries are owned by default
    assert P.router_journal_ids(path, legacy_unstamped_owned=True) == old_ids | new_ids
    machine("machine-B")
    assert P.router_journal_ids(path, legacy_unstamped_owned=True) == frozenset()
    machine("machine-A")
    again = hl_router(tmp_path, FakeVenue())                                   # restart on the mixed journal: both generations dedupe
    assert again.journal.problems == [] and old_ids | new_ids <= again.journal.cloids
    for nb in ("old", "new"):
        assert again.execute(hl_open(nonce_bucket=nb)).status == hl.DUPLICATE_SUPPRESSED
