"""Wave 62 audit fixes for apex/live/fleet_reconciler.py: recoverable read-error halts (A-4), young-orphan RECHECK (A-5), PARTIAL is
not a reject (A-12), and the slippage breaker's timed half-open recovery. Each test fails on the pre-fix module. The PR #565 review
tests (P1-1, P1-2, P1-3, P2) fail on 7e45913b: recoverable and breaker holds now live in RAIL_HOLD_<rail>, a file only the reconciler
writes and removes, and the shared RAIL_HALT_<rail> marker is never removed by it."""
from __future__ import annotations

import json
from decimal import Decimal

from apex.live import fleet_reconciler as fr
from apex.live.execution_slippage_meter import record_fill_slippage
from apex.live.mainnet_fleet_wiring import DurableRailState
from tests.test_wave60_b9_fleet_reconciler import NOW, POLICY, Calls, _book, _mine, _order, _pos, _reconciler
from tests.test_wave53_mainnet_wiring_and_micro_canary import _no_network, intent, live_env, wire  # noqa: F401 (autouse: offline)

D = Decimal
HL = "HL_UNIVERSAL_PERP_HIP3"
MT5 = "MT5_GOLD_FX_BRIDGE"
MIN = 60_000


def _marker(tmp_path, rail):
    return DurableRailState(tmp_path / "state", rail).halt_marker()


def _hold(tmp_path, rail):
    return DurableRailState(tmp_path / "state", rail).hold_marker()


class Flaky:
    """read_open_orders that raises while .down is True."""

    def __init__(self, down=True):
        self.down = down

    def __call__(self):
        if self.down:
            raise ConnectionError("transient")
        return []


# ------------------------------------------------------------------------------------------------------------ A-4
def test_a4_transient_read_error_clears_on_the_next_fully_passing_pass(tmp_path):
    exp, _ = _book()
    flaky = Flaky()
    rec = _reconciler(tmp_path, Calls(), overrides={MT5: {}})
    rec._adapters[MT5] = fr.RailAdapter(rail=MT5, read_positions=rec._adapters[MT5].read_positions, read_open_orders=flaky)
    out = rec.reconcile_boot(exp, now_ms=NOW)
    assert out["rails"][MT5]["reasons"] == [fr.VENUE_UNREADABLE] and _hold(tmp_path, MT5)[0] == "active"
    assert _marker(tmp_path, MT5) == ("absent", None)                               # the shared halt marker is not used for it
    assert rec.opening_allowed(MT5) == (False, f"RAIL_HALT_LATCHED:{fr.VENUE_UNREADABLE}")
    assert rec.reduction_allowed(MT5) is True                                      # reductions always go
    still = rec.reconcile_periodic(exp, now_ms=NOW + MIN)                           # still unreadable: still halted
    assert still["rails"][MT5]["status"] == "RAIL_HALT" and rec.opening_allowed(MT5)[0] is False
    flaky.down = False
    out2 = rec.reconcile_periodic(exp, now_ms=NOW + 2 * MIN)
    assert out2["rails"][MT5] == {"status": "CLEAR", "reasons": []} and out2["verdict"] == "PASS"
    kinds = {x["kind"] for x in out2["findings"] if x.get("rail") == MT5}
    assert {fr.RAIL_LATCH_CLEARED, fr.RAIL_HOLD_CLEARED} <= kinds
    assert _hold(tmp_path, MT5) == ("absent", None)
    assert rec.opening_allowed(MT5) == (True, "CLEAR")


def test_a4_transient_halt_marker_clears_after_a_fresh_boot(tmp_path):
    exp, _ = _book()
    pend = [fr.PendingOrderRecord(rail="PREDICTION_MARKETS_WEATHER", venue="polymarket", cloid="apx-pm-1", state="SENDING",
                                  created_ms=NOW - 600_000)]
    assert _reconciler(tmp_path, Calls()).reconcile_boot(exp, pend, now_ms=NOW)["rails_halted"] == ["PREDICTION_MARKETS_WEATHER"]
    rec2 = _reconciler(tmp_path, Calls())                                          # restart: the pending record has settled
    out = rec2.reconcile_boot(exp, now_ms=NOW + 5 * MIN)
    assert out["rails"]["PREDICTION_MARKETS_WEATHER"]["status"] == "CLEAR", out["rails"]["PREDICTION_MARKETS_WEATHER"]
    assert rec2.opening_allowed("PREDICTION_MARKETS_WEATHER") == (True, "CLEAR")
    assert _hold(tmp_path, "PREDICTION_MARKETS_WEATHER") == ("absent", None)


