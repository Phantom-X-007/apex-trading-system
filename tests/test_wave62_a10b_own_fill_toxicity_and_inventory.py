"""Wave 62 A10b (Lane A): house-MM toxicity and hedge inventory come from APEX's own fills + the public tape only."""
from __future__ import annotations

import pytest

from apex.desk import intafaced_adapter as ia
from apex.desk import market_surveillance as ms

T0 = 1_800_000_000_000


def test_vpin_from_public_tape_buckets():
    one_sided = [{"ts_ms": T0 + i, "price": 100.0, "qty": 10.0, "aggressor_side": "buy"} for i in range(10)]
    assert ms.compute_public_tape_vpin(one_sided, T0 + 100, bucket_notional_usd=1_000.0) == pytest.approx(1.0)
    balanced = [{"ts_ms": T0 + i, "price": 100.0, "qty": 5.0, "aggressor_side": "buy" if i % 2 == 0 else "sell"}
                for i in range(20)]
    assert ms.compute_public_tape_vpin(balanced, T0 + 100, bucket_notional_usd=1_000.0) == pytest.approx(0.0)
    assert ms.compute_public_tape_vpin(balanced[:1], T0 + 100, bucket_notional_usd=1_000.0) is None


def test_vpin_is_causal_and_splits_trades_across_buckets():
    tape = [{"ts_ms": T0, "price": 100.0, "qty": 15.0, "aggressor_side": "buy"},
            {"ts_ms": T0 + 1, "price": 100.0, "qty": 5.0, "aggressor_side": "sell"},
            {"ts_ms": T0 + 999, "price": 100.0, "qty": 99.0, "aggressor_side": "sell"}]
    # bucket 1 = 1000 buy (1.0); bucket 2 = 500 buy + 500 sell (0.0); the future trade is ignored
    assert ms.compute_public_tape_vpin(tape, T0 + 10, bucket_notional_usd=1_000.0) == pytest.approx(0.5)
    with pytest.raises(ValueError):
        ms.compute_public_tape_vpin([{"ts_ms": T0, "price": 1.0, "qty": 1.0, "aggressor_side": "hold"}], T0,
                                    bucket_notional_usd=1.0)


def test_own_fill_toxicity_uses_markouts_of_our_own_fills():
    mids = {"BTC": [(T0, 100.0), (T0 + 5_000, 99.0)]}                  # price falls 1 % after we bought
    fills = [{"ts_ms": T0, "symbol": "BTC", "side": "buy", "qty": 1.0, "price": 100.0}]
    out = ms.score_own_fill_toxicity(fills, mids, T0 + 5_000, horizon_ms=5_000)
    row = out["BTC"]
    assert row["own_markout_bp"] == pytest.approx(-100.0) and row["adverse_selection_bp"] == pytest.approx(100.0)
    assert row["toxic_score"] == pytest.approx(1.0) and row["inputs"] == "APEX_OWN_FILLS+PUBLIC_TAPE"
    early = ms.score_own_fill_toxicity(fills, mids, T0 + 4_999, horizon_ms=5_000)
    assert early == {}                                                 # immature fill, no tape: nothing claimed


def test_own_fill_toxicity_blends_public_vpin():
    mids = {"BTC": [(T0, 100.0), (T0 + 5_000, 100.0)]}
    fills = [{"ts_ms": T0, "symbol": "BTC", "side": "sell", "qty": 1.0, "price": 100.0}]
    tape = [{"ts_ms": T0 + i, "symbol": "BTC", "price": 100.0, "qty": 10.0, "aggressor_side": "buy"} for i in range(10)]
    row = ms.score_own_fill_toxicity(fills, mids, T0 + 6_000, public_trades=tape, vpin_bucket_notional_usd=1_000.0)["BTC"]
    assert row["adverse_selection_bp"] == 0.0 and row["public_vpin"] == pytest.approx(1.0)
    assert row["toxic_score"] == pytest.approx(0.5)


def test_account_scan_requires_apex_house_accounts():
    trade = ms.TradeEvent("t1", "BTC", 100.0, 1.0, T0, "buyer", "seller", "buy")
    with pytest.raises(ValueError, match="house_mm_accounts"):
        ms.score_account_toxicity_causal([trade], [(T0, 100.0)], T0 + 10_000)
    with pytest.raises(ValueError, match="house_mm_accounts"):
        ms.score_account_toxicity_causal([trade], [(T0, 100.0)], T0 + 10_000, house_mm_accounts=[" "])
    rep = ms.run_exchange_surveillance_report(trade_events=[trade], mid_series=[(T0, 100.0)], as_of_ms=T0 + 10_000)
    assert rep is not None                                             # no house accounts -> no account scan, no raise


def test_hedge_plan_derives_inventory_from_own_fills():
    mm = ia.IntafacedHouseMM(symbol="BTC")
    mm.record_fill("sell", fill_px=100_000.0, qty=0.3, ref_mid=100_010.0, symbol="BTC")   # APEX's MM account sells 0.3
    assert mm.own_inventory() == {"BTC": pytest.approx(-0.3)}
    plan = mm.external_hedge_plan(None, 0.05, ["hyperliquid"], 1_000_000.0, mark_prices={"BTC": 100_000.0})
    assert len(plan.orders) == 1 and plan.orders[0].side == "buy"           # house short -> buy externally
    assert plan.orders[0].qty == pytest.approx(0.25)                        # 0.3 - 0.05 band
    snap = mm.desk_snapshot()
    assert snap["inventory_source"] == "OWN_FILLS" and snap["own_inventory_units"] == {"BTC": pytest.approx(-0.3)}


def test_hedge_plan_usd_from_own_fills_and_caller_supplied_is_labelled():
    mm = ia.IntafacedHouseMM(symbol="ETH")
    mm.record_fill("buy", fill_px=3_000.0, qty=10.0, ref_mid=3_001.0)                  # +30k USD long
    usd = mm.external_hedge_plan(None, 10_000.0, ["binance"], 100_000.0)
    assert usd.orders[0].side == "sell" and usd.orders[0].notional_usd == pytest.approx(20_000.0)
    mm.external_hedge_plan({"ETH": 0.0}, 0.0, ["binance"], 0.0)
    assert mm.desk_snapshot()["inventory_source"] == "CALLER_SUPPLIED"
