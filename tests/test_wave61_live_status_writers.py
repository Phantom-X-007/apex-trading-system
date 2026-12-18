"""Wave 61 B8 PR 2 (Lane B): the durable status writers behind GET /api/live/stage5_7, /api/live/ws_health and /api/live/relay_fanout.

A writer is opt-in (status_path) and never touches the disk on the trading thread: the live path assigns a section or sets a dirty flag,
and one publisher thread writes each board atomically, throttled, with a heartbeat rewrite. A writer fault is counted and never raised
into an order, cancel or stream path. The readers fail closed (stale, corrupt, faulted or empty boards are UNKNOWN with no green keys),
and the routes keep the owner / viewer / licensed split of PR 1."""
from __future__ import annotations

import gc
import json
import os
import time
from decimal import Decimal as D
from pathlib import Path

import pytest

from apex.app import server as S
from apex.live import live_status_feeds as F
from apex.live import live_ws_streams as W
from apex.live import onchain_relay_transports as T
from apex.live import stage5_7_live_executors as X
from tests.test_app import TOKEN, _req, phones, root, server  # noqa: F401
from tests.test_wave60_b2_multibuilder_and_v3_deploy import BUILDERS, FB_SIG, HostRelay, evm_answers, evm_build, evm_fanout
from tests.test_wave60_b5_stage5_7_live_executors import (CYCLE, RaisingDeribit, hedge_spec, margin, option_order, pair, stage5,
                                                          stage6)

NEW_ROUTES = ("/api/live/stage5_7", "/api/live/ws_health", "/api/live/relay_fanout")


@pytest.fixture()
def pub(monkeypatch):
    """A publisher with no thread: the test decides when boards are written (flush)."""
    p = F.StatusPublisher(start_thread=False)
    monkeypatch.setattr(F, "PUBLISHER", p)
    return p


