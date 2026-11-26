"""gold_sar engine tests, synthetic ticks only (docs/pending/gold_sar_scalper.md).

Covers the state machine (entry, SL, reverse, re-arm), trail activation and step, the stops-level and freeze-level guards, the modify throttle, the
no-two-positions guard, sessions and the daily cap, cost charging and the fill model, causality (changing the future changes nothing before it), tick
compaction, the trade-sign quote rebuild, the controls, the MT5 clock conversion, swaps, and that the EA exposes the same parameters as the simulator.
"""
from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.gold_sar import EXECUTION_MODE, LIVE_ORDER_CAPABLE
from apex.gold_sar import controls, costs, engine, params, stats, ticks
from apex.gold_sar.fills import FillModel, fill_price
from apex.gold_sar.params import SARParams

ROOT = Path(__file__).resolve().parents[1]
T0 = int(pd.Timestamp("2026-01-05 10:00:00").value // 10 ** 6)       # a Monday, inside london_ny
GROSS = costs.VENUES["gross"]
PAR = FillModel.parity(0.01)
BASE = SARParams(trail_start=0.30, max_mods_per_sec=0)


def mk(rows, t0=T0, step_ms=1000):
    t = np.array([t0 + int(round(r[0] * step_ms)) for r in rows], dtype=np.int64)
    bid = np.array([r[1] for r in rows], float)
    ask = np.array([r[2] for r in rows], float)
    return t, bid, ask, np.ones(len(rows))


def go(rows, p=BASE, cost=GROSS, fill=PAR, log=True, **kw):
    t, b, a, n = mk(rows, **kw)
    return engine.run(t, b, a, n, p.vector(cost, fill), log_events=log)


def ev_names(res):
    return list(res.events["event"])


def test_paper_only_flags():
    assert EXECUTION_MODE == "PAPER_SHADOW_ONLY" and LIVE_ORDER_CAPABLE is False


def test_entry_trail_step_and_reverse():
    rows = [(0, 100.00, 100.10), (1, 100.20, 100.30), (2, 100.31, 100.41), (3, 100.72, 100.82), (4, 100.74, 100.84), (5, 100.77, 100.87),
            (6, 100.40, 100.50), (7, 100.60, 100.70), (8, 100.50, 100.60)]
    r = go(rows)
    tr = r.trades
    assert list(tr.side) == [1, -1, 1]
    # long: buy stop 100.40 filled at the triggering ask 100.41; SL trailed 100.11 -> 100.42 -> 100.47 (100.44 was under the 0.05 step)
    assert tr.px0[0] == pytest.approx(100.41) and tr.trig0[0] == pytest.approx(100.40)
    assert tr.trig1[0] == pytest.approx(100.47) and tr.px1[0] == pytest.approx(100.40)        # gapped through the SL: filled at the gap price
    sl_mods = r.events[r.events.event == "modify_sl"].px.round(2).tolist()
    assert sl_mods[:3] == [100.11, 100.42, 100.47]
    # the reverse short opened on the same tick at the same price, SL reset to fill + init_stop, buy stop there
    assert tr.t0[1] == tr.t1[0] and tr.px0[1] == pytest.approx(100.40)
    assert 100.70 in r.events[r.events.event == "modify_sl"].px.round(2).tolist()
    assert tr.px1[1] == pytest.approx(100.70) and tr.reason[1] == 1
    assert tr.reason[2] == 5                                                                   # closed at the end of the data
    assert tr.pnl.round(6).tolist() == [-0.10, -3.00, -2.00]


def test_rev_gap_stopout_goes_flat_and_rearms_next_tick():
    p = replace(BASE, rev_gap=0.10)
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (2, 100.05, 100.15), (3, 100.10, 100.20), (4, 100.12, 100.22)]
    r = go(rows, p)
    assert len(r.trades) == 1 and r.trades.side[0] == 1 and r.trades.pnl[0] == pytest.approx(-3.6)
    e = r.events
    t2, t3 = T0 + 2000, T0 + 3000
    assert ((e.t == t2) & (e.event == "cancel_stop")).any()                     # the unreached reverse stop is cancelled
    placed = e[(e.t == t3) & e.event.isin(["place_buy_stop", "place_sell_stop"])].px.round(2).tolist()
    assert sorted(placed) == [99.80, 100.50]                                   # re-armed both sides from tick 3's quote
    assert not ((e.t == t2) & e.event.isin(["place_buy_stop", "place_sell_stop"])).any()