def test_a4_sticky_halts_and_foreign_markers_never_clear_and_escalation_wins(tmp_path):
    exp, live = _book()
    # a pass that saw a read error AND drift latches the sticky reason, not the alphabetically first one
    pend = [fr.PendingOrderRecord(rail=HL, venue="hyperliquid", cloid="apx-hl-1", state="SENDING", created_ms=NOW - 600_000)]
    drift = [p for p in live if p.rail != HL] + [_pos(fr.LiveVenuePosition, HL, "-0.3", "-30000")]
    rec = _reconciler(tmp_path, Calls(), live=drift, pairs=())
    rec.reconcile_boot(exp, pend, now_ms=NOW)
    assert rec.status()["rail_latches"][HL] == fr.POSITION_DRIFT
    assert _marker(tmp_path, HL) == ("active", f"{fr.MODULE_ID}:{fr.POSITION_DRIFT}")
    # recoverable first, then drift: the in-process latch is escalated and the sticky reason goes to the shared marker
    rec_b = _reconciler(tmp_path / "b", Calls(), pairs=())
    rec_b._adapters[HL] = fr.RailAdapter(rail=HL, read_positions=rec_b._adapters[HL].read_positions, read_open_orders=Flaky())
    rec_b.reconcile_boot(exp, now_ms=NOW)
    assert _hold(tmp_path / "b", HL) == ("active", f"{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}")
    hl_drift = [p for p in drift if p.rail == HL]
    rec_b._adapters[HL] = fr.RailAdapter(rail=HL, read_positions=lambda: list(hl_drift), read_open_orders=lambda: [])
    rec_b.reconcile_periodic(exp, now_ms=NOW + MIN)
    assert _marker(tmp_path / "b", HL) == ("active", f"{fr.MODULE_ID}:{fr.POSITION_DRIFT}")
    clean = _reconciler(tmp_path / "b", Calls(), pairs=())                         # drift gone, fresh boot: still sticky
    out = clean.reconcile_boot(exp, now_ms=NOW + 2 * MIN)
    assert out["rails"][HL]["reasons"] == [fr.RAIL_HALT_MARKER_PRESENT, fr.RAIL_HOLD_PRESENT]
    assert _marker(tmp_path / "b", HL)[0] == "active" and clean.opening_allowed(HL)[0] is False
    # another writer's marker (the mainnet runtime) is never removed by a clean pass
    DurableRailState(tmp_path / "c" / "state", MT5).write_halt("canary_mismatch", "2026-12-04T00:00:00Z")
    rec_c = _reconciler(tmp_path / "c", Calls())
    assert rec_c.reconcile_boot(exp, now_ms=NOW)["rails"][MT5]["reasons"] == [fr.RAIL_HALT_MARKER_PRESENT]
    assert _marker(tmp_path / "c", MT5) == ("active", "canary_mismatch") and rec_c.opening_allowed(MT5)[0] is False


# ------------------------------------------------------------------------------------------------------------ A-5
def test_a5_young_own_orphan_is_recheck_not_a_latched_halt(tmp_path):
    exp, _ = _book()
    rail = "DERIBIT_OPTIONS_VOL_SURFACE"
    cancels = []
    young = [_order(rail, "60", cloid="apx-young", created_ms=NOW - 1_000)]
    rec = _reconciler(tmp_path, Calls(), overrides={rail: {"owns": _mine, "orders": young,
                                                           "cancel": lambda o: cancels.append(o.venue_order_id) or True}})
    out = rec.reconcile_boot(exp, now_ms=NOW)
    assert out["rails"][rail] == {"status": fr.RAIL_RECHECK, "reasons": [fr.ORPHAN_TOO_RECENT],
                                  "recheck_after_ms": NOW - 1_000 + fr.LOOKUP_GRACE_MS}
    assert out["verdict"] == fr.VERDICT_RECHECK and out["rails_halted"] == [] and out["rails_recheck"] == [rail]
    assert _marker(tmp_path, rail) == ("absent", None) and cancels == []
    assert rec.opening_allowed(rail) == (False, "NOT_RECONCILED") and rail not in rec.status()["rail_latches"]
    out2 = rec.reconcile_boot(exp, now_ms=out["rails"][rail]["recheck_after_ms"])  # re-checked after the grace
    assert cancels == ["60"] and out2["rails"][rail]["status"] == "CLEAR" and rec.opening_allowed(rail) == (True, "CLEAR")


