"""Fail-closed hardening of the OMS core (lane B): a FLATTEN on a non-finite equity read still closes, a NaN position or a NaN
limit never turns an order-gate check off, and the two guardrails that compared against a possibly-NaN number fail closed.
Nothing here reaches a network."""
import math

import pandas as pd
import pytest

from apex.desk.execution import Executioner, Order, PaperVenue
from apex.desk.risk import RiskDecision, flatten_decision
from apex.live import order_gate as og
from apex.risk_guardrails import filter_canonical_spot_pairs, foreign_fills_watermark

NOW = pd.Timestamp("2026-11-12 03:20:00")
EQ = 1_000.0
NAN, INF = float("nan"), float("inf")


def gate(tmp_path, **kw):
    args = dict(max_coin=1.25, day_start=EQ, max_day=0.08)
    args.update(kw)
    return og.OrderGate(tmp_path, NOW, args.pop("max_coin"), args.pop("day_start"), args.pop("max_day"), "HYPE", venue="test", **args)


def o(coin, side, qty, mid=10.0, reduce=False):
    return Order(coin, side, qty, reduce, mid, f"0x{coin}{side}{qty}{reduce}")


# ---------------------------------------------------------------- Executioner.plan: a zero target closes whatever equity reads
@pytest.mark.parametrize("equity", [NAN, INF, -INF])
def test_flatten_on_non_finite_equity_plans_reduce_only_closes(equity):
    ex = Executioner(PaperVenue.__new__(PaperVenue))
    plan = ex.plan(flatten_decision("operator flatten", "c1"), equity, {"BTC": 0.5, "ETH": -2.0}, {"BTC": 100.0, "ETH": 10.0}, {"BTC", "ETH"})
    assert [(x.coin, x.side, x.qty, x.reduce_only) for x in plan.orders] == [("BTC", -1, 0.5, True), ("ETH", 1, 2.0, True)]
    assert all(math.isfinite(x.qty) for x in plan.orders)


@pytest.mark.parametrize("equity", [NAN, INF])
def test_flatten_on_non_finite_equity_goes_through_the_gate_and_fills(tmp_path, equity):
    venue = PaperVenue(tmp_path / "venue", lambda: {"BTC": 100.0, "ETH": 10.0}, equity=EQ)
    venue.s["qty"] = {"BTC": 0.5, "ETH": -2.0}
    venue.s["px"] = {"BTC": 100.0, "ETH": 10.0}
    ex = Executioner(venue, gate=gate(tmp_path / "gate"))
    out = ex.execute(flatten_decision("operator flatten", "c1"), equity, {"BTC": 0.5, "ETH": -2.0}, {"BTC": 100.0, "ETH": 10.0})
    assert out["failed"] == 0 and [f["ok"] for f in out["fills"]] == [True, True]
    assert out["gate"]["passed"] == 2 and out["gate"]["blocked"] == {}
    assert venue.s["qty"] == {}


def test_non_finite_weight_or_position_plans_no_order():
    ex = Executioner(PaperVenue.__new__(PaperVenue))
    d = RiskDecision(True, {"BTC": NAN, "ETH": 0.1, "SOL": 0.1}, cycle_id="c1")
    plan = ex.plan(d, EQ, {"ETH": NAN, "SOL": 0.0}, {"BTC": 100.0, "ETH": 10.0, "SOL": 10.0}, {"BTC", "ETH", "SOL"})
    assert [x.coin for x in plan.orders] == ["SOL"] and math.isfinite(plan.orders[0].qty)
    assert "not finite" in plan.skipped["BTC"] and "not a finite number" in plan.skipped["ETH"]


def test_opening_on_non_finite_equity_plans_no_order():
    ex = Executioner(PaperVenue.__new__(PaperVenue))
    d = RiskDecision(True, {"BTC": 0.2}, cycle_id="c1")
    plan = ex.plan(d, NAN, {}, {"BTC": 100.0}, {"BTC"})
    assert plan.orders == [] and "not finite" in plan.skipped["BTC"]


# ---------------------------------------------------------------- OrderGate: NaN position and NaN limits fail closed
@pytest.mark.parametrize("held", [NAN, -INF])
def test_gate_blocks_an_opening_on_a_non_finite_position(tmp_path, held):
    ok, blocked, _ = gate(tmp_path).check([o("BTC", 1, 1.0)], RiskDecision(True, {"BTC": 0.02}, cycle_id="c1"), EQ, {"BTC": held})
    assert ok == [] and "not a finite number" in blocked["BTC"]


@pytest.mark.parametrize("kw", [{"max_coin": NAN}, {"max_day": NAN}, {"max_order_equity": NAN}, {"day_loss_soft": NAN},
                                {"max_coin": INF}])
