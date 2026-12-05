"""W63 review follow-up (W62 A-9 host stamps): the Stage 5 / 6 executors' own journal rows (stage5_7_live_executors._journal) carry
the machine that wrote them, a stamp fault is loud (host_stamp.record_fault), an opening whose plan row cannot be stamped is refused,
a reduction is never blocked by the stamp, and host_stamp is a leaf module.

Fake venues only: no network, no keys, no orders. Nothing is armed beyond the executors' in-memory env dicts.
"""
from __future__ import annotations

import ast
import logging
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex.live import exch_stops as xs
from apex.live import host_stamp as HS
from apex.live import mainnet
from apex.live import w60_wiring_providers as P
from tests.test_wave60_b5_stage5_7_live_executors import CYCLE, hedge_spec, margin, option_order, pair, stage5, stage6


@pytest.fixture
def machine(monkeypatch):
    def as_(name, boot="boot-1"):
        monkeypatch.setenv("APEX_HOST_ID", name)
        monkeypatch.setattr(HS, "boot_id", lambda: boot)
    HS.FAULTS.clear()
    return as_


def hedged(tmp_path):
    ex, rail, venue, router, _ = stage5(tmp_path)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGED", r
    return ex, rail, venue, r


def test_stage5_rows_are_owned_by_the_writing_machine_and_not_by_another(tmp_path, machine):
    machine("machine-A")
    ex, rail, _, r = hedged(tmp_path)
    recs = rail.journal.records()
    mine = [x for x in recs if x["event"].startswith("EXEC5_")]
    assert [x["event"] for x in mine] == ["EXEC5_PLAN", "EXEC5_HEDGED"]
    assert all(x["data"]["host"] == "machine-A" and x["data"]["boot_id"] == "boot-1" for x in mine)
    assert rail.journal.verify() == (True, "ok")
    plan = P.record_ids(recs, events={"EXEC5_PLAN"})                                   # this machine, no legacy opt-in
    assert plan == {r.option.cloid}
    assert P.record_ids(recs, events={"EXEC5_PLAN"}, host="machine-B") == frozenset()
    machine("machine-B")                                                               # the same journal on another machine
    assert P.record_ids(rail.journal.records(), events={"EXEC5_PLAN"}) == frozenset()
    assert P.record_ids(rail.journal.records(), events={"EXEC5_PLAN"}, legacy_unstamped_owned=True) == frozenset()
    assert not HS.FAULTS


def test_stage6_rows_are_owned_by_the_writing_machine_and_not_by_another(tmp_path, machine):
    machine("machine-A")
    ex, rail, _, _ = stage6(tmp_path)
    assert ex.execute_dutch_book_pair(*pair(), shares=D("10"), cycle=CYCLE, event_key="EVT-1").status == "PAIR_HEDGED"
    recs = rail.journal.records()
    mine = [x for x in recs if x["event"].startswith("EXEC6_")]
    assert mine and all(x["data"]["host"] == "machine-A" for x in mine)
    assert P.record_ids(recs, events={"EXEC6_PLAN"}) == {f"arb:EVT-1:{CYCLE}"}
    assert P.record_ids(recs, events={"EXEC6_PLAN"}, host="machine-B") == frozenset()


@pytest.mark.parametrize("bad", ["apex-server", "  "])
def test_opening_refused_loudly_when_the_plan_row_cannot_be_stamped(tmp_path, machine, monkeypatch, caplog, bad):
    machine("machine-A")
    ex, rail, venue, router, _ = stage5(tmp_path)
    machine(bad)
    monkeypatch.setattr(HS.socket, "gethostname", lambda: bad)                        # an empty APEX_HOST_ID falls back here
    with caplog.at_level(logging.ERROR, logger=HS.__name__):
        r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "REFUSED" and r.reasons == ("HOST_STAMP_FAILED",)
    assert venue.calls == [] and router.orders == [] and rail.journal.records() == []  # nothing sent, no unstamped row
    (alert,) = HS.FAULTS
    assert alert["alert"] == "HOST_STAMP_FAILED" and alert["event"] == "EXEC5_PLAN" and alert["writer"] == "stage5_7_live_executors"
    assert alert["code"] == (HS.HOST_ID_SHARED if bad.strip() else HS.HOST_ID_EMPTY)
    assert any(m.startswith("ALERT HOST_STAMP_FAILED ") for m in caplog.messages)


