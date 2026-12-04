"""Wave 62 A6 (Lane A): HIP-3 / spot 2x fee-tier credit only for ledger-verified registered hedged legs that pay for themselves."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from apex import cross_exchange_edge_loophole_matrix as M

NOW = M.SAMPLE_NOW_MS


def row(leg, vol, pnl, venue="hyperliquid", market_type="spot"):
    return {"leg_id": leg, "venue": venue, "market_type": market_type, "notional_usd": D(vol), "net_pnl_usd": D(pnl)}


def evaluate(**kw):
    scanner = M.CrossExchangeLoopholeScanner(now_ms=NOW)
    base = dict(hip3_growth_mode_enabled=True, use_maker_on_hip3=True, perp_14d_volume_usd=D("200000000"),
                spot_14d_volume_usd=D("1000000000"), spot_basis_amortized_cost_bps=D("0.40"))
    base.update(kw)
    return scanner.evaluate_hip3_growth_mode_and_spot_2x_fee_tier(**base)


def test_declared_volume_alone_earns_no_spot_credit():
    no_ledger = evaluate()
    assert "ledger_verified_spot_usd=0" in no_ledger.notes
    # 200M perp alone -> 0.4 bp tier: gain 1.1 + hip3 2.7 = 3.8
    assert no_ledger.gross_edge_bps == D("3.8000")


def test_registered_profitable_legs_earn_the_2x_credit():
    ev = evaluate(registered_hedged_legs=("a", "b"), spot_leg_ledger=[row("a", "500000000", "20000"), row("b", "500000000", "20000")])
    assert ev.gross_edge_bps == D("4.5000") and "refused_legs=none" in ev.notes


def test_unregistered_and_non_spot_rows_never_count():
    ev = evaluate(registered_hedged_legs=("a",), spot_leg_ledger=[
        row("a", "100000000", "50000"), row("ghost", "900000000", "999999"),
        row("a", "900000000", "1", market_type="perp"), row("a", "900000000", "1", venue="binance")])
    assert "ledger_verified_spot_usd=100000000.00" in ev.notes and "unregistered_spot_usd=900000000.00" in ev.notes


def test_leg_whose_credit_exceeds_its_pnl_is_refused():
    legs = {"good": (D("500000000"), D("30000")), "farm": (D("500000000"), D("-50"))}  # good covers its 28.3k re-attributed share
    out = M.ledger_verified_spot_volume(D("200000000"), legs)
    assert out["refused_legs"] == ("farm",) and out["counted_legs"] == ("good",)
    assert out["spot_usd"] == D("500000000")


def test_refusal_repeats_until_stable():
    # dropping the farm leg lowers the tier; the remaining leg must still cover its (re-attributed) share
    legs = {"farm": (D("600000000"), D("0")), "thin": (D("300000000"), D("100"))}
    out = M.ledger_verified_spot_volume(D("200000000"), legs)
    assert set(out["refused_legs"]) == {"farm", "thin"} and out["spot_usd"] == D("0")


def test_declared_volume_caps_the_ledger_figure():
    ev = evaluate(spot_14d_volume_usd=D("0"), registered_hedged_legs=("a",), spot_leg_ledger=[row("a", "900000000", "99999")])
    assert ev.gross_edge_bps == D("3.8000")


def test_hard_line_flag_still_raises_and_bad_rows_fail_closed():
    with pytest.raises(M.HardLine1ViolationError):
        evaluate(genuine_economic_flow=False)
    with pytest.raises(M.EdgeMatrixValidationError):
        evaluate(registered_hedged_legs=("a",), spot_leg_ledger=["not a mapping"])
    with pytest.raises(M.EdgeMatrixValidationError):
        evaluate(registered_hedged_legs=("a",), spot_leg_ledger=[row("a", "-1", "0")])


def test_fixture_quote_still_shows_the_mechanic():
    scanner = M.CrossExchangeLoopholeScanner(now_ms=NOW)
    quotes = M.build_default_reference_quotes(NOW)
    ev = scanner.evaluate_edge(M.EDGE_HIP3_GROWTH_SPOT_2X, quotes[M.EDGE_HIP3_GROWTH_SPOT_2X])
    assert "ledger_verified_spot_usd=250000000.00" in ev.notes and "refused_legs=none" in ev.notes
