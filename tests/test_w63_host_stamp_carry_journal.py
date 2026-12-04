"""W63 (W62 A-9 follow-up, writer 1): the carry_exec journal stamps the machine that wrote each row (apex/live/host_stamp.py).

Since #615 the ownership readers (apex/live/w60_wiring_providers.py) own an UNSTAMPED row only with legacy_unstamped_owned=True, and
no writer stamped a host, so nothing the carry executor journaled was claimable for cancel. Now every carry journal row carries
host = exch_stops.host_id() (and boot_id): the machine that wrote the journal owns its intents without the legacy flag, a journal
copied to another machine owns nothing there, a shared host id ("apex-server") stamps nothing, and older unstamped journals (and
files mixing old and new rows) replay exactly as before. Simulator only (apex/carry_exec/sim.py): no network, no keys, no orders.
"""
from __future__ import annotations

import json

import pytest

from apex.carry_exec import executor as X
from apex.live import exch_stops as xs
from apex.live import fleet_reconciler as fr
from apex.live import host_stamp as HS
from apex.live import mainnet
from apex.live import w60_wiring_providers as P
from tests.test_carry_exec_sim import make, passes, world

CEX = "CEX_MULTI_VENUE_PERP_SPOT"


@pytest.fixture
def machine(monkeypatch):
    def as_(name, boot="boot-1"):
        monkeypatch.setenv("APEX_HOST_ID", name)
        monkeypatch.setattr(HS, "boot_id", lambda: boot)
        P.clear_read_cache()
    yield as_
    P.clear_read_cache()


def rows(path):
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def write_rows(path, rs):
    path.write_text("".join(json.dumps(r) + "\n" for r in rs), encoding="utf-8")


def state(pairs):
    return {c: (p.spot, p.perp, p.seq, p.clip, p.pending, p.broken) for c, p in pairs.items()}


def run(tmp_path, n=8):
    clock, m, bn, hl = world()
    ex = make(tmp_path, clock, bn, hl, {"ZRO": "800"})
    passes(ex, clock, m, n)
    return ex


# ------------------------------------------------------------------------------------------------ the stamp itself
def test_stamp_is_the_readers_host_id_and_refuses_shared_names(machine, monkeypatch):
    assert (HS.HOST_FIELD, HS.BOOT_FIELD) == (P.HOST_FIELD, P.BOOT_FIELD)
    assert HS.SHARED_HOST_IDS == P.SHARED_HOST_IDS == tuple(mainnet.SHARED_HOST_IDS)
    machine("machine-A")
    assert HS.stamp() == {"host": xs.host_id(), "boot_id": "boot-1"} == {"host": "machine-A", "boot_id": "boot-1"}
    machine("  machine-A  ")
    assert HS.stamp()["host"] == "machine-A" == P._me(None)                # stripped exactly as the readers strip it
    machine("machine-A", boot=None)
    assert HS.stamp() == {"host": "machine-A"}
    for shared in ("apex-server", "APEX-Server", " apex-server "):
        machine(shared)
        assert HS.stamp() == {} and HS.host() is None
    row = {"k": "intent", "cloid": "c1"}
    machine("machine-A")
    assert HS.stamped(row) == {**row, "host": "machine-A", "boot_id": "boot-1"} and row == {"k": "intent", "cloid": "c1"}
    monkeypatch.setattr(xs, "host_id", lambda env=None: "   ")
    assert HS.stamp() == {}
    monkeypatch.setattr(xs, "host_id", lambda env=None: (_ for _ in ()).throw(OSError("no hostname")))
    assert HS.stamp() == {}                                                # never raises: the row is written unstamped


def test_boot_id_is_a_cached_string_or_none():
    HS.boot_id.cache_clear()
    b = HS.boot_id()
    assert b is None or (isinstance(b, str) and b.strip() == b and b)
    assert HS.boot_id() == b