def test_flatten_goes_out_when_the_stamp_cannot_be_made_and_the_fault_is_recorded(tmp_path, machine, monkeypatch, caplog):
    machine("machine-A")
    ex, rail, venue, _ = hedged(tmp_path)
    monkeypatch.setattr(HS, "host_id", lambda env=None: (_ for _ in ()).throw(OSError("no hostname")))
    ex.halt()
    with caplog.at_level(logging.ERROR, logger=HS.__name__):
        fr = ex.flatten_all("flat1")
    assert fr.errors == () and fr.options[0].payload["reduce_only"] is True          # the reduction still went out
    assert fr.hedges[0][1].status == "FILLED" and ex.book() == ((), ())
    (row,) = [x for x in rail.journal.records() if x["event"] == "EXEC5_FLATTEN_ALL"]
    assert row["data"][HS.FAULT_FIELD] == HS.HOST_ID_UNREADABLE and "host" not in row["data"]   # written, unstamped, and says why
    assert rail.journal.verify() == (True, "ok")
    assert {(a["code"], a["event"]) for a in HS.FAULTS if a["writer"]} == {(HS.HOST_ID_UNREADABLE, "EXEC5_FLATTEN_ALL")}
    assert all(a["code"] == HS.HOST_ID_UNREADABLE for a in HS.FAULTS)                 # the rail's own unwind records alert too
    assert sum(m.startswith("ALERT HOST_STAMP_FAILED ") for m in caplog.messages) == len(HS.FAULTS) >= 2


def test_a_failed_journal_write_refuses_the_opening_and_alerts(tmp_path, machine, monkeypatch):
    machine("machine-A")
    ex, rail, venue, _, _ = stage5(tmp_path)
    monkeypatch.setattr(rail.journal, "append", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "REFUSED" and r.reasons == ("JOURNAL_WRITE_FAILED",) and venue.calls == []
    (alert,) = HS.FAULTS
    assert (alert["alert"], alert["event"], alert["detail"]) == ("JOURNAL_WRITE_FAILED", "EXEC5_PLAN", "OSError")


def test_stamp_never_raises_and_is_never_quiet(machine, monkeypatch):
    machine("apex-server")
    assert HS.stamp(writer="w", event="e") == {} and HS.stamped({"a": 1}) == {"a": 1}
    with pytest.raises(HS.HostStampError) as e:
        HS.stamp_checked()
    assert e.value.code == HS.HOST_ID_SHARED
    assert [a["code"] for a in HS.FAULTS] == [HS.HOST_ID_SHARED] * 2
    monkeypatch.setattr(HS.LOG, "error", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("handler down")))
    assert HS.stamp() == {} and len(HS.FAULTS) == 3                                    # a broken log handler blocks nothing


def test_host_stamp_is_a_leaf_with_the_same_host_rule_as_exch_stops(monkeypatch):
    tree = ast.parse(Path(HS.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("apex"), ast.unparse(node)
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("apex") for a in node.names), ast.unparse(node)
    uses = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "socket"}
    assert uses == {"gethostname"}                                                     # no connection is ever opened
    monkeypatch.setattr(HS.socket, "gethostname", lambda: "box-7")
    for env in ({}, {"APEX_HOST_ID": ""}, {"APEX_HOST_ID": "  "}, {"APEX_HOST_ID": " m-A "}, {"APEX_HOST_ID": "apex-server"}):
        assert HS.host_id(env) == xs.host_id(env) == mainnet.host_id(env)
    for name in ("host", "boot_id", "stamp", "stamped", "HOST_FIELD", "BOOT_FIELD", "SHARED_HOST_IDS", "LINUX_BOOT_ID"):
        assert hasattr(HS, name)                                                       # public names kept
