"""hl_mm: the queue-aware simulator's fill rules, causality, inventory and loss limits, determinism and fee math.

Offline only: hand-built books and trades, no network, no files outside tmp_path. Registration: docs/pending/hl_mm_engine.md.
"""
from __future__ import annotations

import io
import json
import math
import zipfile

import numpy as np
import pandas as pd
import pytest

from apex.strategies import hl_mm
from apex.strategies.hl_mm import data, fees, lead, policy, risk, sim
from apex.strategies.hl_mm.policy import INF, QuoteParams
from apex.strategies.hl_mm.sim import ASK, BID, Engine, SimConfig

TICK = 0.01


def cfg(**kw) -> SimConfig:
    p = kw.pop("params", QuoteParams(size_usd=1_000.0).no_lead())
    base = dict(maker_bp=0.3, taker_bp=0.9, latency_ms=200, pi_hl_ms=100, pi_bn_ms=10, join_window_ms=150)
    base.update(kw)
    return SimConfig(p, **base)


def engine(**kw) -> Engine:
    e = Engine(cfg(**kw), TICK)
    e.on_quote(0, 10_000, 10_001, 50.0, 50.0)           # 100.00 / 100.01, 50 a side
    return e


def place(e: Engine, side: int, px: int, qty: float, t_eff: int = 1_000) -> None:
    e.actions.append((t_eff, "set", side, px, qty))
    e.advance(t_eff)


# ------------------------------------------------------------------------------------------------ fill realism
def test_no_fill_at_touch_until_the_queue_ahead_is_consumed():
    e = engine()
    place(e, BID, 10_000, 5.0)
    e.on_quote(1_200, 10_000, 10_001, 50.0, 50.0)       # after the join window: queue = 50 displayed
    assert e.live[BID].queue == 50.0
    e.on_trade(2_000, False, 10_000, 30.0)              # a seller takes 30 at our price: 20 still ahead
    assert e.fills == [] and e.live[BID].queue == 20.0
    e.on_trade(2_100, False, 10_000, 22.0)              # 2 past the queue: a partial fill of 2
    assert len(e.fills) == 1 and e.fills[0][3] == pytest.approx(2.0) and e.fills[0][4] == "queue"
    assert e.live[BID].qty == pytest.approx(3.0) and e.inv == pytest.approx(2.0)


def test_a_touch_print_with_no_queue_progress_never_fills():
    e = engine()
    place(e, BID, 10_000, 5.0)
    for k in range(10):
        e.on_trade(2_000 + k, True, 10_001, 1.0)        # buyers lifting the ask: nothing to do with our bid
    assert e.fills == []


def test_join_window_counts_same_block_joiners_ahead():
    e = engine()
    place(e, BID, 10_000, 5.0, t_eff=1_000)
    e.on_quote(1_050, 10_000, 10_001, 80.0, 50.0)       # the block we landed in shows 80: all counted ahead
    assert e.live[BID].queue == 80.0
    e.on_quote(1_500, 10_000, 10_001, 30.0, 50.0)       # later shrink caps the queue at what is displayed
    assert e.live[BID].queue == 30.0
    e.on_quote(1_600, 10_000, 10_001, 90.0, 50.0)       # later growth is behind us
    assert e.live[BID].queue == 30.0


def test_trade_through_fills_in_full_at_our_price():
    e = engine()
    place(e, BID, 10_000, 5.0)
    e.on_trade(2_000, False, 9_999, 0.5)                # a sell prints below our bid
    assert len(e.fills) == 1 and e.fills[0][2] == pytest.approx(100.00) and e.fills[0][3] == 5.0
    assert e.fills[0][4] == "through" and e.live[BID] is None


def test_book_crossing_our_bid_fills_in_full():
    e = engine()
    place(e, BID, 10_000, 5.0)
    e.on_quote(2_000, 9_999, 10_000, 10.0, 7.0)         # the ask comes down to our bid
    assert len(e.fills) == 1 and e.fills[0][4] == "cross" and e.fills[0][3] == 5.0


