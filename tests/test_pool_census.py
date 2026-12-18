"""apex.pool_census: funding-spread replay causality and costs, the HIP-3 crossing replay, the HLP replay and planner, the R6 carry
replay and the census ranking. Offline fixtures only (no network)."""
import gzip
import json
import math
import random
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from apex.pool_census import carry as C
from apex.pool_census import census as CE
from apex.pool_census import funding as FU
from apex.pool_census import hip3_cross as X
from apex.pool_census import hlp as HLP
from apex.pool_census import run as R

H = FU.HOUR_MS
D = FU.DAY_MS
T0 = 1_795_000_000_000 - (1_795_000_000_000 % D)
SNAP = Path("docs/research/extraction/data_2026-12-09")


def _hours(n_days):
    return np.arange(T0, T0 + n_days * D, H, dtype=np.int64)


# ---------------- funding ----------------

def test_cex_hourly_spreads_each_settlement_over_its_own_interval():
    hours = _hours(2)
    recs = [(T0, 0.0008), (T0 + 8 * H, 0.0008), (T0 + 12 * H, 0.0004)]     # 8 h then a 4 h interval
    s = FU.cex_hourly(recs, hours)
    assert math.isnan(s[T0])                                              # first settlement: interval unknown, dropped
    assert s[T0 + H] == pytest.approx(0.0001) and s[T0 + 8 * H] == pytest.approx(0.0001)
    assert s[T0 + 9 * H] == pytest.approx(0.0001) and s[T0 + 12 * H] == pytest.approx(0.0001)
    assert math.isnan(s[T0 + 13 * H])


def test_hl_hourly_last_row_in_hour_wins():
    hours = _hours(1)
    s = FU.hl_hourly([(T0 + 5, 0.1, 0), (T0 + 10, 0.2, 0)], hours)
    assert s[T0] == 0.2


def test_decide_is_causal_changing_the_future_leaves_earlier_sides_unchanged():
    rng = np.random.default_rng(1)
    hours = _hours(20)
    g = pd.DataFrame({"a": rng.normal(0, 5e-5, len(hours)), "b": rng.normal(3e-5, 5e-5, len(hours))}, index=hours)
    side0 = FU.decide(g)
    g2 = g.copy()
    cut = T0 + 10 * D
    g2.loc[g2.index >= cut] = 9.0                                          # rewrite everything from day 10 on
    side1 = FU.decide(g2)
    day10 = cut // D
    pd.testing.assert_frame_equal(side0.loc[: day10], side1.loc[: day10])  # the side for day 10 was decided at the close of day 9


def test_replay_constant_gap_earns_gap_minus_one_open_cost():
    hours = _hours(10)
    gap = 1e-4                                                             # 87.6 %/yr: above the 25 % threshold
    g = pd.DataFrame({"x": np.full(len(hours), gap)}, index=hours)
    cap = pd.Series({"x": 1_000_000.0})
    pnl = FU.replay(g, cap, {"x": 14.0})
    held_days = int((FU.decide(g)["x"].reindex(pnl.index).fillna(0) != 0).sum())
    assert held_days == 8                                                  # 48 h present by day 1's close: held days 2..9
    assert pnl.sum() == pytest.approx(held_days * 24 * gap * 1e6 - 14e-4 * 1e6)


def test_replay_flip_pays_two_units_and_shuffle_is_a_control():
    hours = _hours(12)
    v = np.where(hours < T0 + 6 * D, 1e-4, -1e-4)
    g = pd.DataFrame({"x": v}, index=hours)
    cap = pd.Series({"x": 1.0})
    pnl = FU.replay(g, cap, {"x": 10.0})
    side = FU.decide(g)["x"].fillna(0)
    turns = side.diff().abs().fillna(side.abs()).sum()
    assert turns == 3                                                      # open, then one flip (2 units)
    rng = random.Random(0)
    noise = pd.DataFrame({"x": np.random.default_rng(2).normal(0, 1e-4, 24 * 60)}, index=_hours(60))
    ctrl = [FU.replay(noise, cap, {"x": 10.0}, shuffle=rng).sum() for _ in range(50)]
    assert np.mean(ctrl) < 0.0005                                          # shuffled sides earn nothing but pay costs


def test_evaluate_reports_every_stress_and_refuses_to_pass_noise():
    rng = np.random.default_rng(3)
    hours = _hours(30)
    g = pd.DataFrame({c: rng.normal(0, 2e-5, len(hours)) for c in "abc"}, index=hours)
    out = FU.evaluate(g, pd.Series({c: 1e6 for c in "abc"}), {c: 14.0 for c in "abc"}, n_controls=20)
    for k in ("net_usd_day", "late_usd_day", "double_cost_usd_day", "control_mean_usd_day", "pool_usd_day", "per_pair_usd_day"):
        assert k in out
    assert out["passes"] is False


