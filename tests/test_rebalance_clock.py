"""rebalance_clock: no look-ahead, a like-for-like control, costs and funding charged, and the 2026 holdout locked behind development."""
import json

import numpy as np
import pandas as pd

from apex import bayes_v2 as bv
from apex import rebalance_clock as rc


def _bars(days=120, seed=0, start="2024-01-01", planted=None, noise=0.004):
    """1-hour bars. planted: {utc_hour: return of that bar (open to next open)} added to every day."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=24 * days, freq="h")
    r = rng.normal(0, noise, len(idx))
    if planted:
        for h, x in planted.items():
            r[idx.hour == h] += x
    o = 100 * np.exp(np.cumsum(np.r_[0.0, r[:-1]]))
    return pd.DataFrame({"open": o, "high": o * 1.001, "low": o * 0.999, "close": o, "volume": 1.0}, index=idx)


def _random_weights(seed=0):
    def fn(raw, n):
        d = bv.resample(raw, "4h")
        g = np.random.default_rng(seed + n)
        return d, pd.Series(g.choice([-1.0, 0.0, 1.0], len(d)), index=d.index)
    return fn


def test_offsets_follow_the_learned_drift_ahead():
    mu = np.zeros(24)
    mu[1], mu[2], mu[4] = -0.002, -0.002, 0.003
    a = rc.drift_ahead(mu)
    assert np.allclose(a, [0, 0, -0.002, -0.004, -0.004, -0.001])
    assert rc.offsets(mu) == (3, 0)                       # buy after the two falling hours (earliest of the tie), sell now


def test_no_lookahead_orders_and_offsets_at_or_before_t_unchanged():
    raw = _bars(days=110, seed=3)
    build = {"BTC": _bars(days=60, seed=9, planted={1: -0.001})}
    drift = rc.learned_drift(build)
    a = rc.prepare({"BTC": raw}, {})                       # the real bayes_band weights
    assert len(a.size) > 5
    for cut in (raw.index[24 * 60], raw.index[24 * 90 + 7]):
        raw2 = raw.copy()
        later = raw2.index >= cut
        raw2.loc[later, ["open", "high", "low", "close"]] *= np.linspace(1.3, 0.6, later.sum())[:, None]
        b = rc.prepare({"BTC": raw2}, {})
        # an order decided at day d's 00:00 close is known by then; every decision strictly before the cut must be identical
        ka, kb = a.day < cut, b.day < cut
        assert ka.sum() == kb.sum() and ka.sum() > 0
        assert np.allclose(a.size[ka], b.size[kb]) and np.array_equal(a.side[ka], b.side[kb])
        assert np.array_equal(rc.rule_offsets(a, drift)[ka], rc.rule_offsets(b, drift)[kb])
    # the learned hours come from build alone: rewriting the scored period cannot move them
    assert np.allclose(rc.learned_drift(build)["BTC"], drift["BTC"])


def test_costs_charged_and_funding_at_a_four_hour_settlement():
    raw = _bars(days=40, seed=1, noise=0.0)               # flat price: what is left is cost and funding
    raw["open"] = 100.0
    rate = pd.Series(0.0005, index=pd.date_range("2024-01-01 04:00", periods=40, freq="D"))   # a 4-hour coin settling at 04:00
    book = rc.prepare({"X": raw}, {"X": rate}, weights_fn=_random_weights(2))
    assert len(book.size) > 5
    k0 = np.zeros(len(book.size), dtype=int)
    assert np.allclose(rc.shortfall_bp(book, k0), rc.SIDE_BP)                 # the baseline pays its side
    k5 = np.full(len(book.size), 5)
    # waiting five hours crosses the 04:00 settlement (bar 03:00-04:00): a buy avoids paying 5 bp, a sell misses receiving it
    assert np.allclose(rc.shortfall_bp(book, k5), rc.SIDE_BP - book.side * 5.0)
    k3 = np.full(len(book.size), 3)
    assert np.allclose(rc.shortfall_bp(book, k3), rc.SIDE_BP)                  # bars 00-03 hold no settlement
    m = rc.saving(book, k5)
    assert np.isclose(m["rule_shortfall_bp"], rc.SIDE_BP - 5.0 * (book.side * book.size).sum() / book.size.sum())
    # an 8-hour coin with no rate at its own grid hour (08) is unaffected inside this window
    assert np.allclose(rc.shortfall_bp(rc.prepare({"X": raw}, {}, weights_fn=_random_weights(2)), k5), rc.SIDE_BP)


def test_control_is_the_same_orders_at_a_random_hour_of_the_same_window():
    data = {"BTC": _bars(days=80, seed=4), "ETH": _bars(days=80, seed=5)}
    book = rc.prepare(data, {}, weights_fn=_random_weights(1))
    per_k = [rc.saving(book, np.full(len(book.size), k))["saving_bp"] for k in range(rc.WINDOW_H)]
    c = rc.controls(book, draws=400)
    assert abs(c.mean() - np.mean(per_k)) < 3 * c.std() / np.sqrt(len(c)) + 1e-9   # uniform over the same six offsets
    assert rc.saving(book, np.zeros(len(book.size), dtype=int))["saving_bp"] == 0.0
    assert c.min() >= min(per_k) - 1e-9 - 50 and c.max() <= max(per_k) + 50


def _loader(planted):
    def load():
        build = {"BTC": _bars(60, 11, "2024-01-01", planted), "ETH": _bars(60, 12, "2024-01-01", planted)}
        test = {"BTC": _bars(120, 13, "2021-01-01", planted), "ETH": _bars(120, 14, "2021-01-01", planted)}
        y26 = {"BTC": _bars(80, 15, "2025-12-01", planted)}
        return build, test, (y26, pd.Timestamp("2026-01-01")), {}
    return load


def test_holdout_refused_unless_development_passed(tmp_path):
    opened = tmp_path / "opened.txt"
    out = rc.run(open_holdout=True, loader=_loader(None), weights_fn=_random_weights(0), draws=30, opened=opened)
    assert not out["development"]["passes"]
    assert out["holdout"] == {"refused": "development did not pass, so 2026 stays locked"} and not opened.exists()
    out = rc.run(open_holdout=True, loader=_loader({1: -0.003, 2: -0.003}), weights_fn=_random_weights(0), draws=30, opened=opened)
    assert out["development"]["passes"], out["development"]
    assert out["holdout"]["passes"] and opened.read_text().split() == ["rebalance_clock"]
    # without the flag nothing past development is read
    out = rc.run(open_holdout=False, loader=_loader({1: -0.003, 2: -0.003}), weights_fn=_random_weights(0), draws=30, opened=opened)
    assert out["holdout"] is None and opened.read_text().split() == ["rebalance_clock"]


def test_cli_writes_a_timed_report(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "load_all", _loader(None))
    monkeypatch.setattr(rc, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(rc, "OPENED", tmp_path / "opened.txt")
    monkeypatch.setattr(rc, "CONTROL_DRAWS", 5)
    monkeypatch.setattr(rc, "_bayes_band", _random_weights(0))
    assert rc.main(["run", "--open-holdout"]) == 0
    files = list((tmp_path / "reports").glob("rebalance_clock_*.json"))
    assert len(files) == 1 and json.loads(files[0].read_text())["holdout"]["refused"]