def test_no_rearm_keeps_the_resting_stop():
    p = replace(BASE, rev_gap=0.10, rearm_after_stopout=False)
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (2, 100.05, 100.15), (3, 99.95, 100.05), (4, 99.90, 100.00)]
    r = go(rows, p)
    assert list(r.trades.side) == [1, -1]
    assert r.trades.trig0[1] == pytest.approx(100.01) and r.trades.px0[1] == pytest.approx(99.95)


def test_trail_start_gate():
    # +0.29 of profit is not enough with trail_start 0.30; the SL stays at fill - init_stop
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (2, 100.70, 100.80), (3, 100.69, 100.79)]
    r = go(rows)
    assert r.events[r.events.event == "modify_sl"].px.round(2).tolist() == [100.11]
    r0 = go(rows, replace(BASE, trail_start=0.0))
    assert r0.events[r0.events.event == "modify_sl"].px.round(2).tolist() == [100.11, 100.40]


def test_stops_level_guard_skips_the_modify():
    p = replace(BASE, init_stop=0.50, rev_sl=0.50, trail_dist=0.20, trail_start=0.0, stops_level=0.30)
    rows = [(0, 100.00, 100.10), (1, 100.51, 100.61), (2, 100.80, 100.90), (3, 100.95, 101.05), (4, 101.10, 101.20)]
    r = go(rows, p)
    e = r.events
    assert (e.event == "skip_stops_level").sum() == 2                          # ticks 2 and 3; tick 4 is the end of the data
    assert e[e.event == "modify_sl"].empty or (e[e.event == "modify_sl"].px.round(2) == 100.11).all()


def test_freeze_level_guard():
    p = replace(BASE, trail_dist=0.20, freeze_level=0.30)
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (2, 100.80, 100.90), (3, 100.86, 100.96), (4, 100.87, 100.97)]
    r = go(rows, p)
    e = r.events
    assert e[e.event == "modify_sl"].px.round(2).tolist() == [100.11, 100.60]
    assert (e.event == "skip_freeze_level").sum() >= 1


def test_modify_throttle_caps_modifies_per_second():
    p = replace(BASE, trail_start=0.0, trail_step=0.01, max_mods_per_sec=2)
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41)] + [(1 + 0.1 * k, 100.41 + 0.05 * k, 100.51 + 0.05 * k) for k in range(1, 31)]
    r = go(rows, p)
    m = r.events[r.events.event == "modify_sl"].t.to_numpy()
    for x in m:                                               # never more than 2 modifies of the SL in any 1-second window
        assert ((m > x - 1000) & (m <= x)).sum() <= 2
    assert (r.events.event == "skip_throttle").sum() > 0
    free = go(rows, replace(p, max_mods_per_sec=0))
    assert (free.events.event == "modify_sl").sum() > len(m)


def test_never_two_positions_guard_closes_the_old_leg_first():
    # force the reverse stop above the SL (a negative gap cannot be set from a .set file; here it stands in for a refused SL modify)
    p = replace(BASE, rev_gap=-0.05)
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (2, 100.15, 100.25), (3, 100.15, 100.25)]
    r = go(rows, p)
    tr = r.trades
    assert tr.reason[0] == 3                                  # guard_close
    assert tr.t1[0] == tr.t0[1] and tr.side[1] == -1
    assert "guard_close" in ev_names(r)