def test_gate_blocks_openings_on_a_non_finite_limit_but_reductions_go(tmp_path, kw):
    red, opn = o("ETH", -1, 1.0, reduce=True), o("BTC", 1, 1.0)
    ok, blocked, _ = gate(tmp_path, **kw).check([red, opn], RiskDecision(True, {"BTC": 0.02}, cycle_id="c1"), EQ, {"ETH": 1.0})
    assert ok == [red] and "limits:" in blocked["BTC"]


def test_gate_nan_coin_cap_no_longer_lets_an_oversized_position_through(tmp_path):
    # Before: after > nan was False, so a hedge-coin position at 3x equity (the hedge is exempt from the order size cap) passed.
    ok, blocked, _ = gate(tmp_path, max_coin=NAN).check([o("HYPE", 1, 300.0)], RiskDecision(True, {"HYPE": 5.0}, cycle_id="c1"), EQ, {})
    assert ok == [] and "limits:" in blocked["HYPE"]
    ok, blocked, _ = gate(tmp_path / "finite").check([o("HYPE", 1, 300.0)], RiskDecision(True, {"HYPE": 5.0}, cycle_id="c1"), EQ, {})
    assert ok == [] and "coin cap" in blocked["HYPE"]


def test_gate_bool_target_is_not_an_approved_target(tmp_path):
    ok, blocked, _ = gate(tmp_path).check([o("BTC", 1, 1.0)], RiskDecision(True, {"BTC": True}, cycle_id="c1"), EQ, {})
    assert ok == [] and "no approved target" in blocked["BTC"]


def test_gate_finite_limits_still_pass_a_normal_order(tmp_path):
    ok, blocked, _ = gate(tmp_path).check([o("BTC", 1, 1.0)], RiskDecision(True, {"BTC": 0.02}, cycle_id="c1"), EQ, {"BTC": 0.0})
    assert len(ok) == 1 and blocked == {}


# ---------------------------------------------------------------- risk_guardrails
SPOT_META = {"tokens": [{"name": "UBTC", "isCanonical": True}]}


@pytest.mark.parametrize("cap", [NAN, INF, -0.01, None, "x"])
def test_canonical_spot_filter_refuses_a_non_finite_basis_cap(cap):
    with pytest.raises(ValueError):
        filter_canonical_spot_pairs({"BTC": "UBTC"}, SPOT_META, {"BTC": 100.0}, {"UBTC": 1.0}, max_basis_abs=cap)


def test_canonical_spot_filter_still_rejects_a_depeg_and_accepts_a_peg():
    acc, rej = filter_canonical_spot_pairs({"BTC": "UBTC"}, SPOT_META, {"BTC": 100.0}, {"UBTC": 1.0}, max_basis_abs=0.05)
    assert acc == {} and "depeg" in rej["BTC"]
    acc, rej = filter_canonical_spot_pairs({"BTC": "UBTC"}, SPOT_META, {"BTC": 100.0}, {"UBTC": 100.5}, max_basis_abs=0.05)
    assert acc == {"BTC": "UBTC"} and rej == {}


@pytest.mark.parametrize("bad_time", [None, "", "NaN", float("nan"), "garbage"])
def test_foreign_fill_with_unreadable_time_is_flagged_not_skipped(bad_time):
    fills = [{"coin": "BTC", "time": bad_time, "cloid": "0xforeign"}, {"coin": "ETH", "time": 5_000, "cloid": "0xmine"}]
    found, clean, status = foreign_fills_watermark(fills, last_clean_ms=1_000, armed_ms=500, sent_start_ms=500,
                                                   is_own=lambda c: c == "0xmine")
    assert status == "foreign_fills_detected" and [f["cloid"] for f in found] == ["0xforeign"] and clean == 1_000


def test_own_fill_with_unreadable_time_is_not_foreign_and_never_moves_the_watermark():
    fills = [{"coin": "BTC", "time": None, "cloid": "0xmine"}]
    found, clean, status = foreign_fills_watermark(fills, last_clean_ms=1_000, armed_ms=500, sent_start_ms=500,
                                                   is_own=lambda c: c == "0xmine")
    assert (found, clean, status) == ([], 1_000, "ok")


def test_old_foreign_fill_with_a_readable_time_is_still_ignored():
    fills = [{"coin": "BTC", "time": 10, "cloid": "0xforeign"}]
    found, clean, status = foreign_fills_watermark(fills, last_clean_ms=1_000, armed_ms=500, sent_start_ms=500, is_own=lambda c: False)
    assert (found, status) == ([], "ok")
