"""Wave 60 PR-B9: apex/live/fleet_reconciler.py — 7-rail boot reconciliation, orphan recovery, delta and slippage circuit breaker."""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from apex.live import fleet_reconciler as fr
from apex.live import universal_fleet_launcher as fleet
from apex.live.execution_slippage_meter import record_fill_slippage

NOW = 1_796_342_400_000                       # 2026-12-04T00:00:00Z
VENUE = {
    "ZERO_CAP_MEV_FLASHLOAN_11BOTS": ("hyperevm", "WHYPE"),
    "HL_UNIVERSAL_PERP_HIP3": ("hyperliquid", "BTC"),
    "CEX_MULTI_VENUE_PERP_SPOT": ("binance", "BTCUSDT"),
    "MT5_GOLD_FX_BRIDGE": ("icmarkets", "XAUUSD"),
    "DERIBIT_OPTIONS_VOL_SURFACE": ("deribit", "BTC-26DEC26-100000-C"),
    "PREDICTION_MARKETS_WEATHER": ("polymarket", "NYC-RAIN-DEC"),
    "DEFI_YIELD_ACTIVE_CLMM_LP": ("uniswap_v3", "ETH-USDC-500"),
}
D = Decimal


def _pos(cls, rail, qty, notional, *, venue=None, symbol=None, delta=None, margin="0"):
    v, s = VENUE[rail]
    return cls(rail=rail, venue=venue or v, symbol=symbol or s, qty=D(qty), notional_usd=D(notional), margin_used_usd=D(margin),
               delta_usd=None if delta is None else D(delta))


def _order(rail, oid, *, cloid=None, comment=None, reduce_only=False, **kw):
    v, s = VENUE[rail]
    return fr.VenueOpenOrder(rail=rail, venue=v, symbol=s, venue_order_id=oid, cloid=cloid, comment=comment, reduce_only=reduce_only,
                             **kw)


def _mine(o):
    return True


class Calls:
    def __init__(self):
        self.reads = 0
        self.cancels = []
        self.unwinds = []
        self.lookups = []


def _adapter(rail, calls, *, positions=(), orders=(), lookup=None, cancel=None, unwind=None, **kw):
    def read_positions():
        calls.reads += 1
        return list(positions)

    def read_open_orders():
        calls.reads += 1
        return list(orders)

    return fr.RailAdapter(rail=rail, read_positions=read_positions, read_open_orders=read_open_orders, lookup=lookup, cancel=cancel,
                          unwind=unwind, **kw)


def _book():
    """One matched position per rail; HL short hedged by Binance spot long."""
    exp, live = [], []
    for rail in fr.STAGE_RAILS:
        if rail == "HL_UNIVERSAL_PERP_HIP3":
            q, n = "-0.1", "-10000"
        elif rail == "CEX_MULTI_VENUE_PERP_SPOT":
            q, n = "0.1", "10000"
        else:
            q, n = "2", "50"
        exp.append(_pos(fr.ExpectedPosition, rail, q, n, margin="5"))
        live.append(_pos(fr.LiveVenuePosition, rail, q, n, margin="5"))
    return exp, live


HEDGE = fr.DeltaPair(pair_id="hl_vs_binance_btc",
                     legs=(("HL_UNIVERSAL_PERP_HIP3", "hyperliquid", "BTC"), ("CEX_MULTI_VENUE_PERP_SPOT", "binance", "BTCUSDT")),
                     max_net_delta_usd=D("250"))


def _reconciler(tmp_path, calls, *, live=None, overrides=None, pairs=(HEDGE,), **kw):
    _exp, default_live = _book()
    live = default_live if live is None else live
    adapters = []
    for rail in fr.STAGE_RAILS:
        args = {"positions": [p for p in live if p.rail == rail]}
        args.update((overrides or {}).get(rail, {}))
        adapters.append(_adapter(rail, calls, **args))
    return fr.FleetReconciler(tmp_path / "state", adapters=adapters, delta_pairs=pairs, **kw)


def _no_float_json(raw: bytes):
    def boom(tok):
        raise AssertionError(f"float/constant in receipt: {tok}")
    return json.loads(raw.decode("ascii"), parse_float=boom, parse_constant=boom)


# ------------------------------------------------------------------------------------------------------------ module posture
def test_module_flags_rails_and_not_live_reachable():
    assert fr.LIVE_ORDER_CAPABLE is False and fr.STRICT_MAINNET_ONLY is True and fr.TESTNET_ALLOWED is False
    assert set(fr.STAGE_RAILS) == set(fleet.VENUE_RAILS) and len(fr.STAGE_RAILS) == 7
    from tests.test_live_reachability import ROOT, compute_live_reachable
    assert "apex/live/fleet_reconciler.py" not in compute_live_reachable(ROOT)


def test_stage1_sleeve_table_matches_kill_status_fourteen_sleeves():
    from apex.app.kill_status import STAGE1_RUNTIME_SPECS
    assert [s.sleeve_id for s in fr.STAGE1_SLEEVES] == [s["id"] for s in STAGE1_RUNTIME_SPECS]
    assert len(fr.STAGE1_SLEEVES) == 14
    for s, k in zip(fr.STAGE1_SLEEVES, STAGE1_RUNTIME_SPECS):
        assert s.state_dir == k["state_dir"]


# ------------------------------------------------------------------------------------------------------------ clean boot + receipt
def test_clean_seven_rail_boot_pass_and_receipt_verifies(tmp_path):
    calls = Calls()
    exp, _ = _book()
    pend = [fr.PendingOrderRecord(rail="MT5_GOLD_FX_BRIDGE", venue="icmarkets", cloid="apx-mt5-1", state="RESTING", created_ms=NOW - 5000),
            fr.PendingOrderRecord(rail="HL_UNIVERSAL_PERP_HIP3", venue="hyperliquid", cloid="0x" + "a" * 32, state="RESTING",
                                  created_ms=NOW - 5000)]
    rec = _reconciler(tmp_path, calls, overrides={
        "MT5_GOLD_FX_BRIDGE": {"orders": [_order("MT5_GOLD_FX_BRIDGE", "9001", comment="apx-mt5-1")]},
        "HL_UNIVERSAL_PERP_HIP3": {"orders": [_order("HL_UNIVERSAL_PERP_HIP3", "77", cloid="0x" + "a" * 32)]}})
    for rail in fr.STAGE_RAILS:
        assert rec.opening_allowed(rail) == (False, "NOT_RECONCILED")
    out = rec.reconcile_boot(exp, pend, now_ms=NOW)
    assert out["verdict"] == "PASS", out["findings"]
    assert out["rails_cleared"] == list(fr.STAGE_RAILS) and out["rails_halted"] == []
    assert sum(1 for f in out["findings"] if f["kind"] == fr.POSITION_MATCHED) == 7
    assert all(rec.opening_allowed(r) == (True, "CLEAR") for r in fr.STAGE_RAILS)
    assert out["receipt"] == {"written": True, "path": fr.RECEIPT_NAME}
    raw = (tmp_path / "state" / fr.RECEIPT_NAME).read_bytes()
    doc = _no_float_json(raw)
    assert fr.verify_reconcile_receipt(doc) == {"ok": True, "reason": None}
    assert doc["receipt_sha256"] == out["receipt_sha256"] and doc["prev_receipt_sha256"] is None
    assert fr.load_reconcile_receipt(tmp_path / "state" / fr.RECEIPT_NAME)[0] == "ok"
    out2 = rec.reconcile_periodic(exp, pend, now_ms=NOW + 60_000)
    assert out2["verdict"] == "PASS" and out2["prev_receipt_sha256"] == out["receipt_sha256"] and out2["phase"] == "PERIODIC"
    assert not (tmp_path / "state" / fleet.GLOBAL_HALT_NAME).exists()