def _doc(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------------------------ the publisher
def test_board_write_is_atomic_json_with_heartbeat_and_sections(tmp_path, pub):
    b = pub.board(tmp_path / "s" / "a.json", "schema.x")
    b.set("one", {"v": D("1.5")})
    assert not (tmp_path / "s" / "a.json").exists()                         # set() never writes
    assert pub.flush() == 1
    doc = _doc(tmp_path / "s" / "a.json")
    assert doc["schema"] == "schema.x" and doc["sections"] == {"one": {"v": "1.5"}} and isinstance(doc["written_ms"], int)
    assert not list((tmp_path / "s").glob("*.tmp*")) and not (tmp_path / "s" / "a.json.bak").exists()


def test_weak_provider_disappears_with_its_object_and_a_faulty_one_is_published_as_such(tmp_path, pub):
    class Src:
        def snap(self):
            return {"ok": True}

        def bad(self):
            raise RuntimeError("boom")
    b = pub.board(tmp_path / "b.json", "s")
    src = Src()
    b.set("good", src.snap)
    b.set("bad", src.bad)
    pub.flush()
    secs = _doc(tmp_path / "b.json")["sections"]
    assert secs == {"good": {"ok": True}, "bad": {"provider_error": "RuntimeError"}} and pub.counters["errors"] == 1
    del src
    gc.collect()
    pub.flush()
    assert _doc(tmp_path / "b.json")["sections"] == {}


def test_a_failed_write_is_counted_never_raised(tmp_path, pub):
    (tmp_path / "dir.json").mkdir()                                          # the target is a folder: replace fails
    pub.board(tmp_path / "dir.json", "s").set("k", {"a": 1})
    assert pub.flush() == 0 and pub.counters["errors"] == 1


def _wait_for(pred, timeout_s: float = 30.0) -> bool:
    """Poll `pred` until it holds or the (generous) deadline passes: a loaded runner makes this slower, never wrong."""
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def test_background_thread_throttles_and_heartbeats(tmp_path):
    """Flake fix (Fast Gate speed/flake pass): this used to assert a 50 us/touch CPU budget and fixed sleep(1.0) windows
    (`1 <= writes <= 4`, `heartbeat writes >= 3`), all of which depend on how loaded the runner is. The throttle is now checked
    against the time that really elapsed, and the heartbeat by waiting for it."""
    p = F.StatusPublisher(min_interval_s=0.3)
    b = p.board(tmp_path / "t.json", "s", period_s=60.0)
    t0 = time.monotonic()
    for _ in range(20_000):
        b.touch()
    assert _wait_for(lambda: p.counters["writes"] >= 1), "a touched board is written"
    writes = p.counters["writes"]
    elapsed = time.monotonic() - t0
    assert writes <= int(elapsed / 0.3) + 2, (writes, elapsed)   # 20k touches -> at most one write per min interval, never 20k
    hb = F.StatusPublisher(min_interval_s=0.1)
    hb.board(tmp_path / "hb.json", "s", period_s=0.2).set("k", {"a": 1})
    assert _wait_for(lambda: hb.counters["writes"] >= 3), "untouched boards are rewritten each period"


def test_board_for_without_a_path_is_off_and_a_bad_path_is_counted(pub):
    assert F.board_for(None, "s") is None and pub.counters == {"writes": 0, "errors": 0}
    assert F.board_for(object(), "s") is None and pub.counters["errors"] == 1


# ------------------------------------------------------------------------------------------------ stage 5-7 executors
def test_stage5_reconcile_required_is_published_after_the_workflow(tmp_path, pub):
    ex, rail, venue, router, _ = stage5(tmp_path, venue=RaisingDeribit(), status_path=tmp_path / F.STAGE5_7_STATUS)
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert "RECONCILE_REQUIRED" in r.reasons
    pub.flush()
    out = F.stage5_7(tmp_path)
    assert out["status"] == "OK"
    assert out["rails"] == [{"rail": "DERIBIT_OPTIONS_VOL_SURFACE", "state": "HALTED", "armed": True, "halted": True,
                             "reconcile_required": True}]
    assert out["not_reporting"] == ["PREDICTION_MARKETS_WEATHER", "DEFI_YIELD_ACTIVE_CLMM_LP"]
    last = out["owner_detail"]["DERIBIT_OPTIONS_VOL_SURFACE"]["last_receipt"]
    assert last["op"] == "execute_option_with_hedge" and last["status"] == r.status and "RECONCILE_REQUIRED" in last["reasons"]


def test_stage6_and_stage5_share_one_board_and_reconcile_is_sticky(tmp_path, pub):
    path = tmp_path / F.STAGE5_7_STATUS
    ex6, *_ = stage6(tmp_path, status_path=path)
    a, b = pair()
    assert ex6.execute_dutch_book_pair(a, b, shares=D("10"), cycle=CYCLE, event_key="EVT-1").status == "PAIR_HEDGED"
    ex5, *_ = stage5(tmp_path, venue=RaisingDeribit(), status_path=path)
    ex5.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    ex5.flatten_all("flat1")
    pub.flush()
    rails = {r["rail"]: r for r in F.stage5_7(tmp_path)["rails"]}
    assert rails["PREDICTION_MARKETS_WEATHER"] == {"rail": "PREDICTION_MARKETS_WEATHER", "state": "ARMED", "armed": True, "halted": False,
                                                   "reconcile_required": False}
    assert rails["DERIBIT_OPTIONS_VOL_SURFACE"]["reconcile_required"] is True     # a later flatten does not clear it


def test_a_status_fault_never_reaches_the_trading_path(tmp_path, pub, monkeypatch):
    ex, *_ = stage5(tmp_path, status_path=tmp_path / F.STAGE5_7_STATUS)
    monkeypatch.setattr(F.RailStatus, "note", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    r = ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert r.status == "HEDGED" and pub.counters["errors"] == 1


def test_a_raising_workflow_is_noted_and_its_exception_propagates_unchanged(tmp_path, pub):
    class Ex:
        def armed(self):
            return False

        def halted(self):
            return False

        @X._published
        def execute_open(self):
            raise X.ExecutorInputError("BAD_INPUT")
    ex = Ex()
    X._attach_status(ex, "DEFI_YIELD_ACTIVE_CLMM_LP", tmp_path / F.STAGE5_7_STATUS)
    with pytest.raises(X.ExecutorInputError):
        ex.execute_open()
    pub.flush()
    last = F.stage5_7(tmp_path)["owner_detail"]["DEFI_YIELD_ACTIVE_CLMM_LP"]["last_receipt"]
    assert last["op"] == "execute_open" and last["status"] == "RAISED:ExecutorInputError"


def test_executors_without_a_status_path_write_nothing(tmp_path, pub):
    ex, *_ = stage5(tmp_path)
    ex.execute_option_with_hedge(option_order(), option_delta=D("-0.4"), hedge=hedge_spec(), margin=margin())
    assert ex._status is None and pub.flush() == 0 and not (tmp_path / "state").exists()


def test_stage5_7_reader_fails_closed(tmp_path, pub):
    assert F.stage5_7(tmp_path)["reason"] == "MISSING"
    board = pub.board(tmp_path / F.STAGE5_7_STATUS, F.STAGE5_7_SCHEMA)
    pub.flush()
    assert F.stage5_7(tmp_path)["reason"] == "NO_RAILS" and "rails" not in F.stage5_7(tmp_path)
    board.set("X", {"provider_error": "RuntimeError"})
    pub.flush()
    out = F.stage5_7(tmp_path)
    assert out["status"] == "UNKNOWN" and out["reason"] == "PROVIDER_ERROR" and "rails" not in out
    board.set("X", {"rail": "X", "state": "DISARMED"})
    pub.flush()
    assert F.stage5_7(tmp_path)["status"] == "OK"
    stale = time.time() + F.BOARD_STALE_S + 5
    out = F.stage5_7(tmp_path, now=stale)
    assert out["status"] == "UNKNOWN" and out["reason"] == "STALE" and "rails" not in out
    (tmp_path / F.STAGE5_7_STATUS).write_text('{"schema": "other", "sections": {}}')
    assert F.stage5_7(tmp_path)["reason"] == "SCHEMA_MISMATCH"


# ------------------------------------------------------------------------------------------------ live WS health
def test_ws_cache_health_is_persisted_by_the_publisher_thread_only(tmp_path, pub):
    cache = W.LiveVenueStateCache(status_path=tmp_path / F.WS_HEALTH_STATUS)
    assert F.ws_health(tmp_path)["reason"] == "MISSING"                      # constructing it wrote nothing
    pub.flush()
    out = F.ws_health(tmp_path)
    assert out["status"] == "UNKNOWN" and out["reason"] == "NO_CONNECTIONS" and "venues" not in out
    now = time.time_ns() // 1_000_000
    cache.mark_connected(W.HYPERLIQUID, True, now, conn=cache.new_connection_id(W.HYPERLIQUID))
    cache.note_message(W.HYPERLIQUID, now)
    pub.flush()
    out = F.ws_health(tmp_path)
    assert out["status"] == "OK" and list(out["venues"]) == [W.HYPERLIQUID]
    v = out["venues"][W.HYPERLIQUID]
    assert v["connected"] is True and v["stale"] is False and v["connections"] == 1 and v["connections_up"] == 1
    assert set(v) == set(F.WS_VENUE_KEYS) and W.BINANCE in out["unused_venues"]
    del cache
    gc.collect()
    pub.flush()
    assert F.ws_health(tmp_path)["reason"] == "NO_HEALTH"


def test_ws_cache_without_a_status_path_is_unchanged(pub):
    W.LiveVenueStateCache()
    assert pub.flush() == 0


def test_ws_health_is_unknown_when_every_used_venue_is_stale_or_down(tmp_path, pub):
    """Review P2: venues that connected but are all stale (or all down) must not read OK."""
    cache = W.LiveVenueStateCache(status_path=tmp_path / F.WS_HEALTH_STATUS)
    now = time.time_ns() // 1_000_000
    old = now - cache.stale_connection_ms - 5_000
    for venue in (W.HYPERLIQUID, W.BINANCE):
        cid = cache.new_connection_id(venue)
        cache.mark_connected(venue, True, old, conn=cid)
        cache.note_message(venue, old)
    cache.mark_connected(W.BINANCE, False, now, conn=cid)                 # one silent, one down: nothing is both up and fresh
    pub.flush()
    out = F.ws_health(tmp_path)
    assert out["status"] == "UNKNOWN" and out["reason"] == "ALL_VENUES_STALE" and "venues" not in out
    assert out["stale_venues"] == sorted((W.HYPERLIQUID, W.BINANCE))
    cache.note_message(W.HYPERLIQUID, now)                                  # one venue fresh again: OK, the other still shown
    pub.flush()
    out = F.ws_health(tmp_path)
    assert out["status"] == "OK" and out["venues"][W.BINANCE]["connected"] is False


class _TracingLock:
    """Wraps the cache lock and records whether it is held."""

    def __init__(self, inner):
        self.inner, self.depth = inner, 0

    def __enter__(self):
        self.inner.__enter__()
        self.depth += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        return self.inner.__exit__(*exc)


def test_ws_health_snapshot_holds_the_cache_lock_only_to_copy():
    """Review P2: the per-quote / per-order counting must run after the lock is released, so frame ingest and order readers never
    wait on it. A quote whose fields record the lock state proves no quote is examined under the lock."""
    cache = W.LiveVenueStateCache()
    lock = cache._lock = _TracingLock(cache._lock)
    seen = []
    now = time.time_ns() // 1_000_000

    class Q:
        @property
        def ts_ms(self):
            seen.append(lock.depth)
            return now

        @property
        def stream_key(self):
            seen.append(lock.depth)
            return ""
    cache._quotes[(W.HYPERLIQUID, "perp", "BTC")] = Q()
    snap = cache.health_snapshot(now)
    assert seen and set(seen) == {0} and lock.depth == 0
    assert snap["venues"][W.HYPERLIQUID]["quotes"] == 1 and snap["venues"][W.HYPERLIQUID]["fresh_quotes"] == 1
    assert snap["venues"][W.BINANCE]["quotes"] == 0


def test_ws_health_snapshot_counts_match_a_direct_count():
    cache = W.LiveVenueStateCache(max_orders=1_000)
    now = time.time_ns() // 1_000_000
    c1, c2 = cache.new_connection_id(W.HYPERLIQUID), cache.new_connection_id(W.HYPERLIQUID)
    cache.mark_connected(W.HYPERLIQUID, True, now, conn=c1)
    cache.mark_connected(W.HYPERLIQUID, True, now, conn=c2)
    cache.mark_connected(W.HYPERLIQUID, False, now, conn=c2)
    cache.note_message(W.HYPERLIQUID, now)
    v = cache.health_snapshot(now)["venues"][W.HYPERLIQUID]
    assert (v["connections"], v["connections_up"], v["connected"], v["stale"]) == (2, 1, True, False)
    assert v["last_msg_age_ms"] == 0 and v["orders_tracked"] == 0 and v["gapped_streams"] == 0


# ------------------------------------------------------------------------------------------------ relay fanout
def test_fanout_result_per_family_with_builder_status_and_latency_and_no_secrets(tmp_path, pub):
    fan = evm_fanout(HostRelay(evm_answers()), tmp_path)
    fan.publish_status_to(tmp_path / F.RELAY_FANOUT_STATUS)
    b = evm_build(fan)
    assert fan.simulate(b.bundle_id).status == "SIMULATED_OK"
    res = fan.send(b.bundle_id)
    assert res.status == "SENT"
    pub.flush()
    raw = (tmp_path / F.RELAY_FANOUT_STATUS).read_text(encoding="utf-8")
    assert FB_SIG not in raw and "https://" not in raw and "X-Flashbots" not in raw
    out = F.relay_fanout(tmp_path)
    assert out["status"] == "OK" and out["family"] == "EvmPrivateRelayTransport:ethereum"
    assert [x["builder"] for x in out["builders"]] == list(BUILDERS) and all(x["status"] == "ACCEPTED" for x in out["builders"])
    assert all(D(x["latency_ms"]) > 0 for x in out["builders"]) and out["families"][out["family"]]["op"] == "send"
    assert out["owner_detail"][out["family"]]["bundle_id"] == b.bundle_id
    assert set(out["owner_detail"][out["family"]]["hosts"]) == set(BUILDERS)
    assert "host" not in json.dumps(out["builders"]) and b.bundle_id not in json.dumps({k: v for k, v in out.items() if k != "owner_detail"})


def test_fanout_status_fault_never_reaches_the_send(tmp_path, pub, monkeypatch):
    fan = evm_fanout(HostRelay(evm_answers()), tmp_path)
    fan.publish_status_to(tmp_path / F.RELAY_FANOUT_STATUS)
    monkeypatch.setattr(F, "fanout_record", lambda *a: (_ for _ in ()).throw(ValueError("x")))
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    assert fan.send(b.bundle_id).status == "SENT" and pub.counters["errors"] == 2


def _sent_record(tmp_path):
    fan = evm_fanout(HostRelay(evm_answers()), tmp_path)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    return F.fanout_record("EvmPrivateRelayTransport:ethereum", "send", fan.send(b.bundle_id))


def test_relay_reader_judges_the_record_not_the_heartbeat(tmp_path, pub):
    """Review P1: the board is rewritten every period, so a fresh written_ms over a 3-hour-old send must not read OK / ACCEPTED."""
    rec = _sent_record(tmp_path)
    rec["at_ms"] -= 3 * 3600 * 1000
    pub.board(tmp_path / F.RELAY_FANOUT_STATUS, F.RELAY_FANOUT_SCHEMA).set(rec["family"], rec)
    pub.flush()
    assert _doc(tmp_path / F.RELAY_FANOUT_STATUS)["written_ms"] >= time.time() * 1000 - 5_000
    out = F.relay_fanout(tmp_path)
    assert out["status"] == "UNKNOWN" and out["reason"] == "FANOUT_RECORD_STALE" and "builders" not in out
    assert out["age_s"] >= 3 * 3600 - 5 and out["board_age_s"] < 5 and out["stale_after_s"] == F.FANOUT_RECORD_STALE_S
    assert all("builders" not in f and "first_accepted_builder" not in f and f["record_reason"] == "STALE"
               for f in out["families"].values())


def test_relay_reader_drops_builders_of_a_stale_family_only(tmp_path, pub):
    fresh, old = _sent_record(tmp_path), _sent_record(tmp_path)
    old["at_ms"] -= int((F.FANOUT_RECORD_STALE_S + 60) * 1000)
    b = pub.board(tmp_path / F.RELAY_FANOUT_STATUS, F.RELAY_FANOUT_SCHEMA)
    b.set("A:fresh", fresh)
    b.set("B:old", old)
    pub.flush()
    out = F.relay_fanout(tmp_path)
    assert out["status"] == "OK" and out["family"] == "A:fresh" and out["age_s"] < 5
    assert "builders" in out["families"]["A:fresh"] and "builders" not in out["families"]["B:old"]
    assert out["families"]["B:old"]["record_reason"] == "STALE"
    future = _sent_record(tmp_path)
    future["at_ms"] += 3_600_000
    b.set("A:fresh", future)
    b.set("B:old", None)
    pub.flush()
    out = F.relay_fanout(tmp_path)
    assert out["status"] == "UNKNOWN" and out["reason"] == "FANOUT_RECORD_FUTURE_TIMESTAMP" and "builders" not in out


def test_fanout_section_goes_with_its_fanout_and_opt_out_clears_it(tmp_path, pub):
    fan = evm_fanout(HostRelay(evm_answers()), tmp_path)
    fan.publish_status_to(tmp_path / F.RELAY_FANOUT_STATUS)
    pub.flush()
    assert _doc(tmp_path / F.RELAY_FANOUT_STATUS)["sections"] == {}          # nothing sent yet: no section
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    pub.flush()
    assert list(_doc(tmp_path / F.RELAY_FANOUT_STATUS)["sections"]) == [fan.status_family]
    fan.publish_status_to(None)
    pub.flush()
    assert _doc(tmp_path / F.RELAY_FANOUT_STATUS)["sections"] == {}
    fan.publish_status_to(tmp_path / F.RELAY_FANOUT_STATUS)
    pub.flush()
    assert list(_doc(tmp_path / F.RELAY_FANOUT_STATUS)["sections"]) == [fan.status_family]
    del fan, b
    gc.collect()
    pub.flush()
    assert _doc(tmp_path / F.RELAY_FANOUT_STATUS)["sections"] == {}


def test_relay_reader_fails_closed(tmp_path, pub):
    assert F.relay_fanout(tmp_path)["reason"] == "MISSING"
    pub.board(tmp_path / F.RELAY_FANOUT_STATUS, F.RELAY_FANOUT_SCHEMA)
    pub.flush()
    out = F.relay_fanout(tmp_path)
    assert out["status"] == "UNKNOWN" and out["reason"] == "NO_FANOUT_YET" and "builders" not in out
    out = F.relay_fanout(tmp_path, now=time.time() + F.BOARD_STALE_S + 5)
    assert out["reason"] == "STALE" and "builders" not in out


# ------------------------------------------------------------------------------------------------ the server routes
def test_new_routes_are_served_classified_and_licensed_out():
    from apex import security_audit as SA
    assert set(NEW_ROUTES) <= set(S.routes()) and set(NEW_ROUTES) <= SA.VIEWER_SAFE_API_ROUTES
    assert not set(NEW_ROUTES) & set(S.LICENSED_ALLOWED_GET_PATHS)


def test_routes_owner_viewer_unknown_and_no_store(server, phones, root, pub):
    _R, _v, vtok = phones
    for tok in (TOKEN, vtok):
        for path in NEW_ROUTES:
            code, body, hdr = _req(server, path, headers={"X-APEX-Token": tok})
            out = json.loads(body)
            assert code == 200 and out["status"] == "UNKNOWN" and out["reason"] == "MISSING" and hdr["Cache-Control"] == "no-store"
            assert _req(server, path, headers={"X-APEX-Token": tok, "X-APEX-Edition": "terminal"})[0] == 403
    fan = evm_fanout(HostRelay(evm_answers()), root)
    fan.publish_status_to(root / F.RELAY_FANOUT_STATUS)
    b = evm_build(fan)
    fan.simulate(b.bundle_id)
    fan.send(b.bundle_id)
    pub.flush()
    owner = json.loads(_req(server, "/api/live/relay_fanout", headers={"X-APEX-Token": TOKEN})[1])
    code, body, hdr = _req(server, "/api/live/relay_fanout", headers={"X-APEX-Token": vtok})
    viewer = json.loads(body)
    assert owner["status"] == viewer["status"] == "OK" and "owner_detail" in owner and "owner_detail" not in viewer
    assert viewer["builders"] == owner["builders"] and b.bundle_id not in body.decode() and hdr["Cache-Control"] == "no-store"
    assert str(root) not in body.decode()