# ------------------------------------------------------------------------------------------------------------ A-12
def test_a12_ioc_partial_fills_are_not_a_reject_streak(tmp_path):
    rec = _reconciler(tmp_path, Calls())
    rec.reconcile_boot(_book()[0], now_ms=NOW)
    res = rec.evaluate_slippage_breaker(HL, [], ["PARTIAL"] * 5, POLICY, now_ms=NOW + 10)
    assert res["tripped"] is False and res["detail"]["reject_streak"] == 0
    res2 = rec.evaluate_slippage_breaker(HL, [], ["PARTIAL_FILL_ANOMALY"] * 3, POLICY, now_ms=NOW + 20)
    assert res2["tripped"] is True and res2["reasons"] == ["CONSECUTIVE_REJECT_STREAK"]


# ------------------------------------------------------------------------------------------------------------ breaker recovery
def _fill_at(ts, px="100030"):
    r = record_fill_slippage(symbol="BTC", side="BUY", decision_mid=D("100000"), fill_px=D(px), qty=D("0.01"), modelled_slip_bp=D("2"),
                             decision_ts_ms=ts - 50, fill_ts_ms=ts, cloid=f"c{ts}", venue="hyperliquid")
    assert r["ok"] is True
    return r


def test_slippage_breaker_half_open_then_closes_after_a_clean_reduced_clip_fill(tmp_path):
    exp, _ = _book()
    rec = _reconciler(tmp_path, Calls())
    rec.reconcile_boot(exp, now_ms=NOW)
    t = NOW + 1_000
    outlier = _fill_at(t - 10, "100300")                                           # 28 bp over model > 25
    assert rec.evaluate_slippage_breaker(HL, [outlier], [], POLICY, now_ms=t)["tripped"] is True
    cool = fr.BREAKER_BASE_COOLDOWN_MS
    assert rec.opening_allowed(HL, now_ms=t + cool - 1) == (False, fr.SLIPPAGE_BREAKER_OPEN)
    assert rec.opening_clip(HL, now_ms=t + cool - 1)[0] == 0
    assert rec.opening_allowed(HL)[0] is False                                     # no clock: fail closed
    p = rec.reconcile_periodic(exp, now_ms=t + MIN)
    assert p["rails"][HL] == {"status": "RAIL_HALT", "reasons": [fr.SLIPPAGE_BREAKER_OPEN]}
    assert rec.opening_allowed("CEX_MULTI_VENUE_PERP_SPOT") == (True, "CLEAR")
    half = t + cool
    assert rec.opening_allowed(HL, now_ms=half) == (False, f"{fr.SLIPPAGE_BREAKER_HALF_OPEN}:USE_OPENING_CLIP")
    assert rec.opening_clip(HL, now_ms=half) == (fr.BREAKER_HALF_OPEN_CLIP, fr.SLIPPAGE_BREAKER_HALF_OPEN)
    assert _hold(tmp_path, HL)[0] == "active"                                      # a file-only consumer stays blocked
    # the already-judged outlier does not re-trip; no fresh fill keeps it half-open
    r = rec.evaluate_slippage_breaker(HL, [outlier], [], POLICY, now_ms=half + 1)
    assert r["tripped"] is False and r["breaker"]["phase"] == fr.BREAKER_HALF_OPEN
    r2 = rec.evaluate_slippage_breaker(HL, [outlier, _fill_at(half + 100)], ["VENUE_ACCEPTED"], POLICY, now_ms=half + 200)
    assert r2["breaker_close"] == {"code": "RAIL_HOLD_REMOVED", "closed": True} and fr.verify_reconcile_receipt(r2)["ok"]
    assert _hold(tmp_path, HL) == ("absent", None) and _marker(tmp_path, HL) == ("absent", None)
    assert rec.opening_allowed(HL, now_ms=half + 300) == (True, "CLEAR") and rec.opening_clip(HL, now_ms=half + 300)[0] == 1


