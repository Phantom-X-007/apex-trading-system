"""Clusters 258 to 260: the twin-gap book on a synthetic tape."""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from apex import twin_tape as T
from apex.maker_exec import Market

A, B = T.PAIRS[0]
T0 = int(pd.Timestamp("2026-11-10").value // 1_000_000)
MIN = 60_000


def tape(path_a, minutes=180, spread=0.01, prints=True):
    """a follows path_a(minute); b stays at 100. Quotes every 10 s, prints through both sides every 20 s."""
    rows = {A: [], B: []}
    trades = {A: [], B: []}
    tid = 0
    for s in range(0, minutes * 60, 10):
        t = T0 + s * 1000
        for c, mid in ((A, path_a(s / 60)), (B, 100.0)):
            rows[c].append({"time": t, "coin": c, "bid": round(mid - spread / 2, 4), "bid_sz": 1e6, "ask": round(mid + spread / 2, 4), "ask_sz": 1e6})
            if prints and s % 20 == 0:
                tid += 1
                trades[c].append({"time": t + 1, "coin": c, "px": round(mid - spread, 4), "sz": 1e6, "side": "A", "tid": tid})
                tid += 1
                trades[c].append({"time": t + 2, "coin": c, "px": round(mid + spread, 4), "sz": 1e6, "side": "B", "tid": tid})
    return {c: Market(pd.DataFrame(rows[c]), pd.DataFrame(trades[c]) if trades[c] else pd.DataFrame(columns=["time", "px", "sz", "side"])) for c in (A, B)}


BASE = {(A, B): pd.Series([0.0], index=[pd.Timestamp(T0, unit="ms") - pd.Timedelta(hours=1)])}
GROWTH = {c: True for c in T.COINS}


def jump(m):
    return 102.0 if 10 <= m < 60 else 100.0


def test_a_gap_is_sold_rich_and_bought_cheap_then_closed_for_a_gain():
    M = tape(jump)
    b = T.Book("twin_tape", GROWTH)
    b.run(M, BASE, pd.DataFrame(), T0, T0 + 170 * MIN)
    assert len(b.state["trades"]) == 1 and not b.state["open"]
    tr = b.state["trades"][0]
    assert tr["sign"] == 1                                     # a rich: short a, long b
    assert tr["mid_usd"] == pytest.approx(T.LEG_USD / 102 * 2, rel=0.01)
    assert tr["spread_usd"] == pytest.approx(0.005 * 2 * (T.LEG_USD / 102 + T.LEG_USD / 100), rel=1e-6)    # half the 0.01 spread, in and out, both legs
    assert tr["fee_usd"] > 0 and tr["net_usd"] > 0
    assert tr["passive"] == 0.0                                # policy A crosses


def test_resting_orders_fill_from_prints_and_pay_maker_fees():
    M = tape(jump)
    b = T.Book("twin_maker", GROWTH)
    b.run(M, BASE, pd.DataFrame(), T0, T0 + 170 * MIN)
    tr = b.state["trades"][0]
    assert tr["passive"] == 1.0
    assert tr["spread_usd"] < 0                                # resting at the touch earns the half spread
    taker = T.Book("twin_tape", GROWTH)
    taker.run(M, BASE, pd.DataFrame(), T0, T0 + 170 * MIN)
    assert tr["fee_usd"] < taker.state["trades"][0]["fee_usd"]


def test_without_prints_a_resting_order_crosses_at_its_deadline():
    M = tape(jump, prints=False)
    b = T.Book("twin_maker", GROWTH)
    b.run(M, BASE, pd.DataFrame(), T0, T0 + 170 * MIN)
    assert b.state["trades"][0]["passive"] == 0.0


def test_no_trade_when_the_gap_is_under_entry_or_the_round_trip_gate():
    M = tape(lambda m: 100.5)                                  # 0.5 %: under twin_tape's 1 %
    b = T.Book("twin_tape", GROWTH)
    b.run(M, BASE, pd.DataFrame(), T0, T0 + 170 * MIN)
    assert not b.state["trades"] and not b.state["open"]
    wide = tape(lambda m: 101.2, spread=2.0)                   # 1.2 % gap, 100 bp spreads: fails the 3 round trips gate
    w = T.Book("twin_tape", GROWTH)
    w.run(wide, BASE, pd.DataFrame(), T0, T0 + 170 * MIN)
    assert not w.state["open"]
    tight = T.Book("twin_tight", GROWTH)
    tight.run(tape(lambda m: 100.5 if m < 60 else 100.0), BASE, pd.DataFrame(), T0, T0 + 170 * MIN)
    assert len(tight.state["trades"]) == 1                     # 0.30 % entry takes it


def test_a_run_split_in_two_matches_one_run_and_its_state_is_json():
    M = tape(jump)
    one = T.Book("twin_tape", GROWTH)
    one.run(M, BASE, pd.DataFrame(), T0, T0 + 170 * MIN)
    two = T.Book("twin_tape", GROWTH)
    two.run(M, BASE, pd.DataFrame(), T0, T0 + 30 * MIN)
    assert two.state["open"]
    st = json.loads(json.dumps(two.state))
    resumed = T.Book("twin_tape", GROWTH, st)
    resumed.run(M, BASE, pd.DataFrame(), T0 + 30 * MIN, T0 + 170 * MIN)
    assert [round(t["net_usd"], 9) for t in resumed.state["trades"]] == [round(t["net_usd"], 9) for t in one.state["trades"]]


def test_a_position_is_closed_after_five_days_whatever_the_gap():
    M = tape(lambda m: 102.0, minutes=60)
    b = T.Book("twin_tape", GROWTH)
    b.run(M, BASE, pd.DataFrame(), T0, T0 + 30 * MIN)
    assert b.state["open"]
    b.state["open"][f"{A}|{B}"]["t"] -= T.MAX_HOLD_MS
    b.run(M, BASE, pd.DataFrame(), T0 + 30 * MIN, T0 + 50 * MIN)
    assert len(b.state["trades"]) == 1 and b.state["trades"][0]["net_usd"] < 0       # held through no convergence, paid costs


def test_funding_is_paid_by_longs_on_a_positive_rate():
    idx = pd.date_range("2026-11-10 01:00", periods=5, freq="h")
    F = pd.DataFrame({A: [0.0001] * 5}, index=idx)
    got = T.held_funding(F, A, 1, 1000.0, T0, T0 + 3 * 3_600_000)
    assert got == pytest.approx(-1000 * 0.0001 * 3)
    assert T.held_funding(F, A, -1, 1000.0, T0, T0 + 3 * 3_600_000) == pytest.approx(-got)
    late = T.held_funding(F, A, 1, 1000.0, T0, T0 + 8 * 3_600_000)                   # past the download: last rate carried
    assert late == pytest.approx(-1000 * 0.0001 * 8)


def test_scoring_reads_promising_only_with_enough_trades_and_every_check():
    good = {"trades": 12, "sharpe": 1.2, "late": 0.3, "double_cost": 0.2, "control_mean": -0.5}
    assert T.read(good) == "promising"
    assert T.read({**good, "trades": 9}) == "too few trades to read"
    assert T.read({**good, "double_cost": -0.1}) == "not promising"
    tr = [{"close": T0 + 3_600_000, "net_usd": 10.0, "mid_usd": 12.0, "spread_usd": 1.0, "fee_usd": 1.0, "funding_usd": 0.0}]
    s, e = pd.Timestamp("2026-11-10"), pd.Timestamp("2026-11-12")
    assert T.daily(tr, s, e).sum() == pytest.approx(10 / T.BOOK_USD)
    assert T.daily(tr, s, e, "double").sum() == pytest.approx(8 / T.BOOK_USD)
    assert T.daily(tr, s, e, "control", np.array([-1])).sum() == pytest.approx(-14 / T.BOOK_USD)