def test_behind_the_touch_has_unknown_queue_and_fills_only_through():
    e = engine()
    place(e, BID, 9_998, 5.0)
    assert e.live[BID].queue == INF
    e.on_trade(2_000, False, 9_998, 100.0)              # prints at our level while it is not the touch: no fill
    assert e.fills == []
    e.on_quote(2_100, 9_998, 10_000, 40.0, 5.0)         # our level becomes the touch: everything displayed is ahead
    assert e.live[BID].queue == 40.0
    e.on_trade(2_200, False, 9_997, 1.0)                # a print below us
    assert len(e.fills) == 1 and e.fills[0][4] == "through"


def test_inside_the_spread_is_first_in_line():
    e = engine()
    e.on_quote(0, 10_000, 10_004, 50.0, 50.0)
    place(e, BID, 10_002, 5.0)
    assert e.live[BID].queue == 0.0
    e.on_trade(2_000, False, 10_002, 1.5)
    assert len(e.fills) == 1 and e.fills[0][3] == pytest.approx(1.5)


def test_post_only_order_that_would_cross_is_rejected():
    e = engine()
    place(e, BID, 10_001, 5.0)                          # at the ask: post-only refuses it
    assert e.live[BID] is None and e.n_rejects == 1 and e.fills == []


def test_latency_old_quote_fills_until_the_cancel_lands_and_cancels_beat_same_block_trades():
    e = engine(latency_ms=200)
    place(e, BID, 10_000, 5.0)
    e.on_quote(1_100, 10_000, 10_001, 50.0, 50.0)
    e.actions.append((3_000, "set", BID, None, 0.0))    # a cancel decided at 2,800 lands at 3,000
    e.on_trade(2_999, False, 9_999, 1.0)                # one ms before: the old quote is swept
    assert len(e.fills) == 1
    e2 = engine(latency_ms=200)
    place(e2, BID, 10_000, 5.0)
    e2.actions.append((3_000, "set", BID, None, 0.0))
    e2.on_trade(3_000, False, 9_999, 1.0)               # same block as the cancel: the cancel goes first
    assert e2.fills == []


def test_decision_reaches_the_venue_only_after_latency():
    p = QuoteParams(size_usd=1_000.0).no_lead()
    e = Engine(cfg(params=p, latency_ms=200), TICK)
    e.on_quote(0, 10_000, 10_001, 50.0, 50.0)
    e.on_decision(100, (10_000, 10_001, 50.0, 50.0, 0), 0.0)
    assert e.live == [None, None] and len(e.actions) == 2
    e.on_trade(250, False, 9_999, 1.0)                  # before the order exists: no fill
    assert e.fills == []
    e.advance(300)
    assert e.live[BID] is not None and e.live[BID].px == 10_000


# ------------------------------------------------------------------------------------------------ fees and P&L
def test_maker_fee_and_round_trip_pnl():
    e = engine(maker_bp=0.3)
    e.on_quote(0, 10_000, 10_004, 50.0, 50.0)
    place(e, BID, 10_001, 10.0)
    place(e, ASK, 10_003, 10.0)
    e.on_trade(2_000, False, 10_001, 10.0)
    e.on_trade(2_100, True, 10_003, 10.0)
    assert e.inv == pytest.approx(0.0)
    gross = 10.0 * (100.03 - 100.01)
    fee = (10.0 * 100.01 + 10.0 * 100.03) * 0.3e-4
    assert e.fees == pytest.approx(fee)
    assert e.cash - e.fees == pytest.approx(gross - fee)


def test_flatten_pays_taker_fee_and_one_more_spread_past_the_touch():
    e = engine(taker_bp=0.9)
    e.inv, e.cash = 8.0, -800.0
    e.on_quote(0, 10_000, 10_002, 5.0, 5.0)             # 5 at the bid; spread 0.02
    e.flatten(0)
    ntl = 5.0 * 100.00 + 3.0 * (100.00 - 0.02)
    assert e.inv == 0.0 and e.cash == pytest.approx(-800.0 + ntl)
    assert e.fees == pytest.approx(ntl * 0.9e-4)