def test_slippage_breaker_second_trip_relatches_and_doubles_and_restart_is_sticky(tmp_path):
    exp, _ = _book()
    rec = _reconciler(tmp_path, Calls())
    rec.reconcile_boot(exp, now_ms=NOW)
    cool = fr.BREAKER_BASE_COOLDOWN_MS
    rec.evaluate_slippage_breaker(HL, [_fill_at(NOW + 5, "100300")], [], POLICY, now_ms=NOW + 10)
    t2 = NOW + 10 + cool + 1_000                                                   # half-open probe slips again
    res = rec.evaluate_slippage_breaker(HL, [_fill_at(t2 - 10, "100300")], [], POLICY, now_ms=t2)
    assert res["tripped"] is True and res["breaker"]["cooldown_ms"] == 2 * cool and res["breaker"]["trips"] == 2
    assert rec.opening_clip(HL, now_ms=t2 + cool)[0] == 0                          # the base wait is not enough any more
    assert rec.opening_clip(HL, now_ms=t2 + 2 * cool)[0] == fr.BREAKER_HALF_OPEN_CLIP
    rec2 = _reconciler(tmp_path, Calls())                                          # a restart forgets the timer: operator
    out = rec2.reconcile_boot(exp, now_ms=t2 + 3 * cool)
    assert out["rails"][HL]["reasons"] == [fr.RAIL_HOLD_PRESENT] and rec2.opening_clip(HL, now_ms=t2 + 3 * cool)[0] == 0


def test_slippage_breaker_escalates_a_recoverable_hold_so_a_clean_pass_cannot_lift_it(tmp_path):
    exp, _ = _book()
    rec = _reconciler(tmp_path, Calls())
    flaky = Flaky()
    rec._adapters[HL] = fr.RailAdapter(rail=HL, read_positions=rec._adapters[HL].read_positions, read_open_orders=flaky)
    rec.reconcile_boot(exp, now_ms=NOW)
    assert _hold(tmp_path, HL) == ("active", f"{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}")
    rec.evaluate_slippage_breaker(HL, [_fill_at(NOW + 5, "100300")], [], POLICY, now_ms=NOW + 10)
    state, reason = _hold(tmp_path, HL)
    assert state == "active" and reason.startswith(f"{fr.MODULE_ID}:{fr.SLIPPAGE_BREAKER_TRIP}:")
    flaky.down = False
    out = rec.reconcile_periodic(exp, now_ms=NOW + MIN)                            # read error gone; the breaker still holds
    assert out["rails"][HL]["reasons"] == [fr.SLIPPAGE_BREAKER_OPEN] and _hold(tmp_path, HL)[0] == "active"
    assert rec.opening_allowed(HL, now_ms=NOW + MIN)[0] is False
    assert json.loads((tmp_path / "state" / fr.RECEIPT_NAME).read_text())["verdict"] == "RAIL_HALT"


# ------------------------------------------------------------------------------------------------------------ PR #565 review
def test_review565_p1_2_recheck_on_an_already_cleared_rail_blocks_openings(tmp_path):
    exp, _ = _book()
    rail = "DERIBIT_OPTIONS_VOL_SURFACE"
    orders = []
    rec = _reconciler(tmp_path, Calls(), overrides={rail: {"owns": _mine, "orders": orders, "cancel": lambda o: True}})
    assert rec.reconcile_boot(exp, now_ms=NOW)["rails"][rail]["status"] == "CLEAR"
    assert rec.opening_allowed(rail) == (True, "CLEAR")
    orders.append(_order(rail, "99", cloid="apx-unknown", created_ms=NOW + 10 * MIN - 1_000))     # an unexplained own order rests
    out = rec.reconcile_boot(exp, now_ms=NOW + 10 * MIN)
    assert out["rails"][rail]["status"] == fr.RAIL_RECHECK
    assert rec.opening_allowed(rail) == (False, "NOT_RECONCILED") and rec.reduction_allowed(rail) is True
    orders.clear()                                                                 # it filled / was cancelled: the re-check clears
    assert rec.reconcile_boot(exp, now_ms=out["rails"][rail]["recheck_after_ms"])["rails"][rail]["status"] == "CLEAR"
    assert rec.opening_allowed(rail) == (True, "CLEAR")