def test_receipt_tamper_is_rejected_and_next_boot_global_halts(tmp_path):
    calls = Calls()
    exp, _ = _book()
    rec = _reconciler(tmp_path, calls)
    out = rec.reconcile_boot(exp, now_ms=NOW)
    path = tmp_path / "state" / fr.RECEIPT_NAME
    doc = json.loads(path.read_text())
    bad = dict(doc, verdict="GLOBAL_HALT")
    assert fr.verify_reconcile_receipt(bad)["reason"] == "SEAL_MISMATCH"
    assert fr.verify_reconcile_receipt(dict(doc, now_ms=1.5))["ok"] is False
    assert fr.verify_reconcile_receipt(dict(doc, receipt_sha256="z"))["reason"] == "MISSING_OR_MALFORMED_SEAL"
    assert fr.verify_reconcile_receipt({k: v for k, v in doc.items() if k != "schema"})["reason"] == "SCHEMA_MISMATCH"
    assert fr.verify_reconcile_receipt(["x"])["reason"] == "NOT_A_MAPPING"
    # a re-sealed receipt that smuggles an unscrubbed secret is refused too
    smuggled = {k: v for k, v in doc.items() if k != "receipt_sha256"}
    smuggled["api_key"] = "hunter2"
    import hashlib
    smuggled["receipt_sha256"] = hashlib.sha256(fr._canon(smuggled)).hexdigest()
    assert fr.verify_reconcile_receipt(smuggled)["reason"] == "NOT_SCRUBBED_OR_NOT_CANONICAL"
    assert out["verdict"] == "PASS"
    path.write_text(json.dumps(bad))
    rec2 = _reconciler(tmp_path, Calls())
    out2 = rec2.reconcile_boot(exp, now_ms=NOW + 1)
    assert out2["verdict"] == "GLOBAL_HALT"
    assert [f["kind"] for f in out2["findings"]] == [fr.RECEIPT_TAMPERED]
    assert (tmp_path / "state" / fleet.GLOBAL_HALT_NAME).exists()
    assert all(not rec2.opening_allowed(r)[0] for r in fr.STAGE_RAILS)


# ------------------------------------------------------------------------------------------------------------ journal integrity
def _journal(tmp_path) -> Path:
    j = fleet.FleetJournal(tmp_path / "state" / fleet.JOURNAL_NAME)
    j.append("CYCLE", {"n": 1}, "2026-12-04T00:00:00")
    j.append("CYCLE", {"n": 2}, "2026-12-04T00:01:00")
    return tmp_path / "state" / fleet.JOURNAL_NAME


@pytest.mark.parametrize("mutate", ["tamper", "wipe", "truncate"])
def test_corrupt_fleet_journal_triggers_global_halt_before_any_venue_call(tmp_path, mutate):
    p = _journal(tmp_path)
    assert fleet.verify_fleet_journal(p)["ok"]
    raw = p.read_bytes()
    p.write_bytes({"tamper": raw.replace(b'"n":1', b'"n":9'), "wipe": b"", "truncate": raw[:-7]}[mutate])
    calls = Calls()
    exp, _ = _book()
    rec = _reconciler(tmp_path, calls, overrides={rail: {"lookup": lambda r: "FILLED"} for rail in fr.STAGE_RAILS})
    out = rec.reconcile_boot(exp, now_ms=NOW)
    assert out["verdict"] == "GLOBAL_HALT" and out["rails_halted"] == list(fr.STAGE_RAILS)
    assert out["findings"][0]["kind"] == fr.JOURNAL_CORRUPT
    assert out["global_halt"]["file"]["code"] == "GLOBAL_HALT_WRITTEN"
    assert calls.reads == 0                                    # nothing touched a venue on untrusted state
    gh = json.loads((tmp_path / "state" / fleet.GLOBAL_HALT_NAME).read_text())
    assert gh["source"] == fr.MODULE_ID and "JOURNAL_CORRUPT" in gh["reason"]
    assert all(rec.opening_allowed(r)[0] is False for r in fr.STAGE_RAILS)
    assert fr.FleetReconciler.reduction_allowed("HL_UNIVERSAL_PERP_HIP3") is True


def test_valid_journal_passes_and_corrupt_canary_state_global_halts(tmp_path):
    _journal(tmp_path)
    exp, _ = _book()
    assert _reconciler(tmp_path, Calls()).reconcile_boot(exp, now_ms=NOW)["verdict"] == "PASS"
    bad = tmp_path / "state" / "mainnet_canary" / "DERIBIT_OPTIONS_VOL_SURFACE.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text('{"schema": "x", "orders_sent": 1.5}')
    out = _reconciler(tmp_path, Calls()).reconcile_boot(exp, now_ms=NOW + 1)
    assert out["verdict"] == "GLOBAL_HALT"
    assert {"kind": fr.RAIL_STATE_CORRUPT, "rail": "DERIBIT_OPTIONS_VOL_SURFACE",
            "detail": {"code": "CANARY_STATE_MALFORMED"}} in out["findings"]


def test_existing_global_halt_file_blocks_every_rail(tmp_path):
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / fleet.GLOBAL_HALT_NAME).write_text("{}")
    calls = Calls()
    exp, _ = _book()
    rec = _reconciler(tmp_path, calls)
    out = rec.reconcile_boot(exp, now_ms=NOW)
    assert out["verdict"] == "GLOBAL_HALT" and out["findings"][0]["kind"] == fr.GLOBAL_HALT_PRESENT and calls.reads == 0
    assert rec.opening_allowed("HL_UNIVERSAL_PERP_HIP3")[0] is False