def test_positions_never_overlap_on_random_walks():
    rng = np.random.default_rng(1)
    n = 30_000
    mid = 2000 + np.cumsum(rng.choice([-0.02, -0.01, 0, 0.01, 0.02], n, p=[0.15, 0.2, 0.3, 0.2, 0.15]))
    spr = rng.choice([0.05, 0.10, 0.15], n)
    t = T0 + np.cumsum(rng.integers(20, 400, n))
    bid, ask = np.round(mid - spr / 2, 2), np.round(mid + spr / 2, 2)
    for p in params.grid()[::17]:
        r = engine.run(t, bid, ask, np.ones(n), p.vector(costs.VENUES["icm_raw"], FillModel()))
        tr = r.trades
        assert (tr.t0.to_numpy()[1:] >= tr.t1.to_numpy()[:-1]).all()
        assert (tr.t1 >= tr.t0).all() and not r.overflow


def test_fees_and_pnl_charged_per_fill():
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (2, 100.05, 100.15), (3, 100.06, 100.16)]
    ecn = costs.VENUES["icm_raw"]
    r = go(rows, cost=ecn)
    tr = r.trades.iloc[0]
    assert tr.fees == pytest.approx(2 * 0.035 * 10)
    assert tr.pnl == pytest.approx((100.05 - 100.41) * 10 - 0.70)
    bp = costs.VenueCost("x", taker_bp=5.0)
    rb = go(rows, cost=bp).trades.iloc[0]
    assert rb.fees == pytest.approx(5e-4 * 10 * (rb.px0 + rb.px1))
    assert go(rows, cost=bp.doubled()).trades.iloc[0].fees == pytest.approx(2 * rb.fees)


def test_fill_model_speed_slippage_and_stresses():
    f = FillModel(tick=0.01, slip_per_update=0.25, free_updates=4, cap_ticks=10)
    assert fill_price(1, 100.0, 100.1, 4, f.tick, f.slip_per_update, f.free_updates, f.cap_ticks, 0, 0, True) == pytest.approx(100.1)
    assert fill_price(1, 100.0, 100.1, 12, f.tick, f.slip_per_update, f.free_updates, f.cap_ticks, 0, 0, True) == pytest.approx(100.12)
    assert fill_price(-1, 100.0, 100.1, 1000, f.tick, f.slip_per_update, f.free_updates, f.cap_ticks, 0, 0, True) == pytest.approx(99.9)
    assert fill_price(-1, 100.0, 100.1, 0, 0.01, 0, 0, 0, 1, 0, True) == pytest.approx(99.99)          # +1 tick on a stop
    assert fill_price(-1, 100.0, 100.1, 0, 0.01, 0, 0, 0, 1, 0, False) == pytest.approx(100.0)         # not on a market order
    assert fill_price(1, 100.0, 100.1, 0, 0.01, 0, 0, 0, 0, 1, False) == pytest.approx(100.15)         # double cost: half a spread more


def test_causality_future_changes_nothing_before_it():
    rng = np.random.default_rng(7)
    n = 20_000
    mid = 2000 + np.cumsum(rng.normal(0, 0.03, n))
    t = T0 + np.cumsum(rng.integers(50, 600, n))
    spr = np.full(n, 0.10)
    bid, ask = np.round(mid - spr / 2, 2), np.round(mid + spr / 2, 2)
    p = replace(BASE, max_mods_per_sec=2)
    v = p.vector(costs.VENUES["icm_raw"], FillModel())
    base = engine.run(t, bid, ask, np.ones(n), v, log_events=True)
    for k in (5_000, 12_000):
        b2, a2 = bid.copy(), ask.copy()
        shock = np.round(rng.normal(0, 1.0, n - k).cumsum(), 2)
        b2[k:] += shock
        a2[k:] += shock
        alt = engine.run(t, b2, a2, np.ones(n), v, log_events=True)
        cut = t[k]
        x = base.trades[base.trades.t1 < cut].reset_index(drop=True)
        y = alt.trades[alt.trades.t1 < cut].reset_index(drop=True)
        pd.testing.assert_frame_equal(x, y)
        ex = base.events[base.events.t < cut].reset_index(drop=True)
        ey = alt.events[alt.events.t < cut].reset_index(drop=True)
        pd.testing.assert_frame_equal(ex, ey)


