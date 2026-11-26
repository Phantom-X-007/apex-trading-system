"""Causality and fill-realism tests for the two inefficiency studies (funding mechanics, liquidation cascades, liquidation map).

The rule under test everywhere: changing the future changes nothing before it, and a resting order is filled only by prints strictly
through it after it is live (never at the triggering print, never at the mid)."""
import numpy as np
import pandas as pd
import pytest

from apex.strategies import cascade_study as C
from apex.strategies import funding_mechanics as F
from apex.strategies import liq_map as LM

MIN = 60_000


# ------------------------------------------------------------------ Study 1: funding mechanics
def _prem(n_min=24 * 60, seed=0, start=0):
    rng = np.random.default_rng(seed)
    idx = start + np.arange(n_min, dtype="int64") * MIN
    return pd.DataFrame({"c": rng.normal(0, 3e-4, n_min)}, index=idx)


def test_binance_formula_pins_inside_the_band():
    p = np.array([0.0, 2e-4, -3e-4, 1e-3, -1e-3])
    f = F.binance_formula(p, np.full(5, 8.0), "A")
    assert np.allclose(f[:3], 1e-4)                  # |I - P| <= 5e-4: F = I exactly
    assert np.isclose(f[3], 1e-3 - 5e-4) and np.isclose(f[4], -1e-3 + 5e-4)


def test_predict_uses_only_minutes_closed_by_s_minus_lead_minus_one():
    prem = _prem()
    s = np.array([8 * 60 * MIN, 16 * 60 * MIN], dtype="int64")
    st = pd.DataFrame({"rate": [1e-4, 1e-4], "interval_h": [8.0, 8.0]}, index=s)
    lead = 15
    base = F.predict_binance(prem, st, lead)["pred"].to_numpy()
    fut = prem.copy()
    cut0 = s[0] - (lead + 1) * MIN                   # a bar closing after this is unknown at S - lead (one minute to compute and act)
    fut.loc[fut.index + MIN > cut0, "c"] = 0.05      # change everything after the first settlement's cut
    moved = F.predict_binance(fut, st, lead)["pred"].to_numpy()
    assert moved[0] == base[0]                       # the first settlement's forecast cannot see the change
    assert moved[1] != base[1]                       # the second one's window does contain it
    before = prem.copy()
    before.loc[(before.index >= s[0] - 2 * 60 * MIN) & (before.index + MIN <= cut0), "c"] = 0.05
    assert F.predict_binance(before, st, lead)["pred"].to_numpy()[0] != base[0]


def test_realised_rate_never_enters_the_forecast():
    prem = _prem()
    s = np.array([8 * 60 * MIN], dtype="int64")
    a = F.predict_binance(prem, pd.DataFrame({"rate": [1e-4], "interval_h": [8.0]}, index=s), 5)
    b = F.predict_binance(prem, pd.DataFrame({"rate": [-9e-3], "interval_h": [8.0]}, index=s), 5)
    assert a["pred"].iloc[0] == b["pred"].iloc[0]


def test_close_at_never_reads_a_later_bar():
    o = np.array([0, MIN, 3 * MIN], dtype="int64")       # the bar opening at 2 min is missing
    c = np.array([1.0, 2.0, 4.0])
    v = F.close_at(o, c, np.array([2 * MIN, 3 * MIN, 4 * MIN]))
    assert v[0] == 2.0 and np.isnan(v[1]) and v[2] == 4.0


def test_hl_ctx_prediction_is_causal_and_fails_closed_when_stale():
    t = np.array([0, 50 * MIN, 59 * MIN], dtype="int64")
    f = np.array([1e-5, 2e-5, 3e-5])
    s = np.array([60 * MIN], dtype="int64")
    assert F.hl_predict_from_ctx(t, f, s, 1)[0] == 3e-5
    assert F.hl_predict_from_ctx(t, f, s, 5)[0] == 2e-5 or np.isnan(F.hl_predict_from_ctx(t, f, s, 5)[0])
    assert np.isnan(F.hl_predict_from_ctx(t[:1], f[:1], s, 1)[0])      # 59 min old: unknown, not the last value