def test_funding_stream_signs_longs_pay_shorts_when_positive():
    hours = _hours(1)
    rates = {"A": pd.Series(1e-5, index=hours), "B": pd.Series(-1e-5, index=hours)}
    net, gross = FU.funding_stream_per_day(rates, {"A": 1e9, "B": 5e8})
    assert net == pytest.approx(24 * 1e-5 * (1e9 - 5e8))
    assert gross == pytest.approx(24 * 1e-5 * 1.5e9)


# ---------------- HIP-3 crossing ----------------

def _books(rows):
    t = np.array([r[0] for r in rows], dtype=np.int64)
    q = np.array([r[1:] for r in rows], dtype=float)
    return t, q


def test_hip3_cross_takes_a_crossing_that_survives_latency_and_closes_on_reverse_touch():
    ta, qa = _books([(0, 99.98, 100, 100.0, 100), (2000, 99.98, 100, 100.0, 100), (5000, 100.05, 100, 100.07, 100),
                     (6000, 100.05, 100, 100.07, 100)])
    tb, qb = _books([(0, 100.10, 100, 100.12, 100), (2000, 100.10, 100, 100.12, 100), (5000, 100.0, 100, 100.02, 100),
                     (6000, 100.0, 100, 100.02, 100)])
    T, QA, QB, fresh = X.align(ta, qa, tb, qb, stale_ms=10_000)
    out = X.replay(T, QA, QB, fresh, 0.9, 0.9, latency_ms=300)
    assert out["n"] == 1 and out["closed"] == 1
    tr = out["trades"][0]
    assert tr["side"] == "AB" and tr["t_in"] == 2000 and tr["t_out"] == 6000    # reverse touch at 5000, filled 300 ms later
    units = tr["notional"] / ((100.0 + 100.10) / 2)
    assert tr["gross"] == pytest.approx(units * ((100.05 - 100.0) + (100.10 - 100.02)))
    assert tr["fees"] == pytest.approx(tr["notional"] * 2 * 1.8 / 1e4)


def test_hip3_cross_no_trade_when_the_crossing_is_gone_after_latency_or_quotes_are_stale():
    ta, qa = _books([(0, 99.98, 100, 100.0, 100), (100, 100.10, 100, 100.12, 100)])
    tb, qb = _books([(0, 100.10, 100, 100.12, 100), (100, 100.10, 100, 100.12, 100)])
    T, QA, QB, fresh = X.align(ta, qa, tb, qb, stale_ms=10_000)
    assert X.replay(T, QA, QB, fresh, 0.9, 0.9, latency_ms=300)["n"] == 0
    T, QA, QB, fresh = X.align(ta[:1], qa[:1], np.array([5000]), qb[:1], stale_ms=1000)
    assert X.replay(T, QA, QB, fresh, 0.9, 0.9)["n"] == 0


# ---------------- HLP ----------------

def _vault(points):
    av = [[t, str(a)] for t, a, _ in points]
    pn = [[t, str(p)] for t, _, p in points]
    return {"portfolio": [["allTime", {"accountValueHistory": av, "pnlHistory": pn}]], "leaderCommission": 0.0}


def test_hlp_nav_skips_tiny_vault_and_annualises():
    pts = [(T0, 10.0, 0.0), (T0 + 14 * D, 2e6, 0.0), (T0 + 28 * D, 2e6, 20_000.0), (T0 + 42 * D, 2e6, 40_000.0)]
    av, pn = HLP.portfolio(_vault(pts))
    s = HLP.nav(av, pn)
    assert [round(x[1], 6) for x in s] == [0.01, 0.01]                     # the $10 launch window is dropped
    a = HLP.annualised(s, T0)
    assert a["ann"] == pytest.approx(1.0201 ** (365 / 28) - 1)
    assert HLP.nav_at(s, T0 + 21 * D) == pytest.approx(math.sqrt(1.01))   # geometric interpolation
    with pytest.raises(HLP.HlpDataError):
        HLP.nav_at(s, T0)


def test_hlp_refuses_bad_history_and_short_holds():
    bad = _vault([(T0, 2e6, 0.0), (T0 + D, float("nan"), 1.0)])
    with pytest.raises(HLP.HlpDataError):
        HLP.portfolio(bad)
    av, pn = HLP.portfolio(_vault([(T0, 2e6, 0.0), (T0 + 30 * D, 2e6, 1000.0)]))
    with pytest.raises(ValueError):
        HLP.rolling_holds(HLP.nav(av, pn), hold_days=3)