def test_compaction_leaves_trades_unchanged():
    rng = np.random.default_rng(3)
    n = 8_000
    mid = 2000 + np.cumsum(rng.choice([-0.01, 0, 0.01], n))
    reps = rng.integers(1, 6, n)
    mid = np.repeat(mid, reps)
    m = len(mid)
    t = T0 + np.cumsum(rng.integers(1, 60, m))
    bid, ask = np.round(mid - 0.05, 2), np.round(mid + 0.05, 2)
    n1 = ticks.updates_in_last_second(t)
    tc, bc, ac, nc = ticks.compact(t, bid, ask, n1)
    assert len(tc) < m
    for p in params.grid()[::23]:
        p = replace(p, max_mods_per_sec=0)
        v = p.vector(costs.VENUES["icm_raw"], FillModel())
        full = engine.run(t, bid, ask, n1, v).trades
        comp = engine.run(tc, bc, ac, nc, v).trades
        pd.testing.assert_frame_equal(full, comp)


def test_bounce_quote_rebuild_is_causal_and_uses_the_trade_side():
    t = np.array([0, 100, 200, 300, 2000, 2100], dtype=np.int64)
    px = np.array([100.00, 100.03, 100.00, 100.03, 100.10, 100.10])
    bm = np.array([True, False, True, False, True, True])
    bid, ask = ticks.bounce_quotes(t, px, bm, 0.01, 2, 1000)
    assert bid[0] == pytest.approx(100.00) and ask[0] == pytest.approx(100.01)    # before any pair: one tick
    assert ask[1] == pytest.approx(100.03) and bid[1] == pytest.approx(100.02)
    assert bid[2] == pytest.approx(100.00) and ask[2] == pytest.approx(100.03)    # block of 2 pairs done: s = 0.03
    b2, a2 = ticks.bounce_quotes(t[:3], px[:3], bm[:3], 0.01, 2, 1000)
    assert np.allclose(b2, bid[:3]) and np.allclose(a2, ask[:3])
    df = pd.DataFrame({"t_ms": t, "px": px, "qty": 1.0, "bm": bm})
    q = ticks.quotes_from_trades(df, tick=0.01, block=2)
    assert (q.ask >= q.bid).all() and q.tick == 0.01


