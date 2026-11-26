"""Stop-grid simulator: hand-computed fills, costs, lot progression and every exit variant (offline fixtures)."""
from __future__ import annotations

import numpy as np
import pytest

from apex.strategies.stopgrid import (KIND_CLOSE, KIND_ENTRY, KIND_TP, KIND_TRAIL, OPP_CANCEL, OPP_HEDGE, OPP_SAR,
                                      TP_BASKET, TP_POS, TP_TRAIL, CostModel, GridConfig, Stream,
                                      adverse_fill_window, lot_progression, simulate, summarize)

ZERO = CostModel("zero", taker_bp=0.0, maker_bp=0.0, lat_ms=0, tick=0.01, unit_usd=100.0, fund_interval_ms=0)


def run(px, ts=None, cost=ZERO, hs=0.0, brk=None, **kw):
    """Anchor 100, step 100 bp = 1.0, gap 1 -> buys 101, 102, ...; sells 99, 98, ...; one unit = 1.0 base."""
    px = np.asarray(px, float)
    ts = np.arange(len(px), dtype=np.int64) * 1000 if ts is None else np.asarray(ts, np.int64)
    base = dict(name="t", step_bp=100.0, n_levels=3, gap_steps=1.0, tp_mode=TP_POS, tp_steps=2.0)
    base.update(kw)
    st = Stream.make("t", ts, px, hs=hs, brk=brk)
    return simulate(st, GridConfig(**base), cost, max_log=1000)


def fills(r, kind=None):
    f = r.fills
    m = np.ones(len(f["ts"]), bool) if kind is None else f["kind"] == kind
    return list(zip(f["side"][m].tolist(), f["level"][m].tolist(), np.round(f["px"][m], 6).tolist(),
                    np.round(f["qty"][m], 9).tolist()))


# ------------------------------------------------------------------ lot progression
def test_video_lot_progression_matches_the_clip():
    lots = lot_progression(19, 2.0, 2, "ceil") * 0.01
    assert lots[:7].tolist() == pytest.approx([0.01, 0.02, 0.02, 0.04, 0.04, 0.08, 0.08])
    assert lots[-2:].tolist() == pytest.approx([5.12, 5.12])
    assert lot_progression(19).sum() == 2045            # one side's full ladder in 0.01-lot units
    assert (lot_progression(20, mode="floor") * 0.01)[:4].tolist() == pytest.approx([0.01, 0.01, 0.02, 0.02])
    assert lot_progression(20, mode="floor")[-1] == 512  # 2nd-grid sell side: 20 levels to 5.12
    assert lot_progression(5, ratio=1.0).tolist() == [1, 1, 1, 1, 1]  # flat-sizing control


def test_bad_progression_rejected():
    with pytest.raises(ValueError):
        lot_progression(0)


# ------------------------------------------------------------------ fills
def test_grid_geometry_and_sizes_on_a_clean_up_move():
    r = run([100, 101, 102, 103])
    assert fills(r, KIND_ENTRY) == [(1, 0, 101.0, 1.0), (1, 1, 102.0, 2.0), (1, 2, 103.0, 2.0)]


def test_gap_through_several_levels_fills_all_at_the_gap_price_not_the_levels():
    r = run([100, 103.5])
    assert fills(r, KIND_ENTRY) == [(1, 0, 103.5, 1.0), (1, 1, 103.5, 2.0), (1, 2, 103.5, 2.0)]


def test_sell_side_mirrors():
    r = run([100, 99, 97.2])
    assert fills(r, KIND_ENTRY) == [(-1, 0, 99.0, 1.0), (-1, 1, 97.2, 2.0)]      # 97.2 has not reached 97
    r = run([100, 99, 96.8])
    assert fills(r, KIND_ENTRY) == [(-1, 0, 99.0, 1.0), (-1, 1, 96.8, 2.0), (-1, 2, 96.8, 2.0)]


def test_stop_fill_uses_the_adverse_end_of_a_same_ms_burst():
    # the print at 101 triggers the buy stop, but the sweep continues to 101.7 inside the same millisecond
    r = run([100, 101, 101.7, 101.2], ts=[0, 1000, 1000, 1000], n_levels=1)
    assert fills(r, KIND_ENTRY) == [(1, 0, 101.7, 1.0)]
    hi, lo = adverse_fill_window(np.array([0, 5, 5, 9]), np.array([1.0, 2.0, 0.5, 3.0]), delay_ms=0)
    assert hi.tolist() == [1.0, 2.0, 0.5, 3.0] and lo.tolist() == [1.0, 0.5, 0.5, 3.0]
    hi4, _ = adverse_fill_window(np.array([0, 5, 5, 9]), np.array([1.0, 2.0, 0.5, 3.0]), delay_ms=4)
    assert hi4.tolist() == [1.0, 3.0, 3.0, 3.0]


