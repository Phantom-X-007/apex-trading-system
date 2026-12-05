"""Wave 41-E: Intafaced house-MM toxic-flow engine, 14-venue hedge routing, R1 margin yield, sealed desk snapshot.

Pure Lane A, offline, deterministic. Covers:
 1. Three-plane isolation fails closed (identical addresses, wrong modes, malformed ids, any customer-order input).
 2. Toxic-flow adaptive quoting: O2 cascade, O4 manipulation, H1 wash volume and 30 s markout widen or pull sides;
    exact-Decimal Avellaneda-Stoikov formula, tick grid, non-crossing, strict decimal inputs, determinism.
 3. Locked 2026-11-23 Intafaced fee economics (per million traded) and the immutable locked spec.
 4. 14-venue + 2-guard routing descriptor: Drift PERMANENTLY_BLOCKED, MT5 DEMO_ONLY, consistency with the go-live connector.
 5. Cross-venue hedge router: lowest all-in cost split, Center Book crossing, 80 % margin ceiling, depth, fee tier,
    Drift/MT5 hard block, conservation and property tests over random books.
 6. R1 idle-margin yield optimizer: >= 20 % instant-exit floor, depeg haircut gate, borrow hurdle, staleness, exact numbers.
 7. Sealed `apex.intafaced_mm_desk.v1` snapshot: zero floats, SHA-256 tamper rejection, read-only R1 state discovery.
"""
from __future__ import annotations

import ast
import copy
from decimal import Decimal
import json
from pathlib import Path
import random
from typing import Any, Dict, List

import pytest

from apex import multi_venue_golive_connector as mvc
from apex.desk import cross_venue_margin_rebalancer as cvmr
from apex.desk import intafaced_adapter as ia
from apex.desk import intafaced_mm_engine as mm
from apex.desk import margin_yield_optimizer as myo
from apex.rates import usd_rate_map as r1

REPO = Path(__file__).resolve().parents[1]
D = Decimal
APEX_ADDR = "apex-unified-mm-plane"
BUILDER_ADDR = "intafaced-standard-builder-plane"