def test_review565_p1_1_breaker_hold_from_an_earlier_process_is_never_adopted_or_removed(tmp_path):
    exp, _ = _book()
    rec = _reconciler(tmp_path, Calls())
    rec.reconcile_boot(exp, now_ms=NOW)
    outlier = _fill_at(NOW + 5, "100300")
    rec.evaluate_slippage_breaker(HL, [outlier], [], POLICY, now_ms=NOW + 10)
    sticky = _hold(tmp_path, HL)
    assert sticky[0] == "active" and sticky[1].startswith(fr._BREAKER_MARKER_PREFIX)
    rec2 = _reconciler(tmp_path, Calls())                                          # restart: the hold is now the operator's
    t = NOW + 60 * MIN
    assert rec2.reconcile_boot(exp, now_ms=t)["rails"][HL]["reasons"] == [fr.RAIL_HOLD_PRESENT]
    res = rec2.evaluate_slippage_breaker(HL, [outlier], [], POLICY, now_ms=t + 1)   # same outlier re-fed: same reason
    assert res["tripped"] is True and res["halt"]["marker"] == "RAIL_HOLD_ALREADY_PRESENT"
    assert rec2._breaker[HL]["marker_reason"] is None                              # not adopted as this process's own
    half = t + 1 + fr.BREAKER_BASE_COOLDOWN_MS
    assert rec2.opening_clip(HL, now_ms=half)[0] == 0                              # the sticky hold still blocks the half-open clip
    r = rec2.evaluate_slippage_breaker(HL, [outlier, _fill_at(half + 100)], ["VENUE_ACCEPTED"], POLICY, now_ms=half + 200)
    assert r["breaker_close"] == {"code": "RAIL_HOLD_NOT_OWNED", "closed": True}
    assert _hold(tmp_path, HL) == sticky                                           # the pre-restart hold was NOT removed
    assert rec2.opening_allowed(HL, now_ms=half + 300)[0] is False


def test_review565_p1_1_retrip_while_open_keeps_its_own_hold_and_doubling(tmp_path):
    exp, _ = _book()
    rec = _reconciler(tmp_path, Calls())
    rec.reconcile_boot(exp, now_ms=NOW)
    rec.evaluate_slippage_breaker(HL, [_fill_at(NOW + 5, "100300")], [], POLICY, now_ms=NOW + 10)
    own = rec._breaker[HL]["marker_reason"]
    assert own and _hold(tmp_path, HL) == ("active", own)
    t2 = NOW + 10 + fr.BREAKER_BASE_COOLDOWN_MS + 1_000                            # half-open probe slips again
    res = rec.evaluate_slippage_breaker(HL, [_fill_at(t2 - 10, "100300")], [], POLICY, now_ms=t2)
    assert res["halt"]["marker"] == "RAIL_HOLD_ALREADY_PRESENT" and rec._breaker[HL]["marker_reason"] == own
    assert res["breaker"]["cooldown_ms"] == 2 * fr.BREAKER_BASE_COOLDOWN_MS


def test_review565_p1_3_runtime_halt_during_a_recoverable_hold_survives_the_clean_pass(tmp_path):
    exp, _ = _book()
    flaky = Flaky()
    rec = _reconciler(tmp_path, Calls(), overrides={MT5: {}})
    rec._adapters[MT5] = fr.RailAdapter(rail=MT5, read_positions=rec._adapters[MT5].read_positions, read_open_orders=flaky)
    rec.reconcile_boot(exp, now_ms=NOW)
    assert _hold(tmp_path, MT5) == ("active", f"{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}")
    code = DurableRailState(tmp_path / "state", MT5).write_halt("AUTO_HALT_FIRST_MISMATCH:x", "2026-12-04T00:00:00Z")
    assert code == "RAIL_HALT_MARKER_WRITTEN"                                      # its reason reaches disk
    flaky.down = False
    out = rec.reconcile_periodic(exp, now_ms=NOW + MIN)
    assert _marker(tmp_path, MT5) == ("active", "AUTO_HALT_FIRST_MISMATCH:x")      # never removed by the reconciler
    assert _hold(tmp_path, MT5) == ("active", f"{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}")
    assert out["rails"][MT5]["status"] == "RAIL_HALT" and rec.opening_allowed(MT5)[0] is False
    rec2 = _reconciler(tmp_path, Calls(), overrides={MT5: {}})                     # and after a restart
    assert fr.RAIL_HALT_MARKER_PRESENT in rec2.reconcile_boot(exp, now_ms=NOW + 2 * MIN)["rails"][MT5]["reasons"]
    assert _marker(tmp_path, MT5) == ("active", "AUTO_HALT_FIRST_MISMATCH:x") and rec2.opening_allowed(MT5)[0] is False


