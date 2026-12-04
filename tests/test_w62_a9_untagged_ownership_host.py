"""W62 A-9: CloidOwnership.known_ids is host-aware for ids that carry no machine tag.

A state/ folder copied from machine A to machine B holds A's carry_exec intents, rail journals and router ledger. Those ids carry no
host tag (only mainnet / exch_stops ids do, refused since #519), so before this fix B's boot reconcile owned them and cancelled A's
resting orders. Now each row's recorded host (and boot id) is read: another host's rows, and unstamped rows of a journal that has
been on another host, are not owned, so the reconciler halts with FOREIGN_ORDER and never cancels. Fakes only, no network.
"""
from __future__ import annotations

import hashlib
import json

import pytest

from apex.live import fleet_reconciler as fr
from apex.live import host_stamp
from apex.live import hl_universal_router as R
from apex.live import w60_wiring_providers as P

CEX = "CEX_MULTI_VENUE_PERP_SPOT"
HL = "HL_UNIVERSAL_PERP_HIP3"


def order(rail, oid, cloid):
    v, s = {HL: ("hyperliquid", "BTC"), CEX: ("binance", "BTCUSDT")}[rail]
    return fr.VenueOpenOrder(rail=rail, venue=v, symbol=s, venue_order_id=oid, cloid=cloid)


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_copied_carry_journal_from_machine_a_is_not_owned_on_machine_b(tmp_path, monkeypatch):
    """The default host is this machine's (APEX_HOST_ID): no caller change is needed for the copied journal to stop being owned."""
    journal = tmp_path / "carry_journal.jsonl"
    write_jsonl(journal, [{"k": "baseline", "host": "machine-A"},
                          {"k": "intent", "cloid": "apx-A1", "host": "machine-A", "boot_id": "boot-a1"},
                          {"k": "intent", "cloid": "apx-A2"}])                          # A's row from before A stamped its host
    monkeypatch.setenv("APEX_HOST_ID", "machine-B")
    assert P.jsonl_ids(journal, "cloid", kind="intent") == frozenset()
    own_b = P.CloidOwnership(CEX, known_ids=lambda: P.jsonl_ids(journal, "cloid", kind="intent"))
    assert own_b(order(CEX, "1", "apx-A1")) is False and own_b(order(CEX, "2", "apx-A2")) is False
    monkeypatch.setenv("APEX_HOST_ID", "machine-A")                                     # on A: its stamped row is its own;
    assert P.jsonl_ids(journal, "cloid", kind="intent") == frozenset({"apx-A1"})       # the unstamped one only on opt-in
    assert P.jsonl_ids(journal, "cloid", kind="intent", legacy_unstamped_owned=True) == frozenset({"apx-A1", "apx-A2"})


def test_own_rows_are_owned_and_unstamped_rows_only_on_opt_in(tmp_path):
    journal = tmp_path / "carry_journal.jsonl"
    write_jsonl(journal, [{"k": "intent", "cloid": "apx-B1", "host": "machine-B"}, {"k": "intent", "cloid": "apx-B0"},
                          {"k": "outcome", "cloid": "apx-out", "host": "machine-B"}])
    assert P.jsonl_ids(journal, "cloid", kind="intent", host="machine-B") == frozenset({"apx-B1"})
    assert P.jsonl_ids(journal, "cloid", kind="intent", host="machine-B",
                       legacy_unstamped_owned=True) == frozenset({"apx-B1", "apx-B0"})
    legacy = tmp_path / "legacy.jsonl"
    write_jsonl(legacy, [{"k": "intent", "cloid": "apx-L1"}, {"k": "intent", "cloid": "apx-L2"}])
    assert P.jsonl_ids(legacy, "cloid", kind="intent", host="machine-B") == frozenset()          # strict default
    assert P.jsonl_ids(legacy, "cloid", kind="intent", host="machine-B",
                       legacy_unstamped_owned=True) == frozenset({"apx-L1", "apx-L2"})


def test_mixed_journal_owns_only_this_hosts_rows(tmp_path):
    journal = tmp_path / "carry_journal.jsonl"
    write_jsonl(journal, [{"k": "intent", "cloid": "apx-A1", "host": "machine-A"},
                          {"k": "intent", "cloid": "apx-B1", "host": "machine-B"},
                          {"k": "intent", "cloid": "apx-U1"},                            # unstamped in a two-host journal: not owned
                          {"k": "intent", "cloid": "apx-AB", "host": "machine-A"},
                          {"k": "intent", "cloid": "apx-AB", "host": "machine-B"},       # one id, two writers: not owned
                          {"k": "intent", "cloid": "apx-X", "host": 7}])                 # a stamp that is not a name: not owned
    assert P.jsonl_ids(journal, "cloid", kind="intent", host="machine-B") == frozenset({"apx-B1"})
    assert P.jsonl_ids(journal, "cloid", kind="intent", host="machine-A") == frozenset({"apx-A1"})