# ------------------------------------------------------------------ costs
def test_taker_fee_slippage_spread_and_maker_tp_math():
    cost = CostModel("c", taker_bp=5.0, maker_bp=2.0, slip_bp=1.0, lat_ms=0, tick=0.01, unit_usd=100.0,
                     fund_interval_ms=0)
    r = run([100, 101, 103.02], cost=cost, hs=0.05, n_levels=1)
    entry = 101 + 0.05 + 1e-4 * 101
    fee_in = entry * 1.0 * 5e-4
    fee_tp = 103.0 * 1.0 * 2e-4
    assert r.fills["px"][0] == pytest.approx(entry)
    assert r.fills["fee"][0] == pytest.approx(fee_in)
    assert r.fills["kind"][1] == KIND_TP and r.fills["px"][1] == pytest.approx(103.0)
    assert r.fills["fee"][1] == pytest.approx(fee_tp)
    assert r.pnl == pytest.approx(103.0 - entry - fee_in - fee_tp)
    assert r.fees == pytest.approx(fee_in + fee_tp)
    s = summarize(r)
    assert s["gross_pnl"] == pytest.approx(103.0 - entry)
    assert s["breakeven_extra_bp"] == pytest.approx(r.pnl / r.volume_usd * 1e4)


def test_size_impact_adds_slippage_with_notional():
    cost = CostModel("c", 0.0, 0.0, impact_bp_per_10k=10.0, lat_ms=0, tick=0.01, unit_usd=10_000.0,
                     fund_interval_ms=0)
    r = run([100, 101], cost=cost, n_levels=1)
    q = 10_000.0 / 100.0
    assert r.fills["px"][0] == pytest.approx(101 + 10.0 * (101 * q / 1e4) * 1e-4 * 101)


def test_tp_needs_a_print_through_the_limit():
    r = run([100, 101, 103.0, 103.0], n_levels=1)
    assert fills(r, KIND_TP) == []
    r = run([100, 101, 103.0, 103.01], n_levels=1)
    assert fills(r, KIND_TP) == [(-1, 0, 103.0, 1.0)]


def test_quote_stream_triggers_on_ask_and_takes_profit_on_bid():
    cfd = CostModel("cfd", 0.0, 0.0, lat_ms=0, tick=0.01, unit_usd=100.0, trig_on_quote=True, fund_interval_ms=0)
    r = run([100, 100.5, 103.4, 103.5], cost=cfd, hs=0.5, n_levels=1)
    assert fills(r, KIND_ENTRY) == [(1, 0, 101.0, 1.0)]       # ask = 100.5 + 0.5 reaches 101, filled at the ask
    assert fills(r, KIND_TP) == [(-1, 0, 103.0, 1.0)]          # bid = 103.5 - 0.5 reaches the 103 limit


# ------------------------------------------------------------------ exits
def test_position_tp_cycle_and_flat_reanchor():
    r = run([100, 100.5, 101, 102, 104, 103.5, 103, 105.2, 105, 104.0])
    assert r.pnl == pytest.approx(8.0)                         # (103-101)*1 + (104-102)*2 + (105-104)*2
    assert r.cycles["reason"].tolist() == [1]                  # flat after TPs -> re-anchor
    assert r.cycles["pnl"].tolist() == pytest.approx([8.0])


def test_basket_take_profit():
    r = run([100, 101, 102, 103, 103.5, 103.5], tp_mode=TP_BASKET, basket_tp_us=3.0)
    assert r.cycles["reason"][0] == 2
    assert r.cycles["pnl"][0] == pytest.approx(1 * 2.5 + 2 * 1.5 + 2 * 0.5)


def test_trailing_stop_follows_last_fill():
    r = run([100, 101, 102, 103, 104, 102.5, 101.9], n_levels=5, tp_mode=TP_TRAIL, trail_k=2.0, opposite=OPP_CANCEL)
    assert r.cycles["reason"][0] == 3
    assert r.cycles["pnl"][0] == pytest.approx(0.9 - 0.2 - 2.2 - 8.4)
    assert set(r.fills["kind"][r.fills["kind"] != KIND_ENTRY].tolist()) == {KIND_TRAIL}


def test_trailing_stop_follows_price_once_the_ladder_is_used_up():
    r = run([100, 101, 102, 110, 108.5, 107.9], n_levels=2, tp_mode=TP_TRAIL, trail_k=2.0, opposite=OPP_CANCEL)
    assert r.cycles["reason"][0] == 3
    assert r.cycles["pnl"][0] == pytest.approx(1 * 6.9 + 2 * 5.9)


def test_trailing_stop_fires_on_a_perfectly_hedged_basket():
    r = run([100, 101, 99, 99], n_levels=1, tp_mode=TP_TRAIL, trail_k=2.0, opposite=OPP_HEDGE)
    assert r.cycles["reason"][0] == 3
    assert r.cycles["pnl"][0] == pytest.approx(-2.0)