def _capture_inputs(seed=1):
    rng = np.random.default_rng(seed)
    hours = 24 * 10
    s = np.arange(1, hours // 8, dtype="int64") * 8 * 60 * MIN
    st = pd.DataFrame({"rate": rng.normal(0, 2e-3, len(s)), "interval_h": 8.0}, index=s)
    hl = pd.Series(rng.normal(1.25e-5, 1e-5, hours), index=np.arange(hours, dtype="int64") * 60 * MIN)
    bo = np.arange(hours * 60, dtype="int64") * MIN
    bs = np.cumsum(rng.normal(0, 1e-5, len(bo)))
    pred = {x: st["rate"].to_numpy() + rng.normal(0, 1e-4, len(s)) for x in F.GRID_X}
    return st, hl, bo, bs, pred


def test_capture_direction_does_not_depend_on_the_realised_rate():
    st, hl, bo, bs, pred = _capture_inputs()
    a = F.capture_trades("BTC", st, pred, hl, bo, bs, 30, 30, 1.0)
    st2 = st.copy()
    st2["rate"] = st2["rate"].sample(frac=1.0, random_state=3).to_numpy()
    b = F.capture_trades("BTC", st2, pred, hl, bo, bs, 30, 30, 1.0)
    assert len(a) > 0
    assert a["settle"].tolist() == b["settle"].tolist() and a["d"].tolist() == b["d"].tolist()


def test_capture_ignores_data_after_its_exit():
    st, hl, bo, bs, pred = _capture_inputs()
    a = F.capture_trades("BTC", st, pred, hl, bo, bs, 30, 30, 1.0)
    last_exit = int(a["exit"].iloc[len(a) // 2])
    bs2 = bs.copy()
    bs2[bo + MIN > last_exit] += 0.5
    hl2 = hl.copy()
    hl2[hl2.index > last_exit] = 0.1
    b = F.capture_trades("BTC", st, pred, hl2, bo, bs2, 30, 30, 1.0)
    keep = a["exit"] <= last_exit
    pd.testing.assert_frame_equal(a[keep].reset_index(drop=True), b[b["exit"] <= last_exit].reset_index(drop=True))


def test_capture_pays_hl_settlements_after_entry_and_up_to_exit():
    t = np.array([0, 60, 120], dtype="int64") * MIN
    v = np.array([1.0, 2.0, 4.0])
    s, n = F.sum_between(t, v, np.array([0]), np.array([120 * MIN]))
    assert s[0] == 6.0 and n[0] == 2                 # the entry instant's payment is not paid; the exit instant's is


def test_round_trip_cost_counts_four_taker_legs():
    c = F.round_trip_cost("BTC", F.BASE)
    assert np.isclose(c, 2 * (5e-4 + 1e-4) + 2 * (4.5e-4 + 2e-4))


# ------------------------------------------------------------------ Study 2: cascades
def _tape(seed=0, hours=30, crash_at_s=None):
    rng = np.random.default_rng(seed)
    t0 = 1_700_000_000_000 - 1_700_000_000_000 % 3_600_000
    n = hours * 3600 * 2
    t = t0 + np.sort(rng.integers(0, hours * 3_600_000, n))
    lp = np.cumsum(rng.normal(0, 2e-5, n))
    px = 100 * np.exp(lp)
    ntl = rng.exponential(1000, n)
    if crash_at_s is not None:
        k = (t - t0) // 1000 >= crash_at_s
        w = k & ((t - t0) // 1000 < crash_at_s + 30)
        px = np.where(k, px * 0.97, px)
        ntl = np.where(w, ntl * 80, ntl)
    hrs = pd.date_range(pd.Timestamp(t0, unit="ms"), periods=hours, freq="h")
    return t, px, ntl, hrs


def test_cascade_signal_is_causal():
    t, px, ntl, hrs = _tape(crash_at_s=26 * 3600)
    g = C.second_grid(t, px, ntl, hrs)
    sig = C.signal_frame(g)
    cut_s = int(g.index[0]) + 25 * 3600
    t2 = t.copy()
    px2 = np.where(t // 1000 >= cut_s, px * 1.5, px)
    sig2 = C.signal_frame(C.second_grid(t2, px2, ntl, hrs))
    before = sig.index < cut_s
    for col in ("r60", "v60", "sd", "vmed"):
        a, b = sig.loc[before, col].to_numpy(), sig2.loc[before, col].to_numpy()
        assert np.array_equal(np.isnan(a), np.isnan(b)) and np.allclose(a[~np.isnan(a)], b[~np.isnan(b)])


def test_cascade_detector_finds_the_planted_crash_and_blocks_30_minutes():
    t, px, ntl, hrs = _tape(crash_at_s=26 * 3600)
    sig = C.signal_frame(C.second_grid(t, px, ntl, hrs))
    ev = C.detect_events(sig, 5.0, 5.0)
    s0 = int(sig.index[0]) - 1 + 26 * 3600
    near = ev[(ev.index >= s0) & (ev.index <= s0 + 60)]
    assert len(near) == 1 and near["D"].iloc[0] < 0
    assert (np.diff(ev.index.to_numpy()) >= C.BLOCK_S).all()


def test_forward_returns_read_only_prices_at_or_before_each_horizon():
    ref_t = np.array([0, 1000, 11_000, 40_000, 61_000], dtype="int64")
    ref_p = np.array([100.0, 100.0, 101.0, 101.0, 99.0])
    fr = C.forward_returns(np.array([0]), np.array([-1.0]), ref_t, ref_p, latency_ms=250, horizons_s=(10, 60))
    assert np.isclose(fr["fr_10s"].iloc[0], 0.0)    # the 101 print is at 11 s, after t_d + 10 s = 10.25 s
    assert np.isclose(fr["fr_60s"].iloc[0], -np.log(101 / 100))   # the 99 print at 61 s is after t_d + 60 s
    stale = C.forward_returns(np.array([0]), np.array([-1.0]), ref_t[:3], ref_p[:3], horizons_s=(60,))
    assert np.isnan(stale["fr_60s"].iloc[0])        # a price 49 s old is not a price


def test_queue_fill_needs_a_print_strictly_through_the_limit_after_it_is_live():
    orders = pd.DataFrame({"side": ["buy"], "tau": [0], "live0": [1_000], "live1": [11_000], "limit": [100.0]})
    t = np.array([900, 2_000, 3_000, 4_000], dtype="int64")
    px = np.array([90.0, 100.0, 100.0, 100.0])       # through before live; then only AT the limit (queued ahead of us)
    v = np.array([1e6, 1e6, 1e6, 1e6])
    assert len(C.queue_fills(orders, t, px, v, 10_000)) == 0
    px2 = np.array([90.0, 100.0, 99.99, 99.0])
    v2 = np.array([1e6, 1e6, 4_000.0, 1e6])
    f = C.queue_fills(orders, t, px2, v2, 10_000)
    assert len(f) == 1 and f["t_fill"].iloc[0] == 4_000 and f["frac"].iloc[0] == 1.0
    assert f["limit"].iloc[0] == 100.0                # filled at our limit, not at the better print
    f3 = C.queue_fills(orders, t[:3], px2[:3], v2[:3], 10_000)
    assert np.isclose(f3["frac"].iloc[0], 0.4)        # 4,000 of 10,000 printed through: a partial fill


def test_queue_fill_ignores_prints_after_the_order_is_replaced():
    orders = pd.DataFrame({"side": ["sell"], "tau": [0], "live0": [250], "live1": [10_250], "limit": [101.0]})
    f = C.queue_fills(orders, np.array([10_250], dtype="int64"), np.array([105.0]), np.array([1e6]), 10_000)
    assert len(f) == 0


def test_lp_trades_hold_one_position_per_side_and_pay_the_taker_exit():
    fills = pd.DataFrame({"side": ["buy", "buy", "buy"], "tau": [0, 10, 400], "limit": [100.0, 99.0, 98.0],
                          "t_fill": [1_000, 20_000, 400_000], "frac": [1.0, 1.0, 1.0]})
    cfg = C.LPConfig(k=3, hold_s=60, mode="always")
    tr = C.lp_trades(fills, cfg, lambda side, t: 100.0, C.HL_PROD, slip=1e-4)
    assert tr["t_fill"].tolist() == [1_000, 400_000]  # the second fill lands while the first is held
    assert np.isclose(tr["pnl"].iloc[0], 0.0 - 1e-4 - C.HL_PROD.maker - C.HL_PROD.taker)


def test_lp_orders_are_pegged_to_the_past_mid_and_live_after_latency():
    mid_t = np.array([0, 5_000, 10_000], dtype="int64")
    mid_p = np.array([100.0, 101.0, 102.0])
    atr = pd.Series([0.001], index=np.array([0], dtype="int64"))
    o = C.lp_orders(mid_t, mid_p, atr, np.array([5, 9], dtype="int64"), C.LPConfig(k=2, hold_s=60, mode="always"))
    b = o[o["side"] == "buy"].sort_values("tau")
    assert np.allclose(b["limit"].to_numpy(), [101.0 * np.exp(-0.002), 101.0 * np.exp(-0.002)])  # 10 s mid is the future at tau 9
    assert (b["live0"].to_numpy() == np.array([5_250, 9_250])).all()


def test_armed_orders_only_rest_against_the_cascade_inside_the_window():
    mid_t = np.array([0], dtype="int64")
    mid_p = np.array([100.0])
    atr = pd.Series([0.001], index=np.array([0], dtype="int64"))
    tau = np.array([5, 15, 400], dtype="int64")
    o = C.lp_orders(mid_t, mid_p, atr, tau, C.LPConfig(k=2, hold_s=60, mode="armed", arm_s=300),
                    arm=(np.array([10], dtype="int64"), np.array([-1.0])))
    o = o[o["tau"] <= 30]                               # the 30 s staleness limit drops tau 400 anyway
    assert o["side"].tolist() == ["buy"] and o["tau"].tolist() == [15]


def test_bar_lp_enters_only_after_the_event_bar():
    idx = np.arange(200, dtype="int64") * MIN
    c = np.full(200, 100.0)
    h, l = c * 1.001, c * 0.999
    l[150] = 90.0                                       # the event bar itself trades far through; it must not be the fill bar
    bars = pd.DataFrame({"o": c, "h": h, "l": l, "c": c, "qv": 1.0}, index=idx)
    ev = pd.DataFrame({"i": [150], "D": [-1.0]}, index=idx[[150]])
    tr = C.bar_armed_lp(bars, ev, k=3, hold_bars=5, fees=C.BN_PROD, slip=0.0)
    assert len(tr) == 0


def test_random_directions_find_nothing_on_a_random_walk():
    rng = np.random.default_rng(7)
    t = np.arange(0, 3_600_000 * 48, 1000, dtype="int64")
    p = 100 * np.exp(np.cumsum(rng.normal(0, 1e-4, len(t))))
    ev = rng.integers(100, 48 * 3600 - 400, 400)
    fr = C.forward_returns(ev.astype("int64"), rng.choice([-1.0, 1.0], 400), t, p, horizons_s=(300,))
    assert abs(fr["fr_300s"].mean()) < 4 * fr["fr_300s"].std() / np.sqrt(400)


# ------------------------------------------------------------------ liquidation map
def test_liq_map_bins_and_inverted_positions():
    pos = [{"coin": "BTC", "szi": 1.0, "liq_px": 95.0}, {"coin": "BTC", "szi": -2.0, "liq_px": 110.0},
           {"coin": "BTC", "szi": 1.0, "liq_px": 101.0}, {"coin": "BTC", "szi": 1.0, "liq_px": None}]
    m = LM.build_map(pos, {"BTC": 100.0})["BTC"]
    assert m["long"] == {-20: 100.0} and m["short"] == {40: 200.0}
    assert m["inverted"] == 100.0 and m["long_ntl"] == 300.0 and m["long_mapped"] == 100.0


def test_level_hit_reads_only_bars_after_the_snapshot():
    idx = np.arange(0, 100, dtype="int64") * MIN
    bars = pd.DataFrame({"h": 101.0, "l": 99.0, "c": 100.0}, index=idx)
    bars.loc[idx[5], "l"] = 90.0                       # before the snapshot: must be ignored
    assert LM.level_hit(bars, 95.0, "long", int(idx[10])) == (False, False)
    bars.loc[idx[20], "l"] = 94.0
    assert LM.level_hit(bars, 95.0, "long", int(idx[10])) == (True, True)


def test_rank_addresses_by_notional():
    tr = pd.DataFrame({"px": [10.0, 10.0], "sz": [1.0, 5.0], "buyer": ["0xa", "0xb"], "seller": ["0xc", "0xa"]})
    assert LM.rank_addresses(tr, 2) == ["0xa", "0xb"]