def test_sessions_close_at_20_utc_and_skip_weekends():
    p = replace(BASE, sessions="london_ny")
    t_late = int(pd.Timestamp("2026-01-05 19:59:50").value // 10 ** 6)
    rows = [(0, 100.00, 100.10), (2, 100.31, 100.41), (5, 100.35, 100.45), (10, 100.36, 100.46), (20, 100.37, 100.47)]
    r = go(rows, p, t0=t_late)
    tr = r.trades
    assert len(tr) == 1 and tr.reason[0] == 2
    assert tr.t1[0] == int(pd.Timestamp("2026-01-05 20:00:00").value // 10 ** 6)
    sat = int(pd.Timestamp("2026-01-10 10:00:00").value // 10 ** 6)
    r2 = go(rows, p, t0=sat)
    assert r2.trades.empty and not r2.events.event.str.startswith("place").any()


def test_daily_loss_cap_flattens_and_waits_for_the_next_day():
    p = replace(BASE, daily_loss_cap_usd=2.0)
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (2, 100.05, 100.15), (3, 99.60, 99.70), (4, 99.00, 99.10), (5, 98.0, 98.1)]
    r = go(rows, p)
    assert len(r.trades) == 2 and r.trades.reason.tolist() == [1, 4]       # the reverse opened, then the cap closed it
    nxt = int(pd.Timestamp("2026-01-06 00:00:01").value // 10 ** 6)
    t, b, a, n = mk(rows)
    t = np.concatenate([t, [nxt, nxt + 1000, nxt + 2000]])
    b = np.concatenate([b, [98.0, 98.4, 98.5]])
    a = np.concatenate([a, [98.1, 98.5, 98.6]])
    r2 = engine.run(t, b, a, np.ones(len(t)), p.vector(GROSS, PAR), log_events=True)
    assert len(r2.trades) == 3 and r2.trades.t0.iloc[-1] >= nxt


def test_bar_close_mode_trails_only_on_new_bars():
    p = replace(BASE, trail_mode="bar_close", trail_start=0.0)
    start = int(pd.Timestamp("2026-01-05 10:01:00").value // 10 ** 6)
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (30, 100.90, 101.00), (60, 101.00, 101.10), (239, 101.20, 101.30), (241, 101.10, 101.20),
            (250, 101.15, 101.25)]
    r = go(rows, p, t0=start)
    mods = r.events[r.events.event == "modify_sl"]
    trail = mods[mods.px.round(2) != 100.11]
    assert len(trail) == 1
    assert trail.t.iloc[0] == start + 241_000                                 # first tick of the 10:05 bar
    assert trail.px.iloc[0] == pytest.approx(101.20 - 0.30)                   # best bid through the closed bar


def test_controls_c1_c2_c3():
    rng = np.random.default_rng(11)
    n = 40_000
    mid = 2000 + np.cumsum(rng.normal(0, 0.04, n))
    t = T0 + np.cumsum(rng.integers(100, 900, n))
    bid, ask = np.round(mid - 0.05, 2), np.round(mid + 0.05, 2)
    tk = ticks.Ticks(t, bid, ask, np.ones(n), 0.01)
    p = replace(BASE, max_mods_per_sec=2)
    v = p.vector(costs.VENUES["icm_raw"], FillModel())
    rule = engine.run(t, bid, ask, np.ones(n), v).trades
    c2 = engine.run(t, bid, ask, np.ones(n), controls.c2_params(p).vector(costs.VENUES["icm_raw"], FillModel())).trades
    assert not c2.t0.isin(c2.t1).any()                                       # no reversals: an entry never sits on an exit tick
    c1 = engine.run(t, bid, ask, np.ones(n), controls.c1_params(p, 5).vector(costs.VENUES["icm_raw"], FillModel())).trades
    assert c1.kind0.iloc[0] == 1
    c3 = controls.c3_trades(tk, v, rule, seed=1)
    assert abs(len(c3) - len(rule)) <= 0.1 * len(rule)
    assert c3.kind0.eq(1).all() and set(np.unique(c3.side)) <= {-1.0, 1.0}
    assert (c3.t0.to_numpy()[1:] >= c3.t1.to_numpy()[:-1]).all()


def test_grid_is_the_registered_216_points():
    g = params.grid()
    assert len(g) == 216 and len({tuple(sorted(x.as_dict().items())) for x in g}) == 216
    assert all(x.rev_sl == x.init_stop for x in g)
    s = SARParams().scaled(10.0, 0.1)
    assert s.init_stop == pytest.approx(3.0) and s.trail_step == pytest.approx(0.5)


def test_mt5_server_clock_to_utc():
    from apex.gold_sar.ticks import server_to_utc_ms
    w = int(pd.Timestamp("2026-01-15 10:00").value // 10 ** 6)     # US winter: server = UTC+2
    s = int(pd.Timestamp("2026-07-15 10:00").value // 10 ** 6)     # US summer: server = UTC+3
    out = server_to_utc_ms(np.array([w, s], dtype=np.int64))
    assert out[0] == w - 2 * 3_600_000 and out[1] == s - 3 * 3_600_000


def test_swap_nights_and_triple_wednesday():
    tr = pd.DataFrame({"t0": [int(pd.Timestamp("2026-01-06 20:00").value // 10 ** 6)],      # Tuesday 15:00 New York
                       "t1": [int(pd.Timestamp("2026-01-08 21:00").value // 10 ** 6)],      # Thursday 16:00 New York
                       "side": [1.0], "qty": [10.0]})
    c = costs.swap_cost(tr, swap_long_per_unit=-0.5, swap_short_per_unit=0.1)
    assert c[0] == pytest.approx(4 * 0.5 * 10)                   # Tuesday night 1 + Wednesday night 3
    tr.loc[0, "t1"] = int(pd.Timestamp("2026-01-08 23:00").value // 10 ** 6)                    # past Thursday's 17:00 too
    assert costs.swap_cost(tr, -0.5, 0.1)[0] == pytest.approx(5 * 0.5 * 10)


def test_ea_exposes_the_simulator_parameters():
    src = (ROOT / "mt5" / "GoldSAR.mq5").read_text(encoding="utf-8")
    inputs = set(re.findall(r"^input\s+\w+\s+(\w+)\s*=", src, flags=re.M))
    need = {"InpLots", "InpInitStop", "InpRevGap", "InpTrailDist", "InpTrailStart", "InpTrailStep", "InpTrailMode", "InpRevSL", "InpMaxSpread",
            "InpSessions", "InpSessionStartMin", "InpSessionEndMin", "InpNewsBlackoutMin", "InpMaxFlipsPerHour", "InpDailyLossCapUSD",
            "InpDailyProfitLockUSD", "InpFirstEntry", "InpRearmAfterStopout", "InpMaxModsPerSec", "InpMagic", "InpLogCsv"}
    assert need <= inputs, need - inputs
    init = src[src.index("int OnInit()"):src.index("void OnDeinit")]
    assert "ACCOUNT_TRADE_MODE_REAL" in init and "INIT_FAILED" in init and "MQL_TESTER" in init    # refuses a real account outside the tester


def test_day_totals_match_the_trade_rows():
    rng = np.random.default_rng(5)
    n = 50_000
    mid = 2000 + np.cumsum(rng.normal(0, 0.03, n))
    t = T0 + np.cumsum(rng.integers(500, 6000, n))
    bid, ask = np.round(mid - 0.05, 2), np.round(mid + 0.05, 2)
    v = replace(BASE, max_mods_per_sec=2).vector(costs.VENUES["binance_um"], FillModel())
    tr = engine.run(t, bid, ask, np.ones(n), v).trades
    days = stats.trading_days(t)
    dd = engine.run_days(t, bid, ask, np.ones(n), v, days)
    assert int(dd.trades.sum()) == len(tr)
    np.testing.assert_allclose(dd.net.to_numpy(), stats.daily_pnl(tr, days).to_numpy(), atol=1e-6)
    np.testing.assert_allclose(dd.fees.sum(), tr.fees.sum(), rtol=1e-9)


def test_mt5_trade_session_mask():
    from apex.gold_sar import mt5io
    sess = pd.DataFrame({"day_of_week": [1, 1], "index": [0, 1], "from_sec": [3600, 13 * 3600], "to_sec": [12 * 3600, 23 * 3600]})
    mon = int(pd.Timestamp("2026-02-02").value // 10 ** 6)                       # a Monday on the server clock
    t = np.array([mon + 30 * 60_000, mon + 2 * 3_600_000, mon + 12 * 3_600_000 + 1, mon + 22 * 3_600_000, mon + 23 * 3_600_000,
                  mon + 86_400_000 + 2 * 3_600_000])
    assert mt5io.trade_session_mask(t, sess).tolist() == [False, True, False, True, False, False]


def test_fill_latency_fills_at_the_first_tick_after_the_delay():
    rows = [(0, 100.00, 100.10), (1, 100.31, 100.41), (1.001, 100.40, 100.50), (1.050, 100.60, 100.70), (2, 100.62, 100.72)]
    r0 = go(rows)                                                       # registered rule: the triggering tick
    assert r0.trades.px0[0] == pytest.approx(100.41)
    r1 = go(rows, replace(BASE, fill_latency_ms=1))                    # after the same-ms burst: the next tick
    assert r1.trades.px0[0] == pytest.approx(100.50) and r1.trades.trig0[0] == pytest.approx(100.40)
    r50 = go(rows, replace(BASE, fill_latency_ms=50))
    assert r50.trades.px0[0] == pytest.approx(100.70)
    # with no trigger, latency changes nothing
    flat = [(0, 100.00, 100.10), (1, 100.05, 100.15), (2, 100.02, 100.12)]
    assert go(flat, replace(BASE, fill_latency_ms=50)).events.equals(go(flat).events)


def test_mt5_eet_clock_rule():
    from apex.gold_sar.ticks import server_to_utc_ms
    ms = lambda s: int(pd.Timestamp(s).value // 10 ** 6)
    # 2026-03-16: US already on summer time, EU not yet -> the two rules differ by an hour
    x = server_to_utc_ms(np.array([ms("2026-03-16 10:00")]), "eet")[0]
    y = server_to_utc_ms(np.array([ms("2026-03-16 10:00")]), "ny7")[0]
    assert x == ms("2026-03-16 08:00") and y == ms("2026-03-16 07:00")
    assert server_to_utc_ms(np.array([ms("2026-07-15 10:00")]), "eet")[0] == ms("2026-07-15 07:00")


def test_days_fold_weekend_pnl_into_the_next_trading_day():
    from apex.gold_sar.study import Days
    day = lambda s: int(pd.Timestamp(s).value // 86_400_000_000_000)
    t = np.array([int(pd.Timestamp(x).value // 10 ** 6) for x in ["2026-01-02 10:00", "2026-01-03 10:00", "2026-01-04 23:00", "2026-01-05 10:00"]])
    d = Days.of(t)                                              # Fri, Sat, Sun, Mon quoted: a 24/7 source
    assert not d.weekday_src and list(d.wk) == [day("2026-01-02"), day("2026-01-05")]
    dense = np.array([1.0, 2.0, 3.0, 4.0])                      # P&L by exit day Fri..Mon
    wk = SARParams(sessions="london_ny")
    s, ann = d.series(dense, wk)
    assert ann == 252.0 and s.tolist() == [1.0, 9.0]            # Saturday and Sunday closes fold into Monday, nothing is dropped
    s2, ann2 = d.series(dense, SARParams())
    assert ann2 == 365.0 and s2.sum() == dense.sum()
    mt5 = Days.of(t[[0, 2, 3]])                                 # no Saturday ticks: an MT5-like source with a Sunday-evening open
    assert mt5.weekday_src and mt5.keep(SARParams())[1] == 252.0


def test_c3_matches_the_rule_trade_count_under_london_ny():
    rng = np.random.default_rng(2)
    n = 120_000
    t = T0 + np.cumsum(rng.integers(5_000, 15_000, n))           # about 14 days of 24/7 quotes
    mid = 2000 + np.cumsum(rng.normal(0, 0.05, n))
    bid, ask = np.round(mid - 0.05, 2), np.round(mid + 0.05, 2)
    tk = ticks.Ticks(t, bid, ask, np.ones(n), 0.01)
    p = replace(BASE, sessions="london_ny", rev_gap=0.20, max_mods_per_sec=2)
    v = p.vector(costs.VENUES["icm_raw"], FillModel())
    rule = engine.run(t, bid, ask, np.ones(n), v).trades
    c3 = controls.c3_trades(tk, v, rule, seed=3)
    assert len(rule) > 100 and abs(len(c3) - len(rule)) <= 0.05 * len(rule)
