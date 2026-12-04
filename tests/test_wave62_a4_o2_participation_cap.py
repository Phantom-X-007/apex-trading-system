"""Wave 62 A4 (Lane A): O2 participation cap. PROHIBITS_PRICE_PUSHING is enforced on order size, with the ratio logged."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

import apex.liq_desk.cascade_and_radar as liq_mod
from tests.test_liq_ground_truth_weather import NOW_MS, _make_o2_market, _make_o2_positions


def magnet(mkt=None, **kw):
    mkt = mkt or _make_o2_market(mark_px=D("100"), prev_mark_px=D("100.60"))
    lmap = liq_mod.build_hl_liquidation_map(_make_o2_positions(), mkt, NOW_MS)
    return liq_mod.evaluate_front_run_magnet(lmap, mkt, NOW_MS, **kw)


def test_active_magnet_carries_cap_and_ratios():
    sig = magnet()
    assert sig["active"] is True and sig["direction"] == "SHORT"
    p = sig["participation"]
    dist = sig["gross_move_pct"]
    depth_between = D("200000") * min(dist / D("0.01"), D(1))      # SHORT consumes bid depth, pro-rated inside 1 %
    vol_1m = D("15000000") / D(60)
    assert p["depth_between_usd"] == depth_between and p["volume_1m_usd"] == vol_1m and p["volume_1m_source"] == "1H_AVG"
    assert sig["max_order_notional_usd"] == p["max_order_notional_usd"] == min(D("0.05") * depth_between, D("0.05") * vol_1m)
    assert p["depth_participation"] <= D("0.05") and p["volume_1m_participation"] <= D("0.05")
    assert p["requested_notional_usd"] is None and p["capped"] is False
    assert not any(isinstance(v, float) for v in p.values())


def test_requested_size_is_cut_to_the_cap_and_logged():
    big = magnet(requested_notional_usd=D("10000000"))
    p = big["participation"]
    assert p["capped"] is True and p["order_notional_usd"] == p["max_order_notional_usd"] < D("10000000")
    small = magnet(requested_notional_usd=D("100"))
    q = small["participation"]
    assert q["capped"] is False and q["order_notional_usd"] == D("100")
    assert q["depth_participation"] == D("100") / q["depth_between_usd"]


def test_one_minute_feed_volume_is_used_when_present_and_can_bind():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("100.60"), volume_1m_usd=D("20000"))
    p = magnet(mkt)["participation"]
    assert p["volume_1m_source"] == "1M_FEED" and p["binding_limit"] == "VOLUME_1M"
    assert p["max_order_notional_usd"] == D("1000")


def test_depth_is_never_extrapolated_past_one_percent():
    mkt = _make_o2_market(mark_px=D("100"), prev_mark_px=D("100.60"))
    cap = liq_mod.o2_participation_cap(liq_mod._coerce_market(mkt, NOW_MS, 30_000), "SHORT", D("0.03"),
                                       liq_mod.O2CascadeConfig())
    assert cap["depth_between_usd"] == D("200000")
    long_cap = liq_mod.o2_participation_cap(liq_mod._coerce_market(mkt, NOW_MS, 30_000), "LONG", D("0.004"),
                                            liq_mod.O2CascadeConfig())
    assert long_cap["depth_between_usd"] == D("200000") * D("0.4")


def test_config_may_tighten_but_never_loosen():
    tight = liq_mod.O2CascadeConfig(max_depth_participation=D("0.01"))
    sig = liq_mod.evaluate_front_run_magnet(
        liq_mod.build_hl_liquidation_map(_make_o2_positions(), _make_o2_market(), NOW_MS), _make_o2_market(), NOW_MS, tight)
    assert sig["participation"]["max_depth_participation"] == D("0.01")
    with pytest.raises(liq_mod.LiqDeskValidationError):
        magnet(cfg=liq_mod.O2CascadeConfig(max_depth_participation=D("0.06")))
    with pytest.raises(liq_mod.LiqDeskValidationError):
        magnet(cfg=liq_mod.O2CascadeConfig(max_volume_1m_participation=D("0.5")))
    with pytest.raises(liq_mod.LiqDeskValidationError):
        magnet(requested_notional_usd=D("-1"))
    with pytest.raises(liq_mod.LiqDeskValidationError):
        magnet(_make_o2_market(volume_1m_usd=D("0")))


def test_ride_chain_is_capped_too():
    mkt = _make_o2_market(mark_px=D("98.40"), prev_mark_px=D("99.50"), recently_fired_cluster_px=D("98.50"),
                          recently_fired_cluster_side="LONG", recently_fired_notional_usd=D("550000"),
                          recently_fired_ts_ms=NOW_MS - 20_000)
    pos = [liq_mod.PublicLeveragedPosition(position_id="c2_down", wallet="w_c2", coin="SOL", side="LONG",
                                           notional_usd=D("700000"), entry_px=D("104"), liq_px=D("95.80"), leverage=D("15"),
                                           ts_ms=NOW_MS - 1_000)]
    lmap = liq_mod.build_hl_liquidation_map(pos, mkt, NOW_MS)
    chain = liq_mod.evaluate_ride_chain(lmap, mkt, NOW_MS, requested_notional_usd=D("5000000"))
    assert chain["active"] is True
    p = chain["participation"]
    assert p["capped"] is True and p["depth_participation"] <= D("0.05") and p["volume_1m_participation"] <= D("0.05")


def test_inactive_decisions_carry_no_size():
    flat = magnet(_make_o2_market(mark_px=D("100"), prev_mark_px=D("100")))
    assert flat["active"] is False and "participation" not in flat