# ------------------------------------------------------------------------------------------------ helpers
def _no_floats(obj: Any, path: str = "$") -> None:
    assert not isinstance(obj, float), f"float found at {path}"
    if isinstance(obj, dict):
        for k, v in obj.items():
            _no_floats(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _no_floats(v, f"{path}[{i}]")


def _strict_loads(text: str) -> Any:
    def _boom(tok: str) -> Any:
        raise AssertionError(f"float literal {tok} on the wire")

    return json.loads(text, parse_float=_boom, parse_constant=_boom)


def _quote(**over: Any) -> mm.AdaptiveMMQuote:
    kw: Dict[str, Any] = dict(
        symbol="BTC", mid="91500", sigma="55", inventory_units="0", max_inventory_units="5", gamma="0.01",
        kappa="0.065", tick_size="0.1",
    )
    kw.update(over)
    return mm.compute_adaptive_mm_quotes(**kw)


def _spread(q: mm.AdaptiveMMQuote) -> Decimal:
    assert q.bid is not None and q.ask is not None
    return q.ask - q.bid


T0 = 1_000_000
LEG_DEPTH = {"BTC": {"depth_usd": "500000"}, "ETH": {"depth_usd": "500000"}, "SOL": {"depth_usd": "500000"},
             "HYPE": {"depth_usd": "500000"}}


def _vs(venue: str, equity: str = "1000000", used: str = "100000", books: Any = None, **kw: Any) -> Dict[str, Any]:
    d: Dict[str, Any] = {"venue": venue, "equity_usd": equity, "used_margin_usd": used, "event_ts_ms": T0 - 1000,
                         "arrival_ts_ms": T0 - 900, "books": copy.deepcopy(LEG_DEPTH if books is None else books)}
    d.update(kw)
    return d


def _plan(delta: Dict[str, str], states: List[Dict[str, Any]], **kw: Any) -> Dict[str, Any]:
    return cvmr.plan_cross_venue_inventory_hedge(delta, states, decision_ts_ms=T0, **kw)


def _legs(plan: Dict[str, Any], asset: str) -> List[Dict[str, Any]]:
    return plan["assets"][asset]["legs"]


SAMPLE_R1 = r1.build_offline_sample_snapshot()


def _write_r1(dirpath: Path, doc: Dict[str, Any]) -> Path:
    path = dirpath / "usd_rate_map.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _reseal(snap: Dict[str, Any]) -> Dict[str, Any]:
    body = {k: v for k, v in snap.items() if k != "snapshot_sha256"}
    body["snapshot_sha256"] = mm._canon_sha256(body)
    return body


# ================================================================================================ 1. isolation
def test_isolation_passes_with_distinct_unified_and_standard_planes() -> None:
    ev = mm.verify_three_plane_isolation(APEX_ADDR, BUILDER_ADDR, apex_mode="unified", builder_mode="standard")
    # W65 R-101: the string guard passes but never certifies isolation (entity linkage is read only by Stage 2 C04)
    assert ev["isolated"] is False and ev["status"] == "NOT_CHECKED" and ev["distinct_planes"] == "NOT_CHECKED"
    assert ev["apex_receives_builder_fee"] == "NOT_CHECKED" and ev["apex_holds_customer_funds"] == "NOT_CHECKED"
    assert ev["customer_order_inputs"] == "NOT_CHECKED"                       # no payload was screened
    assert ev["checks"]["identifiers_distinct"] == "PASS" and ev["checks"]["venue_entity_linkage"] == "NOT_CHECKED"
    assert APEX_ADDR not in json.dumps(ev) and BUILDER_ADDR not in json.dumps(ev)  # identifiers are never echoed


@pytest.mark.parametrize("a,b", [
    (APEX_ADDR, APEX_ADDR),
    ("0x" + "ab" * 20, "0x" + "AB" * 20),       # same address, different case
    ("0x" + "cd" * 20, "cd" * 20),              # same address, 0x prefix stripped
    ("  plane-a  ", "PLANE-A"),
])
def test_isolation_rejects_identical_addresses(a: str, b: str) -> None:
    with pytest.raises(mm.ThreePlaneIsolationError, match="identical"):
        mm.verify_three_plane_isolation(a, b)


@pytest.mark.parametrize("apex_mode,builder_mode", [
    ("standard", "standard"),
    ("portfolio", "standard"),
    ("default", "standard"),
    ("unified", "unified"),
    ("unified", "portfolio"),
    ("", "standard"),
    ("unified", ""),
    (None, "standard"),
    ("unified", None),
])
def test_isolation_rejects_wrong_modes(apex_mode: Any, builder_mode: Any) -> None:
    with pytest.raises(mm.ThreePlaneIsolationError):
        mm.verify_three_plane_isolation(APEX_ADDR, BUILDER_ADDR, apex_mode, builder_mode)


@pytest.mark.parametrize("bad", ["", "   ", None, 7, "a b", "x" * 129, "drop;table"])
def test_isolation_rejects_malformed_addresses(bad: Any) -> None:
    with pytest.raises(mm.ThreePlaneIsolationError):
        mm.verify_three_plane_isolation(bad, BUILDER_ADDR)
    with pytest.raises(mm.ThreePlaneIsolationError):
        mm.verify_three_plane_isolation(APEX_ADDR, bad)


@pytest.mark.parametrize("payload", [
    {"customer_orders": []},
    {"book": {"nested": [{"customerId": "u1"}]}},
    {"flow": ["ok", {"end_user_fills": 1}]},
    {"note": "ingesting customer_order feed"},
    {"user_order_ids": [1, 2]},
    {"retail_order_flow": 3},
])
def test_isolation_rejects_any_customer_order_input(payload: Dict[str, Any]) -> None:
    with pytest.raises(mm.ThreePlaneIsolationError, match="customer-order"):
        mm.verify_three_plane_isolation(APEX_ADDR, BUILDER_ADDR, payload=payload)


def test_isolation_accepts_clean_payload_and_own_client_order_ids() -> None:
    # APEX's own idempotent client order ids are not customer orders.
    ev = mm.verify_three_plane_isolation(APEX_ADDR, BUILDER_ADDR, payload={"cloid": "ifx-0", "client_order_id": "x"})
    assert ev["isolated"] is False and ev["customer_order_inputs"] == 0          # screened, but not proof of isolation
    assert ev["checks"]["payload_key_allowlist"] == "PASS" and ev["checks"]["payload_value_provenance"] == "NOT_CHECKED"


@pytest.mark.parametrize("bad_key", ["customer_orders", "customerId", "end_user_fill", "user_order", "retail_order_flow"])
def test_hedge_router_rejects_customer_order_fields(bad_key: str) -> None:
    states = [_vs("hyperliquid")]
    with pytest.raises(ValueError, match="customer-order"):
        _plan({"BTC": "1000"}, states, center_book_opposite_delta_usd={bad_key: "5"})
    with pytest.raises(ValueError, match="customer-order"):
        _plan({bad_key: "1000"}, states)
    dirty = _vs("hyperliquid")
    dirty[bad_key] = [1]
    with pytest.raises(ValueError, match="customer-order"):
        _plan({"BTC": "1000"}, [dirty])


# ================================================================================================ 2. toxic-flow quoting
def test_calm_quote_matches_exact_decimal_avellaneda_stoikov_formula() -> None:
    q = _quote()
    gamma, sigma, kappa, tau = D("0.01"), D("55"), D("0.065"), D("1")
    as_half = gamma * sigma * sigma * tau / 2 + (1 / gamma) * (1 + gamma / kappa).ln()
    assert q.reservation == D("91500")          # flat inventory: reservation == mid
    assert abs(q.as_half_spread - as_half) < D("1e-20")
    fee_px = D("1.5") / 10000 * D("91500")
    min_half = max(D("0.1"), D("2") / 10000 * D("91500"))
    half = max(min_half, as_half + fee_px)
    assert q.bid is not None and q.ask is not None
    assert q.bid == (((D("91500") - half) / D("0.1")).to_integral_value(rounding="ROUND_FLOOR")) * D("0.1")
    assert q.ask == (((D("91500") + half) / D("0.1")).to_integral_value(rounding="ROUND_CEILING")) * D("0.1")
    assert q.action is mm.AdaptiveAction.NONE and q.triggers == () and q.pulled_sides == ()
    assert q.bid < q.reservation < q.ask


def test_inventory_skew_lowers_both_quotes_when_long_and_raises_when_short() -> None:
    flat, long_, short_ = _quote(), _quote(inventory_units="2"), _quote(inventory_units="-2")
    assert long_.reservation < flat.reservation < short_.reservation
    assert long_.bid < flat.bid and long_.ask <= flat.ask
    assert short_.bid >= flat.bid and short_.ask > flat.ask


def test_quotes_sit_on_tick_grid_and_never_cross_a_supplied_book() -> None:
    q = _quote(best_bid="91499.9", best_ask="91500.1", o2_cascade_pressure="0.6")
    assert q.bid is not None and q.ask is not None
    assert (q.bid / D("0.1")) % 1 == 0 and (q.ask / D("0.1")) % 1 == 0
    assert q.bid <= D("91500.0") and q.ask >= D("91500.0")  # best_ask - 1 tick, best_bid + 1 tick
    assert q.bid < q.ask


def test_o2_cascade_widens_then_pulls_the_run_over_side() -> None:
    base = _quote()
    widened = _quote(o2_cascade_pressure="0.60")
    assert widened.action is mm.AdaptiveAction.WIDEN and "O2_CASCADE_WIDEN" in widened.triggers
    assert widened.bid_widen_multiplier == D("2.2") and widened.ask_widen_multiplier == D("2.2")  # 1 + 2 * 0.6
    assert _spread(widened) > _spread(base)
    assert widened.bid < base.bid and widened.ask > base.ask
    below = _quote(o2_cascade_pressure="0.49")
    assert below.action is mm.AdaptiveAction.NONE and below.triggers == ()

    down = _quote(o2_cascade_pressure="0.90", o2_cascade_direction="DOWN")
    assert down.action is mm.AdaptiveAction.PULL_BID and down.bid is None and down.ask is not None
    assert down.pulled_sides == ("BID",) and "O2_CASCADE_PULL" in down.triggers
    up = _quote(o2_cascade_pressure="0.90", o2_cascade_direction="up")
    assert up.action is mm.AdaptiveAction.PULL_ASK and up.ask is None and up.bid is not None
    long_unknown = _quote(o2_cascade_pressure="0.90", inventory_units="1")
    assert long_unknown.action is mm.AdaptiveAction.PULL_BID
    short_unknown = _quote(o2_cascade_pressure="0.90", inventory_units="-1")
    assert short_unknown.action is mm.AdaptiveAction.PULL_ASK
    flat_unknown = _quote(o2_cascade_pressure="0.90")
    assert flat_unknown.action is mm.AdaptiveAction.PULL_BOTH and flat_unknown.bid is None and flat_unknown.ask is None


def test_o4_manipulation_widens_reduces_only_or_pulls() -> None:
    base = _quote(inventory_units="1")
    watch = _quote(inventory_units="1", o4_manipulation_alert="WATCH")
    assert watch.action is mm.AdaptiveAction.WIDEN and watch.bid_widen_multiplier == D("1.5")
    assert _spread(watch) > _spread(base)

    alert = _quote(inventory_units="1", o4_manipulation_alert=True, lot_size="0.001", quote_notional_usd="500000")
    assert alert.action is mm.AdaptiveAction.REDUCE_ONLY_SKEW and alert.reduce_only is True
    assert alert.bid is None and alert.ask is not None            # long: only the reducing (ask) side is quoted
    assert alert.ask_qty is not None and alert.ask_qty <= D("1")  # never sells through flat
    assert alert.bid_widen_multiplier == D("2.5")
    assert alert.reservation < base.reservation                   # extra skew toward flat

    alert_short = _quote(inventory_units="-1", o4_manipulation_alert="ALERT")
    assert alert_short.ask is None and alert_short.bid is not None and alert_short.action is mm.AdaptiveAction.REDUCE_ONLY_SKEW

    assert _quote(o4_manipulation_alert="ALERT").action is mm.AdaptiveAction.PULL_BOTH  # flat: nothing to reduce
    crit = _quote(inventory_units="1", o4_manipulation_alert="CRITICAL")
    assert crit.action is mm.AdaptiveAction.PULL_BOTH and crit.bid is None and crit.ask is None
    with pytest.raises(ValueError):
        _quote(o4_manipulation_alert="MAYBE")


def test_h1_wash_volume_widens_then_pulls_both_sides() -> None:
    base = _quote()
    low = _quote(h1_wash_volume_score="0.39")
    assert low.action is mm.AdaptiveAction.NONE
    mid = _quote(h1_wash_volume_score="0.50")
    assert mid.action is mm.AdaptiveAction.WIDEN and mid.bid_widen_multiplier == D("2.5")  # 1 + 3 * 0.5
    assert "H1_WASH_WIDEN" in mid.triggers and _spread(mid) > _spread(base)
    hi = _quote(h1_wash_volume_score="0.85")
    assert hi.action is mm.AdaptiveAction.PULL_BOTH and hi.bid is None and hi.ask is None
    assert "H1_WASH_PULL" in hi.triggers


def test_markout_minus_6bp_widens_and_deeper_markout_pulls() -> None:
    base = _quote()
    ok = _quote(markout_30s_bp="-4.99")
    assert ok.action is mm.AdaptiveAction.NONE and ok.bid == base.bid and ok.ask == base.ask
    tox = _quote(markout_30s_bp="-6")
    assert tox.action is mm.AdaptiveAction.WIDEN and "MARKOUT_30S_TOXIC" in tox.triggers
    assert tox.bid_widen_multiplier == D("1.2") and tox.ask_widen_multiplier == D("1.2")  # 1 + (-5 - -6)/5
    assert _spread(tox) > _spread(base) and tox.bid < base.bid and tox.ask > base.ask
    worse = _quote(markout_30s_bp="-10")
    assert worse.bid_widen_multiplier == D("2") and _spread(worse) > _spread(tox)
    assert _quote(markout_30s_bp="3").action is mm.AdaptiveAction.NONE  # favourable markout never widens
    severe = _quote(markout_30s_bp="-15")
    assert severe.action is mm.AdaptiveAction.PULL_BOTH and severe.bid is None and severe.ask is None
    one_side = _quote(bid_markout_30s_bp="-16")
    assert one_side.action is mm.AdaptiveAction.PULL_BID and one_side.ask is not None
    assert one_side.ask == base.ask
    per_side = _quote(bid_markout_30s_bp="-6")
    assert per_side.bid_widen_multiplier == D("1.2") and per_side.ask_widen_multiplier == D("1")
    assert per_side.ask == base.ask and per_side.bid < base.bid


def test_widen_multiplier_is_capped_and_stacking_is_monotonic() -> None:
    q = _quote(o2_cascade_pressure="0.79", h1_wash_volume_score="0.79", o4_manipulation_alert="WATCH", markout_30s_bp="-14")
    assert q.bid_widen_multiplier == mm.MAX_WIDEN_MULTIPLIER == D("8")
    spreads = [_spread(_quote(o2_cascade_pressure=p)) for p in ("0.50", "0.60", "0.70", "0.79")]
    assert spreads == sorted(spreads) and len(set(spreads)) > 1


def test_inventory_cap_pulls_the_increasing_side_as_reduce_only() -> None:
    long_cap = _quote(inventory_units="5")
    assert long_cap.action is mm.AdaptiveAction.REDUCE_ONLY_SKEW and long_cap.bid is None and long_cap.ask is not None
    assert "INVENTORY_CAP_LONG" in long_cap.triggers
    short_cap = _quote(inventory_units="-7")
    assert short_cap.ask is None and short_cap.bid is not None and "INVENTORY_CAP_SHORT" in short_cap.triggers


def test_invalid_or_crossed_book_fails_closed() -> None:
    q = _quote(best_bid="91500.2", best_ask="91500.1")
    assert q.action is mm.AdaptiveAction.PULL_BOTH and "INVALID_OR_CROSSED_BOOK" in q.triggers
    assert q.bid is None and q.ask is None
    assert _quote(best_bid="-1").action is mm.AdaptiveAction.PULL_BOTH


@pytest.mark.parametrize("field,value", [
    ("mid", 91500.5), ("mid", "NaN"), ("mid", "Infinity"), ("mid", True), ("mid", None), ("mid", "0"), ("mid", "-1"),
    ("sigma", "-0.1"), ("sigma", 1.5), ("gamma", "0"), ("kappa", "0"), ("tau", "0"), ("tick_size", "0"),
    ("max_inventory_units", "0"), ("inventory_units", float("inf")), ("o2_cascade_pressure", "1.01"),
    ("o2_cascade_pressure", "-0.1"), ("h1_wash_volume_score", "2"), ("markout_30s_bp", "NaN"), ("markout_30s_bp", 1.0),
    ("min_half_spread_bp", "-1"), ("maker_fee_bp", "NaN"),
])
def test_quotes_reject_non_exact_or_out_of_range_inputs(field: str, value: Any) -> None:
    with pytest.raises(ValueError):
        _quote(**{field: value})


def test_unknown_cascade_direction_and_blank_symbol_rejected() -> None:
    with pytest.raises(ValueError):
        _quote(o2_cascade_direction="SIDEWAYS")
    with pytest.raises(ValueError):
        _quote(symbol="  ")


def test_adaptive_quote_is_deterministic_float_free_and_json_safe() -> None:
    kw = dict(inventory_units="1.5", o2_cascade_pressure="0.6", markout_30s_bp="-6", lot_size="0.001",
              quote_notional_usd="10000")
    a, b = _quote(**kw).to_wire(), _quote(**kw).to_wire()
    assert a == b
    _no_floats(a)
    text = json.dumps(a, allow_nan=False, sort_keys=True)
    assert _strict_loads(text) == a
    assert a["order_path"] == "paper" and a["live_order_capable"] is False


def test_quote_order_size_floors_to_lot_and_respects_reduce_only_cap() -> None:
    q = _quote(lot_size="0.001", quote_notional_usd="10000")
    assert q.bid_qty == (D("10000") / q.bid / D("0.001")).to_integral_value(rounding="ROUND_FLOOR") * D("0.001")
    assert (q.ask_qty / D("0.001")) % 1 == 0
    assert _quote(lot_size="0.001").bid_qty is None  # no notional -> no size


# ================================================================================================ 3. fee economics + locked spec
def test_fee_economics_per_million_exact_numbers() -> None:
    e = mm.model_intafaced_fee_economics(half_spread_bp="3.5", markout_30s_bp="-6", maker_fee_bp="1.5")
    assert e["traded_notional_usd"] == "1000000"
    assert e["gross_spread_capture_usd"] == "350" and e["maker_fee_usd"] == "150"
    assert e["adverse_selection_pnl_usd"] == "-600" and e["net_pnl_usd"] == "-400"
    assert e["net_edge_bp"] == "-4" and e["profitable"] is False
    assert e["breakeven_half_spread_bp"] == "7.5"
    assert e["rebate_net_of_adverse_selection_usd"] == "-750"
    assert e["locked_fee_schedule"]["builder_fee_bp"] == "2.5"
    assert e["locked_fee_schedule"]["all_in_taker_bp"] == "7"
    assert e["locked_fee_schedule"]["builder_fee_accrues_to_apex"] is False
    assert e["apex_taker_flatten_cost_bp"] == "4.5"       # venue component only: APEX never pays a builder fee
    assert e["builder_fee_excluded_from_apex_pnl_usd"] == "250"
    assert e["fee_schedule_verified"] is False
    _no_floats(e)


def test_fee_economics_maker_rebate_and_spot_schedule() -> None:
    e = mm.model_intafaced_fee_economics(half_spread_bp="2", markout_30s_bp="-1", maker_fee_bp="-0.5")
    assert e["maker_fee_usd"] == "-50" and e["maker_rebate_usd"] == "50"
    assert e["rebate_net_of_adverse_selection_usd"] == "-50"          # +50 rebate, -100 markout
    assert D(e["net_pnl_usd"]) == D("200") + D("50") - D("100")           # spread + rebate - adverse selection
    spot = mm.model_intafaced_fee_economics(half_spread_bp="6", markout_30s_bp="0", market_type="spot",
                                            traded_notional_usd="2500000")
    assert spot["locked_fee_schedule"]["builder_fee_bp"] == "10"
    assert spot["locked_fee_schedule"]["all_in_taker_bp"] is None and spot["apex_taker_flatten_cost_bp"] is None
    assert spot["builder_fee_excluded_from_apex_pnl_usd"] == "2500"
    assert D(spot["gross_spread_capture_usd"]) == D("1500")
    with pytest.raises(ValueError):
        mm.model_intafaced_fee_economics(half_spread_bp="1", markout_30s_bp="0", market_type="option")
    with pytest.raises(ValueError):
        mm.model_intafaced_fee_economics(half_spread_bp=1.0, markout_30s_bp="0")


def test_locked_spec_exact_constants() -> None:
    s = ia.INTAFACED_LOCKED_SPEC
    assert s["perp_builder_fee_frac"] == D("0.00025") and s["perp_builder_fee_bp"] == D("2.5")
    assert s["all_in_taker_frac"] == D("0.00070") and s["all_in_taker_bp"] == D("7.0")
    assert s["spot_builder_fee_frac"] == D("0.0010") and s["spot_builder_fee_bp"] == D("10")
    assert s["default_slippage_frac"] == D("0.02")
    assert s["stop_loss_slippage_frac"] == D("0.10") and s["stop_loss_reduce_only"] is True
    assert s["one_click_cap_usd"] == D("10000")
    assert s["margin_warning_frac"] == D("0.80")
    assert s["transfer_card_fx_markup_frac"] == D("0")
    assert dict(s["referral_share_frac"]) == {"tier_1": D("0.20"), "tier_2": D("0.10")}
    assert s["referral_lifetime_volume_capped"] is True
    assert s["copy_trading_v1_scope"] == "TRADING_FEE_SHARE_ONLY"
    assert s["apex_account_mode"] == "unified" and s["builder_address_mode"] == "standard"
    assert s["builder_fee_accrues_to_apex"] is False and s["apex_reads_customer_orders"] is False
    assert s["apex_holds_customer_funds"] is False
    assert s["perp_builder_fee_bp"] + s["venue_taker_component_bp"] == s["all_in_taker_bp"]
    for frac, bp in (("perp_builder_fee_frac", "perp_builder_fee_bp"), ("all_in_taker_frac", "all_in_taker_bp"),
                     ("spot_builder_fee_frac", "spot_builder_fee_bp")):
        assert s[frac] * 10000 == s[bp]


def test_locked_spec_is_immutable_float_free_and_pinned() -> None:
    with pytest.raises(TypeError):
        ia.INTAFACED_LOCKED_SPEC["default_slippage_frac"] = D("0.5")  # type: ignore[index]
    with pytest.raises(TypeError):
        ia.INTAFACED_LOCKED_SPEC["referral_share_frac"]["tier_1"] = D("0.5")  # type: ignore[index]
    wire = ia.intafaced_locked_spec_wire()
    _no_floats(wire)
    assert wire["default_slippage_frac"] == "0.02" and wire["one_click_cap_usd"] == "10000"
    assert wire["schema"] == ia.LOCKED_SPEC_SCHEMA
    assert ia.INTAFACED_LOCKED_SPEC_SHA256 == mm._canon_sha256(wire)
    # Drift alarm: changing any locked value changes this digest and must be a deliberate, owner-approved edit.
    assert ia.INTAFACED_LOCKED_SPEC_SHA256 == "bbe9927b14a39876678215579fb8251671cf91f15691a3cf631edb301c56ae1d"


# ================================================================================================ 4. 14-venue routing
def test_routing_descriptor_has_14_active_venues_and_2_guards() -> None:
    desc = ia.build_hedge_routing_descriptor()
    assert desc["active_venue_count"] == 14 and desc["guard_count"] == 2
    assert desc["drift_status"] == "PERMANENTLY_BLOCKED" and desc["mt5_status"] == "DEMO_ONLY"
    by_id = {v["venue_id"]: v for v in desc["venues"]}
    assert by_id["drift"]["route_status"] == "PERMANENTLY_BLOCKED" and by_id["drift"]["hedge_candidate"] is False
    assert by_id["icmarkets_mt5"]["route_status"] == "DEMO_ONLY" and by_id["icmarkets_mt5"]["hedge_candidate"] is False
    assert all(v["live_order_capable"] is False for v in desc["venues"])
    cands = [vid for vid, v in by_id.items() if v["hedge_candidate"]]
    assert sorted(cands) == sorted(["hyperliquid", "bybit_v5", "okx_v5", "binance_usdm", "coinbase_adv"])
    assert all(by_id[c]["margin_ceiling_frac"] == "0.8" for c in cands)
    assert desc["routing_sha256"] == ia.HEDGE_ROUTING_SHA256
    _no_floats(desc)


def test_routing_roster_matches_the_go_live_connector() -> None:
    desc = ia.build_hedge_routing_descriptor()
    mine = {v["venue_id"]: v["route_status"] for v in desc["venues"]}
    assert set(mine) == set(mvc.VENUES)
    for vid, status in mine.items():
        theirs = mvc.VENUES[vid]["status"]
        if vid == "drift":
            assert theirs == "HARD_BLOCKED" and status == "PERMANENTLY_BLOCKED"
        elif vid == "icmarkets_mt5":
            # Wave 53/57: the go-live connector lists MT5 as LIVE_AUTHORIZED_DISARMED (APEX's own book); it is still never an
            # Intafaced hedge route, which stays DEMO_ONLY with hedging refused
            assert theirs == mvc.LIVE_AUTHORIZED_DISARMED and status == "DEMO_ONLY"
            assert ia.resolve_hedge_route(vid)["hedge_allowed"] is False
        else:
            assert theirs == "ACTIVE" and status == "ACTIVE"
    assert tuple(mvc.GUARD_VENUES) == ("drift", "icmarkets_mt5")


@pytest.mark.parametrize("name", ["drift", "Drift", "DRIFT-PERP", "Drift Protocol", "drift_v2", "solana/drift", " drift "])
def test_every_drift_spelling_is_permanently_blocked(name: str) -> None:
    res = ia.resolve_hedge_route(name)
    assert res["status"] == "PERMANENTLY_BLOCKED" and res["hedge_allowed"] is False
    with pytest.raises(ia.HedgeRouteRefused):
        ia.assert_hedge_route_allowed(name)
    assert cvmr.classify_hedge_venue(name) == ("drift", "PERMANENTLY_BLOCKED")


@pytest.mark.parametrize("name", ["icmarkets_mt5", "IC Markets MT5", "mt5", "MetaTrader 5", "ic_markets"])
def test_every_mt5_spelling_is_demo_only(name: str) -> None:
    assert ia.resolve_hedge_route(name)["status"] == "DEMO_ONLY"
    assert ia.resolve_hedge_route(name)["hedge_allowed"] is False
    assert cvmr.classify_hedge_venue(name) == ("icmarkets_mt5", "DEMO_ONLY")
    with pytest.raises(ia.HedgeRouteRefused):
        ia.assert_hedge_route_allowed(name)


def test_route_resolution_aliases_self_unknown_and_non_candidates() -> None:
    for alias, canonical in (("hl", "hyperliquid"), ("Bybit", "bybit_v5"), ("OKX", "okx_v5"), ("binance", "binance_usdm"),
                             ("coinbase", "coinbase_adv"), ("Coinbase International", "coinbase_adv")):
        assert ia.assert_hedge_route_allowed(alias) == canonical
    assert ia.resolve_hedge_route("intafaced")["status"] == "SELF_VENUE"
    assert ia.resolve_hedge_route("some_new_dex")["status"] == "UNKNOWN_VENUE"
    assert ia.resolve_hedge_route("deribit")["hedge_allowed"] is False   # perp venue, but not a router candidate
    for bad in ("", "   ", None, 5):
        with pytest.raises(ia.HedgeRouteRefused):
            ia.resolve_hedge_route(bad)
    assert cvmr.classify_hedge_venue("deribit") == ("deribit", "NOT_A_HEDGE_CANDIDATE")
    assert cvmr.classify_hedge_venue("intafaced") == ("intafaced", "SELF_VENUE")
    assert cvmr.classify_hedge_venue("mystery")[1] == "UNKNOWN_VENUE"


def test_router_and_adapter_candidate_sets_agree() -> None:
    mapped = {cvmr._HEDGE_VENUE_ALIASES[k] for k in cvmr._HEDGE_VENUE_ALIASES}
    assert set(cvmr.HEDGE_CANDIDATE_VENUES) == mapped
    for v in cvmr.HEDGE_CANDIDATE_VENUES:
        assert ia.resolve_hedge_route(v)["hedge_allowed"] is True


# ================================================================================================ 5. hedge router
def test_lowest_all_in_cost_split_exact() -> None:
    states = [
        _vs("hyperliquid", books={"BTC": {"depth_usd": "300000"}}),   # 4.5 + 1.5 + 2.0 = 8.0 bp
        _vs("okx", books={"BTC": {"depth_usd": "150000"}}),           # 5.0 + 1.5 + 2.0 = 8.5 bp
        _vs("bybit", books={"BTC": {"depth_usd": "500000"}}),         # 5.5 + 1.5 + 2.0 = 9.0 bp
        _vs("coinbase", books={"BTC": {"depth_usd": "500000"}}),      # 4.0 + 2.0 + 3.0 = 9.0 bp
    ]
    plan = _plan({"BTC": "600000"}, states)
    legs = _legs(plan, "BTC")
    assert [(l["venue"], l["notional_usd"], l["all_in_bp"]) for l in legs] == [
        ("hyperliquid", "300000.00", "8.0000"), ("okx", "150000.00", "8.5000"), ("bybit", "150000.00", "9.0000"),
    ]
    assert all(l["side"] == "SELL" for l in legs)                   # long inventory is hedged by selling
    assert D(plan["assets"]["BTC"]["total_cost_usd"]) == D("240.00") + D("127.50") + D("135.00")
    assert plan["assets"]["BTC"]["status"] == "FULLY_HEDGED" and plan["assets"]["BTC"]["unhedged_usd"] == "0.00"
    assert plan["assets"]["BTC"]["blended_all_in_bp"] == "8.3750"   # 502.50 / 600,000 * 10,000
    assert plan["totals"]["all_conserved"] is True and plan["totals"]["leg_count"] == 3
    assert plan["recommended_mm_action"] == "NONE"
    assert plan["paper_shadow_only"] is True and plan["live_order_capable"] is False and plan["orders_submitted"] == 0
    assert all(l["executed"] is False and l["advisory_only"] is True and l["approval_required"] is True for l in legs)


def test_short_inventory_is_hedged_by_buying() -> None:
    plan = _plan({"ETH": "-50000"}, [_vs("hyperliquid")])
    assert plan["assets"]["ETH"]["hedge_side"] == "BUY" and _legs(plan, "ETH")[0]["side"] == "BUY"


def test_fee_tier_changes_the_ranking() -> None:
    base = [_vs("hyperliquid"), _vs("binance")]
    p1 = _plan({"BTC": "100000"}, base)
    assert _legs(p1, "BTC")[0]["venue"] == "binance"                  # 8.0 bp ties 8.0 bp; venue name breaks the tie
    cheaper = [_vs("hyperliquid", taker_bp="1.0", fee_tier="vip-test"), _vs("binance")]
    p2 = _plan({"BTC": "100000"}, cheaper)
    leg = _legs(p2, "BTC")[0]
    assert leg["venue"] == "hyperliquid" and leg["fee_bp"] == "1.0000" and leg["fee_tier"] == "vip-test"
    assert leg["all_in_bp"] == "4.5000"
    pricier = [_vs("hyperliquid", taker_bp="9.0"), _vs("binance")]
    assert _legs(_plan({"BTC": "100000"}, pricier), "BTC")[0]["venue"] == "binance"
    assert p2["fee_schedule_verified"] is False


def test_book_overrides_for_spread_and_slippage_are_used() -> None:
    wide = {"BTC": {"depth_usd": "500000", "half_spread_bp": "6", "slippage_bp": "5"}}
    plan = _plan({"BTC": "100000"}, [_vs("hyperliquid", books=wide), _vs("bybit")])
    assert _legs(plan, "BTC")[0]["venue"] == "bybit"                  # 9.0 bp beats 4.5 + 6 + 5 = 15.5 bp


def test_depth_caps_each_venue_and_overflow_is_unhedged_with_reduce_only_skew() -> None:
    plan = _plan({"BTC": "400000"}, [_vs("hyperliquid", books={"BTC": {"depth_usd": "100000"}}),
                                     _vs("okx", books={"BTC": {"depth_usd": "50000"}})])
    a = plan["assets"]["BTC"]
    assert [l["notional_usd"] for l in a["legs"]] == ["100000.00", "50000.00"]
    assert a["status"] == "PARTIAL_HEDGE" and a["unhedged_usd"] == "250000.00" and a["conservation_ok"] is True
    assert plan["recommended_mm_action"] == "REDUCE_ONLY_SKEW" and plan["totals"]["unhedged_usd"] == "250000.00"
    none = _plan({"BTC": "400000"}, [])
    assert none["assets"]["BTC"]["status"] == "NO_CAPACITY" and none["recommended_mm_action"] == "REDUCE_ONLY_SKEW"


def test_center_book_crossing_saves_cost_and_consumes_no_depth_or_margin() -> None:
    states = [_vs("hyperliquid", books={"BTC": {"depth_usd": "100000"}})]
    without = _plan({"BTC": "250000"}, states)
    assert without["assets"]["BTC"]["unhedged_usd"] == "150000.00"
    crossed = _plan({"BTC": "250000"}, states, center_book_opposite_delta_usd={"BTC": "150000"})
    a = crossed["assets"]["BTC"]
    assert a["internal_cross_usd"] == "150000.00" and a["external_hedged_usd"] == "100000.00"
    assert a["unhedged_usd"] == "0.00" and a["status"] == "FULLY_HEDGED"
    assert a["center_book_savings_usd"] == "120.00"                   # 150,000 * 8.0 bp avoided
    assert crossed["totals"]["center_book_savings_usd"] == "120.00"
    assert crossed["venues"]["hyperliquid"]["post_hedge_margin_utilization"] == "0.110000"  # only 100k external * 10 %
    over = _plan({"BTC": "100000"}, states, center_book_opposite_delta_usd={"BTC": "900000"})
    assert over["assets"]["BTC"]["internal_cross_usd"] == "100000.00" and over["assets"]["BTC"]["legs"] == []
    assert over["assets"]["BTC"]["external_hedged_usd"] == "0.00"
    priced = _plan({"BTC": "250000"}, states, center_book_opposite_delta_usd={"BTC": "150000"},
                   config=cvmr.HedgeRouterConfig(center_book_cross_cost_bp="1"))
    assert priced["assets"]["BTC"]["center_book_savings_usd"] == "105.00"   # 150,000 * (8.0 - 1.0) bp
    with pytest.raises(ValueError):
        _plan({"BTC": "1"}, states, center_book_opposite_delta_usd={"BTC": "-5"})


def test_drift_is_hard_blocked_even_when_it_is_the_cheapest_and_deepest_route() -> None:
    drift_books = {"BTC": {"depth_usd": "999999999", "half_spread_bp": "0", "slippage_bp": "0"}}
    for name in ("drift", "Drift Protocol", "DRIFT-PERP", "solana/drift"):
        states = [_vs(name, equity="999999999", used="0", books=drift_books, taker_bp="0"), _vs("hyperliquid")]
        plan = _plan({"BTC": "100000"}, states)
        assert {l["venue"] for l in _legs(plan, "BTC")} == {"hyperliquid"}
        assert plan["blocked_venues"] == [{"venue": "drift", "status": "PERMANENTLY_BLOCKED"}]
        assert "drift" not in plan["venues"]
    only_drift = _plan({"BTC": "100000"}, [_vs("drift", books=drift_books)])
    assert only_drift["assets"]["BTC"]["legs"] == [] and only_drift["assets"]["BTC"]["status"] == "NO_CAPACITY"


def test_mt5_self_unknown_and_non_candidate_venues_are_never_routed() -> None:
    states = [_vs("icmarkets_mt5"), _vs("IC Markets MT5"), _vs("intafaced"), _vs("deribit"), _vs("mystery_dex"),
              _vs("bybit")]
    plan = _plan({"BTC": "100000"}, states)
    assert {l["venue"] for l in _legs(plan, "BTC")} == {"bybit"}
    got = {(b["venue"], b["status"]) for b in plan["blocked_venues"]}
    assert got == {("icmarkets_mt5", "DEMO_ONLY"), ("intafaced", "SELF_VENUE"), ("deribit", "NOT_A_HEDGE_CANDIDATE"),
                   ("mystery_dex", "UNKNOWN_VENUE")}


def test_eighty_percent_margin_ceiling_is_enforced_exactly() -> None:
    # equity 1,000,000, used 790,000 -> room 10,000 of margin -> 100,000 notional at 10 % IMR, ending at exactly 0.80
    plan = _plan({"BTC": "500000"}, [_vs("binance", used="790000", books={"BTC": {"depth_usd": "900000"}}),
                                     _vs("bybit", books={"BTC": {"depth_usd": "900000"}})])
    legs = {l["venue"]: l for l in _legs(plan, "BTC")}
    assert legs["binance"]["notional_usd"] == "100000.00" and legs["binance"]["post_leg_margin_utilization"] == "0.800000"
    assert plan["venues"]["binance"]["post_hedge_margin_utilization"] == "0.800000"
    assert plan["venues"]["binance"]["within_margin_ceiling"] is True
    assert legs["bybit"]["notional_usd"] == "400000.00"
    # already at / past the ceiling -> excluded, and the cost-optimal venue gets nothing
    full = _plan({"BTC": "50000"}, [_vs("binance", used="800000"), _vs("okx", used="850000"), _vs("bybit")])
    assert {l["venue"] for l in _legs(full, "BTC")} == {"bybit"}
    assert full["venues"]["binance"]["status"] == "MARGIN_CEILING_80PCT"
    assert full["venues"]["okx"]["status"] == "MARGIN_CEILING_80PCT"
    assert full["venues"]["okx"]["post_hedge_margin_utilization"] == "0.850000"   # untouched, never "improved"
    assert full["margin_ceiling_frac"] == "0.8"


def test_margin_ceiling_cannot_be_raised_and_can_be_tightened() -> None:
    with pytest.raises(ValueError):
        cvmr.HedgeRouterConfig(margin_ceiling="0.81")
    with pytest.raises(ValueError):
        cvmr.HedgeRouterConfig(margin_ceiling="0")
    with pytest.raises(ValueError):
        cvmr.HedgeRouterConfig(max_venue_share="1.5")
    with pytest.raises(ValueError):
        cvmr.HedgeRouterConfig(min_order_usd="-1")
    with pytest.raises(ValueError):
        cvmr.HedgeRouterConfig(max_staleness_ms=True)  # type: ignore[arg-type]
    tight = cvmr.HedgeRouterConfig(margin_ceiling="0.50")
    plan = _plan({"BTC": "9999999"}, [_vs("okx", used="100000", books={"BTC": {"depth_usd": "99999999"}})], config=tight)
    assert plan["venues"]["okx"]["post_hedge_margin_utilization"] == "0.500000"
    assert _legs(plan, "BTC")[0]["notional_usd"] == "4000000.00"       # (0.5*1,000,000 - 100,000) / 0.10


def test_margin_is_carried_across_assets_and_largest_risk_gets_it_first() -> None:
    books = {"BTC": {"depth_usd": "9000000"}, "ETH": {"depth_usd": "9000000"}}
    states = [_vs("hyperliquid", used="700000", books=books)]          # room for 1,000,000 notional in total
    plan = _plan({"ETH": "-300000", "BTC": "800000"}, states)
    assert _legs(plan, "BTC")[0]["notional_usd"] == "800000.00"        # larger |delta| routed first
    assert _legs(plan, "ETH")[0]["notional_usd"] == "200000.00"        # only 200k of room left
    assert plan["assets"]["ETH"]["status"] == "PARTIAL_HEDGE" and plan["assets"]["ETH"]["unhedged_usd"] == "100000.00"
    assert plan["venues"]["hyperliquid"]["post_hedge_margin_utilization"] == "0.800000"
    assert list(plan["assets"]) == ["BTC", "ETH"]


def test_max_venue_share_spreads_the_hedge() -> None:
    cfg = cvmr.HedgeRouterConfig(max_venue_share="0.40")
    plan = _plan({"BTC": "100000"}, [_vs("hyperliquid"), _vs("binance"), _vs("okx"), _vs("bybit")], config=cfg)
    assert [l["notional_usd"] for l in _legs(plan, "BTC")] == ["40000.00", "40000.00", "20000.00"]
    assert all(D(l["notional_usd"]) <= D("40000") for l in _legs(plan, "BTC"))


def test_dust_below_min_order_is_not_routed() -> None:
    plan = _plan({"BTC": "9.99"}, [_vs("hyperliquid")])
    assert plan["assets"]["BTC"]["legs"] == [] and plan["assets"]["BTC"]["unhedged_usd"] == "9.99"
    ok = _plan({"BTC": "10.00"}, [_vs("hyperliquid")])
    assert _legs(ok, "BTC")[0]["notional_usd"] == "10.00"
    band = _plan({"BTC": "5000"}, [_vs("hyperliquid")], config=cvmr.HedgeRouterConfig(hedge_band_usd="5000"))
    assert band["assets"]["BTC"]["status"] == "NO_HEDGE_REQUIRED" and band["totals"]["leg_count"] == 0
    flat = _plan({"BTC": "0"}, [_vs("hyperliquid")])
    assert flat["assets"]["BTC"]["status"] == "NO_HEDGE_REQUIRED" and flat["assets"]["BTC"]["hedge_side"] == "NONE"


@pytest.mark.parametrize("mutate,note", [
    (lambda s: s.update(event_ts_ms=T0 - 31_000, arrival_ts_ms=T0 - 30_900), "stale"),
    (lambda s: s.update(event_ts_ms=T0 + 1, arrival_ts_ms=T0 + 2), "future"),
    (lambda s: s.update(arrival_ts_ms=T0 - 2000), "inverted clock"),
    (lambda s: s.update(equity_usd="NaN"), "nan equity"),
    (lambda s: s.update(equity_usd="-5"), "negative equity"),
    (lambda s: s.update(used_margin_usd="-1"), "negative margin"),
    (lambda s: s.update(equity_usd=True), "bool equity"),
    (lambda s: s.update(initial_margin_rate="0"), "zero imr"),
    (lambda s: s.update(books={"BTC": {"depth_usd": "NaN"}}), "bad book"),
    (lambda s: s.update(account_plane="INTAFACED_STANDARD_BUILDER"), "foreign plane"),
    (lambda s: s.update(trading_halted=True), "halted"),
])
def test_bad_or_foreign_venue_telemetry_is_excluded_not_routed(mutate: Any, note: str) -> None:
    bad = _vs("hyperliquid")
    mutate(bad)
    plan = _plan({"BTC": "100000"}, [bad, _vs("bybit")])
    assert {l["venue"] for l in _legs(plan, "BTC")} == {"bybit"}, note
    assert plan["venues"]["hyperliquid"]["status"] in {"VENUE_TELEMETRY_STALE", "FOREIGN_ACCOUNT_PLANE", "TRADING_HALTED"}


def test_unsupported_assets_are_rejected_and_inputs_validated() -> None:
    plan = _plan({"BTC": "1000", "DOGE": "5000"}, [_vs("hyperliquid")])
    assert "DOGE" not in plan["assets"] and plan["rejected_assets"] == [{"asset": "DOGE", "reason": "UNSUPPORTED_ASSET"}]
    for bad in ("NaN", "Infinity", True, None, "abc"):
        with pytest.raises(ValueError):
            _plan({"BTC": bad}, [_vs("hyperliquid")])
    for bad_ts in (True, -1, 1.5, "x", None):
        with pytest.raises(ValueError):
            cvmr.plan_cross_venue_inventory_hedge({"BTC": "1"}, [], decision_ts_ms=bad_ts)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        cvmr.plan_cross_venue_inventory_hedge([("BTC", 1)], [], decision_ts_ms=T0)  # type: ignore[arg-type]


def test_hedge_router_refuses_live_and_is_deterministic_json_safe_sealed() -> None:
    with pytest.raises(PermissionError):
        cvmr.plan_cross_venue_inventory_hedge({"BTC": "1"}, [], decision_ts_ms=T0, live=True)
    with pytest.raises(PermissionError):
        cvmr.plan_cross_venue_inventory_hedge({"BTC": "1"}, [], decision_ts_ms=T0, live=1)  # type: ignore[arg-type]
    states = [_vs("hyperliquid"), _vs("okx"), _vs("drift")]
    a = _plan({"BTC": "123456.78", "SOL": "-4321.09"}, states, center_book_opposite_delta_usd={"BTC": "1000"})
    b = _plan({"BTC": "123456.78", "SOL": "-4321.09"}, copy.deepcopy(states), center_book_opposite_delta_usd={"BTC": "1000"})
    assert a == b and a["plan_sha256"] == b["plan_sha256"]
    _no_floats(a)
    assert _strict_loads(cvmr.dumps_strict_json(a)) == a
    assert cvmr.verify_cross_venue_hedge_plan(a) is True
    cloids = [l["planned_client_id"] for asset in a["assets"].values() for l in asset["legs"]]
    assert len(cloids) == len(set(cloids)) and all(c.startswith("0x") and len(c) == 34 for c in cloids)
    # sensitivity: a different decision clock changes the idempotent ids
    c = cvmr.plan_cross_venue_inventory_hedge({"BTC": "123456.78"}, [_vs("hyperliquid")], decision_ts_ms=T0 + 5)
    assert c["assets"]["BTC"]["legs"][0]["planned_client_id"] != a["assets"]["BTC"]["legs"][0]["planned_client_id"]


def test_hedge_plan_tamper_is_rejected() -> None:
    plan = _plan({"BTC": "100000"}, [_vs("hyperliquid")])
    assert cvmr.verify_cross_venue_hedge_plan(plan)
    t1 = copy.deepcopy(plan)
    t1["assets"]["BTC"]["legs"][0]["notional_usd"] = "1.00"
    t2 = copy.deepcopy(plan)
    t2["live_order_capable"] = True
    t3 = copy.deepcopy(plan)
    t3["orders_submitted"] = 1
    t4 = copy.deepcopy(plan)
    del t4["plan_sha256"]
    t5 = copy.deepcopy(plan)
    t5["plan_sha256"] = "0" * 64
    for bad in (t1, t2, t3, t4, t5, None, "plan", {}):
        assert cvmr.verify_cross_venue_hedge_plan(bad) is False  # type: ignore[arg-type]


def _random_scenario(rng: random.Random, assets: List[str]) -> Any:
    names = ["hyperliquid", "bybit", "okx", "binance", "coinbase", "drift", "icmarkets_mt5", "deribit"]
    states = []
    for name in rng.sample(names, rng.randint(3, len(names))):
        eq = rng.choice(["50000", "250000", "1000000", "7500000"])
        used = (D(eq) * D(rng.randint(0, 95)) / 100).quantize(D("0.01"))
        books = {a: {"depth_usd": str(rng.choice([0, 5, 20_000, 150_000, 2_000_000])),
                     **({"half_spread_bp": str(rng.randint(0, 6))} if rng.random() < 0.3 else {}),
                     **({"slippage_bp": str(rng.randint(0, 8))} if rng.random() < 0.3 else {})}
                 for a in assets if rng.random() < 0.9}
        extra = {"taker_bp": str(rng.randint(0, 10))} if rng.random() < 0.4 else {}
        states.append(_vs(name, equity=eq, used=str(used), books=books, **extra))
    deltas = {a: str((D(rng.randint(-3_000_000, 3_000_000)) / 100).quantize(D("0.01"))) for a in assets}
    opp = {a: str(rng.choice([0, 100, 5000, 200_000])) for a in assets if rng.random() < 0.5}
    return deltas, states, opp


@pytest.mark.parametrize("seed", range(150))
def test_hedge_router_invariants_hold_on_random_books(seed: int) -> None:
    rng = random.Random(seed)
    assets = rng.sample(["BTC", "ETH", "SOL", "HYPE"], rng.randint(1, 4))
    deltas, states, opp = _random_scenario(rng, assets)
    plan = _plan(deltas, states, center_book_opposite_delta_usd=opp)
    by_state = {cvmr.classify_hedge_venue(s["venue"])[0]: s for s in states}
    used_now = {v: D(by_state[v]["used_margin_usd"]) for v in by_state}
    assert plan["totals"]["all_conserved"] is True
    for asset, rep in plan["assets"].items():
        gross = abs(D(rep["net_delta_usd"]))
        assert D(rep["internal_cross_usd"]) + D(rep["external_hedged_usd"]) + D(rep["unhedged_usd"]) == gross
        assert D(rep["internal_cross_usd"]) <= D(opp.get(asset, "0"))
        assert sum((D(l["notional_usd"]) for l in rep["legs"]), D(0)) == D(rep["external_hedged_usd"])
        for leg in rep["legs"]:
            v = leg["venue"]
            assert v in cvmr.HEDGE_CANDIDATE_VENUES                       # never drift / mt5 / deribit / unknown
            assert D(leg["notional_usd"]) >= D("10.00")
            assert D(leg["notional_usd"]) <= D(by_state[v]["books"][asset]["depth_usd"])
            assert leg["executed"] is False and leg["advisory_only"] is True
            used_now[v] += D(leg["notional_usd"]) * D(by_state[v].get("initial_margin_rate", "0.10"))
    for v, rep in plan["venues"].items():
        eq = D(by_state[v]["equity_usd"])
        if rep.get("start_margin_utilization") is not None and used_now[v] != D(by_state[v]["used_margin_usd"]):
            assert used_now[v] / eq <= D("0.80")                          # exact, not rounded
            assert rep["within_margin_ceiling"] is True
    assert {b["venue"] for b in plan["blocked_venues"]}.isdisjoint({l["venue"] for r in plan["assets"].values() for l in r["legs"]})
    assert cvmr.verify_cross_venue_hedge_plan(plan)
    _no_floats(plan)


@pytest.mark.parametrize("seed", range(60))
def test_single_asset_split_is_cost_optimal_greedy(seed: int) -> None:
    """No cheaper venue may have usable spare capacity while a costlier venue receives a leg."""
    rng = random.Random(1000 + seed)
    deltas, states, _ = _random_scenario(rng, ["BTC"])
    plan = _plan({"BTC": deltas["BTC"]}, states)
    legs = _legs(plan, "BTC")
    if not legs:
        return
    by_state = {cvmr.classify_hedge_venue(s["venue"])[0]: s for s in states}
    prof = {v: cvmr._hedge_profile(v) for v in cvmr.HEDGE_CANDIDATE_VENUES}

    def all_in(v: str) -> Decimal:
        s, b = by_state[v], by_state[v]["books"]["BTC"]
        return (D(s["taker_bp"]) if "taker_bp" in s else prof[v]["taker_bp"]) + \
            (D(b["half_spread_bp"]) if "half_spread_bp" in b else prof[v]["half_spread_bp"]) + \
            (D(b["slippage_bp"]) if "slippage_bp" in b else prof[v]["slippage_bp"])

    def cap(v: str) -> Decimal:
        s = by_state[v]
        room = D("0.80") * D(s["equity_usd"]) - D(s["used_margin_usd"])
        margin_cap = (room / D("0.10")).quantize(D("0.01"), rounding="ROUND_DOWN") if room > 0 else D(0)
        return min(D(s["books"]["BTC"]["depth_usd"]).quantize(D("0.01"), rounding="ROUND_DOWN"), margin_cap)

    taken = {l["venue"]: D(l["notional_usd"]) for l in legs}
    for v, n in taken.items():
        for u in by_state:
            if u in cvmr.HEDGE_CANDIDATE_VENUES and u != v and "BTC" in by_state[u]["books"] and all_in(u) < all_in(v):
                if cap(u) >= D("10.00"):
                    assert taken.get(u, D(0)) == cap(u), (u, v)           # cheaper venue is saturated first


# ================================================================================================ 6. R1 yield optimizer
SAMPLE_NOW = SAMPLE_R1["as_of_ms"]


def _yield(**over: Any) -> Dict[str, Any]:
    kw: Dict[str, Any] = dict(idle_margin_usd="1000000", usd_rate_map=SAMPLE_R1, now_ms=SAMPLE_NOW)
    kw.update(over)
    return myo.optimize_idle_margin_yield_r1(**kw)


def test_r1_yield_exact_allocation_and_net_carry() -> None:
    r = _yield()
    assert r["status"] == "OK" and r["execution_mode"] == "DRY_RUN_PLAN_ONLY"
    assert r["instant_exit_reserve_usd"] == "200000.00" and r["deployable_usd"] == "800000.00"
    got = {(a["venue"], a["instrument"]): a for a in r["allocations"]}
    # kamino 6.40 % - 50 bp USDC haircut = 590 bp; morpho 6.10 % - 50 bp = 560 bp; each venue capped at 50 % of 800k
    assert [a["venue"] for a in r["allocations"]] == ["kamino", "morpho"]
    assert got[("kamino", "USDC")]["allocation_usd"] == "400000.00"
    assert got[("kamino", "USDC")]["net_annualized_carry_bps"] == "590.0000"
    assert got[("kamino", "USDC")]["annual_net_carry_usd"] == "23600.00"
    assert got[("morpho", "USDC")]["net_annualized_carry_bps"] == "560.0000"
    assert got[("morpho", "USDC")]["annual_net_carry_usd"] == "22400.00"
    assert r["allocated_usd"] == "800000.00" and r["annual_net_carry_usd"] == "46000.00"
    assert r["blended_net_carry_bps_on_idle"] == "460.0000" and r["blended_net_carry_bps_on_deployed"] == "575.0000"
    assert all(a["dry_run_only"] is True and a["depeg_haircut_frac"] == "0.0050" for a in r["allocations"])
    assert "aave_v3" not in {a["venue"] for a in r["allocations"]}  # lower carry loses once the cap binds
    cheapest = min(Decimal(row["effective_borrow_apr_pct"]) for row in SAMPLE_R1["borrow_ladder"]) * 100
    assert Decimal(r["cheapest_borrow"]["effective_borrow_apr_bps"]) == cheapest
    assert got[("kamino", "USDC")]["carry_over_cheapest_borrow_bps"] == str(
        (D("590") - cheapest).quantize(D("0.0001")))
    _no_floats(r)
    assert r["orders_submitted"] == 0 and r["live_order_capable"] is False


@pytest.mark.parametrize("idle", ["1000000", "123456.78", "0.01", "7777777.77", "250000"])
@pytest.mark.parametrize("floor", ["0.20", "0.25", "0.50", "1"])
def test_r1_yield_never_breaches_the_instant_exit_floor(idle: str, floor: str) -> None:
    r = _yield(idle_margin_usd=idle, liquidity_floor_frac=floor)
    idle_d, floor_d = D(idle), D(floor)
    assert D(r["instant_liquid_usd"]) >= idle_d * floor_d
    assert D(r["instant_exit_reserve_usd"]) >= (idle_d * floor_d).quantize(D("0.01"), rounding="ROUND_FLOOR")
    assert D(r["allocated_usd"]) <= idle_d - D(r["instant_exit_reserve_usd"])
    assert r["liquidity_floor_ok"] is True
    assert D(r["instant_liquid_usd"]) + D(r["allocated_usd"]) == idle_d
    assert D(r["instant_liquid_frac"]) >= floor_d.quantize(D("0.0001"), rounding="ROUND_FLOOR")


@pytest.mark.parametrize("floor", ["0.19", "0.1", "0", "-0.5", "1.01", "NaN", 0.2, True, None])
def test_r1_yield_floor_cannot_be_lowered_below_20_percent(floor: Any) -> None:
    with pytest.raises(ValueError):
        _yield(liquidity_floor_frac=floor)


def test_r1_yield_depeg_haircut_gate() -> None:
    names = {e["instrument"] for e in _yield()["excluded"] if e["reason"] == "DEPEG_HAIRCUT_GATE"}
    assert names == {"sUSDe"}                                              # 3 % stress haircut > 2.5 % gate
    relaxed = _yield(max_depeg_haircut_frac="0.04")
    assert "sUSDe" in {a["instrument"] for a in relaxed["allocations"]}    # 875 bp - 300 bp = 575 bp beats morpho 560 bp
    tight = _yield(max_depeg_haircut_frac="0.004")
    assert tight["status"] == "NO_ELIGIBLE_YIELD" and tight["allocations"] == []
    assert tight["unallocated_instant_usd"] == "800000.00" and tight["instant_liquid_frac"] == "1.0000"
    over = _yield(depeg_haircut_frac_by_instrument={"usdc": "0.05"})      # case-insensitive override, above the gate
    assert over["status"] == "NO_ELIGIBLE_YIELD" and over["allocations"] == []
    amort = _yield(depeg_amortization_years="2")                           # halves the per-year haircut charge
    assert amort["allocations"][0]["depeg_haircut_charge_bps"] == "25.0000"
    with pytest.raises(ValueError):
        _yield(depeg_amortization_years="0")
    with pytest.raises(ValueError):
        _yield(depeg_haircut_frac_by_instrument={"USDC": "1"})


def test_r1_yield_net_carry_must_be_positive_after_haircut() -> None:
    # 2.4 % haircut passes the 2.5 % gate but, amortised over 0.4 years, charges 600 bp a year:
    # aave 540 - 600 = -60 bp (excluded); kamino 640 - 600 = +40 bp; morpho 610 - 600 = +10 bp.
    r = _yield(depeg_haircut_frac_by_instrument={"USDC": "0.024"}, depeg_amortization_years="0.4")
    nonpos = {e["venue"]: e for e in r["excluded"] if e["reason"] == "NET_CARRY_NON_POSITIVE"}
    assert nonpos["aave_v3"]["net_carry_bps"] == "-60.0000"
    assert [(a["venue"], a["net_annualized_carry_bps"]) for a in r["allocations"]] == [
        ("kamino", "40.0000"), ("morpho", "10.0000")]
    assert all(D(a["net_annualized_carry_bps"]) > 0 for a in r["allocations"])


def test_r1_yield_borrow_hurdle() -> None:
    free = _yield(outstanding_borrow_usd="0")
    assert free["borrow_hurdle_bps"] == "0.0000"
    levered = _yield(outstanding_borrow_usd="100000", desk_borrow_apr_pct="5.80")
    assert levered["borrow_hurdle_bps"] == "580.0000"
    assert [a["venue"] for a in levered["allocations"]] == ["kamino"]      # 590 bp clears 580 bp; morpho 560 bp does not
    assert any(e["reason"] == "BELOW_BORROW_HURDLE" and e["venue"] == "morpho" for e in levered["excluded"])
    edge = _yield(outstanding_borrow_usd="100000", desk_borrow_apr_pct="5.80", min_edge_over_borrow_bps="11")
    assert edge["allocations"] == [] and edge["status"] == "NO_ELIGIBLE_YIELD"
    auto = _yield(outstanding_borrow_usd="100000")
    assert auto["borrow_hurdle_bps"] == auto["cheapest_borrow"]["effective_borrow_apr_bps"]
    no_borrow_rows = copy.deepcopy(SAMPLE_R1)
    no_borrow_rows["borrow_ladder"] = []
    unknown = _yield(usd_rate_map=no_borrow_rows, outstanding_borrow_usd="100000")
    assert unknown["status"] == "NO_BORROW_RATE_FOR_HURDLE" and unknown["allocations"] == []


def test_r1_yield_staleness_future_and_missing_clock() -> None:
    stale = _yield(now_ms=SAMPLE_NOW + 4 * 3_600_000)
    assert stale["status"] == "NO_ELIGIBLE_YIELD" and stale["allocations"] == []
    assert {e["reason"] for e in stale["excluded"]} >= {"STALE_QUOTE"}
    early = _yield(now_ms=SAMPLE_NOW - 3_600_000)
    assert early["allocations"] == [] and "FUTURE_TIMESTAMP" in {e["reason"] for e in early["excluded"]}
    wide = _yield(now_ms=SAMPLE_NOW + 4 * 3_600_000, max_row_age_ms=10 * 3_600_000)
    assert wide["status"] == "OK"
    unclocked = _yield(now_ms=None)
    assert unclocked["status"] == "OK" and any("freshness was NOT evaluated" in n for n in unclocked["notes"])
    with pytest.raises(ValueError):
        _yield(now_ms=-1)
    with pytest.raises(ValueError):
        _yield(max_row_age_ms=-5)


def test_r1_yield_missing_or_invalid_rate_map_claims_nothing() -> None:
    none = _yield(usd_rate_map=None)
    assert none["status"] == "NO_R1_RATE_MAP" and none["allocations"] == [] and none["annual_net_carry_usd"] == "0.00"
    assert none["instant_exit_reserve_usd"] == "200000.00"
    for bad in ({}, {"schema": "apex.other.v1"}, {"schema": "apex.usd_rate_map.v1"},
                {"schema": "apex.usd_rate_map.v1", "lend_carry_ladder": 5, "borrow_ladder": []}, "text", 5):
        assert _yield(usd_rate_map=bad)["status"] == "INVALID_R1_RATE_MAP"
    assert _yield(idle_margin_usd="0")["allocations"] == []


@pytest.mark.parametrize("bad", [100.5, True, None, "NaN", "Infinity", "1e999999", "", "  ", "12abc", "1.2.3", -1, [1]])
def test_r1_yield_refuses_floats_and_malformed_numbers(bad: Any) -> None:
    with pytest.raises(ValueError):
        _yield(idle_margin_usd=bad)


def test_r1_yield_per_venue_cap_row_liquidity_and_category_gates() -> None:
    thin = copy.deepcopy(SAMPLE_R1)
    for row in thin["lend_carry_ladder"]:
        if row["venue"] == "kamino":
            row["available_liquidity_usd"] = "1234.567"
    r = _yield(usd_rate_map=thin)
    kam = [a for a in r["allocations"] if a["venue"] == "kamino"][0]
    assert kam["allocation_usd"] == "1234.56"                              # floored to the cent, never rounded up
    cats = {a["category"] for a in _yield()["allocations"]}
    assert cats == {"DEFI_LENDING"}
    excluded_cats = {e["category"] for e in _yield()["excluded"] if e["reason"] == "CATEGORY_NOT_IDLE_MARGIN_ELIGIBLE"}
    assert {"PERP_CARRY", "TRADFI_BENCHMARK"} <= excluded_cats
    assert _yield(max_single_venue_frac="0.25")["allocations"][0]["allocation_usd"] == "200000.00"
    with pytest.raises(ValueError):
        _yield(max_single_venue_frac="0")
    with pytest.raises(ValueError):
        _yield(max_single_venue_frac="1.1")


def test_r1_yield_is_deterministic_and_matches_independent_decimal_math() -> None:
    a, b = _yield(), _yield()
    assert a == b
    total = sum((D(x["allocation_usd"]) * D(x["net_annualized_carry_bps"]) / D(10000) for x in a["allocations"]), D(0))
    assert total.quantize(D("0.01")) == D(a["annual_net_carry_usd"])
    assert (total / D("1000000") * D(10000)).quantize(D("0.0001")) == D(a["blended_net_carry_bps_on_idle"])


def test_optimizer_still_has_no_decimal_import_and_fixed_point_helpers_are_exact() -> None:
    src = (REPO / "apex" / "desk" / "margin_yield_optimizer.py").read_text(encoding="utf-8")
    assert "import decimal" not in src and "from decimal" not in src         # pinned import allow-list (existing audit)
    assert myo._fx_str(myo._fx_parse("0.1", "x") + myo._fx_parse("0.2", "x"), 4) == "0.3000"   # no binary-float drift
    assert myo._fx_parse("1.5E+2", "x") == 150 * myo._FX_ONE
    assert myo._fx_parse(D("12.345"), "x") == 12_345_000_000
    assert myo._fx_str(myo._fx_parse("2.675", "x"), 2) == "2.68"                              # half-up, not half-even
    assert myo._fx_str(myo._fx_parse("-0.004", "x"), 2) == "0.00"                             # no negative zero
    assert myo._fx_str(myo._fx_parse("-1.005", "x"), 2) == "-1.01"
    assert myo._fx_parse("0.0000000004", "x") == 0 and myo._fx_parse("0.0000000005", "x") == 1


# ================================================================================================ 7. snapshot
def _empty_state_dir(tmp_path: Path) -> Path:
    d = tmp_path / "state"
    d.mkdir()
    return d


def test_snapshot_schema_flags_seal_and_zero_floats(tmp_path: Path) -> None:
    snap = mm.build_intafaced_mm_desk_snapshot(state_dir=_empty_state_dir(tmp_path))
    assert snap["schema"] == "apex.intafaced_mm_desk.v1"
    assert snap["paper_shadow_only"] is True and snap["live_order_capable"] is False
    assert snap["three_plane_isolated"] is False and snap["execution_mode"] == "PAPER_SHADOW_ONLY"   # W65 R-101
    assert snap["is_live_data"] is False
    assert isinstance(snap["snapshot_sha256"], str) and len(snap["snapshot_sha256"]) == 64
    int(snap["snapshot_sha256"], 16)
    _no_floats(snap)
    text = json.dumps(snap, allow_nan=False, sort_keys=True)
    assert _strict_loads(text) == snap                                       # round-trips with floats forbidden
    assert mm.verify_intafaced_mm_desk_snapshot(snap) is True
    assert mm.verify_intafaced_mm_desk_snapshot(json.loads(text)) is True    # survives a JSON round trip
    assert snap["isolation"]["real_addresses_verified"] is False and snap["isolation"]["isolated"] is False
    assert snap["isolation"]["status"] == "NOT_CHECKED"
    assert snap["locked_spec"] == ia.intafaced_locked_spec_wire()
    assert snap["hedge_routing"]["drift_status"] == "PERMANENTLY_BLOCKED"
    assert snap["hedge_routing"]["mt5_status"] == "DEMO_ONLY"
    assert [q["symbol"] for q in snap["adaptive_quotes"]] == ["BTC", "ETH", "SOL", "HYPE"]
    by_symbol = {q["symbol"]: q for q in snap["adaptive_quotes"]}
    assert by_symbol["BTC"]["action"] == "NONE"
    assert by_symbol["ETH"]["action"] == "PULL_BID" and by_symbol["ETH"]["bid"] is None
    assert by_symbol["SOL"]["action"] == "WIDEN" and by_symbol["HYPE"]["action"] == "WIDEN"
    assert set(snap["fee_economics_per_million"]) == {"perp_calm", "perp_toxic", "spot_calm"}
    plan = snap["hedge_plan"]
    assert {b["venue"] for b in plan["blocked_venues"]} == {"drift", "icmarkets_mt5"}
    assert plan["totals"]["all_conserved"] is True and cvmr.verify_cross_venue_hedge_plan(plan)
    assert plan["venues"]["binance"]["post_hedge_margin_utilization"] <= "0.800000"


def test_snapshot_is_deterministic_and_records_its_clock(tmp_path: Path) -> None:
    sd = _empty_state_dir(tmp_path)
    a, b = mm.build_intafaced_mm_desk_snapshot(state_dir=sd), mm.build_intafaced_mm_desk_snapshot(state_dir=sd)
    assert a == b and a["snapshot_sha256"] == b["snapshot_sha256"]
    assert a["clock_source"] == "FIXTURE_CONSTANT" and a["as_of_ms"] == mm.DEFAULT_SNAPSHOT_AS_OF_MS
    c = mm.build_intafaced_mm_desk_snapshot(state_dir=sd, now_ms=1_800_000_000_000)
    assert c["clock_source"] == "CALLER" and c["as_of_ms"] == 1_800_000_000_000
    assert c["snapshot_sha256"] != a["snapshot_sha256"] and mm.verify_intafaced_mm_desk_snapshot(c)
    for bad in (-1, True, 1.5, "1"):
        with pytest.raises(ValueError):
            mm.build_intafaced_mm_desk_snapshot(state_dir=sd, now_ms=bad)  # type: ignore[arg-type]


def test_snapshot_without_r1_claims_no_yield(tmp_path: Path) -> None:
    snap = mm.build_intafaced_mm_desk_snapshot(state_dir=_empty_state_dir(tmp_path))
    assert snap["r1_rate_map"] == {"status": "ABSENT", "as_of_ms": None, "snapshot_sha256": None}
    y = snap["margin_yield"]
    assert y["status"] == "NO_R1_RATE_MAP" and y["allocations"] == [] and y["annual_net_carry_usd"] == "0.00"
    assert y["instant_exit_reserve_usd"] == "50000.00"                       # 20 % of the $250,000 fixture


def test_snapshot_reads_r1_from_explicit_state_dir_read_only(tmp_path: Path) -> None:
    sd = _empty_state_dir(tmp_path)
    path = _write_r1(sd, SAMPLE_R1)
    before = path.read_bytes()
    snap = mm.build_intafaced_mm_desk_snapshot(state_dir=sd)
    assert path.read_bytes() == before and sorted(p.name for p in sd.iterdir()) == ["usd_rate_map.json"]
    assert snap["r1_rate_map"] == {"status": "LOADED", "as_of_ms": SAMPLE_NOW, "snapshot_sha256": SAMPLE_R1["snapshot_sha256"]}
    assert snap["clock_source"] == "R1_AS_OF" and snap["as_of_ms"] == SAMPLE_NOW
    y = snap["margin_yield"]
    assert y["status"] == "OK" and D(y["instant_liquid_frac"]) >= D("0.20") and y["liquidity_floor_ok"] is True
    assert any("freshness was NOT evaluated" in n for n in y["notes"])       # no caller clock -> says so
    evaluated = mm.build_intafaced_mm_desk_snapshot(state_dir=sd, now_ms=SAMPLE_NOW)
    assert evaluated["margin_yield"]["notes"] == [] and evaluated["clock_source"] == "CALLER"
    stale = mm.build_intafaced_mm_desk_snapshot(state_dir=sd, now_ms=SAMPLE_NOW + 5 * 3_600_000)
    assert stale["margin_yield"]["status"] == "NO_ELIGIBLE_YIELD" and mm.verify_intafaced_mm_desk_snapshot(stale)
    assert mm.verify_intafaced_mm_desk_snapshot(snap) and mm.verify_intafaced_mm_desk_snapshot(evaluated)


def test_state_dir_discovery_honours_apex_state_dir_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sd = _empty_state_dir(tmp_path)
    _write_r1(sd, SAMPLE_R1)
    monkeypatch.setenv("APEX_STATE_DIR", str(sd))
    assert ia.discover_state_dir() == sd
    snap = mm.build_intafaced_mm_desk_snapshot()
    assert snap["r1_rate_map"]["status"] == "LOADED" and snap["r1_rate_map"]["as_of_ms"] == SAMPLE_NOW
    # an explicit argument beats the environment, and a missing explicit dir never falls back to it
    other = tmp_path / "other"
    other.mkdir()
    assert ia.discover_state_dir(other) == other
    assert ia.discover_state_dir(tmp_path / "does_not_exist") is None
    monkeypatch.setenv("APEX_STATE_DIR", str(tmp_path / "nope"))
    assert ia.discover_state_dir() != tmp_path / "nope"


def test_git_pointer_resolves_the_main_checkout(tmp_path: Path) -> None:
    main = tmp_path / "main"
    (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8")
    assert ia._main_checkout_of(wt) == main
    assert ia._main_checkout_of(main) is None                                # a real checkout has a .git directory
    (wt / ".git").write_text("not a pointer", encoding="utf-8")
    assert ia._main_checkout_of(wt) is None


def test_r1_loader_fails_closed_on_every_bad_file(tmp_path: Path) -> None:
    counter = {"n": 0}

    def load(text: str) -> Any:
        counter["n"] += 1
        sd = tmp_path / f"case{counter['n']}"
        sd.mkdir()
        (sd / "usd_rate_map.json").write_text(text, encoding="utf-8")
        return ia.load_r1_usd_rate_map(sd)

    good = json.dumps(SAMPLE_R1)
    assert load(good)[1] == "LOADED"
    tampered = copy.deepcopy(SAMPLE_R1)
    tampered["summary"]["valid_box_count"] = 99
    assert load(json.dumps(tampered)) == (None, "SNAPSHOT_SHA256_MISMATCH")
    assert load(json.dumps({**SAMPLE_R1, "schema": "apex.other.v1"})) == (None, "INVALID_SCHEMA")
    assert load("[]") == (None, "INVALID_SCHEMA")
    assert load("{not json") == (None, "INVALID_JSON")
    assert load(good.replace('"as_of_ms"', '"as_of_ms": NaN, "x"', 1))[0] is None            # NaN constant
    assert load('{"a": 1, "a": 2}') == (None, "INVALID_JSON")                                  # duplicate key
    assert load("") == (None, "INVALID_JSON")
    assert ia.load_r1_usd_rate_map(tmp_path / "missing") == (None, "STATE_DIR_NOT_FOUND")
    empty = tmp_path / "empty"
    empty.mkdir()
    assert ia.load_r1_usd_rate_map(empty) == (None, "ABSENT")


def test_r1_loader_refuses_mainnet_testnet_paths_and_oversize_files(tmp_path: Path) -> None:
    for part in ("mainnet", "testnet"):
        d = tmp_path / part
        d.mkdir()
        _write_r1(d, SAMPLE_R1)
        assert ia.load_r1_usd_rate_map(d) == (None, "STATE_DIR_NOT_FOUND")
    big = tmp_path / "big"
    big.mkdir()
    (big / "usd_rate_map.json").write_text(" " * (8 * 1024 * 1024 + 1), encoding="utf-8")
    assert ia.load_r1_usd_rate_map(big) == (None, "INVALID_JSON")


def test_r1_loader_refuses_symlinks(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text(json.dumps(SAMPLE_R1), encoding="utf-8")
    sd = tmp_path / "linked"
    sd.mkdir()
    try:
        (sd / "usd_rate_map.json").symlink_to(real)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted in this environment")
    assert ia.load_r1_usd_rate_map(sd) == (None, "ABSENT")


def test_snapshot_survives_a_corrupt_r1_file_without_claiming_yield(tmp_path: Path) -> None:
    sd = _empty_state_dir(tmp_path)
    doc = copy.deepcopy(SAMPLE_R1)
    doc["lend_carry_ladder"][0]["effective_lend_carry_apr_pct"] = "99.0000"   # edited after sealing
    _write_r1(sd, doc)
    snap = mm.build_intafaced_mm_desk_snapshot(state_dir=sd)
    assert snap["r1_rate_map"]["status"] == "SNAPSHOT_SHA256_MISMATCH"
    assert snap["margin_yield"]["status"] == "NO_R1_RATE_MAP" and snap["margin_yield"]["allocations"] == []


def test_snapshot_tamper_is_rejected(tmp_path: Path) -> None:
    snap = mm.build_intafaced_mm_desk_snapshot(state_dir=_empty_state_dir(tmp_path))
    assert mm.verify_intafaced_mm_desk_snapshot(snap)

    def mutated(fn: Any) -> Dict[str, Any]:
        d = copy.deepcopy(snap)
        fn(d)
        return d

    # 1) any edit without re-sealing breaks the digest
    for fn in (
        lambda d: d["adaptive_quotes"][0].update(bid="1"),
        lambda d: d.update(as_of_ms=d["as_of_ms"] + 1),
        lambda d: d["margin_yield"].update(annual_net_carry_usd="999999.99"),
        lambda d: d["hedge_plan"]["totals"].update(unhedged_usd="0.01"),
        lambda d: d.update(snapshot_sha256="0" * 64),
        lambda d: d.update(snapshot_sha256=d["snapshot_sha256"].upper()),
        lambda d: d.update(snapshot_sha256=d["snapshot_sha256"][:-1]),
        lambda d: d.pop("snapshot_sha256"),
        lambda d: d.update(extra_field="x"),
    ):
        assert mm.verify_intafaced_mm_desk_snapshot(mutated(fn)) is False
    # 2) constitutional flags and schema, even when re-sealed with a fresh, valid digest
    for fn in (
        lambda d: d.update(live_order_capable=True),
        lambda d: d.update(paper_shadow_only=False),
        lambda d: d.update(three_plane_isolated=True),               # W65 R-101: a claim the desk cannot verify
        lambda d: d["isolation"].update(isolated=True),
        lambda d: d["isolation"].update(status="ISOLATED"),
        lambda d: d["isolation"].update(real_addresses_verified=True),
        lambda d: d.update(execution_mode="LIVE"),
        lambda d: d.update(schema="apex.intafaced_mm_desk.v2"),
    ):
        assert mm.verify_intafaced_mm_desk_snapshot(_reseal(mutated(fn))) is False
    # 3) a re-sealed forgery of the locked spec or the Drift / MT5 guards still fails the canonical cross-checks
    forged_spec = _reseal(mutated(lambda d: d["locked_spec"].update(default_slippage_frac="0.5")))
    assert mm.verify_intafaced_mm_desk_snapshot(forged_spec) is False
    forged_fee = _reseal(mutated(lambda d: d["locked_spec"].update(perp_builder_fee_bp="0")))
    assert mm.verify_intafaced_mm_desk_snapshot(forged_fee) is False

    def unblock_drift(d: Dict[str, Any]) -> None:
        for v in d["hedge_routing"]["venues"]:
            if v["venue_id"] == "drift":
                v["route_status"] = "ACTIVE"
                v["hedge_candidate"] = True

    assert mm.verify_intafaced_mm_desk_snapshot(_reseal(mutated(unblock_drift))) is False
    # 4) a float anywhere is rejected on its own merits: the forgery below carries a VALID digest of its float body
    floaty = copy.deepcopy(snap)
    floaty["adaptive_quotes"][0]["bid_qty"] = 0.1
    assert mm.verify_intafaced_mm_desk_snapshot(floaty) is False
    resealed_float = _reseal(floaty)
    assert resealed_float["snapshot_sha256"] == mm._canon_sha256({k: v for k, v in resealed_float.items()
                                                                  if k != "snapshot_sha256"})
    assert mm.verify_intafaced_mm_desk_snapshot(resealed_float) is False
    # 5) garbage never raises
    for junk in (None, [], "snap", 5, {}, {"schema": mm.MM_DESK_SCHEMA}, object()):
        assert mm.verify_intafaced_mm_desk_snapshot(junk) is False


def test_snapshot_builder_rejects_floats_on_the_wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    sd = _empty_state_dir(tmp_path)
    real = mm.model_intafaced_fee_economics

    def leaky(**kw: Any) -> Dict[str, Any]:
        out = real(**kw)
        out["net_pnl_usd"] = float(out["net_pnl_usd"])
        return out

    monkeypatch.setattr(mm, "model_intafaced_fee_economics", leaky)
    with pytest.raises(TypeError, match="float on the wire"):
        mm.build_intafaced_mm_desk_snapshot(state_dir=sd)


# ================================================================================================ 8. lane + API preservation
OWNED = ("intafaced_mm_engine", "intafaced_adapter", "cross_venue_margin_rebalancer", "margin_yield_optimizer")


@pytest.mark.parametrize("name", OWNED)
def test_owned_modules_never_import_the_live_money_path(name: str) -> None:
    tree = ast.parse((REPO / "apex" / "desk" / f"{name}.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        mods: List[str] = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = ("." * node.level) + (node.module or "")
            mods = [base] + [f"{base}.{a.name}".lstrip(".") for a in node.names]
        for m in mods:
            flat = m.replace("..", "apex.").lstrip(".")
            assert not flat.startswith("apex.live"), (name, m)
            assert "desk.execution" not in flat and flat not in {"execution", "apex.desk.execution"}, (name, m)
            assert "mev_bot" not in flat and "ratelimit" not in flat and "risk_guardrails" not in flat, (name, m)


def test_constitutional_constants_on_all_new_surfaces() -> None:
    assert mm.PAPER_SHADOW_ONLY is True and mm.LIVE_ORDER_CAPABLE is False and mm.THREE_PLANE_ISOLATED is False
    assert ia.PAPER_SHADOW_ONLY is True and ia.LIVE_ORDER_CAPABLE is False
    assert cvmr.PAPER_SHADOW_ONLY is True and cvmr.LIVE_ORDER_CAPABLE is False
    assert myo.EXECUTION_MODE_DRY_RUN == "DRY_RUN_PLAN_ONLY"
    assert ia.PAPER_SHADOW_ONLY is True and ia.EXECUTION_MODE_PAPER_SHADOW == "PAPER_SHADOW_ONLY"


def test_every_pre_existing_public_api_is_still_exported() -> None:
    for name in ("KillGateMode", "AssetConfig", "MarketMakerConfig", "ToxicityShield", "MultiAssetQuoter",
                 "SLAComplianceTracker", "SimulatedIntafacedAdapter", "run_house_mm_simulation"):
        assert name in mm.__all__ and hasattr(mm, name)
    for name in ("IntafacedVenueAdapter", "FakeIntafacedExchange", "IntafacedHouseMM", "compute_as_quotes",
                 "check_insurance_guardrail", "encode_intafaced_cloid", "round_price_to_tick", "round_qty_to_lot",
                 "INTAFACED_VENUE_NAME", "INTAFACED_CLOID_PATTERN"):
        assert hasattr(ia, name)
    for name in ("plan_margin_rebalance_causal", "assess_cross_venue_margin_health", "build_margin_rebalancer_summary",
                 "simulate_cross_venue_crisis_rebalancing", "VENUE_EXECUTION_PROFILES", "RebalancerConfig"):
        assert hasattr(cvmr, name)
    assert set(cvmr.VENUE_EXECUTION_PROFILES) == {"hyperliquid", "binance", "okx", "bybit", "deribit", "intafaced"}
    for name in ("optimize_collateral_mix", "optimize_multi_venue_treasury", "simulate_borrow_spike_stress",
                 "compute_kinked_borrow_apr", "DEFAULT_COLLATERAL_ASSETS", "SUPPORTED_VENUES"):
        assert hasattr(myo, name)
    assert ia.INTAFACED_VENUE_NAME == "intafaced" and ia.encode_intafaced_cloid("c", "BTC").startswith("ifx-")


def test_existing_a_s_quote_helper_is_unchanged_by_the_adaptive_engine() -> None:
    q = ia.compute_as_quotes(mid=100.0, sigma=0.5, inventory=0.0, max_inventory=10.0, gamma=0.1, kappa=1.5,
                             toxic_score=0.0, external_mid=None, fee_bp=0.0, tick_size=0.01)
    assert q.reason == "ok" and q.bid is not None and q.ask is not None and q.bid < 100.0 < q.ask