# ------------------------------------------------------------------------------------------------ the writer
def test_every_carry_journal_row_carries_this_machine(tmp_path, machine):
    machine("machine-A")
    ex = run(tmp_path)
    rs = rows(tmp_path / X.JOURNAL)
    assert {r["k"] for r in rs} >= {"start", "baseline", "clip", "intent", "outcome"}
    assert all(r["host"] == "machine-A" and r["boot_id"] == "boot-1" for r in rs)
    pairs, _, ids = X.replay(X.Journal(tmp_path / X.JOURNAL).read(), ex.cfg)
    assert state(pairs) == state(ex.pairs) and ids == ex.cloids         # replay of its own stamped journal is unchanged


def test_own_host_owns_its_intents_without_the_legacy_flag_and_a_copy_owns_nothing(tmp_path, machine):
    machine("machine-A")
    ex = run(tmp_path)
    j = tmp_path / X.JOURNAL
    want = frozenset(P._norm_id(c) for c in ex.cloids)
    assert want and P.jsonl_ids(j, "cloid", kind="intent") == want == P.jsonl_ids(j, "cloid", kind="intent", host="machine-A")
    machine("machine-B")                                                  # the same state/ folder, copied to another machine
    assert P.jsonl_ids(j, "cloid", kind="intent") == frozenset()
    assert P.jsonl_ids(j, "cloid", kind="intent", legacy_unstamped_owned=True) == frozenset()
    own = P.CloidOwnership(CEX, known_ids=lambda: P.jsonl_ids(j, "cloid", kind="intent"))
    c = sorted(ex.cloids)[0]
    assert own(fr.VenueOpenOrder(rail=CEX, venue="binance", symbol="ZROUSDT", venue_order_id="1", cloid=c)) is False
    machine("machine-A")
    assert own(fr.VenueOpenOrder(rail=CEX, venue="binance", symbol="ZROUSDT", venue_order_id="1", cloid=c)) is True


def test_shared_host_id_writes_unstamped_rows_that_nothing_owns(tmp_path, machine):
    machine("apex-server")
    run(tmp_path, n=4)
    rs = rows(tmp_path / X.JOURNAL)
    assert rs and not any("host" in r or "boot_id" in r for r in rs)
    assert P.jsonl_ids(tmp_path / X.JOURNAL, "cloid", kind="intent") == frozenset()


# ------------------------------------------------------------------------------------------------ old journals
def test_old_unstamped_journal_replays_unchanged_and_mixed_files_read(tmp_path, machine):
    machine("machine-A")
    ex = run(tmp_path)
    j = tmp_path / X.JOURNAL
    new = rows(j)
    old = [{k: v for k, v in r.items() if k not in ("host", "boot_id")} for r in new]
    write_rows(j, old)                                                    # the same journal as an older build wrote it
    p_old, b_old, ids_old = X.replay(X.Journal(j).read(), ex.cfg)
    assert state(p_old) == state(ex.pairs) and ids_old == ex.cloids
    assert P.jsonl_ids(j, "cloid", kind="intent") == frozenset()          # strict default: unstamped is not owned
    assert P.jsonl_ids(j, "cloid", kind="intent", legacy_unstamped_owned=True) == frozenset(P._norm_id(c) for c in ex.cloids)

    X.Journal(j).append({"k": "intent", "cloid": "0x" + "a" * 32, "venue": "hl", "coin": "ZRO", "symbol": "ZRO", "side": "sell",
                         "qty": "1", "ref_px": "4", "slip_bp": "10", "reduce_only": True, "role": "hedge", "kind": "flatten",
                         "seq": 99, "attempt": 0, "wall": 1})
    mixed = X.Journal(j).read()
    assert mixed[:-1] == old and mixed[-1]["host"] == "machine-A"
    p_mixed, _, ids_mixed = X.replay(mixed, ex.cfg)
    assert ids_mixed == ex.cloids | {"0x" + "a" * 32}
    assert P.jsonl_ids(j, "cloid", kind="intent") == {"0x" + "a" * 32}    # only the stamped row is owned by default
    machine("machine-B")
    assert P.jsonl_ids(j, "cloid", kind="intent", legacy_unstamped_owned=True) == frozenset()   # a row names machine-A