def test_fee_helpers_and_schedules():
    assert fees.fee_usd(10_000, 0.3) == pytest.approx(0.3)
    assert fees.fee_usd(10_000, -0.1) == pytest.approx(-0.1)
    g = {"xyz:NVDA": True, "xyz:GOLD": False}
    assert fees.schedule_for("xyz:NVDA", g) == fees.GROWTH
    assert fees.schedule_for("xyz:GOLD", g) == fees.BUILDER_STANDARD
    assert fees.schedule_for("BTC", g) == fees.CORE
    assert (fees.GROWTH.maker_bp, fees.GROWTH.taker_bp, fees.CORE.maker_bp, fees.CORE.taker_bp) == (0.3, 0.9, 1.5, 4.5)


# ------------------------------------------------------------------------------------------------ policy and inventory
def test_policy_joins_backs_off_and_pulls():
    p = QuoteParams(size_usd=1_000.0, edge_bp=0.0, theta_bp=2.0)
    q = policy.quote(10_000, 10_001, 50.0, 50.0, TICK, 0.0, 0.0, p)
    assert (q.bid_t, q.ask_t) == (10_000, 10_001)
    q = policy.quote(10_000, 10_010, 50.0, 50.0, TICK, 0.0, 0.0, p)       # wide spread: improve by one tick
    assert (q.bid_t, q.ask_t) == (10_001, 10_009)
    q = policy.quote(10_000, 10_001, 50.0, 50.0, TICK, -3.0, 0.0, p)      # Binance fell 3 bp more than HL: bid pulled, ask leans
    assert q.bid_t is None and q.ask_t == 10_001
    q = policy.quote(10_000, 10_001, 50.0, 50.0, TICK, 3.0, 0.0, p)
    assert q.ask_t is None and q.bid_t == 10_000
    far = QuoteParams(size_usd=1_000.0, edge_bp=10.0)
    q = policy.quote(10_000, 10_001, 50.0, 50.0, TICK, 0.0, 0.0, far)     # 10 bp edge: behind the touch
    assert q.bid_t < 10_000 and q.ask_t > 10_001


def test_policy_never_crosses_and_is_deterministic():
    p = QuoteParams(size_usd=1_000.0, edge_bp=0.0, beta=1.0, theta_bp=INF)
    rng = np.random.default_rng(3)
    for _ in range(500):
        b = int(rng.integers(5_000, 20_000))
        a = b + int(rng.integers(1, 8))
        g = float(rng.normal(0, 5))
        inv = float(rng.normal(0, 30))
        bs, as_ = float(rng.uniform(1, 99)), float(rng.uniform(1, 99))
        q1 = policy.quote(b, a, bs, as_, TICK, g, inv, p)
        q2 = policy.quote(b, a, bs, as_, TICK, g, inv, p)
        assert q1 == q2
        if q1.bid_t is not None:
            assert q1.bid_t < a
        if q1.ask_t is not None:
            assert q1.ask_t > b


def test_inventory_cap_quotes_only_the_reducing_side():
    p = QuoteParams(size_usd=1_000.0, inv_max_mult=4.0)
    mid = 100.005
    cap = 4.0 * 1_000.0 / mid
    q = policy.quote(10_000, 10_001, 50.0, 50.0, TICK, 0.0, cap, p)
    assert q.bid_t is None and q.ask_t is not None and "inv_cap_bid" in q.why
    q = policy.quote(10_000, 10_001, 50.0, 50.0, TICK, 0.0, -cap, p)
    assert q.ask_t is None and q.bid_t is not None
    q = policy.quote(10_000, 10_001, 50.0, 50.0, TICK, 0.0, cap - 0.5 * 1_000.0 / mid, p)
    assert q.bid_qty == pytest.approx(0.5 * 1_000.0 / mid, rel=1e-6)


def test_engine_respects_the_inventory_cap_through_a_one_sided_sweep():
    """Sellers hit every bid we post: inventory stops at the cap (plus at most the orders in flight), never runs away."""
    md = synthetic_day(n=4_000, drift_ticks=-1, seed=2)
    p = QuoteParams(size_usd=1_000.0, inv_max_mult=4.0).no_lead()
    r = sim.run_day(md, cfg(params=p, hour_loss_bp=1e9, day_loss_bp=1e9))
    assert r["max_abs_inv_usd"] <= 4.0 * 1_000.0 + 2 * 1_000.0 + 1e-6