def test_review565_p1_3_runtime_halt_during_a_breaker_survives_the_breaker_close(tmp_path):
    exp, _ = _book()
    rec = _reconciler(tmp_path, Calls())
    rec.reconcile_boot(exp, now_ms=NOW)
    rec.evaluate_slippage_breaker(HL, [_fill_at(NOW + 5, "100300")], [], POLICY, now_ms=NOW + 10)
    assert DurableRailState(tmp_path / "state", HL).write_halt("AUTO_HALT_FIRST_MISMATCH:y", "2026-12-04T00:00:00Z") \
        == "RAIL_HALT_MARKER_WRITTEN"
    half = NOW + 10 + fr.BREAKER_BASE_COOLDOWN_MS
    r = rec.evaluate_slippage_breaker(HL, [_fill_at(half + 100)], ["VENUE_ACCEPTED"], POLICY, now_ms=half + 200)
    assert r["breaker_close"] == {"code": "RAIL_HOLD_REMOVED", "closed": True}
    assert _marker(tmp_path, HL) == ("active", "AUTO_HALT_FIRST_MISMATCH:y")
    assert rec.opening_allowed(HL, now_ms=half + 300) == (False, "RAIL_HALT_MARKER:AUTO_HALT_FIRST_MISMATCH:y")


def test_review565_legacy_recoverable_reason_in_the_shared_marker_is_never_removed(tmp_path):
    exp, _ = _book()
    legacy = f"{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}"
    DurableRailState(tmp_path / "state", MT5).write_halt(legacy, "2026-12-01T00:00:00Z")
    rec = _reconciler(tmp_path, Calls())
    assert rec.reconcile_boot(exp, now_ms=NOW)["rails"][MT5]["reasons"] == [fr.RAIL_HALT_MARKER_PRESENT]
    assert _marker(tmp_path, MT5) == ("active", legacy) and rec.opening_allowed(MT5)[0] is False


def test_review565_breaker_close_puts_back_an_unresolved_recoverable_hold(tmp_path):
    exp, _ = _book()
    flaky = Flaky(down=False)
    rec = _reconciler(tmp_path, Calls())
    rec._adapters[HL] = fr.RailAdapter(rail=HL, read_positions=rec._adapters[HL].read_positions, read_open_orders=flaky)
    rec.reconcile_boot(exp, now_ms=NOW)
    rec.evaluate_slippage_breaker(HL, [_fill_at(NOW + 5, "100300")], [], POLICY, now_ms=NOW + 10)
    flaky.down = True
    rec.reconcile_periodic(exp, now_ms=NOW + MIN)                                  # read error under the breaker: breaker hold kept
    assert _hold(tmp_path, HL)[1].startswith(fr._BREAKER_MARKER_PREFIX)
    half = NOW + 10 + fr.BREAKER_BASE_COOLDOWN_MS
    r = rec.evaluate_slippage_breaker(HL, [_fill_at(half + 100)], ["VENUE_ACCEPTED"], POLICY, now_ms=half + 200)
    assert r["breaker_close"] == {"code": "RAIL_HOLD_REPLACED", "closed": True}
    assert _hold(tmp_path, HL) == ("active", f"{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}")   # still unresolved: still held on disk
    flaky.down = False
    assert rec.reconcile_periodic(exp, now_ms=half + MIN)["rails"][HL]["status"] == "CLEAR"
    assert _hold(tmp_path, HL) == ("absent", None) and rec.opening_allowed(HL, now_ms=half + MIN) == (True, "CLEAR")


def test_review565_p2_runtime_refuses_openings_while_a_hold_exists_and_never_latches_it(tmp_path):
    fx = wire(tmp_path, live_env(), rails=(HL,))
    h = fx.rt.handlers[HL]
    st = DurableRailState(tmp_path / "state", HL)
    assert fr.FleetReconciler._swap_hold(st, None, f"{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}", "t") == "RAIL_HOLD_WRITTEN"
    assert h.opening_refusals(D("20")) == [f"RAIL_HOLD:{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}"] and h.halted is False
    d = fx.rt.run_cycle([intent(HL, 0)])["decisions"][0]
    assert d["live_block_reasons"] == [f"RAIL_HOLD:{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}"] and fx.hl.posts == []
    red = fx.rt.run_cycle([intent(HL, 1, side="SELL", reduce_only=True)])["decisions"][0]
    assert red["rail_outcome"] == "VENUE_ACCEPTED"                                 # a hold never blocks a reduction
    assert fr.FleetReconciler._swap_hold(st, f"{fr.MODULE_ID}:{fr.VENUE_UNREADABLE}", None, "t") == "RAIL_HOLD_REMOVED"
    assert h.opening_refusals(D("20")) == [] and h.halted is False                 # lifted for the running runtime too
    (tmp_path / "state" / f"RAIL_HOLD_{HL}").mkdir()                               # unreadable hold: fail closed
    assert h.opening_refusals(D("20"))[0].startswith("RAIL_HOLD:RAIL_HOLD_")