# ------------------------------------------------------------------------------------------------------------ pending orders
def test_send_unconfirmed_resolved_by_lookup_first_passes(tmp_path):
    calls = Calls()
    exp, _ = _book()
    seen = []

    def lookup(r):
        seen.append(r.cloid)
        return {"status": "filled"}

    pend = [fr.PendingOrderRecord(rail="CEX_MULTI_VENUE_PERP_SPOT", venue="binance", cloid="apx-cex-7", state="SEND_UNCONFIRMED",
                                  created_ms=NOW - 600_000),
            fr.PendingOrderRecord(rail="HL_UNIVERSAL_PERP_HIP3", venue="hyperliquid", cloid="0x" + "b" * 32, state="UNKNOWN",
                                  created_ms=NOW - 1000)]
    rec = _reconciler(tmp_path, calls, overrides={
        "CEX_MULTI_VENUE_PERP_SPOT": {"lookup": lookup},
        # no lookup callable on HL, but the order rests on the venue under that cloid: resolved by the venue's own book
        "HL_UNIVERSAL_PERP_HIP3": {"orders": [_order("HL_UNIVERSAL_PERP_HIP3", "5", cloid="0x" + "b" * 32)]}})
    out = rec.reconcile_boot(exp, pend, now_ms=NOW)
    assert out["verdict"] == "PASS", out["findings"]
    assert seen == ["apx-cex-7"]
    resolved = {f["cloid"]: f["detail"] for f in out["findings"] if f["kind"] == fr.PENDING_RESOLVED}
    assert resolved["apx-cex-7"]["source"] == "FILLED"
    assert resolved["0x" + "b" * 32]["source"] == "venue_open_orders"


@pytest.mark.parametrize("lookup,age_ms,expect_halt", [
    (None, 600_000, True),                                          # no lookup callable: never assumed "not sent"
    ("raise", 600_000, True),                                       # lookup raises / times out
    (lambda r: "WHO_KNOWS", 600_000, True),                         # unknown answer
    (lambda r: "NOT_FOUND", 1_000, True),                           # NOT_FOUND inside the grace window: may still arrive
    (lambda r: "NOT_FOUND", 600_000, False),                        # NOT_FOUND past the grace window: never reached the venue
    (lambda r: "CANCELLED", 1_000, False),
])
def test_unresolved_pending_latches_surgical_rail_halt(tmp_path, lookup, age_ms, expect_halt):
    def boom(r):
        raise TimeoutError("Bearer sk-live-SECRETSECRETSECRET")
    lk = boom if lookup == "raise" else lookup
    exp, _ = _book()
    pend = [fr.PendingOrderRecord(rail="DERIBIT_OPTIONS_VOL_SURFACE", venue="deribit", cloid="apx-drb-1", state="SEND_UNCONFIRMED",
                                  created_ms=NOW - age_ms)]
    rec = _reconciler(tmp_path, Calls(), overrides={"DERIBIT_OPTIONS_VOL_SURFACE": {"lookup": lk}})
    out = rec.reconcile_boot(exp, pend, now_ms=NOW)
    marker = tmp_path / "state" / "RAIL_HOLD_DERIBIT_OPTIONS_VOL_SURFACE"          # recoverable: the reconciler's own hold file
    if expect_halt:
        assert out["verdict"] == "RAIL_HALT" and out["rails_halted"] == ["DERIBIT_OPTIONS_VOL_SURFACE"]
        assert out["rails"]["DERIBIT_OPTIONS_VOL_SURFACE"]["reasons"] == [fr.PENDING_UNRESOLVED]
        assert rec.opening_allowed("DERIBIT_OPTIONS_VOL_SURFACE")[0] is False
        assert rec.opening_allowed("HL_UNIVERSAL_PERP_HIP3") == (True, "CLEAR")         # surgical: other rails keep trading
        assert "PENDING_UNRESOLVED" in json.loads(marker.read_text())["reason"]
    else:
        assert out["verdict"] == "PASS" and not marker.exists()
    assert not (tmp_path / "state" / "RAIL_HALT_DERIBIT_OPTIONS_VOL_SURFACE").exists()
    text = (tmp_path / "state" / fr.RECEIPT_NAME).read_text()
    assert "SECRETSECRET" not in text and "Bearer" not in text


def test_rail_halt_marker_is_sticky_and_shared_with_mainnet_wiring(tmp_path):
    from apex.live.mainnet_fleet_wiring import DurableRailState
    exp, _ = _book()
    orders = [_order("PREDICTION_MARKETS_WEATHER", "7", cloid="hand-placed")]          # no owns callable -> FOREIGN_ORDER (sticky)
    rec = _reconciler(tmp_path, Calls(), overrides={"PREDICTION_MARKETS_WEATHER": {"orders": orders}})
    assert rec.reconcile_boot(exp, now_ms=NOW)["rails_halted"] == ["PREDICTION_MARKETS_WEATHER"]
    state, reason = DurableRailState(tmp_path / "state", "PREDICTION_MARKETS_WEATHER").halt_marker()
    assert state == "active" and reason.startswith(fr.MODULE_ID)
    # the foreign order is gone now, but neither a periodic pass nor a restart clears a sticky halt
    orders.clear()
    out = rec.reconcile_periodic(exp, now_ms=NOW + 60_000)
    assert out["rails"]["PREDICTION_MARKETS_WEATHER"]["status"] == "RAIL_HALT"
    rec2 = _reconciler(tmp_path, Calls())
    out2 = rec2.reconcile_boot(exp, now_ms=NOW + 120_000)
    assert out2["rails"]["PREDICTION_MARKETS_WEATHER"]["reasons"] == [fr.RAIL_HALT_MARKER_PRESENT]
    assert rec2.opening_allowed("PREDICTION_MARKETS_WEATHER")[0] is False
    assert rec2.opening_allowed("MT5_GOLD_FX_BRIDGE") == (True, "CLEAR")


# ------------------------------------------------------------------------------------------------------------ drift + unwind
def test_position_drift_halts_and_unwind_is_reduce_only_never_crossing_zero(tmp_path):
    exp, live = _book()
    live = [p for p in live if p.rail not in ("MT5_GOLD_FX_BRIDGE", "DEFI_YIELD_ACTIVE_CLMM_LP", "PREDICTION_MARKETS_WEATHER")]
    live += [_pos(fr.LiveVenuePosition, "MT5_GOLD_FX_BRIDGE", "2.5", "62.5"),            # +0.5 too long -> SELL 0.5
             _pos(fr.LiveVenuePosition, "DEFI_YIELD_ACTIVE_CLMM_LP", "-3", "-75"),        # wrong side -> BUY 3 (to flat, not +2)
             _pos(fr.LiveVenuePosition, "PREDICTION_MARKETS_WEATHER", "1", "25")]         # too small -> only an opening fixes it
    calls = Calls()

    def unwind(order):
        calls.unwinds.append(order)
        return {"accepted": True}

    rec = _reconciler(tmp_path, calls, live=live, auto_unwind_on_drift=True,
                      overrides={r: {"unwind": unwind} for r in fr.STAGE_RAILS})
    out = rec.reconcile_boot(exp, now_ms=NOW)
    assert out["rails_halted"] == ["MT5_GOLD_FX_BRIDGE", "PREDICTION_MARKETS_WEATHER", "DEFI_YIELD_ACTIVE_CLMM_LP"]
    by = {o["rail"]: o for o in calls.unwinds}
    assert set(by) == {"MT5_GOLD_FX_BRIDGE", "DEFI_YIELD_ACTIVE_CLMM_LP"}
    assert by["MT5_GOLD_FX_BRIDGE"]["side"] == "SELL" and by["MT5_GOLD_FX_BRIDGE"]["qty"] == D("0.5")
    assert by["DEFI_YIELD_ACTIVE_CLMM_LP"]["side"] == "BUY" and by["DEFI_YIELD_ACTIVE_CLMM_LP"]["qty"] == D("3")
    assert all(o["reduce_only"] is True and o["cloid"].startswith("0x") and len(o["cloid"]) == 34 for o in calls.unwinds)
    # deterministic client id: the same drift gives the same cloid
    calls2 = Calls()
    rec2 = _reconciler(tmp_path / "b", calls2, live=live, auto_unwind_on_drift=True,
                       overrides={r: {"unwind": lambda o: calls2.unwinds.append(o) or True} for r in fr.STAGE_RAILS})
    rec2.reconcile_boot(exp, now_ms=NOW + 5)
    assert sorted(o["cloid"] for o in calls2.unwinds) == sorted(o["cloid"] for o in calls.unwinds)
    drift = [f for f in out["findings"] if f["kind"] == fr.POSITION_DRIFT and f["rail"] == "MT5_GOLD_FX_BRIDGE"][0]
    assert drift["detail"]["qty_gap"] == "0.5"