def test_loss_limit_trips_flattens_and_blocks_until_the_hour_ends():
    book = risk.RiskBook(risk.Limits(cap_notional_usd=10_000.0, hour_loss_bp=50.0, day_loss_bp=150.0))
    assert book.check(10, 0.0) is None
    assert book.check(20, -49.0) is None
    assert book.check(30, -51.0) == "hour"
    assert not book.may_quote(31) and book.may_quote(risk.HOUR_MS)
    book.halt()
    assert not book.may_quote(risk.HOUR_MS + 1)


def test_engine_kill_switch_cancels_and_flattens():
    e = engine(hour_loss_bp=1.0)
    place(e, BID, 10_000, 10.0)
    e.on_decision(1_500, (10_000, 10_001, 50.0, 50.0, 1_400), 0.0)   # the hour's first look sets the baseline
    e.actions.clear()
    e.on_trade(2_000, False, 9_990, 1.0)                # swept: long 10 at 100.00
    e.on_quote(2_001, 9_900, 9_901, 50.0, 50.0)         # 1 % lower
    e.on_decision(2_200, (9_900, 9_901, 50.0, 50.0, 2_001), 0.0)
    assert e.actions and e.actions[-1][1] == "kill"
    e.advance(2_400)
    assert e.inv == 0.0 and e.live == [None, None] and e.n_kills == 1


# ------------------------------------------------------------------------------------------------ causality and determinism
def synthetic_day(n: int = 3_000, drift_ticks: int = 0, seed: int = 0, with_bn: bool = True, bn_lead_ms: int = 300):
    """A random-walk book with trades on both sides; Binance's mid is HL's mid `bn_lead_ms` earlier."""
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype=np.int64) * 100 + 1_000_000
    steps = rng.choice([-1, 0, 0, 0, 1], size=n) + (drift_ticks if drift_ticks else 0) * (rng.random(n) < 0.3)
    b = 10_000 + np.cumsum(steps).astype(np.int64)
    a = b + rng.choice([1, 1, 2, 3], size=n)
    bsz = rng.uniform(1, 30, n)
    asz = rng.uniform(1, 30, n)
    k = rng.random(n) < 0.6
    tt = t[k] + 50
    buy = rng.random(k.sum()) < 0.5
    px = np.where(buy, a[k], b[k])
    sz = rng.uniform(0.1, 20, k.sum())
    md = sim.MarketDay("SYN", "2026-01-01", TICK, t, b, a, bsz, asz, tt, buy, px, sz, [(int(t[0]), int(t[-1]))], source="synthetic")
    if with_bn:
        md.bn_t = t - bn_lead_ms
        md.bn_mid = 0.5 * (b + a) * TICK
    return md


def _clip(md: sim.MarketDay, t_end: int) -> sim.MarketDay:
    q = md.q_t <= t_end
    tr = md.tr_t <= t_end
    out = sim.MarketDay(md.coin, md.day, md.tick, md.q_t[q], md.q_b[q], md.q_a[q], md.q_bsz[q], md.q_asz[q], md.tr_t[tr],
                        md.tr_buy[tr], md.tr_px[tr], md.tr_sz[tr], [(md.segments[0][0], t_end)], source=md.source)
    if md.bn_t is not None:
        bk = md.bn_t <= t_end
        out.bn_t, out.bn_mid = md.bn_t[bk], md.bn_mid[bk]
    return out