def test_cancel_opposite_lands_after_latency():
    cost = CostModel("z", 0.0, 0.0, lat_ms=500, tick=0.01, unit_usd=100.0, fund_interval_ms=0)
    r = run([100, 101, 99, 98], ts=[0, 100, 200, 700], cost=cost, n_levels=2, tp_mode=0, opposite=OPP_CANCEL)
    assert fills(r, KIND_ENTRY) == [(1, 0, 101.0, 1.0), (-1, 0, 99.0, 1.0)]   # 99 inside the latency, 98 after


def test_stop_and_reverse_closes_the_old_side_and_cancels_its_ladder():
    r = run([100, 101, 102, 99, 98.5, 103], n_levels=3, tp_mode=0, opposite=OPP_SAR)
    closes = fills(r, KIND_CLOSE)
    assert closes[:2] == [(-1, 0, 98.5, 1.0), (-1, 1, 98.5, 2.0)]
    entries = fills(r, KIND_ENTRY)
    assert (1, 2, 103.0, 2.0) not in entries                 # buy ladder cancelled after the reversal
    assert (-1, 0, 99.0, 1.0) in entries


def test_per_cycle_max_loss():
    r = run([100, 101, 102, 100, 100], max_loss_us=3.0)
    assert r.cycles["reason"][0] == 4
    assert r.cycles["pnl"][0] == pytest.approx(-1.0 - 4.0)


def test_time_stop():
    r = run([100, 101, 101.5, 101.4], ts=[0, 1000, 61_000, 62_000], cycle_s=60.0)
    assert r.cycles["reason"][0] == 5
    assert r.cycles["pnl"][0] == pytest.approx(0.4)


def test_minute_reset_reanchors_each_minute():
    r = run([100, 100.5, 100.2, 100.3, 101.3], ts=[0, 30_000, 61_000, 62_000, 63_000], minute_reset=True)
    assert fills(r, KIND_ENTRY) == [(1, 0, 101.3, round(100.0 / 100.3, 9))]  # new grid at 100.3 -> buy at 101.3
    assert r.fills["ts"][0] == 63_000


def test_funding_long_pays_positive_rate_at_settlement():
    cost = CostModel("f", 0.0, 0.0, lat_ms=0, tick=0.01, unit_usd=100.0, fund_interval_ms=3_600_000, fund_rate=1e-4)
    r = run([100, 101, 101.5], ts=[0, 1000, 3_600_500], cost=cost, n_levels=1)
    assert r.funding == pytest.approx(1.0 * 101 * 1e-4)


def test_data_gap_force_closes_at_the_last_price_and_restarts():
    brk = np.array([False, False, False, True, False])
    r = run([100, 101, 101.5, 120, 121.2], brk=brk, n_levels=1)
    assert fills(r, KIND_CLOSE)[0] == (-1, 0, 101.5, 1.0)
    assert r.cycles["reason"][0] == 7
    assert fills(r, KIND_ENTRY)[-1] == (1, 0, 121.2, round(100.0 / 120.0, 9))  # new grid anchored at 120


def test_end_of_data_closes_open_positions():
    r = run([100, 101, 100.2], n_levels=1)
    assert fills(r, KIND_CLOSE) == [(-1, 0, 100.2, 1.0)]
    assert r.pnl == pytest.approx(-0.8)


# ------------------------------------------------------------------ determinism
def _rw(n=20_000, seed=3):
    rng = np.random.default_rng(seed)
    px = np.round(100 * np.exp(np.cumsum(rng.normal(0, 3e-4, n))), 2)
    ts = np.cumsum(rng.integers(1, 400, n)).astype(np.int64)
    return ts, px


def test_deterministic_including_random_anchor_control():
    ts, px = _rw()
    st = Stream.make("rw", ts, px, hs=0.005)
    cost = CostModel("c", 4.5, 1.5, slip_bp=0.5, lat_ms=250, tick=0.01)
    cfg = GridConfig(step_bp=5.0, anchor_jitter_steps=0.9, seed=11, tp_mode=TP_TRAIL, opposite=OPP_CANCEL)
    a, b = simulate(st, cfg, cost, max_log=100), simulate(st, cfg, cost, max_log=100)
    assert a.pnl == b.pnl and np.array_equal(a.equity_h, b.equity_h)
    assert np.array_equal(a.cycles["pnl"], b.cycles["pnl"]) and np.array_equal(a.fills["px"], b.fills["px"])
    c = simulate(st, GridConfig(step_bp=5.0, anchor_jitter_steps=0.9, seed=12, tp_mode=TP_TRAIL,
                                opposite=OPP_CANCEL), cost)
    assert c.pnl != a.pnl


def test_stream_validation():
    with pytest.raises(ValueError):
        Stream.make("x", [2, 1], [1.0, 1.0])
    with pytest.raises(ValueError):
        Stream.make("x", [1, 2], [1.0, np.nan])
    st = Stream.make("x", [0, 10, 500_000], [1.0, 1.0, 1.0], max_gap_ms=60_000)
    assert st.brk.tolist() == [False, False, True]