def test_notional_drift_and_tolerances_and_no_unwind_by_default(tmp_path):
    exp, live = _book()
    live = [p for p in live if p.rail != "HL_UNIVERSAL_PERP_HIP3"] + [_pos(fr.LiveVenuePosition, "HL_UNIVERSAL_PERP_HIP3", "-0.1",
                                                                            "-10003")]
    calls = Calls()
    out = _reconciler(tmp_path, calls, live=live, overrides={"HL_UNIVERSAL_PERP_HIP3": {"unwind": calls.unwinds.append}}
                      ).reconcile_boot(exp, now_ms=NOW)
    assert out["rails_halted"] == ["HL_UNIVERSAL_PERP_HIP3"] and calls.unwinds == []
    out2 = _reconciler(tmp_path / "t", Calls(), live=live, overrides={"HL_UNIVERSAL_PERP_HIP3": {"tol_usd": D("5")}}
                       ).reconcile_boot(exp, now_ms=NOW)
    assert out2["verdict"] == "PASS"


def test_unknown_live_position_and_unreadable_venue_halt(tmp_path):
    exp, live = _book()
    live = live + [_pos(fr.LiveVenuePosition, "CEX_MULTI_VENUE_PERP_SPOT", "-5", "-500", symbol="ETHUSDT")]

    def broken():
        raise ConnectionError("down")
    out = _reconciler(tmp_path, Calls(), live=live, pairs=(), overrides={
        "PREDICTION_MARKETS_WEATHER": {}}).reconcile_boot(exp, now_ms=NOW)
    assert out["rails_halted"] == ["CEX_MULTI_VENUE_PERP_SPOT"]
    rec = fr.FleetReconciler(tmp_path / "u", adapters=[fr.RailAdapter(rail="MT5_GOLD_FX_BRIDGE", read_positions=broken,
                                                                      read_open_orders=lambda: [])])
    out2 = rec.reconcile_boot(exp, now_ms=NOW)
    assert out2["rails"]["MT5_GOLD_FX_BRIDGE"]["reasons"] == [fr.VENUE_UNREADABLE]
    assert {"kind": fr.VENUE_UNREADABLE, "rail": "MT5_GOLD_FX_BRIDGE", "detail": {"code": "READ_POSITIONS_RAISED:ConnectionError"}} \
        in out2["findings"]
    # rails with book state but no adapter are halted; rails with nothing at all are NOT_WIRED (never cleared, never halted)
    assert out2["rails"]["HL_UNIVERSAL_PERP_HIP3"]["reasons"] == [fr.RAIL_NOT_WIRED_WITH_STATE]
    rec3 = fr.FleetReconciler(tmp_path / "w", adapters=[])
    out3 = rec3.reconcile_boot([], now_ms=NOW)
    assert out3["verdict"] == "PASS" and out3["rails_cleared"] == [] and rec3.opening_allowed("MT5_GOLD_FX_BRIDGE")[0] is False
    assert {r["status"] for r in out3["rails"].values()} == {"NOT_WIRED"}


# ------------------------------------------------------------------------------------------------------------ orphans
def test_orphan_orders_cancelled_and_cancel_failure_halts(tmp_path):
    calls = Calls()
    exp, _ = _book()

    def ok_cancel(o):
        calls.cancels.append(o.venue_order_id)
        return {"cancelled": True}

    def bad_cancel(o):
        calls.cancels.append(o.venue_order_id)
        return {"cancelled": False}

    def raising_cancel(o):
        raise RuntimeError("venue 500")

    pend = [fr.PendingOrderRecord(rail="MT5_GOLD_FX_BRIDGE", venue="icmarkets", cloid="apx-mt5-tracked", state="PARTIAL",
                                  created_ms=NOW - 9000)]
    rec = _reconciler(tmp_path, calls, overrides={
        "CEX_MULTI_VENUE_PERP_SPOT": {"orders": [_order("CEX_MULTI_VENUE_PERP_SPOT", "1", cloid="apx-stale")], "cancel": ok_cancel,
                                      "owns": _mine},
        "MT5_GOLD_FX_BRIDGE": {"orders": [_order("MT5_GOLD_FX_BRIDGE", "2", comment="apx-mt5-tracked"),
                                          _order("MT5_GOLD_FX_BRIDGE", "3", comment="apx-mt5-old")], "cancel": bad_cancel,
                               "owns": _mine},
        "DERIBIT_OPTIONS_VOL_SURFACE": {"orders": [_order("DERIBIT_OPTIONS_VOL_SURFACE", "4", cloid="x1")], "cancel": raising_cancel,
                                        "owns": _mine},
        "PREDICTION_MARKETS_WEATHER": {"orders": [_order("PREDICTION_MARKETS_WEATHER", "5", cloid="x2")], "owns": _mine},
        "HL_UNIVERSAL_PERP_HIP3": {"orders": [_order("HL_UNIVERSAL_PERP_HIP3", "6", cloid="stop-1", reduce_only=True)],
                                   "cancel": ok_cancel, "owns": _mine}})
    out = rec.reconcile_boot(exp, pend, now_ms=NOW)
    kinds = {(f["rail"], f["kind"]) for f in out["findings"]}
    assert ("CEX_MULTI_VENUE_PERP_SPOT", fr.ORPHAN_CANCELLED) in kinds
    assert ("MT5_GOLD_FX_BRIDGE", fr.ORPHAN_CANCEL_FAILED) in kinds
    assert ("DERIBIT_OPTIONS_VOL_SURFACE", fr.ORPHAN_CANCEL_FAILED) in kinds
    assert ("PREDICTION_MARKETS_WEATHER", fr.ORPHAN_CANCEL_FAILED) in kinds          # no cancel callable
    assert ("HL_UNIVERSAL_PERP_HIP3", fr.ORPHAN_REDUCE_ONLY_KEPT) in kinds           # protective stop never cancelled
    assert calls.cancels == ["1", "3"]                                              # MT5 tracked order "2" and HL stop untouched
    assert "CEX_MULTI_VENUE_PERP_SPOT" in out["rails_cleared"]
    assert out["rails_halted"] == ["HL_UNIVERSAL_PERP_HIP3", "MT5_GOLD_FX_BRIDGE", "DERIBIT_OPTIONS_VOL_SURFACE",
                                   "PREDICTION_MARKETS_WEATHER"]
    for rail in out["rails_halted"]:
        assert (tmp_path / "state" / f"RAIL_HALT_{rail}").exists()