def test_future_data_changes_nothing_before_it():
    """Fills and the lead gap up to T are identical whatever happens after T (bar the end-of-day flatten)."""
    md = synthetic_day(n=3_000, seed=5)
    T = int(md.q_t[1_800])
    p = QuoteParams(size_usd=1_000.0, edge_bp=0.0, theta_bp=1.0, window_ms=500)
    c = cfg(params=p, hour_loss_bp=1e9, day_loss_bp=1e9)
    full = _fills_before(md, c, T)
    other = synthetic_day(n=3_000, seed=99)
    m2 = _clip(md, T)
    keep = other.q_t > T
    m2.q_t = np.r_[m2.q_t, other.q_t[keep]]
    for f in ("q_b", "q_a", "q_bsz", "q_asz"):
        setattr(m2, f, np.r_[getattr(m2, f), getattr(other, f)[keep]])
    kt = other.tr_t > T
    m2.tr_t, m2.tr_buy = np.r_[m2.tr_t, other.tr_t[kt]], np.r_[m2.tr_buy, other.tr_buy[kt]]
    m2.tr_px, m2.tr_sz = np.r_[m2.tr_px, other.tr_px[kt]], np.r_[m2.tr_sz, other.tr_sz[kt]]
    kb = other.bn_t > T
    m2.bn_t, m2.bn_mid = np.r_[m2.bn_t, other.bn_t[kb]], np.r_[m2.bn_mid, other.bn_mid[kb]]
    m2.segments = md.segments
    assert _fills_before(m2, c, T) == full
    at = np.arange(md.q_t[0], T, 37)
    g1 = lead.gap_bp(at, md.q_t, 0.5 * (md.q_b + md.q_a) * TICK, md.bn_t, md.bn_mid, 500, 100, 10)
    g2 = lead.gap_bp(at, m2.q_t, 0.5 * (m2.q_b + m2.q_a) * TICK, m2.bn_t, m2.bn_mid, 500, 100, 10)
    assert np.array_equal(g1, g2)


def _fills_before(md, c, T):
    captured = {}
    orig = sim.summarize

    def grab(md_, cfg_, eng, hours, q_mid):
        captured["fills"] = [f for f in eng.fills if f[0] <= T]
        return orig(md_, cfg_, eng, hours, q_mid)

    sim.summarize = grab
    try:
        sim.run_day(md, c)
    finally:
        sim.summarize = orig
    return captured["fills"]


def test_shuffled_lead_finds_nothing_the_real_lead_finds():
    """With Binance leading HL by 300 ms the lead variant's fills are less adversely selected than the same quoter fed a Binance
    series from another path; the shuffled control gives no such improvement."""
    md = synthetic_day(n=6_000, seed=11, bn_lead_ms=300)
    p = QuoteParams(size_usd=1_000.0, edge_bp=0.0, theta_bp=1.0, window_ms=500)
    c = cfg(params=p, hour_loss_bp=1e9, day_loss_bp=1e9)
    real = sim.run_day(md, c)
    sh = synthetic_day(n=6_000, seed=11, bn_lead_ms=300)
    rng = np.random.default_rng(0)
    sh.bn_mid = sh.bn_mid[rng.permutation(len(sh.bn_mid))]
    fake = sim.run_day(sh, c)
    assert real["mo1"] > fake["mo1"]


def test_run_day_is_deterministic():
    md = synthetic_day(n=2_000, seed=7)
    p = QuoteParams(size_usd=1_000.0, edge_bp=0.3, theta_bp=2.0, window_ms=200)
    a = sim.run_day(md, cfg(params=p))
    b = sim.run_day(md, cfg(params=p))
    assert a == b


def test_random_pull_control_keeps_count_and_durations():
    segs = [(0, 100_000), (200_000, 300_000)]
    pulls = ([(1_000, 3_000), (50_000, 50_500), (210_000, 215_000)], [(60_000, 61_000)])
    b, a = sim.shuffle_pulls(pulls, segs, seed=1)
    dur = lambda iv: sorted(e - s for s, e in iv)
    assert sum(e - s for s, e in b) == sum(e - s for s, e in pulls[0])
    assert len(a) >= 1 and sum(e - s for s, e in a) == 1_000
    assert all(any(x <= s and e <= y for x, y in segs) for s, e in b + a)
    assert sim.shuffle_pulls(pulls, segs, seed=1) == (b, a)


# ------------------------------------------------------------------------------------------------ lead, data, flags
def test_mid_proxy_uses_both_sides_when_fresh():
    t = np.array([0, 10, 20, 2_000])
    px = np.array([100.0, 100.2, 100.1, 99.0])
    sell = np.array([True, False, True, True])
    m = lead.mid_proxy(t, px, sell, max_age_ms=1_000)
    assert m[1] == pytest.approx(100.1) and m[2] == pytest.approx(100.15)
    assert m[3] == pytest.approx(99.0)                    # the last buy is stale: the last print stands in


