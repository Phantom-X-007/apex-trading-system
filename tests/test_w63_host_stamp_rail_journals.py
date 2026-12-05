"""W63 (W62 A-9 follow-up, writers 3-5): the MT5 gold/FX, prediction-markets and Deribit options rails stamp the machine that wrote
each journal record in its hashed "data" (the shared Wave 51-2 rail kernel's _try_append, apex/live/host_stamp.py).

Every record (INTENT, ACK, REJECT, ...) carries host = exch_stops.host_id() and boot_id; the writing machine owns its INTENT cloids
without legacy_unstamped_owned, a copy on another machine owns nothing, a shared host id writes the record an older build wrote, and
a journal mixing old unstamped records with new stamped ones verifies and replays (lookup-first history) as before. That holds for
the kernel's single-document journal (mt5, deribit) and the prediction rail's append-only JSONL journal (W62 H-3).
Fake venue only: no network, no keys, no orders.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from apex.live import deribit_options_exec as drb
from apex.live import host_stamp as HS
from apex.live import mt5_gold_fx_exec as mt5
from apex.live import prediction_markets_exec as pm
from apex.live import w60_wiring_providers as P

RAILS = {mt5: mt5.Mt5GoldFxRail, drb: drb.DeribitOptionsRail, pm: pm.PredictionMarketsRail}
IDS = lambda m: m.__name__.rsplit(".", 1)[-1]                                       # noqa: E731
NOW = 1_800_000_000_000


class Venue:
    def __init__(self):
        self.sent = []

    def lookup(self, cloid):
        return None

    def send(self, payload):
        self.sent.append(dict(payload))
        return {"accepted": True, "status": "ACCEPTED"}


@pytest.fixture
def machine(monkeypatch):
    def as_(name, boot="boot-1"):
        monkeypatch.setenv("APEX_HOST_ID", name)
        monkeypatch.setattr(HS, "boot_id", lambda: boot)
    return as_


def rail(module, path, venue=None):
    return RAILS[module](path, env={}, transport=venue or Venue(), now_ms=lambda: NOW)


def send(r, cloid, reducing=False):
    return r._dispatch(cloid, {"cloid": cloid, "qty": "1"}, {"cloid": cloid, "qty": "1"}, reducing)


@pytest.mark.parametrize("module", RAILS, ids=IDS)
def test_every_record_carries_this_machine_and_the_copy_owns_nothing(module, tmp_path, machine):
    machine("machine-A")
    v = Venue()
    r = rail(module, tmp_path / "j.json", v)
    assert send(r, "apx-c1").status == module.ACCEPTED
    r._reject("apx-c2", ("TEST",))
    recs = r.journal.records()
    assert [x["event"] for x in recs] == ["INTENT", "ACK", "REJECT"]
    assert all(x["data"]["host"] == "machine-A" and x["data"]["boot_id"] == "boot-1" for x in recs)
    assert r.journal.verify() == (True, "ok")
    assert all("host" not in p and "boot_id" not in p for p in v.sent)            # journal-only: never sent to the venue
    assert P.record_ids(r.journal.records(), events={"INTENT"}) == {"apx-c1"}      # owned without the legacy flag
    machine("machine-B")                                                           # the same journal, copied to another machine
    copy = rail(module, tmp_path / "j.json")
    assert P.record_ids(copy.journal.records(), events={"INTENT"}) == frozenset()
    assert P.record_ids(copy.journal.records(), events={"INTENT"}, legacy_unstamped_owned=True) == frozenset()


@pytest.mark.parametrize("module", RAILS, ids=IDS)
def test_shared_host_id_writes_the_record_an_older_build_wrote(module, tmp_path, machine):
    machine("apex-server")
    r = rail(module, tmp_path / "j.json")
    r._reject("apx-s1", ("TEST",))
    (rec,) = r.journal.records()
    assert rec["data"] == {"reasons": ["TEST"], "payload": {}}
    assert rec["hash"] == module._link(rec["prev"], {k: v for k, v in rec.items() if k != "hash"})
    assert P.record_ids(r.journal.records()) == frozenset()


@pytest.mark.parametrize("module", RAILS, ids=IDS)
def test_mixed_old_and_new_records_verify_and_replay(module, tmp_path, machine):
    path = tmp_path / "j.json"
    machine("apex-server")                                                         # records as an older build wrote them
    assert send(rail(module, path), "apx-old").status == module.ACCEPTED
    machine("machine-A")
    r = rail(module, path)                                                         # a restart on the old journal
    assert send(r, "apx-new").status == module.ACCEPTED
    assert r.journal.verify() == (True, "ok")
    recs = r.journal.records()
    assert ["host" in x["data"] for x in recs] == [False, False, True, True]
    assert P.record_ids(recs, events={"INTENT"}) == {"apx-new"}
    assert P.record_ids(recs, events={"INTENT"}, legacy_unstamped_owned=True) == {"apx-old", "apx-new"}
    again = rail(module, path)                                                     # replay: both generations' history still binds
    for c in ("apx-old", "apx-new"):
        assert send(again, c).reasons == ("RECONCILE_REQUIRED",)
        assert send(again, c.replace("apx", "apx-x"), reducing=False).status == module.ACCEPTED
    machine("machine-B")
    assert P.record_ids(rail(module, path).journal.records(), events={"INTENT"}, legacy_unstamped_owned=True) == frozenset()


def test_host_stamp_module_itself_makes_no_network_imports():
    tree = ast.parse(Path(HS.__file__).read_text(encoding="utf-8"))
    seen = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            seen.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            seen.add("." * node.level + (node.module or ""))
    assert seen == {"__future__", "collections", "functools", "json", "logging", "os", "socket", "threading", "pathlib", "typing",
                    "psutil"}, seen                       # a leaf: no apex module (W63 review); socket for gethostname only