def test_review_p0_1_foreign_protective_and_intent_orders_are_never_cancelled(tmp_path):
    """P0-1: an untracked order is cancelled only when owns() proves it ours and it is not a protective / intent order."""
    calls = Calls()
    exp, _ = _book()

    def cancel(o):
        calls.cancels.append(o.venue_order_id)
        return True

    def owns_apx(o):
        return bool(o.cloid and o.cloid.lower().startswith("apx-"))

    def owns_raises(o):
        raise RuntimeError("id scheme unavailable")

    cex = "CEX_MULTI_VENUE_PERP_SPOT"
    rec = _reconciler(tmp_path, calls, overrides={
        cex: {"cancel": cancel, "owns": owns_apx, "orders": [
            _order(cex, "10", cloid="manual-hand-placed"),                    # hand-placed: not ours
            _order(cex, "11", cloid="apx-spot-sl-1", protective=True),        # spot stop-loss / OCO leg: no reduce-only flag on spot
            _order(cex, "12", cloid="APX-TP-9"),                              # a declared resting intent (case-insensitive)
            _order(cex, "13", cloid="apx-orphan-1")]},                        # ours, stale, plain: the only one cancelled
        "HL_UNIVERSAL_PERP_HIP3": {"cancel": cancel, "orders": [_order("HL_UNIVERSAL_PERP_HIP3", "20", cloid="0x" + "c" * 32)]},
        "MT5_GOLD_FX_BRIDGE": {"cancel": cancel, "owns": owns_raises, "orders": [_order("MT5_GOLD_FX_BRIDGE", "30", comment="x")]}})
    out = rec.reconcile_boot(exp, now_ms=NOW, intents=["apx-tp-9"])
    assert calls.cancels == ["13"]
    by_oid = {f["detail"]["venue_order_id"]: f for f in out["findings"] if "venue_order_id" in f.get("detail", {})}
    assert by_oid["10"]["kind"] == fr.FOREIGN_ORDER and by_oid["10"]["detail"]["code"] == "NOT_OURS"
    assert by_oid["11"]["kind"] == fr.ORPHAN_PROTECTIVE_KEPT
    assert by_oid["12"]["kind"] == fr.RESTING_INTENT_KEPT
    assert by_oid["13"]["kind"] == fr.ORPHAN_CANCELLED
    assert by_oid["20"]["kind"] == fr.FOREIGN_ORDER and by_oid["20"]["detail"]["code"] == "NO_OWNS_CALLABLE"
    assert by_oid["30"]["kind"] == fr.FOREIGN_ORDER and by_oid["30"]["detail"]["code"] == "OWNS_ERROR:RuntimeError"
    assert out["rails"][cex]["reasons"] == [fr.FOREIGN_ORDER, fr.ORPHAN_PROTECTIVE_KEPT]
    assert out["rails_halted"] == ["HL_UNIVERSAL_PERP_HIP3", cex, "MT5_GOLD_FX_BRIDGE"]
    # an intent alone (owned) does not halt the rail
    calls2 = Calls()
    out2 = _reconciler(tmp_path / "b", calls2, overrides={cex: {"cancel": cancel, "owns": owns_apx,
                                                                "orders": [_order(cex, "12", cloid="apx-tp-9")]}}
                       ).reconcile_boot(exp, now_ms=NOW, intents={"apx-tp-9"})
    assert out2["verdict"] == "PASS" and calls2.cancels == []
    with pytest.raises(fr.ReconcileContractError):
        rec.reconcile_boot(exp, now_ms=NOW, intents="apx-tp-9")
    with pytest.raises(fr.ReconcileContractError):
        fr.VenueOpenOrder(rail=cex, venue="binance", symbol="BTCUSDT", venue_order_id="1", protective="yes")


def test_review_p1_2_periodic_pass_and_young_orders_are_never_cancelled(tmp_path):
    """P1-2: the periodic pass's pending snapshot predates its venue read, so it never cancels; nor does boot within the grace."""
    calls = Calls()
    exp, _ = _book()
    rail = "DERIBIT_OPTIONS_VOL_SURFACE"
    orders = []

    def cancel(o):
        calls.cancels.append(o.venue_order_id)
        return True

    adapter_args = {"cancel": cancel, "owns": _mine, "orders": orders}
    rec = _reconciler(tmp_path, calls, overrides={rail: adapter_args})
    assert rec.reconcile_boot(exp, now_ms=NOW)["verdict"] == "PASS"
    # an order this runner placed after the caller snapshotted `pending` but before the venue read
    orders.append(_order(rail, "41", cloid="apx-drb-fresh"))                     # the adapter reads this same list
    out = rec.reconcile_periodic(exp, [], now_ms=NOW + 60_000)
    assert calls.cancels == []
    assert out["rails"][rail]["reasons"] == [fr.ORPHAN_HELD_PERIODIC]
    assert rec.opening_allowed(rail)[0] is False
    # boot: an order younger than the lookup grace (or stamped in the future) is kept; an older one is cancelled
    calls2 = Calls()
    young = [_order(rail, "50", cloid="apx-a", created_ms=NOW - 1_000), _order(rail, "51", cloid="apx-b", created_ms=NOW + 5_000),
             _order(rail, "52", cloid="apx-c", created_ms=NOW - fr.LOOKUP_GRACE_MS)]

    def cancel2(o):
        calls2.cancels.append(o.venue_order_id)
        return True
    out2 = _reconciler(tmp_path / "b", calls2, overrides={rail: {"cancel": cancel2, "owns": _mine, "orders": young}}
                       ).reconcile_boot(exp, now_ms=NOW)
    assert calls2.cancels == ["52"]
    assert out2["rails"][rail]["reasons"] == [fr.ORPHAN_TOO_RECENT]
    with pytest.raises(fr.ReconcileContractError):
        _order(rail, "53", created_ms=1.0)