def test_lead_lag_recovers_a_planted_lag():
    rng = np.random.default_rng(4)
    t = np.arange(0, 600_000, 50, dtype=np.int64)
    x = 100 * np.exp(np.cumsum(rng.normal(0, 2e-4, len(t))))
    out = lead.lead_lag(t + 300, x, t, x, [(0, 600_000)])  # HL shows Binance's price 300 ms later
    assert out["peak_lag_ms"] == 300


def test_aggtrades_parser_accepts_header_and_headerless(tmp_path):
    rows = "1,100.5,2.0,1,2,1795000000000,true\n2,100.6,1.0,3,3,1795000000005,false\n"
    for body in ("agg_trade_id,price,quantity,first_trade_id,last_trade_id,transact_time,is_buyer_maker\n" + rows, rows):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("X-aggTrades-2026-11-20.csv", body)
        d = data.parse_aggtrades_zip(buf.getvalue())
        assert list(d.columns) == ["t", "px", "qty", "sell"]
        assert d["sell"].tolist() == [True, False] and d["t"].tolist() == [1795000000000, 1795000000005]
    got = data.binance_aggtrades("XUSDT", "2026-11-20", root=str(tmp_path), get=lambda url: buf.getvalue())
    assert len(got) == 2 and (tmp_path / "hl_mm" / "binance" / "XUSDT" / "XUSDT-aggTrades-2026-11-20.parquet").exists()
    assert data.binance_aggtrades("XUSDT", "2026-11-20", root=str(tmp_path), fetch=False) is not None


def test_infer_tick():
    assert sim.infer_tick(np.array([100.01, 100.02, 100.05])) == pytest.approx(0.01)
    assert sim.infer_tick(np.array([58_599.0, 58_600.0])) == pytest.approx(1.0)


def test_package_is_paper_only():
    assert hl_mm.PAPER_SHADOW_ONLY is True and hl_mm.LIVE_ORDER_CAPABLE is False and hl_mm.EXECUTION_MODE == "PAPER_SHADOW_ONLY"


# ------------------------------------------------------------------------------------------------ diagnostic queue models
def test_proportional_queue_moves_up_on_unexplained_shrink_only():
    e = engine(queue_model="proportional")
    place(e, BID, 10_000, 5.0)
    e.on_quote(1_100, 10_000, 10_001, 50.0, 50.0)       # join: 50 ahead
    e.on_quote(1_500, 10_000, 10_001, 40.0, 50.0)       # 10 cancelled, no prints: 10 x 50/50 off -> 40, capped at 40
    assert e.live[BID].queue == pytest.approx(40.0)
    e.on_quote(1_600, 10_000, 10_001, 60.0, 50.0)       # 20 joined behind
    e.on_quote(1_700, 10_000, 10_001, 30.0, 50.0)       # 30 left with no prints: 30 x 40/60 = 20 of them were ahead
    assert e.live[BID].queue == pytest.approx(20.0)
    p = engine()                                         # the registered rule does not move us for the same book
    place(p, BID, 10_000, 5.0)
    for t, s in ((1_100, 50.0), (1_500, 40.0), (1_600, 60.0), (1_700, 30.0)):
        p.on_quote(t, 10_000, 10_001, s, 50.0)
    assert p.live[BID].queue == pytest.approx(30.0)


def test_front_queue_is_an_upper_bound():
    e = engine(queue_model="front")
    place(e, BID, 10_000, 5.0)
    assert e.live[BID].queue == 0.0
    e.on_trade(2_000, False, 10_000, 1.0)
    assert len(e.fills) == 1


# ------------------------------------------------------------------------------------------------ the paper runner (offline)
def _hl_bbo(coin, t, bid, bsz, ask, asz):
    return {"channel": "bbo", "data": {"coin": coin, "time": t, "bbo": [{"px": str(bid), "sz": str(bsz), "n": 1},
                                                                      {"px": str(ask), "sz": str(asz), "n": 1}]}}