def test_hlp_plan_caps_at_tvl_share_respects_lockup_and_max_distributable():
    p = HLP.plan(5e6, 0.0, 1.4e8, 4e6, T0, None)
    assert p.action == "deposit" and p.usd == pytest.approx(1.4e6) and p.lockup_until_ms == T0 + HLP.LOCKUP_MS
    p = HLP.plan(0.0, 1e6, 1.4e8, 4e6, T0 + D, T0)
    assert p.action == "hold" and "lockup" in p.reason
    p = HLP.plan(0.0, 1e6, 1.4e8, 2.5e5, T0 + 5 * D, T0)
    assert p.action == "withdraw" and p.usd == pytest.approx(2.5e5) and "maxDistributable" in p.reason
    assert HLP.plan(float("nan"), 0, 1e8, 1e6, T0, None).action == "refuse"
    assert HLP.plan(1e6, 0, 1e8, 1e6, T0, None, allow_deposits=False).action == "refuse"


# ---------------- R6 carry ----------------

def test_impact_walks_the_book_and_is_infinite_when_too_thin():
    lv = [{"px": "100", "sz": "1"}, {"px": "101", "sz": "1"}]
    assert C.impact_bp(lv, 100) == 0.0
    assert C.impact_bp(lv, 201) == pytest.approx((201 / (1 + 101 / 101) / 100 - 1) * 1e4)
    assert C.impact_bp(lv, 1_000) == float("inf")


def test_carry_replay_is_causal_and_charges_open_and_close():
    n = 24 * 12
    t = np.arange(T0, T0 + n * H, H)
    rate = np.where(t < T0 + 8 * D, 5e-5, -5e-5)
    df = C.frame([[x, 100.0, 1e6] for x in t], [[x, 100.0] for x in t], pd.Series(rate, index=t))
    imp = lambda usd: 0.0
    base = C.replay(df, 7.0, 4.5, imp, imp)
    assert base.cost.sum() == pytest.approx(2 * 100_000 * 11.5 / 1e4)    # one open, one close
    df2 = df.copy()
    df2.loc[df2.index >= T0 + 9 * D, "rate"] = 1.0
    b2 = C.replay(df2, 7.0, 4.5, imp, imp)
    day9 = (T0 + 9 * D) // D
    pd.testing.assert_frame_equal(base.loc[: day9 - 1], b2.loc[: day9 - 1])


# ---------------- census ----------------

def _measured():
    r = {"pool_usd_day": 100.0, "net_usd_day": -5.0, "late_usd_day": -1.0, "double_cost_usd_day": -2.0, "sharpe": -1.0, "passes": False}
    return {"hl_funding": {"net_usd_day": 9e5, "gross_usd_day": 1.5e6, "floor_share": 0.5},
            "hip3_funding": {"net_usd_day": 2e5, "gross_usd_day": 2e6, "oi_usd": 3e9},
            "hlp": {"usd_day_12m": 6e4, "usd_day_6m": 2e4, "tvl_usd": 1.4e8, "usd_day_per_100k_12m": 26.0},
            "hlp_liquidators": {"net_usd_30d": 2e6, "all_time_usd": 7e7},
            "r1": {"episodes": 10, "days": 4.0, "usd_day": 66.0, "passes": False, "double_fee_pnl": -1.0, "late_pnl": 1.0,
                   "base": {"median_hold_h": 0.02, "median_notional": 99.0}},
            "r2": dict(r), "r4": dict(r), "r5": dict(r), "r6": {"usd_day": -3.0}}


def test_census_ranks_failing_rules_at_zero_and_marks_every_claim():
    rows = CE.rows(_measured())
    assert rows[0].pool.startswith("HL main-dex funding") and rows[1].pool.startswith("HLP")
    for r in rows:
        assert r.status.split(" ")[0] in ("verified", "not", "could")
        if "fails" in r.status:
            assert r.apex_usd_day == 0.0
    md = CE.markdown(rows)
    assert "ranks at $0" in md and "Excluded" in md


def test_census_never_fills_a_missing_measurement():
    m = _measured()
    del m["hlp"]
    with pytest.raises(KeyError):
        CE.rows(m)


@pytest.mark.skipif(not (SNAP / "hlp.json.gz").exists(), reason="committed snapshot not present")
def test_committed_snapshot_hlp_and_r1_reproduce_the_report():
    vd = json.loads(gzip.open(SNAP / "hlp.json.gz", "rt", encoding="utf-8").read())
    kids = json.loads(gzip.open(SNAP / "hlp_children.json.gz", "rt", encoding="utf-8").read())
    end_ms = json.loads(gzip.open(SNAP / "ctx.json.gz", "rt", encoding="utf-8").read())["end_ms"]
    h = R.hlp(vd, kids, end_ms)
    assert h["ann_12m"] == pytest.approx(0.0959, abs=5e-4)
    assert h["usd_day_12m"] == pytest.approx(63_385, rel=1e-3)
    assert h["liquidators"]["net_usd_30d"] == pytest.approx(2_423_914, rel=1e-4)
    r1 = R.load(SNAP, "r1.json")
    assert r1["passes"] is False and r1["base"]["pnl"] == pytest.approx(263.93, abs=0.05)