def test_review_p1_3_unwind_skips_stale_book_hedge_legs_and_notional_only_drift(tmp_path):
    """P1-3: no reduce-only unwind on a rail whose book may be stale, on a DeltaPair leg, or on notional-only drift."""
    exp, live = _book()
    mt5, hl = "MT5_GOLD_FX_BRIDGE", "HL_UNIVERSAL_PERP_HIP3"
    # MT5: a SENDING order that this very pass learns FILLED (+0.5); the venue position already shows it, the book does not
    live = [p for p in live if p.rail not in (mt5, hl)] + [_pos(fr.LiveVenuePosition, mt5, "2.5", "62.5"),
                                                          _pos(fr.LiveVenuePosition, hl, "-0.15", "-15000")]   # hedge leg drift
    pend = [fr.PendingOrderRecord(rail=mt5, venue="icmarkets", cloid="apx-mt5-new", state="SENDING", created_ms=NOW - 600_000)]
    calls = Calls()

    def unwind(order):
        calls.unwinds.append(order)
        return True
    ov = {r: {"unwind": unwind} for r in fr.STAGE_RAILS}
    ov[mt5]["lookup"] = lambda r: "FILLED"
    out = _reconciler(tmp_path, calls, live=live, auto_unwind_on_drift=True, overrides=ov).reconcile_boot(exp, pend, now_ms=NOW)
    assert calls.unwinds == []
    skipped = {f["rail"]: f["detail"]["code"] for f in out["findings"] if f["kind"] == fr.UNWIND_SKIPPED}
    assert skipped == {mt5: "STALE_BOOK:PENDING_RESOLVED", hl: "DELTA_PAIR_LEG"}
    assert {mt5, hl} <= set(out["rails_halted"])                                     # drift still halts both rails
    # notional-only drift (qty inside tol_qty) halts but never unwinds
    calls2 = Calls()
    live2 = [p for p in _book()[1] if p.rail != mt5] + [_pos(fr.LiveVenuePosition, mt5, "2.05", "51.25")]
    out2 = _reconciler(tmp_path / "b", calls2, live=live2, auto_unwind_on_drift=True,
                       overrides={mt5: {"unwind": unwind, "tol_qty": D("0.1")}}).reconcile_boot(exp, now_ms=NOW)
    assert calls.unwinds == [] and out2["rails"][mt5]["reasons"] == [fr.POSITION_DRIFT]
    assert [f["detail"]["code"] for f in out2["findings"] if f["kind"] == fr.UNWIND_SKIPPED] == ["NOTIONAL_ONLY_DRIFT"]


# ------------------------------------------------------------------------------------------------------------ cross-venue delta
def test_cross_venue_net_delta_breach_halts_only_the_pair(tmp_path):
    exp, live = _book()
    naked = [p for p in live if p.rail != "CEX_MULTI_VENUE_PERP_SPOT"]              # Binance spot leg gone: HL short is naked
    exp_naked = [p for p in exp if p.rail != "CEX_MULTI_VENUE_PERP_SPOT"]
    out = _reconciler(tmp_path, Calls(), live=naked).reconcile_boot(exp_naked, now_ms=NOW)
    assert out["rails_halted"] == ["HL_UNIVERSAL_PERP_HIP3", "CEX_MULTI_VENUE_PERP_SPOT"]
    breach = [f for f in out["findings"] if f["kind"] == fr.DELTA_DRIFT_BREACH][0]["detail"]
    assert breach["net_delta_usd"] == "-10000" and breach["pair_id"] == "hl_vs_binance_btc"
    assert set(out["rails_cleared"]) == set(fr.STAGE_RAILS) - {"HL_UNIVERSAL_PERP_HIP3", "CEX_MULTI_VENUE_PERP_SPOT"}


def test_unhedged_deribit_option_delta_vs_perp_hedge(tmp_path):
    exp, live = _book()
    pair = fr.DeltaPair(pair_id="deribit_call_vs_hl_perp", max_net_delta_usd=D("100"),
                        legs=(("DERIBIT_OPTIONS_VOL_SURFACE", "deribit", "BTC-26DEC26-100000-C"),
                              ("HL_UNIVERSAL_PERP_HIP3", "hyperliquid", "BTC")))
    live = [p for p in live if p.rail != "DERIBIT_OPTIONS_VOL_SURFACE"] + [
        _pos(fr.LiveVenuePosition, "DERIBIT_OPTIONS_VOL_SURFACE", "2", "50", delta="9990")]   # +9,990 delta vs -10,000 perp
    exp = [p for p in exp if p.rail != "DERIBIT_OPTIONS_VOL_SURFACE"] + [
        _pos(fr.ExpectedPosition, "DERIBIT_OPTIONS_VOL_SURFACE", "2", "50", delta="9990")]
    assert _reconciler(tmp_path, Calls(), live=live, pairs=(pair,)).reconcile_boot(exp, now_ms=NOW)["verdict"] == "PASS"
    live2 = [p for p in live if p.rail != "DERIBIT_OPTIONS_VOL_SURFACE"] + [
        _pos(fr.LiveVenuePosition, "DERIBIT_OPTIONS_VOL_SURFACE", "2", "50", delta="4000")]   # vol move: delta fell, hedge stale
    out = _reconciler(tmp_path / "b", Calls(), live=live2, pairs=(pair,)).reconcile_boot(exp, now_ms=NOW)
    assert fr.DELTA_DRIFT_BREACH in out["rails"]["DERIBIT_OPTIONS_VOL_SURFACE"]["reasons"]
    assert fr.DELTA_DRIFT_BREACH in out["rails"]["HL_UNIVERSAL_PERP_HIP3"]["reasons"]


def test_delta_leg_unreadable_is_unverifiable_and_halts(tmp_path):
    exp, _ = _book()

    def down():
        raise OSError("ws closed")
    out = _reconciler(tmp_path, Calls(), overrides={"CEX_MULTI_VENUE_PERP_SPOT": {}}).reconcile_boot(exp, now_ms=NOW)
    assert out["verdict"] == "PASS"
    rec = _reconciler(tmp_path / "b", Calls())
    rec._adapters["CEX_MULTI_VENUE_PERP_SPOT"] = fr.RailAdapter(rail="CEX_MULTI_VENUE_PERP_SPOT", read_positions=down,
                                                                 read_open_orders=lambda: [])
    out2 = rec.reconcile_boot(exp, now_ms=NOW)
    assert fr.DELTA_UNVERIFIABLE in out2["rails"]["HL_UNIVERSAL_PERP_HIP3"]["reasons"]
    assert out2["rails_halted"] == ["HL_UNIVERSAL_PERP_HIP3", "CEX_MULTI_VENUE_PERP_SPOT"]


# ------------------------------------------------------------------------------------------------------------ Stage 1 journals
ADDR = "0x" + "ab12" * 10


def _stage1_tree(root: Path, *, today_day: int):
    (root / "mev_bot").mkdir(parents=True)
    (root / "mev_bot" / "pending_tx.json").write_text(json.dumps({"schema": "APEX_MULTICHAIN_PENDING_V1", "hash": "0x" + "c" * 64,
                                                                  "nonce": 7, "chainId": 999}))
    (root / "mev_bot_v3").mkdir()
    (root / "mev_bot_v3" / "v3_pending_tx.json").write_text(json.dumps({"hash": "0x" + "d" * 64, "nonce": 3, "from": ADDR}))
    (root / "mev_bot_atom").mkdir()
    (root / "mev_bot_atom" / "atom_bid_journal.json").write_text(json.dumps({"day": today_day, "spentWei": "100",
                                                                             "bidIds": ["0x" + "e" * 64]}))
    (root / "keepers_evm").mkdir()
    (root / "keepers_evm" / f"live_pending_tx_999_{ADDR}.json").write_text(json.dumps({"hash": "0x" + "f" * 64, "nonce": 1}))
    (root / "sol_jito_bot" / "live_journal").mkdir(parents=True)
    (root / "sol_jito_bot" / "live_journal" / ("5" * 64 + ".json")).write_text(json.dumps({"state": "SENT", "createdAtMs": NOW}))
    (root / "meme_jito_bot" / "live_journal").mkdir(parents=True)
    (root / "meme_jito_bot" / "live_journal" / ("6" * 64 + ".json")).write_text(json.dumps({"state": "LANDED"}))