def _hl_trade(coin, t, px, sz, side):
    return {"channel": "trades", "data": [{"coin": coin, "side": side, "px": str(px), "sz": str(sz), "time": t, "tid": t, "hash": "0x"}]}


def test_paper_runner_records_would_fills_with_markouts(tmp_path):
    from apex.strategies.hl_mm.paper import PaperRunner
    from apex.strategies.production_rescore.venue_tape import parse
    r = PaperRunner({"xyz:TEST": None}, tmp_path, {"xyz:TEST": True}, params=QuoteParams(size_usd=1_000.0, edge_bp=0.0))
    feed = [_hl_bbo("xyz:TEST", 1_000, 100.00, 50, 100.01, 50), _hl_bbo("xyz:TEST", 1_100, 100.00, 50, 100.01, 50),
            _hl_bbo("xyz:TEST", 1_500, 100.00, 50, 100.01, 50),
            _hl_trade("xyz:TEST", 1_600, 99.99, 1.0, "A"),            # a sell prints through our 100.00 bid
            _hl_bbo("xyz:TEST", 1_700, 99.98, 50, 99.99, 50)]
    for t in range(2_000, 64_000, 1_000):
        feed.append(_hl_bbo("xyz:TEST", t, 99.98, 50, 99.99, 50))
    for msg in feed:
        for rec in parse("hyperliquid", json.dumps(msg)):
            r.on_record(rec, recv_ms=rec["ex_ms"] + 250)
    lines = (tmp_path / "1970-01-01" / "fills.jsonl").read_text().splitlines()
    f = json.loads(lines[0])
    assert f["side"] == "buy" and f["px"] == pytest.approx(100.00) and f["reason"] == "through"
    assert f["mo60_bp"] == pytest.approx((99.985 - 100.0) / 100.0 * 1e4, abs=1e-3)
    s = r.summary()
    assert s["live_order_capable"] is False and s["use_binance"] is False and s["params"]["beta"] == 0.0
    assert s["feed_delay_ms_median"] == 250.0
    r.write_summary()
    assert json.loads((tmp_path / "summary.json").read_text())["markets"]["xyz:TEST"]["fills"] == 1


def test_paper_runner_halt_file_pulls_every_quote(tmp_path):
    from apex.strategies.hl_mm.paper import PaperRunner
    from apex.strategies.production_rescore.venue_tape import parse
    (tmp_path / "HALT").write_text("owner")
    r = PaperRunner({"xyz:TEST": None}, tmp_path, {"xyz:TEST": True}, params=QuoteParams(size_usd=1_000.0))
    for t in range(1_000, 5_000, 100):
        for rec in parse("hyperliquid", json.dumps(_hl_bbo("xyz:TEST", t, 100.00, 50, 100.01, 50))):
            r.on_record(rec, recv_ms=t)
    eng = r.markets["xyz:TEST"].engine
    assert eng.risk.halted and eng.live == [None, None] and eng.n_actions == 0


def test_paper_modules_have_no_signing_or_order_endpoint():
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    for rel in ("apex/strategies/hl_mm/paper.py", "apex/strategies/hl_mm/sim.py", "scripts/run_hl_mm_paper.py"):
        src = (root / rel).read_text(encoding="utf-8")
        for bad in ("eth_account", "sign_l1_action", "/exchange", "private_key", "ccxt", "apex.live", "apex.desk.execution"):
            assert bad not in src, (rel, bad)


def test_binance_loader_treats_only_404_as_missing(tmp_path):
    import urllib.error

    def gone(url):
        raise urllib.error.HTTPError(url, 404, "nf", None, None)

    def down(url):
        raise urllib.error.HTTPError(url, 503, "busy", None, None)

    assert data.binance_aggtrades("XUSDT", "2026-11-20", root=str(tmp_path), get=gone) is None
    with pytest.raises(urllib.error.HTTPError):
        data.binance_aggtrades("XUSDT", "2026-11-20", root=str(tmp_path), get=down)
    assert not (tmp_path / "hl_mm" / "binance" / "XUSDT").exists()