def test_boot_id_seen_under_two_hosts_is_not_owned_and_shared_names_prove_nothing():
    rows = [("c1", "machine-B", "boot-1"), ("c2", "machine-A", "boot-1"), ("c3", "machine-B", "boot-2")]
    assert P.host_owned_ids(rows, "machine-B") == frozenset({"c3"})
    shared = [("s1", "apex-server", None), ("s2", None, None)]
    assert P.host_owned_ids(shared, "apex-server") == frozenset()                       # as unstamped: not owned by default
    assert P.host_owned_ids(shared, "apex-server", legacy_unstamped_owned=True) == frozenset({"s1", "s2"})
    assert P.host_owned_ids(shared + [("s3", "machine-A", None)], "apex-server", legacy_unstamped_owned=True) == frozenset()
    assert P.host_owned_ids(shared, "machine-B") == frozenset()                         # "apex-server" is not machine-B
    hx = "0x" + "AB" * 16
    assert P.host_owned_ids([(hx, "machine-B", None)], "machine-B") == frozenset({hx.lower()})


def test_rail_records_and_router_journal_are_host_aware(tmp_path, monkeypatch):
    recs = [{"seq": 0, "event": "SUBMIT", "cloid": "apx-m1", "data": {"host": "machine-A"}},
            {"seq": 1, "event": "SUBMIT", "cloid": "apx-m2", "data": {"host": "machine-B"}},
            {"seq": 2, "event": "RESULT", "cloid": "apx-m3", "data": {"host": "machine-B"}}]
    assert P.record_ids(recs, events={"SUBMIT"}, host="machine-B") == frozenset({"apx-m2"})
    assert P.record_ids(recs, host="machine-B") == frozenset({"apx-m2", "apx-m3"})
    path = tmp_path / "router_journal.jsonl"
    j = R.HashChainJournal(path, lambda: 1)
    a, b = "0x" + "a" * 32, "0x" + "b" * 32
    for kind, cloid, machine in (("submit", a, "machine-A"), ("submit", b, "machine-B"), ("note", "0x" + "c" * 32, "machine-B")):
        monkeypatch.setenv("APEX_HOST_ID", machine)                                     # the journal stamps the writing machine (W63)
        monkeypatch.setattr(host_stamp, "boot_id", lambda m=machine: f"boot-{m}")      # and its boot: one boot under two names is unowned
        j.append(kind, {"kind": "order", "cloid": cloid} if kind == "submit" else {"cloid": cloid})
    assert P.router_journal_ids(path, host="machine-B") == frozenset({b})
    assert P.router_journal_ids(path, host="machine-A") == frozenset({a})
    assert P.router_journal_ids(tmp_path / "absent.jsonl", host="machine-B") == frozenset()
    path.write_bytes(path.read_bytes()[:-5])                                              # torn / cut: raises, never "no ids"
    with pytest.raises(ValueError):
        P.router_journal_ids(path, host="machine-B")


def test_reconciler_on_machine_b_halts_on_a_copied_journal_and_cancels_nothing(tmp_path):
    from tests import test_wave60_b9_fleet_reconciler as B9
    calls = B9.Calls()
    exp, _ = B9._book()
    journal = tmp_path / "carry_journal.jsonl"
    write_jsonl(journal, [{"k": "intent", "cloid": "apx-A1", "host": "machine-A"}, {"k": "intent", "cloid": "apx-A2"},
                          {"k": "intent", "cloid": "apx-B1", "host": "machine-B"}])
    a_hl = "0x" + hashlib.sha256(b"router-a").hexdigest()[:32]
    router = tmp_path / "router_journal.jsonl"
    R.HashChainJournal(router, lambda: 1).append("submit", {"kind": "order", "cloid": a_hl, "host": "machine-A"})

    def cancel(o):
        calls.cancels.append(o.venue_order_id)
        return True

    rec = B9._reconciler(tmp_path, calls, overrides={
        CEX: {"cancel": cancel, "owns": P.CloidOwnership(CEX, host="machine-B", known_ids=lambda: P.jsonl_ids(
            journal, "cloid", kind="intent", host="machine-B")), "orders": [
            B9._order(CEX, "1", cloid="apx-A1"), B9._order(CEX, "2", cloid="apx-A2"), B9._order(CEX, "3", cloid="apx-B1")]},
        HL: {"cancel": cancel, "owns": P.CloidOwnership(HL, host="machine-B", known_ids=lambda: P.router_journal_ids(
            router, host="machine-B")), "orders": [B9._order(HL, "4", cloid=a_hl)]}})
    out = rec.reconcile_boot(exp, now_ms=B9.NOW, intents=())
    by = {f["detail"]["venue_order_id"]: f for f in out["findings"] if "venue_order_id" in f.get("detail", {})}
    assert calls.cancels == ["3"]                                                        # only machine B's own recorded order
    assert by["3"]["kind"] == fr.ORPHAN_CANCELLED
    assert by["1"]["kind"] == by["2"]["kind"] == by["4"]["kind"] == fr.FOREIGN_ORDER