def test_stage1_orphaned_pending_records_halt_mev_rail_only(tmp_path):
    paper = tmp_path / "paper"
    _stage1_tree(paper, today_day=NOW // 86_400_000)
    exp, _ = _book()
    rec = _reconciler(tmp_path, Calls(), stage1_root=paper)
    out = rec.reconcile_boot(exp, now_ms=NOW)
    assert out["rails_halted"] == ["ZERO_CAP_MEV_FLASHLOAN_11BOTS"]
    paths = sorted(r["path"] for r in out["stage1"]["orphan_records"])
    assert "mev_bot/pending_tx.json" in paths and "mev_bot_v3/v3_pending_tx.json" in paths
    assert "mev_bot_atom/atom_bid_journal.json#bid0" in paths
    assert any(p.startswith("sol_jito_bot/live_journal/") for p in paths)
    assert not any(p.startswith("meme_jito_bot") for p in paths)                  # LANDED is final
    assert out["stage1"]["orphans"] == 5 and out["stage1"]["sleeves"] == 14
    text = (tmp_path / "state" / fr.RECEIPT_NAME).read_text()
    assert ADDR not in text and "0xab12...ab12" in text                          # addresses masked in the receipt
    assert rec.opening_allowed("ZERO_CAP_MEV_FLASHLOAN_11BOTS")[0] is False
    assert rec.opening_allowed("HL_UNIVERSAL_PERP_HIP3") == (True, "CLEAR")


def test_stage1_lookup_settles_records_and_old_atom_day_is_ignored(tmp_path):
    paper = tmp_path / "paper"
    _stage1_tree(paper, today_day=NOW // 86_400_000 - 1)                          # yesterday's bids: auctions long closed
    seen = []

    def lookup(summary):
        seen.append(summary)
        return "CONFIRMED"
    exp, _ = _book()
    out = _reconciler(tmp_path, Calls(), stage1_root=paper, stage1_lookup=lookup).reconcile_boot(exp, now_ms=NOW)
    assert out["verdict"] == "PASS", out["findings"]
    assert out["stage1"]["settled"] == 4 and out["stage1"]["orphans"] == 0
    assert {s["sleeve"] for s in seen} == {"mev_bot", "mev_bot_v3", "keepers_evm", "sol_jito_bot"}
    assert any(s.get("hash") == "0x" + "c" * 64 and s.get("chain_id") == 999 for s in seen)


def test_stage1_corrupt_records_and_absent_root(tmp_path):
    paper = tmp_path / "paper"
    (paper / "mev_bot_v3").mkdir(parents=True)
    (paper / "mev_bot_v3" / "v3_pending_tx.json").write_text("{not json")
    (paper / "mev_bot_atom").mkdir()
    (paper / "mev_bot_atom" / "atom_bid_journal.json").write_text(json.dumps({"day": 1, "spentWei": 1.5, "bidIds": []}))
    exp, _ = _book()
    out = _reconciler(tmp_path, Calls(), stage1_root=paper, stage1_lookup=lambda s: "CONFIRMED").reconcile_boot(exp, now_ms=NOW)
    corrupt = {r["path"]: r["code"] for r in out["stage1"]["corrupt_records"]}
    assert corrupt == {"mev_bot_v3/v3_pending_tx.json": "UNPARSEABLE", "mev_bot_atom/atom_bid_journal.json": "UNPARSEABLE"}
    assert out["rails"]["ZERO_CAP_MEV_FLASHLOAN_11BOTS"]["reasons"] == [fr.STAGE1_JOURNAL_CORRUPT]
    out2 = _reconciler(tmp_path / "b", Calls(), stage1_root=tmp_path / "nope").reconcile_boot(exp, now_ms=NOW)
    assert out2["verdict"] == "PASS" and out2["stage1"]["root_present"] is False


# ------------------------------------------------------------------------------------------------------------ slippage breaker
def _fill(i, mid, px, side="BUY", model="2"):
    r = record_fill_slippage(symbol="BTC", side=side, decision_mid=D(mid), fill_px=D(px), qty=D("0.01"), modelled_slip_bp=D(model),
                             decision_ts_ms=NOW + i, fill_ts_ms=NOW + i + 50, cloid=f"c{i}", venue="hyperliquid")
    assert r["ok"] is True
    return r


POLICY = fr.SlippageBreakerPolicy(max_avg_slip_bp=D("8"), max_single_fill_slip_bp=D("25"), max_consecutive_rejects=3, window=5)


def test_slippage_breaker_clean_window_does_not_trip(tmp_path):
    rec = _reconciler(tmp_path, Calls())
    exp, _ = _book()
    rec.reconcile_boot(exp, now_ms=NOW)
    fills = [_fill(i, "100000", "100030") for i in range(5)]                      # 3 bp realised, 1 bp over model
    res = rec.evaluate_slippage_breaker("HL_UNIVERSAL_PERP_HIP3", fills, ["VENUE_ACCEPTED", "REJECTED"], POLICY, now_ms=NOW)
    assert res["tripped"] is False and res["detail"]["mean_gap_bp"] == "1.000000" and res["detail"]["reject_streak"] == 1
    assert fr.verify_reconcile_receipt(res)["ok"] is True
    assert rec.opening_allowed("HL_UNIVERSAL_PERP_HIP3") == (True, "CLEAR")


@pytest.mark.parametrize("case", ["single", "rolling", "streak", "unsound"])
def test_slippage_breaker_trips_rail_halt(tmp_path, case):
    rec = _reconciler(tmp_path, Calls())
    exp, _ = _book()
    rec.reconcile_boot(exp, now_ms=NOW)
    fills, outcomes = [_fill(i, "100000", "100030") for i in range(5)], ["VENUE_ACCEPTED"]
    if case == "single":
        fills[-1] = _fill(9, "100000", "100300")                                  # 30 bp realised, 28 bp gap > 25 single
    elif case == "rolling":
        fills = [_fill(i, "100000", "100120") for i in range(5)]                  # 12 bp, gap 10 each: none > 25, mean > 8
    elif case == "streak":
        outcomes = ["VENUE_ACCEPTED", "VENUE_REJECTED", "PARTIAL_FILL_ANOMALY", "REJECTED"]
    else:
        fills[2] = dict(fills[2], gap_bp=D("0.5"))                                # gap != realised - modelled: tampered telemetry
    res = rec.evaluate_slippage_breaker("HL_UNIVERSAL_PERP_HIP3", fills, outcomes, POLICY, now_ms=NOW + 10)
    want = {"single": "SINGLE_FILL_SLIP_BREACH", "rolling": "ROLLING_AVG_SLIP_BREACH", "streak": "CONSECUTIVE_REJECT_STREAK",
            "unsound": "SLIPPAGE_TELEMETRY_UNSOUND"}[case]
    assert res["tripped"] is True and want in res["reasons"]
    if case == "single":
        assert "ROLLING_AVG_SLIP_BREACH" not in res["reasons"]                    # (3*1 + 28 + 1) / 5 = 6.4 <= 8
    if case == "rolling":
        assert "SINGLE_FILL_SLIP_BREACH" not in res["reasons"]
    assert res["halt"]["marker"] == "RAIL_HOLD_WRITTEN"
    assert rec.opening_allowed("HL_UNIVERSAL_PERP_HIP3")[0] is False
    assert rec.opening_allowed("CEX_MULTI_VENUE_PERP_SPOT") == (True, "CLEAR")
    assert fr.verify_reconcile_receipt(res)["ok"] is True
    nxt = rec.reconcile_periodic(exp, now_ms=NOW + 60_000)
    assert nxt["breaker_trips"][0]["rail"] == "HL_UNIVERSAL_PERP_HIP3"
    assert nxt["rails"]["HL_UNIVERSAL_PERP_HIP3"]["status"] == "RAIL_HALT"


def test_review_one_meter_reject_is_counted_not_a_trip_but_all_rejects_fail_closed(tmp_path):
    """A single ok=False fill record is counted and left out (as summarize_slippage_gap does), so max_consecutive_rejects stays the
    policy for rejects; a window in which no fill could be measured still fails closed."""
    rec = _reconciler(tmp_path, Calls())
    exp, _ = _book()
    rec.reconcile_boot(exp, now_ms=NOW)
    reject = record_fill_slippage(symbol="BTC", side="BUY", decision_mid=D("100000"), fill_px=D("100030"), qty=D("0.01"),
                                  modelled_slip_bp=D("2"), decision_ts_ms=NOW, fill_ts_ms=0, cloid="c", venue="hyperliquid")
    assert reject["ok"] is False
    fills = [_fill(i, "100000", "100030") for i in range(4)] + [reject]
    res = rec.evaluate_slippage_breaker("HL_UNIVERSAL_PERP_HIP3", fills, ["VENUE_ACCEPTED"], POLICY, now_ms=NOW + 10)
    assert res["tripped"] is False, res["reasons"]
    assert res["detail"]["fill_rejects"] == 1 and res["detail"]["mean_gap_bp"] == "1.000000"
    assert rec.opening_allowed("HL_UNIVERSAL_PERP_HIP3") == (True, "CLEAR")
    res2 = rec.evaluate_slippage_breaker("HL_UNIVERSAL_PERP_HIP3", [reject, reject], [], POLICY, now_ms=NOW + 20)
    assert res2["tripped"] is True and res2["reasons"] == ["SLIPPAGE_TELEMETRY_UNSOUND"]
    assert res2["detail"]["unsound_reason"] == "no_measurable_fill"
    assert rec.opening_allowed("HL_UNIVERSAL_PERP_HIP3")[0] is False


# ------------------------------------------------------------------------------------------------------------ contracts + scrubbing
@pytest.mark.parametrize("bad", [1.5, float("nan"), D("NaN"), D("Infinity"), "inf", True, "1_000", " 1", "1e999"])
def test_contracts_refuse_float_nan_inf_bool(bad):
    with pytest.raises(fr.ReconcileContractError):
        fr.ExpectedPosition(rail="HL_UNIVERSAL_PERP_HIP3", venue="hyperliquid", symbol="BTC", qty=bad, notional_usd=D("1"))
    with pytest.raises(fr.ReconcileContractError):
        fr.SlippageBreakerPolicy(max_avg_slip_bp=bad, max_single_fill_slip_bp=D("1"), max_consecutive_rejects=1)
    with pytest.raises(fr.ReconcileContractError):
        fr.DeltaPair(pair_id="p", legs=(("HL_UNIVERSAL_PERP_HIP3", "hyperliquid", "BTC"), ("CEX_MULTI_VENUE_PERP_SPOT", "binance", "X")),
                     max_net_delta_usd=bad)


def test_contracts_refuse_testnet_unknown_rail_and_bad_shapes(tmp_path):
    with pytest.raises(fr.ReconcileContractError):
        fr.LiveVenuePosition(rail="HL_UNIVERSAL_PERP_HIP3", venue="hyperliquid-testnet", symbol="BTC", qty=D(1), notional_usd=D(1))
    with pytest.raises(fr.ReconcileContractError):
        fr.LiveVenuePosition(rail="NOT_A_RAIL", venue="x", symbol="BTC", qty=D(1), notional_usd=D(1))
    with pytest.raises(fr.ReconcileContractError):                                     # notional sign must follow qty
        fr.LiveVenuePosition(rail="HL_UNIVERSAL_PERP_HIP3", venue="hyperliquid", symbol="BTC", qty=D(-1), notional_usd=D(1))
    with pytest.raises(fr.ReconcileContractError):
        fr.PendingOrderRecord(rail="HL_UNIVERSAL_PERP_HIP3", venue="hyperliquid", cloid="c", state="FILLED", created_ms=NOW)
    with pytest.raises(fr.ReconcileContractError):
        fr.PendingOrderRecord(rail="HL_UNIVERSAL_PERP_HIP3", venue="hyperliquid", cloid="c", state="UNKNOWN", created_ms=1.0)
    with pytest.raises(fr.ReconcileContractError):
        fr.FleetReconciler(tmp_path / "state" / "testnet")
    with pytest.raises(fr.ReconcileContractError):
        fr.Stage1PendingJournalCheck(tmp_path / "sandbox_paper")
    with pytest.raises(fr.ReconcileContractError):
        fr.FleetReconciler(tmp_path / "s").reconcile_boot([], now_ms=1.0)
    p = fr.ExpectedPosition(rail="HL_UNIVERSAL_PERP_HIP3", venue="hyperliquid", symbol="BTC", qty="1.25", notional_usd=125)
    assert p.qty == D("1.25") and isinstance(p.notional_usd, Decimal) and p.delta == D(125)


def test_scrub_redacts_secrets_and_masks_addresses():
    out = fr.scrub({"api_key": "k", "nested": {"private_key": "0x" + "1" * 64, "note": "Bearer abcdefghijklmnop",
                                                "who": "0x" + "a" * 40, "tx": "0x" + "b" * 64},
                    "amount": D("1.5"), "ok": True, "n": 3})
    assert out["api_key"] == "[REDACTED]" and out["nested"]["private_key"] == "[REDACTED]"
    assert out["nested"]["note"] == "[REDACTED]" and out["nested"]["tx"] == "[REDACTED]"
    assert out["nested"]["who"] == "0xaaaa...aaaa" and out["amount"] == "1.5" and out["ok"] is True
    with pytest.raises(fr.ReconcileContractError):
        fr.scrub({"x": 1.5})
    with pytest.raises(fr.ReconcileContractError):
        fr.scrub({"x": D("NaN")})
    sealed = fr.seal_receipt({"schema": fr.RECEIPT_SCHEMA, "module": fr.MODULE_ID, "secret": "s3cr3t"})
    assert sealed["secret"] == "[REDACTED]" and fr.verify_reconcile_receipt(sealed)["ok"] is True
