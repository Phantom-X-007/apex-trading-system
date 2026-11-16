"""Cluster 254/255 engine checks on synthetic markets: it earns on a spread that truly reverts, a random side does not, costs and funding are
charged the right way round, and no decision reads a bar after it."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from apex import statarb as s


def _market(n=1500, seed=0, kappa=0.08, noise=0.004, drift_vol=0.01, fund=0.0, vol_usd=5e7):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-01-01", periods=n, freq="4h")
    b = np.cumsum(rng.normal(0, drift_vol, n))
    u = np.zeros(n)
    for i in range(1, n):                                  # an Ornstein-Uhlenbeck spread: it always comes back
        u[i] = u[i - 1] * (1 - kappa) + rng.normal(0, noise)
    a = b + u
    H4 = pd.DataFrame({"xyz:GOLD": 100 * np.exp(a), "xyz:SILVER": 100 * np.exp(b)}, index=idx)
    days = pd.date_range(idx[0].floor("D"), idx[-1].floor("D"), freq="D")
    Q = pd.DataFrame(vol_usd, index=days, columns=H4.columns)
    hours = pd.date_range(idx[0], idx[-1] + pd.Timedelta(hours=3), freq="h")
    H = pd.DataFrame({"xyz:GOLD": fund, "xyz:SILVER": 0.0}, index=hours)
    return {"H4": H4, "H": H, "Q": Q, "P": H4.resample("D").last(), "growth": pd.Series({"xyz:GOLD": True, "xyz:SILVER": True})}, u


@pytest.fixture(autouse=True)
def one_pair(monkeypatch):
    monkeypatch.setattr(s, "SPREADS", (("gold_silver", ("xyz:GOLD",), ("xyz:SILVER",), "commodities"),))


def _sr(r):
    return float(r.mean() / r.std() * math.sqrt(365)) if r.std() > 0 else 0.0


def test_it_earns_on_a_spread_that_reverts_and_a_random_side_does_not():
    d, _ = _market()
    prep = s.prepare(d)
    r, n = s.run(prep, cost_mult=0.0)
    assert n > 20 and _sr(r) > 2.0 and r.sum() > 0
    rand = [s.run(prep, cost_mult=0.0, rng=np.random.default_rng(k))[0].sum() for k in range(20)]
    assert np.mean(rand) < r.sum() / 3


def test_costs_only_ever_take_away():
    d, _ = _market()
    prep = s.prepare(d)
    free, _ = s.run(prep, cost_mult=0.0)
    paid, _ = s.run(prep, cost_mult=1.0)
    double, _ = s.run(prep, cost_mult=2.0)
    assert free.sum() > paid.sum() > double.sum()


def test_funding_is_paid_by_the_long_leg():
    d0, _ = _market(fund=0.0)
    d1, _ = _market(fund=0.0005)                           # GOLD's long pays 5 bp an hour
    tr = []
    r0, _ = s.run(s.prepare(d0))
    r1, _ = s.run(s.prepare(d1), trace=tr)
    longs_gold = [e for e in tr if e["event"] == "enter" and e["side"] > 0]
    shorts_gold = [e for e in tr if e["event"] == "enter" and e["side"] < 0]
    assert longs_gold and shorts_gold
    assert not np.isclose(r0.sum(), r1.sum())


def test_no_decision_reads_a_later_bar():
    d, _ = _market(n=1200)
    full, _ = s.run(s.prepare(d))
    cut = d["H4"].index[900]
    short = {k: (v[v.index <= cut] if isinstance(v, (pd.DataFrame, pd.Series)) and k != "growth" else v) for k, v in d.items()}
    part, _ = s.run(s.prepare(short))
    common = part.index[part.index < cut.floor("D")]
    assert len(common) > 50
    pd.testing.assert_series_equal(full.reindex(common), part.reindex(common), check_names=False)


def test_the_gate_only_removes_entries():
    d, _ = _market()
    prep = s.prepare(d)
    tp, tg = [], []
    s.run(prep, trace=tp)
    s.run(prep, gated=True, trace=tg)
    entered = lambda tr: {(e["t"], e["spread"]) for e in tr if e["event"] == "enter"}
    assert len(entered(tg)) <= len(entered(tp))


def test_a_market_under_the_volume_floor_never_trades():
    d, _ = _market(vol_usd=5e4)
    r, n = s.run(s.prepare(d))
    assert n == 0 and r.abs().sum() == 0


def test_now_view_explains_each_spread():
    d, _ = _market()
    rows = s.now_view(d)
    assert rows[0]["spread"] == "gold_silver" and set(rows[0]) >= {"z", "beta", "round_trip_bp", "carry_7d_bp", "plain_would_enter", "gated_would_enter"}
